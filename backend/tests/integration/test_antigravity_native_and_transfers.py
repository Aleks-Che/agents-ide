"""Wave 3 Backend Integration Tests for Antigravity (CLI ACP + Experimental App).

Covers:
1. Profile discovery, separate CLI/App profiles & store_ids, missing-binary isolation,
   model catalog refresh, and capability probe preservation/invalidation.
2. Unified "Все" project/session aggregation, same-store deduplication across profiles,
   >200 session pagination without duplicates/drops, and empty-folder ide_only bindings.
3. Background long-turn execution on Antigravity CLI via native_chats.send_native_turn.
4. Cross-harness transfers:
   - IDE -> Antigravity CLI (continue_in / first_message_draft, saved history snapshot,
     two sequential secret redactions, stale preview rejection, two-tab concurrent send_draft,
     lost-response reconcile without creating a 2nd session, creation-marker-absent guard).
   - Antigravity CLI -> IDE (copy_chat preserving order/roles; move_chat 422 rejected).
   - IDE -> Antigravity CLI (move_chat / full_import 422 rejected without silent downgrade).
   - Antigravity App -> IDE (limited_export warning, FTS never treated as full history,
     move_chat 422 rejected).
5. Optional live zero-LLM offline probe_transfer_capabilities against local agy.exe if present.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.acp import AcpClient
from agents_ide.adapters.catalog import (
    CatalogAdapterRegistry,
    compute_store_id,
    default_catalog_registry,
)
from agents_ide.adapters.catalog_antigravity import (
    APP_CONV_SUPPORTED_USER_VERSION,
    APP_INDEX_SUPPORTED_USER_VERSION,
    AntigravityCliCatalogAdapter,
)
from agents_ide.config import Settings
from agents_ide.domain.common import new_id, utc_now
from agents_ide.domain.schemas import (
    ChatCreate,
    HarnessProfileCreate,
    HarnessProfileUpdate,
    MessageCreate,
    ProjectCreate,
)
from agents_ide.engine import antigravity_runtime
from agents_ide.engine.transfer_worker import claim_transfer_job, dispatch_transfer_once
from agents_ide.errors import AppError
from agents_ide.persistence.database import create_database, migrate
from agents_ide.persistence.models import (
    HarnessProfile as HarnessProfileModel,
)
from agents_ide.persistence.models import (
    HarnessSessionIndex as HarnessSessionIndexModel,
)
from agents_ide.persistence.models import (
    TranscriptSnapshot as TranscriptSnapshotModel,
)
from agents_ide.persistence.models import (
    TransferItem as TransferItemModel,
)
from agents_ide.persistence.models import (
    TransferJob as TransferJobModel,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.services import chats as chat_service
from agents_ide.services import harness as harness_service
from agents_ide.services import harness_capabilities as hc
from agents_ide.services import harness_discovery
from agents_ide.services import native_chats as native_svc
from agents_ide.services import projects as project_service
from agents_ide.services import transfers as transfer_svc

# ---------------------------------------------------------------------------
# Mock ACP NDJSON Server (real subprocess stdio, supports delays & faults)
# ---------------------------------------------------------------------------

_MOCK_ACP_SERVER = textwrap.dedent(
    """
    import json
    import os
    import sys
    import time
    from pathlib import Path

    state_path = Path(sys.argv[1])

    def load_state():
        return json.loads(state_path.read_text(encoding="utf-8"))

    def save_state(data):
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(state_path)

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if req_id is None:
            continue

        if method == "initialize":
            st = load_state()
            st.setdefault("pids", []).append(os.getpid())
            save_state(st)
            version = st.get("version", "1.5.16-mock")
            load_cap = bool(st.get("load_session_cap", True))
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "Mock Antigravity ACP", "version": version},
                    "authMethods": [{"id": "google-oauth"}],
                    "agentCapabilities": {
                        "loadSession": load_cap,
                        "promptCapabilities": {"image": True},
                        "sessionCapabilities": {
                            "list": {},
                            "load": {} if load_cap else False,
                            "resume": {},
                            "close": {},
                        },
                    },
                },
            })
            continue

        if method == "session/list":
            st = load_state()
            page_size = int(st.get("list_page_size", 40))
            sessions = [
                s for s in st.get("sessions", []) if not s.get("hidden_until_first_turn")
            ]
            cwd_filter = params.get("cwd")
            if cwd_filter:
                sessions = [
                    s for s in sessions
                    if (s.get("cwd") or "").lower() == cwd_filter.lower()
                ]
            start = int(params.get("cursor") or 0)
            chunk = sessions[start : start + page_size]
            nxt = str(start + page_size) if start + page_size < len(sessions) else None
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"sessions": chunk, "nextCursor": nxt},
            })
            continue

        if method == "session/new":
            st = load_state()
            seq = int(st.get("seq", 0)) + 1
            st["seq"] = seq
            sid = f"agy_sess_{seq:04d}"
            now = int(time.time())
            entry = {
                "sessionId": sid,
                "cwd": params.get("cwd") or "",
                "title": f"Session {seq}",
                "createdAt": now,
                "updatedAt": now,
                "hidden_until_first_turn": True,
            }
            st.setdefault("sessions", []).append(entry)
            st.setdefault("replays", {})[sid] = []
            st["create_count"] = int(st.get("create_count", 0)) + 1
            save_state(st)
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "sessionId": sid,
                    "cwd": entry["cwd"],
                    "configOptions": [{"id": "model", "category": "model", "name": "Model"}],
                },
            })
            continue

        if method in ("session/load", "session/resume"):
            st = load_state()
            sid = params.get("sessionId")
            found = next((s for s in st.get("sessions", []) if s.get("sessionId") == sid), None)
            if found is None:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": f"Session not found: {sid}"},
                })
                continue
            if method == "session/load":
                for upd in st.get("replays", {}).get(sid, []):
                    send({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {"sessionId": sid, "update": upd},
                    })
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "sessionId": sid,
                    "cwd": found.get("cwd"),
                    "title": found.get("title"),
                },
            })
            continue

        if method == "session/prompt":
            st = load_state()
            sid = params.get("sessionId")
            found = next((s for s in st.get("sessions", []) if s.get("sessionId") == sid), None)
            if found is None:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": f"Session not found: {sid}"},
                })
                continue
            prompt_blocks = params.get("prompt") or []
            user_text = "".join(
                b.get("text", "") for b in prompt_blocks if isinstance(b, dict)
            )
            delay = float(st.get("prompt_delay_seconds", 0.0))
            if delay > 0:
                time.sleep(delay)
            reply_text = str(st.get("reply_text", "Mock Antigravity reply"))
            found["hidden_until_first_turn"] = False
            found["updatedAt"] = int(time.time())
            replays = st.setdefault("replays", {}).setdefault(sid, [])
            replays.append({
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": user_text},
            })
            replays.append({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": reply_text},
            })
            st["prompt_count"] = int(st.get("prompt_count", 0)) + 1
            st.setdefault("prompts_received", []).append({"sessionId": sid, "text": user_text})
            drop_response = bool(st.get("drop_prompt_response_once", False))
            if drop_response:
                st["drop_prompt_response_once"] = False
            save_state(st)
            if drop_response:
                # Simulate lost response AFTER server accepted & persisted the turn!
                sys.exit(1)
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": reply_text},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"stopReason": "end_turn"},
            })
            continue

        if method in ("session/set_mode", "session/set_config_option", "session/set_model"):
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        })
    """
)


def _create_mock_acp_server(
    tmp_path: Path,
    initial_state: dict[str, Any] | None = None,
    *,
    name: str = "mock_acp",
) -> tuple[Path, Path]:
    script = tmp_path / f"{name}.py"
    state = tmp_path / f"{name}_state.json"
    script.write_text(_MOCK_ACP_SERVER, encoding="utf-8")
    state.write_text(json.dumps(initial_state or {"sessions": [], "replays": {}}), encoding="utf-8")
    return script, state


def _make_acp_client_factory(script: Path, state: Path):
    def _factory(argv: list[str], cwd: str, env: dict[str, str]) -> AcpClient:
        del argv
        return AcpClient.open([sys.executable, str(script), str(state)], cwd, env)

    return _factory


def _create_fake_exe(path: Path, payload: bytes = b"fake-binary-v1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    path.chmod(0o755)
    return path


def _path_to_file_uri(path: Path) -> str:
    posix = path.resolve().as_posix()
    prefix = "file:///" if not posix.startswith("/") else "file://"
    return prefix + quote(posix, safe="/:")


def _seed_app_sqlite_store(
    store_root: Path,
    *,
    user_version: int = APP_INDEX_SUPPORTED_USER_VERSION,
    conversations: list[dict[str, Any]] | None = None,
    fts_rows: list[tuple[str, str, int]] | None = None,
    create_conv_dbs: bool = True,
) -> Path:
    store_root.mkdir(parents=True, exist_ok=True)
    db_path = store_root / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(f"PRAGMA user_version = {user_version}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                step_count INTEGER,
                last_modified_time REAL,
                workspace_uris TEXT,
                status TEXT,
                source TEXT,
                project_id TEXT,
                agent_name TEXT,
                parent_conversation_id TEXT,
                nesting_depth INTEGER DEFAULT 0,
                not_fully_idle INTEGER DEFAULT 0,
                killed INTEGER DEFAULT 0,
                last_user_input_time REAL,
                group_id TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE conversations_fts (
                conversation_id TEXT,
                content TEXT,
                archived INTEGER DEFAULT 0
            )
            """
        )
        for row in conversations or []:
            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, status, project_id, nesting_depth, not_fully_idle, killed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["conversation_id"],
                    row.get("title", "App Chat"),
                    row.get("preview", "Partial preview snippet"),
                    row.get("step_count", 4),
                    row.get("last_modified_time", time.time()),
                    json.dumps(row.get("workspace_uris", [])),
                    row.get("status", "CASCADE_RUN_STATUS_IDLE"),
                    row.get("project_id"),
                    row.get("nesting_depth", 0),
                    row.get("not_fully_idle", 0),
                    row.get("killed", 0),
                ),
            )
        for cid, content, archived in fts_rows or []:
            conn.execute(
                "INSERT INTO conversations_fts (conversation_id, content, archived) "
                "VALUES (?, ?, ?)",
                (cid, content, archived),
            )
        conn.commit()
    finally:
        conn.close()

    if create_conv_dbs:
        conv_dir = store_root / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        for row in conversations or []:
            conv_path = conv_dir / f"{row['conversation_id']}.db"
            cconn = sqlite3.connect(str(conv_path))
            try:
                cconn.execute(f"PRAGMA user_version = {APP_CONV_SUPPORTED_USER_VERSION}")
                cconn.execute(
                    "CREATE TABLE steps ("
                    "id INTEGER PRIMARY KEY, step_format INTEGER, step_payload BLOB"
                    ")"
                )
                cconn.execute(
                    "INSERT INTO steps (step_format, step_payload) VALUES (0, ?)",
                    (b"\x08\x01\x12\x05proto",),
                )
                cconn.commit()
            finally:
                cconn.close()
    return db_path


@pytest.fixture
def db_env(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], Path]]:
    data_dir = tmp_path / "ide_data"
    settings = Settings(
        data_dir=data_dir,
        port=18779,
        frontend_dir=tmp_path / "frontend",
        dev_origin="http://127.0.0.1:5173",
    )
    prepare_data_dir(data_dir)
    migrate(settings)
    engine = create_database(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory, data_dir
    finally:
        native_svc.stop_background_turns(timeout=5.0)
        native_svc.clear_native_turn_registry()
        default_catalog_registry.clear_overrides()
        engine.dispose()


def _open_db(factory: sessionmaker[Session], data_dir: Path) -> Session:
    db = factory()
    db.info["data_dir"] = data_dir
    return db


def _run_claimed_job(
    factory: sessionmaker[Session],
    data_dir: Path,
    registry: CatalogAdapterRegistry,
) -> str:
    claim = claim_transfer_job(factory, "test-worker")
    assert claim is not None
    dispatch_transfer_once(factory, data_dir, claim, registry=registry)
    return claim.job_id


# ---------------------------------------------------------------------------
# 1. Profile Discovery, Creation, Diagnostics & Capability Preservation
# ---------------------------------------------------------------------------


def test_discovery_creates_separate_cli_and_app_profiles_and_handles_missing_binaries(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, data_dir = db_env
    codex_exe = _create_fake_exe(tmp_path / "bin/codex.exe")
    cli_exe = _create_fake_exe(tmp_path / "bin/agy.exe")
    app_ls_exe = _create_fake_exe(tmp_path / "app/resources/bin/language_server.exe")

    monkeypatch.setattr(
        harness_discovery,
        "discover_executables",
        lambda: {"codex": str(codex_exe)},
    )
    monkeypatch.setattr(
        harness_discovery,
        "discover_antigravity_variants",
        lambda: {
            "cli": {"executable_path": str(cli_exe), "version": "1.5.16", "diagnostic": None},
            "app": {
                "executable_path": str(app_ls_exe),
                "app_executable_path": None,
                "version": "2.33.0",
                "diagnostic": None,
            },
        },
    )

    with _open_db(factory, data_dir) as db:
        discovered = harness_service.discover_harnesses(db)
        db.commit()

        assert len(discovered) == 3
        kinds = [p.harness_kind for p in discovered]
        assert kinds == ["codex", "antigravity", "antigravity"]

        cli_prof = next(p for p in discovered if p.settings.get("client_variant") == "cli")
        app_prof = next(p for p in discovered if p.settings.get("client_variant") == "app")
        assert cli_prof.id != app_prof.id
        assert cli_prof.name == "Antigravity CLI"
        assert app_prof.name == "Antigravity App (экспериментальный)"
        assert cli_prof.settings["permission_mode"] == "default"
        assert app_prof.settings["permission_mode"] == "default"

        cli_store_id = compute_store_id("antigravity", settings=cli_prof.settings)
        app_store_id = compute_store_id("antigravity", settings=app_prof.settings)
        assert cli_store_id != app_store_id

        # Idempotent second call preserves IDs and versions
        again = harness_service.discover_harnesses(db)
        db.commit()
        assert [p.id for p in again] == [p.id for p in discovered]

        # App profile can be updated cleanly (execution=False)
        updated_app = harness_service.update_harness(
            db,
            app_prof.id,
            HarnessProfileUpdate(
                expected_version=app_prof.version,
                settings={**app_prof.settings, "gemini_dir": str(tmp_path / "custom_gemini")},
            ),
        )
        db.commit()
        assert updated_app.settings["client_variant"] == "app"

        # Missing executable on CLI profile produces clear diagnostic mentioning agy.exe
        missing_cli = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="Missing CLI",
                harness_kind="antigravity",
                executable_path=str(tmp_path / "does_not_exist/agy.exe"),
                settings={"client_variant": "cli", "permission_mode": "default"},
            ),
        )
        missing_app = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="Missing App",
                harness_kind="antigravity",
                executable_path=None,
                settings={"client_variant": "app", "permission_mode": "default"},
            ),
        )
        db.commit()

        probe_cli = harness_service.probe_harness(db, missing_cli.id)
        db.commit()
        assert probe_cli.status == "failed"
        assert probe_cli.detail is not None and "agy.exe" in probe_cli.detail

        probe_app = harness_service.probe_harness(db, missing_app.id)
        db.commit()
        assert probe_app.status == "failed"
        assert probe_app.detail is not None and "language_server.exe" in probe_app.detail

        # Other profile (CLI with valid mock probe) still refreshes model catalog cleanly
        monkeypatch.setattr(
            antigravity_runtime,
            "probe_executable",
            lambda exe, settings=None, workspace_path=None: (
                "1.5.16",
                [
                    {
                        "id": "gemini-2.5-pro",
                        "name": "Gemini 2.5 Pro",
                        "metadata": {"source": "cli_models"},
                    }
                ],
            ),
        )
        cat = harness_service.refresh_model_catalog(db, cli_prof.id, force=True)
        assert cat.status == "fresh"
        assert [m.id for m in cat.models] == ["gemini-2.5-pro"]


def test_capability_probe_preserves_and_invalidates_antigravity_transfer_caps(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, data_dir = db_env
    cli_exe = _create_fake_exe(tmp_path / "bin/agy.exe")
    gemini_1 = tmp_path / "gemini_1"
    gemini_2 = tmp_path / "gemini_2"
    gemini_1.mkdir()
    gemini_2.mkdir()

    script, state_path = _create_mock_acp_server(
        tmp_path, {"version": "1.5.16", "sessions": [], "replays": {}}
    )
    acp_factory = _make_acp_client_factory(script, state_path)

    # Redirect AntigravityRuntime.start to launch our mock ACP server
    orig_start = antigravity_runtime.AntigravityRuntime.start

    def _patched_start(cls, *, executable, workspace_path, settings=None, **kwargs):
        return orig_start(
            executable=executable,
            workspace_path=workspace_path,
            settings=settings,
            command_override=[sys.executable, str(script), str(state_path)],
            **kwargs,
        )

    monkeypatch.setattr(
        antigravity_runtime.AntigravityRuntime, "start", classmethod(_patched_start)
    )

    with _open_db(factory, data_dir) as db:
        cli_profile = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="AGY CLI CapTest",
                harness_kind="antigravity",
                executable_path=str(cli_exe),
                settings={
                    "client_variant": "cli",
                    "permission_mode": "default",
                    "gemini_dir": str(gemini_1),
                    "app_data_dir": "antigravity-cli",
                },
            ),
        )
        db.commit()

        # 1. Run regular capability probe (CLI ACP)
        cap_report = hc.probe(db, cli_profile.id)
        db.commit()
        assert cap_report.status == "ok"
        assert cap_report.transport == "antigravity_acp"
        assert cap_report.version == "1.5.16"
        assert cap_report.protocol_version == 1
        assert cap_report.capabilities["prompt"] == "verified"
        assert cap_report.capabilities["load_session"] == "verified"
        assert cap_report.capabilities["list_sessions"] == "verified"
        assert cap_report.capabilities["resume_session"] == "verified"
        assert cap_report.capabilities["image_prompts"] == "advertised"
        assert cap_report.capabilities["structured_output"] == "unverified"

        # 2. Run isolated transfer probe (separate ACP process verification!)
        t_report = hc.probe_transfer_capabilities(
            db,
            cli_profile.id,
            adapter_factory=lambda kind, path, ws, env: AntigravityCliCatalogAdapter(
                path,
                settings={
                    "client_variant": "cli",
                    "gemini_dir": env["GEMINI_DIR"],
                    "app_data_dir": "antigravity-cli",
                    "cloud_code_endpoint": "http://127.0.0.1:1",
                },
                workspace_path=str(ws),
                client_factory=acp_factory,
            ),
        )
        db.commit()
        assert t_report.transfer_capabilities["create_session"] == "verified"
        assert t_report.transfer_capabilities["first_message_draft"] == "verified"
        assert t_report.transfer_capabilities["list_sessions"] == "verified"
        assert t_report.transfer_capabilities["read_history"] == "verified"
        assert t_report.transfer_capabilities["import_with_roles"] == "unsupported"
        assert t_report.transfer_capabilities["context_handoff"] == "unsupported"
        assert t_report.transfer_capabilities["archive_session"] == "unsupported"
        assert t_report.transfer_capabilities["restore_session"] == "unsupported"
        assert t_report.transfer_capabilities["concurrent_write_guard"] == "unsupported"
        verified_at = t_report.transfer_verified_at
        assert verified_at is not None

        # 3. Re-running regular probe with UNCHANGED version + store preserves transfer caps!
        preserved = hc.probe(db, cli_profile.id)
        db.commit()
        assert preserved.status == "ok"
        assert preserved.transfer_capabilities == t_report.transfer_capabilities
        assert preserved.transfer_verified_at == verified_at

        # 4. Changing observed binary version invalidates/resets transfer capabilities!
        st = json.loads(state_path.read_text(encoding="utf-8"))
        st["version"] = "1.6.0-upgraded"
        state_path.write_text(json.dumps(st), encoding="utf-8")

        after_ver_change = hc.probe(db, cli_profile.id)
        db.commit()
        assert after_ver_change.status == "ok"
        assert after_ver_change.version == "1.6.0-upgraded"
        assert after_ver_change.transfer_verified_at is None
        assert all(v == "unverified" for v in after_ver_change.transfer_capabilities.values())

        # 5. Re-verify transfer caps, then change store (gemini_dir) -> stale & reset!
        t_report2 = hc.probe_transfer_capabilities(
            db,
            cli_profile.id,
            adapter_factory=lambda kind, path, ws, env: AntigravityCliCatalogAdapter(
                path,
                settings={
                    "client_variant": "cli",
                    "gemini_dir": env["GEMINI_DIR"],
                    "app_data_dir": "antigravity-cli",
                    "cloud_code_endpoint": "http://127.0.0.1:1",
                },
                workspace_path=str(ws),
                client_factory=acp_factory,
            ),
        )
        db.commit()
        assert t_report2.transfer_capabilities["first_message_draft"] == "verified"

        model_row = db.get(HarnessProfileModel, cli_profile.id)
        assert model_row is not None
        updated_cfg = json.loads(model_row.settings_json)
        updated_cfg["gemini_dir"] = str(gemini_2)
        model_row.settings_json = json.dumps(updated_cfg)
        db.commit()

        stale = hc.read_report(db, cli_profile.id)
        assert stale.status == "stale"
        assert all(v == "unverified" for v in stale.transfer_capabilities.values())

        after_store_change = hc.probe(db, cli_profile.id)
        db.commit()
        assert after_store_change.transfer_verified_at is None
        assert all(v == "unverified" for v in after_store_change.transfer_capabilities.values())

        # 6. Antigravity App read-only capability probe (v3 valid vs v99 mismatch)
        app_gemini = tmp_path / "app_gemini"
        _seed_app_sqlite_store(
            app_gemini / "antigravity",
            user_version=3,
            conversations=[{"conversation_id": "conv-1", "title": "App Conv"}],
        )
        app_prof = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="AGY App CapTest",
                harness_kind="antigravity",
                executable_path=None,
                settings={
                    "client_variant": "app",
                    "gemini_dir": str(app_gemini),
                    "app_data_dir": "antigravity",
                },
            ),
        )
        db.commit()

        app_cap = hc.probe(db, app_prof.id)
        db.commit()
        assert app_cap.status == "ok"
        assert app_cap.transport == "antigravity_app"
        assert app_cap.capabilities["list_sessions"] == "verified"
        assert app_cap.capabilities["read_full_history"] == "unverified"
        assert app_cap.capabilities["create_session"] == "unsupported"
        assert app_cap.capabilities["send_turn"] == "unsupported"
        assert app_cap.capabilities["structured_output"] == "unsupported"
        assert any("user_version=3" in n for n in app_cap.notes)
        assert any("Экспериментальный" in n for n in app_cap.notes)

        app_t = hc.probe_transfer_capabilities(db, app_prof.id)
        db.commit()
        assert app_t.transfer_capabilities["list_sessions"] == "verified"
        assert app_t.transfer_capabilities["read_history"] == "unverified"
        assert app_t.transfer_capabilities["first_message_draft"] == "unsupported"
        assert app_t.transfer_capabilities["import_with_roles"] == "unsupported"
        assert app_t.transfer_capabilities["concurrent_write_guard"] == "unsupported"

        # Unsupported App schema version -> list_sessions unverified with mismatch note
        bad_gemini = tmp_path / "bad_app_gemini"
        _seed_app_sqlite_store(bad_gemini / "antigravity", user_version=99, conversations=[])
        bad_app = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="AGY App BadSchema",
                harness_kind="antigravity",
                executable_path=None,
                settings={
                    "client_variant": "app",
                    "gemini_dir": str(bad_gemini),
                    "app_data_dir": "antigravity",
                },
            ),
        )
        db.commit()
        bad_cap = hc.probe(db, bad_app.id)
        db.commit()
        assert bad_cap.capabilities["list_sessions"] == "unverified"
        assert any("user_version=99" in n for n in bad_cap.notes)


# ---------------------------------------------------------------------------
# 2. Unified "Все" Mode, Same-Store Deduplication, >200 Pagination & Empty Binding
# ---------------------------------------------------------------------------


def test_unified_all_mode_dedup_pagination_and_empty_folder_binding(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    shared_ws = tmp_path / "shared_repo"
    shared_ws.mkdir()
    empty_ws = tmp_path / "empty_repo"
    empty_ws.mkdir()

    cli_exe = _create_fake_exe(tmp_path / "bin/agy.exe")
    cli_gemini = tmp_path / "cli_gemini"
    app_gemini = tmp_path / "app_gemini"

    # Seed 215 CLI sessions (>200) on shared_ws
    base_ts = int(time.time()) - 10_000
    cli_sessions = [
        {
            "sessionId": f"cli_s_{idx:03d}",
            "cwd": str(shared_ws.resolve()),
            "title": f"CLI Session {idx:03d}",
            "createdAt": base_ts + idx,
            "updatedAt": base_ts + idx,
            "hidden_until_first_turn": False,
        }
        for idx in range(215)
    ]
    script, state_path = _create_mock_acp_server(
        tmp_path,
        {"sessions": cli_sessions, "replays": {}, "list_page_size": 37},
        name="acp_215",
    )
    acp_factory = _make_acp_client_factory(script, state_path)

    # Seed App SQLite store on the same shared_ws with distinct external project_id
    _seed_app_sqlite_store(
        app_gemini / "antigravity",
        conversations=[
            {
                "conversation_id": "app_conv_001",
                "title": "App Shared Session",
                "project_id": "app-native-proj-shared",
                "workspace_uris": [_path_to_file_uri(shared_ws)],
                "last_modified_time": float(base_ts + 500),
            }
        ],
    )

    registry = CatalogAdapterRegistry()

    with _open_db(factory, data_dir) as db:
        # Local IDE project + chat on shared_ws
        local_proj = project_service.create_project(
            db, ProjectCreate(name="Shared Repo", workspace_path=str(shared_ws))
        )
        chat_service.create_chat(db, local_proj.id, ChatCreate(title="IDE Local Chat"))

        # Two CLI profiles pointing to the SAME physical store (same store_id!)
        cli_settings = {
            "client_variant": "cli",
            "permission_mode": "default",
            "gemini_dir": str(cli_gemini),
            "app_data_dir": "antigravity-cli",
        }
        cli_p1 = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="Antigravity CLI Primary",
                harness_kind="antigravity",
                executable_path=str(cli_exe),
                settings=cli_settings,
            ),
        )
        cli_p2 = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="Antigravity CLI Duplicate Store",
                harness_kind="antigravity",
                executable_path=str(cli_exe),
                settings=cli_settings,
            ),
        )
        app_p = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="Antigravity App Exp",
                harness_kind="antigravity",
                executable_path=None,
                settings={
                    "client_variant": "app",
                    "gemini_dir": str(app_gemini),
                    "app_data_dir": "antigravity",
                },
            ),
        )
        db.commit()

        for pid in (cli_p1.id, cli_p2.id):
            registry.register_override(
                pid,
                lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                    profile.executable_path or str(cli_exe),
                    settings=json.loads(profile.settings_json),
                    workspace_path=workspace_path or str(shared_ws),
                    timeout=timeout,
                    client_factory=acp_factory,
                ),
            )

        # 1. Unified "all" projects deduplicates shared_ws ONCE with IDE + CLI + App sources
        unified = native_svc.list_unified_projects(
            db, source_filter="all", data_dir=data_dir, registry=registry
        )
        db.commit()
        shared_entries = [
            it for it in unified.items if Path(it.canonical_path).resolve() == shared_ws.resolve()
        ]
        assert len(shared_entries) == 1
        sources = shared_entries[0].sources
        assert any(
            s.source_kind == "ide" and s.external_project_id == local_proj.id for s in sources
        )
        cli_sources = [s for s in sources if s.profile_id == cli_p1.id]
        app_sources = [s for s in sources if s.profile_id == app_p.id]
        assert len(cli_sources) == 1 and cli_sources[0].binding_id is not None
        assert len(app_sources) == 1
        assert app_sources[0].external_project_id == "app-native-proj-shared"
        assert app_sources[0].binding_id is not None
        assert cli_sources[0].store_id != app_sources[0].store_id

        # 2. Empty folder shows ide_only_until_first_message binding when bound to Antigravity CLI
        empty_local = project_service.create_project(
            db, ProjectCreate(name="Empty Repo", workspace_path=str(empty_ws))
        )
        probe_s, probe_st = _create_mock_acp_server(tmp_path, name="acp_empty_cap")
        _seed_verified_cli_caps(db, cli_p1.id, probe_s, probe_st)
        empty_prev = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="copy_project",
                source_kind="ide",
                target_kind="antigravity",
                target_profile_id=cli_p1.id,
                source_project_id=empty_local.id,
                source_cwd=str(empty_ws),
                requested_mode="first_message_draft",
            ),
            registry=registry,
            data_dir=data_dir,
        )
        assert empty_prev.empty_binding_only is True
        empty_job = transfer_svc.create_transfer(
            db,
            transfer_svc.TransferCreateRequest(
                preview_id=empty_prev.preview_id,
                preview_checksum=empty_prev.checksum,
                idempotency_key="empty-folder-binding-agy",
                mode="first_message_draft",
                confirm_empty_binding_only=True,
            ),
            data_dir=data_dir,
        )
        db.commit()

        assert _run_claimed_job(factory, data_dir, registry) == empty_job.id

        unified_with_empty = native_svc.list_unified_projects(
            db, source_filter="all", data_dir=data_dir, registry=registry
        )
        db.commit()
        empty_entries = [
            it
            for it in unified_with_empty.items
            if Path(it.canonical_path).resolve() == empty_ws.resolve()
        ]
        assert len(empty_entries) == 1
        agy_empty_sources = [s for s in empty_entries[0].sources if s.profile_id == cli_p1.id]
        assert len(agy_empty_sources) == 1
        assert agy_empty_sources[0].binding_status == "ide_only_until_first_message"

        # 3. Unified sessions across >200 CLI sessions + App + IDE with two same-store CLI profiles:
        #    ZERO duplicate sessions and ZERO dropped sessions!
        collected: list[tuple[str, str]] = []
        cursor: str | None = None
        pages = 0
        while True:
            page = native_svc.list_unified_sessions(
                db,
                source_filter="all",
                cwd=str(shared_ws),
                limit=50,
                cursor=cursor,
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            pages += 1
            for item in page.items:
                collected.append((item.store_id, item.external_session_id))
            if not page.has_more:
                break
            assert page.next_cursor is not None
            cursor = page.next_cursor
            assert pages < 20

        # 215 CLI (deduplicated across cli_p1 & cli_p2!) + 1 App + 1 IDE = 217 unique sessions
        assert len(collected) == 217
        assert len(set(collected)) == 217
        cli_ids = {sid for _, sid in collected if sid.startswith("cli_s_")}
        assert cli_ids == {f"cli_s_{idx:03d}" for idx in range(215)}
        assert any(sid == "app_conv_001" for _, sid in collected)

        # 4. source_filter="antigravity" returns only Antigravity sessions (215 CLI + 1 App = 216)
        ag_only = native_svc.list_unified_sessions(
            db,
            source_filter="antigravity",
            cwd=str(shared_ws),
            limit=200,
            data_dir=data_dir,
            registry=registry,
        )
        db.commit()
        assert all(item.source_kind == "antigravity" for item in ag_only.items)
        assert len(ag_only.items) == 200
        assert ag_only.has_more is True


# ---------------------------------------------------------------------------
# 3. Background Long-Turn Execution on Antigravity CLI
# ---------------------------------------------------------------------------


def test_antigravity_cli_background_long_turn_completes_after_http_return(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    ws = tmp_path / "turn_repo"
    ws.mkdir()
    cli_exe = _create_fake_exe(tmp_path / "bin/agy.exe")

    script, state_path = _create_mock_acp_server(
        tmp_path,
        {
            "sessions": [
                {
                    "sessionId": "agy_slow_01",
                    "cwd": str(ws.resolve()),
                    "title": "Slow Turn Session",
                    "createdAt": int(time.time()),
                    "updatedAt": int(time.time()),
                    "hidden_until_first_turn": False,
                }
            ],
            "replays": {"agy_slow_01": []},
            "prompt_delay_seconds": 0.45,
            "reply_text": "Completed after background handoff",
        },
        name="acp_slow",
    )
    acp_factory = _make_acp_client_factory(script, state_path)
    registry = CatalogAdapterRegistry()

    with _open_db(factory, data_dir) as db:
        profile = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="AGY Slow CLI",
                harness_kind="antigravity",
                executable_path=str(cli_exe),
                settings={"client_variant": "cli", "gemini_dir": str(tmp_path / "g_slow")},
            ),
        )
        db.commit()

        registry.register_override(
            profile.id,
            lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                profile.executable_path or str(cli_exe),
                settings=json.loads(profile.settings_json),
                workspace_path=workspace_path or str(ws),
                timeout=timeout,
                client_factory=acp_factory,
            ),
        )

        # Short initial_wait triggers immediate background handoff while ACP turn continues
        started = time.monotonic()
        initial_turn = native_svc.send_native_turn(
            db,
            profile.id,
            "agy_slow_01",
            text="Run a long background turn",
            registry=registry,
            initial_wait_seconds=0.05,
            max_wait_seconds=15.0,
        )
        elapsed = time.monotonic() - started
        assert initial_turn.status == "running"
        assert elapsed < 0.35

        # Wait for background daemon thread to complete and persist final status & reply
        assert native_svc.wait_for_background_turns(timeout=10.0)
        final_turn = native_svc.get_native_turn(profile.id, "agy_slow_01", initial_turn.turn_id)
        assert final_turn.status == "completed"
        assert final_turn.assistant_text == "Completed after background handoff"

        # Index row persisted with updated timestamp
        idx_row = db.scalar(
            select(HarnessSessionIndexModel).where(
                HarnessSessionIndexModel.external_session_id == "agy_slow_01"
            )
        )
        assert idx_row is not None and idx_row.source_updated_at is not None


# ---------------------------------------------------------------------------
# 4. Cross-Harness Transfers (IDE <-> Antigravity CLI, Antigravity App -> IDE)
# ---------------------------------------------------------------------------


def _seed_verified_cli_caps(
    db: Session,
    profile_id: str,
    script: Path,
    state_path: Path,
) -> hc.HarnessCapabilityReport:
    acp_factory = _make_acp_client_factory(script, state_path)
    report = hc.probe_transfer_capabilities(
        db,
        profile_id,
        adapter_factory=lambda kind, path, ws, env: AntigravityCliCatalogAdapter(
            path,
            settings={
                "client_variant": "cli",
                "gemini_dir": env["GEMINI_DIR"],
                "app_data_dir": "antigravity-cli",
                "cloud_code_endpoint": "http://127.0.0.1:1",
            },
            workspace_path=str(ws),
            client_factory=acp_factory,
        ),
    )
    db.commit()
    return report


def test_ide_to_antigravity_cli_draft_redactions_concurrency_and_reconcile(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    ws = tmp_path / "xfer_repo"
    ws.mkdir()
    cli_exe = _create_fake_exe(tmp_path / "bin/agy.exe")
    cli_gemini = tmp_path / "xfer_cli_gemini"

    script, state_path = _create_mock_acp_server(
        tmp_path,
        {"sessions": [], "replays": {}, "reply_text": "Continuing from draft!"},
        name="acp_xfer",
    )
    acp_factory = _make_acp_client_factory(script, state_path)
    registry = CatalogAdapterRegistry()

    secret_1 = "sk-proj-1234567890ABCDEFGHIJKLMN"
    secret_2 = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"

    with _open_db(factory, data_dir) as db:
        proj = project_service.create_project(
            db, ProjectCreate(name="Xfer Repo", workspace_path=str(ws))
        )
        chat = chat_service.create_chat(db, proj.id, ChatCreate(title="Secret Chat"))
        chat_service.add_message(
            db,
            chat.id,
            MessageCreate(
                role="user",
                content=f"Please rotate {secret_1} and also check {secret_2} before deploy.",
            ),
        )
        chat_service.add_message(
            db,
            chat.id,
            MessageCreate(role="assistant", content="Understood, will inspect both tokens."),
        )

        cli_prof = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="AGY CLI Target",
                harness_kind="antigravity",
                executable_path=str(cli_exe),
                settings={
                    "client_variant": "cli",
                    "permission_mode": "default",
                    "gemini_dir": str(cli_gemini),
                    "app_data_dir": "antigravity-cli",
                },
            ),
        )
        db.commit()

        # Verify capabilities on separate mock server so xfer state stays clean
        probe_script, probe_state = _create_mock_acp_server(tmp_path, name="acp_cap_only")
        _seed_verified_cli_caps(db, cli_prof.id, probe_script, probe_state)

        registry.register_override(
            cli_prof.id,
            lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                profile.executable_path or str(cli_exe),
                settings=json.loads(profile.settings_json),
                workspace_path=workspace_path or str(ws),
                timeout=timeout,
                client_factory=acp_factory,
            ),
        )

        # 1. IDE -> Antigravity CLI move_chat / full_import MUST be strictly rejected (422)!
        move_prev = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="move_chat",
                source_kind="ide",
                target_kind="antigravity",
                target_profile_id=cli_prof.id,
                source_project_id=proj.id,
                source_cwd=str(ws),
                session_ids=[chat.id],
                requested_mode="full_import",
            ),
            registry=registry,
            data_dir=data_dir,
        )
        assert "full_import" not in move_prev.available_modes
        assert move_prev.selected_mode is None
        with pytest.raises(AppError) as exc_move:
            transfer_svc.create_transfer(
                db,
                transfer_svc.TransferCreateRequest(
                    preview_id=move_prev.preview_id,
                    preview_checksum=move_prev.checksum,
                    idempotency_key="move-ide-to-agy-blocked",
                    mode="full_import",
                ),
                data_dir=data_dir,
            )
        assert exc_move.value.status == 422

        # 2. Sequential redactions: find both secrets, redact 1st, then redact 1st + 2nd
        p0 = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="continue_in",
                source_kind="ide",
                target_kind="antigravity",
                target_profile_id=cli_prof.id,
                source_project_id=proj.id,
                source_cwd=str(ws),
                session_ids=[chat.id],
                requested_mode="first_message_draft",
            ),
            registry=registry,
            data_dir=data_dir,
        )
        assert p0.available_modes == ["first_message_draft"]
        assert p0.selected_mode == "first_message_draft"
        findings_0 = p0.items[0].secret_findings
        assert len(findings_0) >= 2
        fid_1 = findings_0[0].finding_id

        p1 = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="continue_in",
                source_kind="ide",
                target_kind="antigravity",
                target_profile_id=cli_prof.id,
                source_project_id=proj.id,
                source_cwd=str(ws),
                session_ids=[chat.id],
                requested_mode="first_message_draft",
                redact_finding_ids={chat.id: [fid_1]},
            ),
            registry=registry,
            data_dir=data_dir,
        )
        findings_1 = p1.items[0].secret_findings
        assert len(findings_1) >= 1
        fid_2 = findings_1[0].finding_id

        p2 = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="continue_in",
                source_kind="ide",
                target_kind="antigravity",
                target_profile_id=cli_prof.id,
                source_project_id=proj.id,
                source_cwd=str(ws),
                session_ids=[chat.id],
                requested_mode="first_message_draft",
                redact_finding_ids={chat.id: [fid_1, fid_2]},
            ),
            registry=registry,
            data_dir=data_dir,
        )
        assert p2.items[0].context_preview_text is not None
        assert secret_1 not in p2.items[0].context_preview_text
        assert secret_2 not in p2.items[0].context_preview_text

        # Stale preview checksum rejected (409)
        with pytest.raises(AppError) as exc_stale:
            transfer_svc.create_transfer(
                db,
                transfer_svc.TransferCreateRequest(
                    preview_id=p2.preview_id,
                    preview_checksum="0" * 64,
                    idempotency_key="stale-checksum-test",
                    mode="first_message_draft",
                ),
                data_dir=data_dir,
            )
        assert exc_stale.value.status == 409

        # Create job from valid redacted preview & run worker
        job = transfer_svc.create_transfer(
            db,
            transfer_svc.TransferCreateRequest(
                preview_id=p2.preview_id,
                preview_checksum=p2.checksum,
                idempotency_key="ide-to-agy-draft-ok",
                mode="first_message_draft",
            ),
            data_dir=data_dir,
        )
        assert job.state == "queued"

    # Dispatch worker outside DB session
    processed = _run_claimed_job(factory, data_dir, registry)
    assert processed == job.id

    with _open_db(factory, data_dir) as db:
        detail = transfer_svc.get_transfer(db, job.id, data_dir=data_dir)
        assert detail.state == "draft_ready"
        item = detail.items[0]
        assert item.state == "draft_ready"
        assert item.target_session_id is not None
        assert item.draft_text is not None
        assert secret_1 not in item.draft_text
        assert secret_2 not in item.draft_text
        assert item.verification.get("hidden_until_first_turn") is True

        # Saved history snapshot persisted in IDE
        assert item.snapshot_id is not None
        snap = db.get(TranscriptSnapshotModel, item.snapshot_id)
        assert snap is not None and snap.retention_kind == "saved_history"

        # 0 LLM prompts invoked so far!
        st_before = json.loads(state_path.read_text(encoding="utf-8"))
        assert st_before.get("prompt_count", 0) == 0
        assert st_before.get("create_count", 0) == 1

        # 3. Two-tab concurrent send_draft -> only ONE turn invoked!
        results: list[Any] = []
        errors: list[AppError] = []
        barrier = threading.Barrier(2)

        def _tab_send() -> None:
            with _open_db(factory, data_dir) as tab_db:
                barrier.wait(timeout=5.0)
                try:
                    res = transfer_svc.perform_transfer_action(
                        tab_db,
                        job.id,
                        action="send_draft",
                        expected_version=detail.state_version,
                        registry=registry,
                        data_dir=data_dir,
                    )
                    results.append(res)
                except AppError as exc:
                    errors.append(exc)

        t1 = threading.Thread(target=_tab_send)
        t2 = threading.Thread(target=_tab_send)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert len(results) == 1
        assert len(errors) == 1
        assert errors[0].status == 409
        assert results[0].state == "completed"
        st_after_send = json.loads(state_path.read_text(encoding="utf-8"))
        assert st_after_send.get("prompt_count") == 1
        assert st_after_send.get("create_count") == 1

        # 4. Lost-response reconcile on a second draft job verifies existing target_session_id
        #    WITHOUT creating a second session!
        p_lost = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="continue_in",
                source_kind="ide",
                target_kind="antigravity",
                target_profile_id=cli_prof.id,
                source_project_id=proj.id,
                source_cwd=str(ws),
                session_ids=[chat.id],
                requested_mode="first_message_draft",
                redact_finding_ids={chat.id: [fid_1, fid_2]},
            ),
            registry=registry,
            data_dir=data_dir,
        )
        job_lost = transfer_svc.create_transfer(
            db,
            transfer_svc.TransferCreateRequest(
                preview_id=p_lost.preview_id,
                preview_checksum=p_lost.checksum,
                idempotency_key="ide-to-agy-lost-resp",
                mode="first_message_draft",
            ),
            data_dir=data_dir,
        )

    assert _run_claimed_job(factory, data_dir, registry) == job_lost.id

    # Inject lost response AFTER mock server persists the prompt turn
    st_inj = json.loads(state_path.read_text(encoding="utf-8"))
    st_inj["drop_prompt_response_once"] = True
    creates_before_send = st_inj["create_count"]
    state_path.write_text(json.dumps(st_inj), encoding="utf-8")

    with _open_db(factory, data_dir) as db:
        lost_detail = transfer_svc.get_transfer(db, job_lost.id, data_dir=data_dir)
        orig_target_sid = lost_detail.items[0].target_session_id
        assert orig_target_sid is not None

        uncertain = transfer_svc.perform_transfer_action(
            db,
            job_lost.id,
            action="send_draft",
            expected_version=lost_detail.state_version,
            registry=registry,
            data_dir=data_dir,
        )
        assert uncertain.state == "needs_reconciliation"
        assert uncertain.items[0].target_session_id == orig_target_sid

        reconciled = transfer_svc.perform_transfer_action(
            db,
            job_lost.id,
            action="reconcile",
            expected_version=uncertain.state_version,
            registry=registry,
            data_dir=data_dir,
        )
        assert reconciled.state == "completed"
        assert reconciled.items[0].state == "verified"
        assert reconciled.items[0].target_session_id == orig_target_sid

        st_after_rec = json.loads(state_path.read_text(encoding="utf-8"))
        assert st_after_rec["create_count"] == creates_before_send

        # 5. Creation-marker-absent reconcile (target_session_id is None) MUST NOT requeue
        #    to create a second Antigravity session!
        now = utc_now()
        orphan_job = TransferJobModel(
            id=new_id(),
            operation="continue_in",
            mode="first_message_draft",
            format_version="TranscriptV1",
            idempotency_key="orphan-agy-reconcile",
            request_hash="h" * 64,
            preview_id=p_lost.preview_id,
            preview_checksum=p_lost.checksum,
            source_kind="ide",
            source_profile_id=None,
            source_store_id=compute_store_id("ide", data_dir=str(data_dir)),
            target_kind="antigravity",
            target_profile_id=cli_prof.id,
            target_store_id=compute_store_id("antigravity", settings=cli_prof.settings),
            source_workspace_path=str(ws),
            target_workspace_path=str(ws),
            options_json="{}",
            state="needs_reconciliation",
            state_version=1,
            created_at=now,
            updated_at=now,
        )
        db.add(orphan_job)
        db.flush()
        orphan_item = TransferItemModel(
            id=new_id(),
            job_id=orphan_job.id,
            ordinal=0,
            source_session_id=chat.id,
            source_title="Secret Chat",
            source_cwd=str(ws),
            target_cwd=str(ws),
            source_fingerprint="f" * 64,
            operation_marker="agide-tx-missing-marker",
            mode="first_message_draft",
            conflict_resolution="suffix",
            target_title="Secret Chat",
            target_session_id=None,
            state="needs_reconciliation",
            verification_state="pending",
            verification_json="{}",
            archive_state="none",
            losses_json="[]",
            attempt_count=1,
            version=1,
            created_at=now,
            updated_at=now,
        )
        db.add(orphan_item)
        db.commit()

        orphan_rec = transfer_svc.perform_transfer_action(
            db,
            orphan_job.id,
            action="reconcile",
            expected_version=orphan_job.state_version,
            registry=registry,
            data_dir=data_dir,
        )
        assert orphan_rec.state == "needs_reconciliation"
        assert orphan_rec.items[0].state == "needs_reconciliation"
        assert (
            orphan_rec.items[0].verification.get("error_code") == "antigravity_marker_unsupported"
        )


def test_antigravity_cli_to_ide_copy_preserves_order_and_roles_and_blocks_move(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    ws = tmp_path / "cli_to_ide_repo"
    ws.mkdir()
    cli_exe = _create_fake_exe(tmp_path / "bin/agy.exe")

    script, state_path = _create_mock_acp_server(
        tmp_path,
        {
            "sessions": [
                {
                    "sessionId": "agy_src_01",
                    "cwd": str(ws.resolve()),
                    "title": "Antigravity Source Chat",
                    "createdAt": int(time.time()) - 100,
                    "updatedAt": int(time.time()),
                    "hidden_until_first_turn": False,
                }
            ],
            "replays": {
                "agy_src_01": [
                    {
                        "sessionUpdate": "user_message_chunk",
                        "content": {"type": "text", "text": "First user question"},
                    },
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "First assistant answer"},
                    },
                    {
                        "sessionUpdate": "user_message_chunk",
                        "content": {"type": "text", "text": "Second user follow-up"},
                    },
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Second assistant answer"},
                    },
                ]
            },
        },
        name="acp_src_copy",
    )
    acp_factory = _make_acp_client_factory(script, state_path)
    registry = CatalogAdapterRegistry()

    with _open_db(factory, data_dir) as db:
        ide_proj = project_service.create_project(
            db, ProjectCreate(name="Target IDE Repo", workspace_path=str(ws))
        )
        cli_prof = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="AGY CLI Source",
                harness_kind="antigravity",
                executable_path=str(cli_exe),
                settings={
                    "client_variant": "cli",
                    "permission_mode": "default",
                    "gemini_dir": str(tmp_path / "g_src"),
                },
            ),
        )
        db.commit()

        probe_script, probe_state = _create_mock_acp_server(tmp_path, name="acp_src_cap")
        _seed_verified_cli_caps(db, cli_prof.id, probe_script, probe_state)

        registry.register_override(
            cli_prof.id,
            lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                profile.executable_path or str(cli_exe),
                settings=json.loads(profile.settings_json),
                workspace_path=workspace_path or str(ws),
                timeout=timeout,
                client_factory=acp_factory,
            ),
        )

        # 1. copy_chat Antigravity CLI -> IDE succeeds and preserves exact order & roles
        copy_prev = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="copy_chat",
                source_kind="antigravity",
                source_profile_id=cli_prof.id,
                target_kind="ide",
                target_project_id=ide_proj.id,
                target_workspace_path=str(ws),
                session_ids=["agy_src_01"],
            ),
            registry=registry,
            data_dir=data_dir,
        )
        assert "full_import" in copy_prev.available_modes
        assert copy_prev.selected_mode == "full_import"
        assert copy_prev.archive_eligible is False

        copy_job = transfer_svc.create_transfer(
            db,
            transfer_svc.TransferCreateRequest(
                preview_id=copy_prev.preview_id,
                preview_checksum=copy_prev.checksum,
                idempotency_key="copy-agy-cli-to-ide",
                mode="full_import",
            ),
            data_dir=data_dir,
        )

        # 2. move_chat Antigravity CLI -> IDE strictly rejected (422) due to concurrent_write_guard
        move_prev = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="move_chat",
                source_kind="antigravity",
                source_profile_id=cli_prof.id,
                target_kind="ide",
                target_project_id=ide_proj.id,
                target_workspace_path=str(ws),
                session_ids=["agy_src_01"],
            ),
            registry=registry,
            data_dir=data_dir,
        )
        assert move_prev.archive_eligible is False
        assert "source_lacks_concurrent_write_guard" in move_prev.archive_block_reasons
        with pytest.raises(AppError) as exc_move:
            transfer_svc.create_transfer(
                db,
                transfer_svc.TransferCreateRequest(
                    preview_id=move_prev.preview_id,
                    preview_checksum=move_prev.checksum,
                    idempotency_key="move-agy-cli-to-ide-blocked",
                    mode="full_import",
                ),
                data_dir=data_dir,
            )
        assert exc_move.value.status == 422

    assert _run_claimed_job(factory, data_dir, registry) == copy_job.id

    with _open_db(factory, data_dir) as db:
        done = transfer_svc.get_transfer(db, copy_job.id, data_dir=data_dir)
        assert done.state == "completed"
        target_chat_id = done.items[0].target_session_id
        assert target_chat_id is not None

        copied_msgs = chat_service.list_messages(db, target_chat_id)
        assert [(m.role, m.content) for m in copied_msgs] == [
            ("user", "First user question"),
            ("assistant", "First assistant answer"),
            ("user", "Second user follow-up"),
            ("assistant", "Second assistant answer"),
        ]


def test_antigravity_app_to_ide_limited_export_never_uses_fts_and_blocks_move(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    ws = tmp_path / "app_repo"
    ws.mkdir()
    app_gemini = tmp_path / "app_store_gemini"
    _seed_app_sqlite_store(
        app_gemini / "antigravity",
        conversations=[
            {
                "conversation_id": "app-conv-proto-1",
                "title": "App Protobuf Conversation",
                "workspace_uris": [_path_to_file_uri(ws)],
                "step_count": 12,
            }
        ],
        fts_rows=[
            (
                "app-conv-proto-1",
                "FTS_PARTIAL_SNIPPET_MUST_NOT_BE_FULL_HISTORY",
                0,
            )
        ],
    )

    with _open_db(factory, data_dir) as db:
        ide_proj = project_service.create_project(
            db, ProjectCreate(name="IDE App Target", workspace_path=str(ws))
        )
        app_prof = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="AGY App Source",
                harness_kind="antigravity",
                executable_path=None,
                settings={
                    "client_variant": "app",
                    "gemini_dir": str(app_gemini),
                    "app_data_dir": "antigravity",
                },
            ),
        )
        db.commit()

        # Probe transfer capabilities read-only
        hc.probe_transfer_capabilities(db, app_prof.id)
        db.commit()

        # Native messages read surfaces limited_export warning and NEVER returns FTS snippet
        msg_page = native_svc.list_session_messages(
            db, app_prof.id, "app-conv-proto-1", data_dir=data_dir
        )
        assert msg_page.items == []
        assert any(w.get("code") == "limited_export" for w in msg_page.warnings)
        assert "FTS_PARTIAL_SNIPPET" not in json.dumps(msg_page.model_dump(mode="json"))

        # Preview Antigravity App -> IDE surfaces limited_export warning & blocks move_chat
        preview = transfer_svc.preview_transfer(
            db,
            transfer_svc.TransferPreviewRequest(
                operation="move_chat",
                source_kind="antigravity",
                source_profile_id=app_prof.id,
                target_kind="ide",
                target_project_id=ide_proj.id,
                target_workspace_path=str(ws),
                session_ids=["app-conv-proto-1"],
            ),
            data_dir=data_dir,
        )
        assert preview.limited_export is True
        assert any("limited_export" in w for w in preview.warnings)
        assert preview.items[0].message_count == 0
        assert preview.archive_eligible is False
        assert any("limited_export" in r for r in preview.archive_block_reasons)
        assert "FTS_PARTIAL_SNIPPET" not in (preview.items[0].context_preview_text or "")

        # move_chat strictly rejected (422)
        with pytest.raises(AppError) as exc_move:
            transfer_svc.create_transfer(
                db,
                transfer_svc.TransferCreateRequest(
                    preview_id=preview.preview_id,
                    preview_checksum=preview.checksum,
                    idempotency_key="move-agy-app-blocked",
                    mode="full_import",
                ),
                data_dir=data_dir,
            )
        assert exc_move.value.status == 422


def test_http_api_antigravity_source_filter_and_capabilities_serialization(
    authenticated: Any,
    tmp_path: Path,
) -> None:
    client, headers = authenticated
    ws = tmp_path / "http_ws"
    ws.mkdir()
    app_gemini = tmp_path / "http_app_gemini"
    _seed_app_sqlite_store(
        app_gemini / "antigravity",
        conversations=[
            {
                "conversation_id": "http-app-conv-1",
                "title": "HTTP App Conv",
                "workspace_uris": [_path_to_file_uri(ws)],
            }
        ],
    )

    created = client.post(
        "/api/harness_profiles",
        headers=headers,
        json={
            "name": "HTTP Antigravity App",
            "harness_kind": "antigravity",
            "executable_path": None,
            "settings": {
                "client_variant": "app",
                "gemini_dir": str(app_gemini),
                "app_data_dir": "antigravity",
            },
        },
    )
    assert created.status_code == 201, created.text
    prof_id = created.json()["id"]

    # Capability probe returns transport='antigravity_app' and 'unsupported' values over HTTP
    cap_resp = client.post(f"/api/harness_profiles/{prof_id}/capabilities", headers=headers)
    assert cap_resp.status_code == 200, cap_resp.text
    cap_body = cap_resp.json()
    assert cap_body["transport"] == "antigravity_app"
    assert cap_body["capabilities"]["list_sessions"] == "verified"
    assert cap_body["capabilities"]["structured_output"] == "unsupported"
    assert any("user_version=3" in n for n in cap_body["notes"])

    # Unified catalog endpoints accept source_filter='antigravity'
    projs_resp = client.get("/api/catalog/projects?source_filter=antigravity")
    assert projs_resp.status_code == 200, projs_resp.text
    assert any(
        Path(it["canonical_path"]).resolve() == ws.resolve() for it in projs_resp.json()["items"]
    )

    sess_resp = client.get("/api/catalog/sessions?source_filter=antigravity")
    assert sess_resp.status_code == 200, sess_resp.text
    assert any(
        s["external_session_id"] == "http-app-conv-1" and s["source_kind"] == "antigravity"
        for s in sess_resp.json()["items"]
    )

    msgs_resp = client.get(f"/api/harness_profiles/{prof_id}/sessions/http-app-conv-1/messages")
    assert msgs_resp.status_code == 200, msgs_resp.text
    assert msgs_resp.json()["items"] == []
    assert any(w.get("code") == "limited_export" for w in msgs_resp.json()["warnings"])


# ---------------------------------------------------------------------------
# 5. Optional Live Zero-LLM Offline Probe against Local agy.exe (if installed)
# ---------------------------------------------------------------------------


def test_live_offline_antigravity_cli_transfer_probe_if_installed(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    live_agy = Path.home() / ".gemini/bin/agy.exe"
    if not live_agy.is_file():
        pytest.skip("Local Antigravity CLI (agy.exe) not installed on this machine")

    factory, data_dir = db_env
    iso_gemini = tmp_path / "live_isolated_gemini"
    iso_gemini.mkdir()

    with _open_db(factory, data_dir) as db:
        prof = harness_service.create_harness(
            db,
            HarnessProfileCreate(
                name="Live Offline AGY CLI",
                harness_kind="antigravity",
                executable_path=str(live_agy),
                settings={
                    "client_variant": "cli",
                    "permission_mode": "default",
                    "gemini_dir": str(iso_gemini),
                    "app_data_dir": "antigravity-cli",
                    "cloud_code_endpoint": "http://127.0.0.1:1",
                },
            ),
        )
        db.commit()

        cap = hc.probe(db, prof.id)
        db.commit()
        assert cap.status == "ok"
        assert cap.transport == "antigravity_acp"
        assert cap.protocol_version == 1
        assert cap.capabilities["prompt"] == "verified"

        t_cap = hc.probe_transfer_capabilities(db, prof.id)
        db.commit()
        assert t_cap.transfer_capabilities["create_session"] == "verified"
        assert t_cap.transfer_capabilities["first_message_draft"] == "verified"
        assert t_cap.transfer_capabilities["list_sessions"] == "verified"
        assert t_cap.transfer_capabilities["import_with_roles"] == "unsupported"
        assert t_cap.transfer_capabilities["context_handoff"] == "unsupported"
        assert t_cap.transfer_capabilities["archive_session"] == "unsupported"
        assert t_cap.transfer_capabilities["concurrent_write_guard"] == "unsupported"
