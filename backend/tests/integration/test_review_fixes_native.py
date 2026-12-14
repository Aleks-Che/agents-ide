"""Regression tests for Review Defects #4 (backend), #5 (backend), and #9."""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    CatalogAdapterRegistry,
    CatalogSession,
    CodexCatalogAdapter,
    OpenCodeCatalogAdapter,
    compute_store_id,
)
from agents_ide.config import Settings
from agents_ide.domain.common import new_id, utc_now
from agents_ide.domain.schemas import ChatCreate, ProjectCreate
from agents_ide.persistence.database import create_database, migrate
from agents_ide.persistence.models import HarnessProfile as HarnessProfileModel
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.services import chats as chat_service
from agents_ide.services import harness_capabilities as hc
from agents_ide.services import native_chats as native_svc
from agents_ide.services import projects as project_service
from agents_ide.services.harness_discovery import discover_executables
from tests.integration.test_native_chats import FakeHarnessCatalogAdapter
from tests.unit.test_catalog_adapters import MockCodexServerState, MockOpenCodeServer


@pytest.fixture
def db_env(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], Path]]:
    native_svc.clear_native_turn_registry()
    data_dir = tmp_path / "data"
    prepare_data_dir(data_dir)
    app_settings = Settings(
        data_dir=data_dir,
        port=18799,
        frontend_dir=tmp_path / "frontend",
        dev_origin="http://127.0.0.1:5173",
    )
    migrate(app_settings, lock_held=True)
    engine = create_database(app_settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory, data_dir
    finally:
        native_svc.clear_native_turn_registry()
        engine.dispose()


def _open_session(factory: sessionmaker[Session], data_dir: Path) -> Session:
    session = factory()
    session.info["data_dir"] = data_dir
    return session


def _create_profile(
    session: Session,
    *,
    name: str,
    kind: str,
    executable_path: str,
    settings: dict[str, Any] | None = None,
) -> HarnessProfileModel:
    now = utc_now()
    row = HarnessProfileModel(
        id=new_id(),
        name=name,
        harness_kind=kind,
        executable_path=executable_path,
        settings_json=json.dumps(settings or {}),
        catalog_models_json="[]",
        catalog_metadata_json="{}",
        catalog_ttl_seconds=900,
        archived_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.commit()
    return row


# ------------------------------------------------------------------ Defect #4


def test_defect4_regular_probe_preserves_verified_transfer_capabilities_until_changed(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, data_dir = db_env
    exe = tmp_path / "codex_fake.exe"
    exe.write_bytes(b"codex-binary-v1")
    exe.chmod(0o755)
    codex_home_1 = tmp_path / "codex_home_1"
    codex_home_2 = tmp_path / "codex_home_2"
    codex_home_1.mkdir()
    codex_home_2.mkdir()

    def fake_observe(kind: str, path: str, report: hc.HarnessCapabilityReport) -> None:
        report.version = "codex-cli 0.177.4"
        report.capabilities["initialize"] = "verified"
        if kind == "codex":
            report.capabilities["model_catalog"] = "verified"

    monkeypatch.setattr(hc, "_observe", fake_observe)

    with _open_session(factory, data_dir) as db:
        profile = _create_profile(
            db,
            name="Codex Probe",
            kind="codex",
            executable_path=str(exe),
            settings={"codex_home": str(codex_home_1)},
        )

        # 1. Run isolated transfer capability probe -> verified results saved.
        codex_state = MockCodexServerState(support_experimental_projects=True)
        transfer_report = hc.probe_transfer_capabilities(
            db,
            profile.id,
            adapter_factory=lambda kind, path, ws, env: CodexCatalogAdapter(
                path,
                env=env,
                codex_home=env["CODEX_HOME"],
                workspace_path=str(ws),
                stream_factory=codex_state.open_stream,
            ),
        )
        db.commit()
        assert transfer_report.transfer_capabilities["list_sessions"] == "verified"
        assert transfer_report.transfer_capabilities["read_history"] == "verified"
        assert transfer_report.transfer_capabilities["context_handoff"] == "verified"
        assert transfer_report.transfer_capabilities["import_with_roles"] == "unsupported"
        assert transfer_report.transfer_verified_at is not None
        verified_at_before = transfer_report.transfer_verified_at
        store_id_before = transfer_report.store_id

        # 2. Run regular probe() with UNCHANGED binary and store -> transfer caps PRESERVED!
        regular_report = hc.probe(db, profile.id)
        db.commit()
        assert regular_report.status == "ok"
        assert regular_report.version == "codex-cli 0.177.4"
        assert regular_report.capabilities["initialize"] == "verified"
        assert regular_report.transfer_capabilities == transfer_report.transfer_capabilities
        assert regular_report.transfer_verified_at == verified_at_before
        assert regular_report.store_id == store_id_before

        reloaded = hc.read_report(db, profile.id)
        assert reloaded.status == "ok"
        assert reloaded.transfer_capabilities == transfer_report.transfer_capabilities
        assert reloaded.transfer_verified_at == verified_at_before

        # 3. Change store setting -> read_report becomes stale, regular probe resets transfer caps!
        profile.settings_json = json.dumps({"codex_home": str(codex_home_2)})
        db.commit()

        stale_on_store_change = hc.read_report(db, profile.id)
        assert stale_on_store_change.status == "stale"
        assert all(v == "unverified" for v in stale_on_store_change.transfer_capabilities.values())

        after_store_change = hc.probe(db, profile.id)
        db.commit()
        assert after_store_change.status == "ok"
        assert after_store_change.transfer_verified_at is None
        assert all(v == "unverified" for v in after_store_change.transfer_capabilities.values())

        # 4. Re-verify transfer probe, then change executable binary -> stale & reset on probe()!
        re_verified = hc.probe_transfer_capabilities(
            db,
            profile.id,
            adapter_factory=lambda kind, path, ws, env: CodexCatalogAdapter(
                path,
                env=env,
                codex_home=env["CODEX_HOME"],
                workspace_path=str(ws),
                stream_factory=codex_state.open_stream,
            ),
        )
        db.commit()
        assert re_verified.transfer_capabilities["list_sessions"] == "verified"

        exe.write_bytes(b"codex-binary-v2-upgraded")
        stale_on_bin_change = hc.read_report(db, profile.id)
        assert stale_on_bin_change.status == "stale"

        after_bin_change = hc.probe(db, profile.id)
        db.commit()
        assert after_bin_change.status == "ok"
        assert after_bin_change.transfer_verified_at is None
        assert all(v == "unverified" for v in after_bin_change.transfer_capabilities.values())


# ------------------------------------------------------------------ Defect #5


class _ThreadingMockServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_mock_openai_server(
    reply_text: str,
) -> tuple[_ThreadingMockServer, int, list[dict[str, Any]]]:
    recorded: list[dict[str, Any]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", "replace")
            parsed = json.loads(raw) if raw else {}
            recorded.append({"path": self.path, "stream": bool(parsed.get("stream"))})
            model_name = str(parsed.get("model") or "mock-model")
            now_sec = int(time.time())
            if parsed.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    {
                        "id": "cmpl-review-1",
                        "object": "chat.completion.chunk",
                        "created": now_sec,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": reply_text},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "cmpl-review-1",
                        "object": "chat.completion.chunk",
                        "created": now_sec,
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 8, "completion_tokens": 7, "total_tokens": 15},
                    },
                ]
                for chunk in chunks:
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            else:
                resp = {
                    "id": "cmpl-review-1",
                    "object": "chat.completion",
                    "created": now_sec,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": reply_text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 7, "total_tokens": 15},
                }
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

    server = _ThreadingMockServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, recorded


def test_defect5_opencode_adapter_async_poll_error_and_wait_false(tmp_path: Path) -> None:
    """Mock transport check for async polling, error outcome, and wait_for_completion=False."""
    ws = tmp_path / "oc_mock_ws"
    ws.mkdir()
    mock_srv = MockOpenCodeServer(v2=True)
    poll_counter = {"count": 0}
    orig_handle = mock_srv._handle

    def delayed_handle(request: httpx.Request) -> httpx.Response:
        resp = orig_handle(request)
        if request.method == "GET" and request.url.path.endswith("/message"):
            sid = request.url.path.split("/")[3]
            poll_counter["count"] += 1
            if poll_counter["count"] == 2 and sid in mock_srv.sessions:
                mock_srv.messages[sid] = [
                    {"id": "turn_oc_1", "type": "user", "time": {"created": 1000}, "text": "Hi"},
                    {
                        "id": "msg_asst_1",
                        "type": "assistant",
                        "time": {"created": 1001, "completed": 1002},
                        "content": [{"type": "text", "text": "Delayed assistant reply"}],
                        "finish": "stop",
                    },
                    {
                        "id": "msg_idle_1",
                        "type": "idle",
                        "time": {"created": 1003},
                        "outcome": "succeeded",
                    },
                ]
                return orig_handle(request)
        return resp

    adapter = OpenCodeCatalogAdapter(
        base_url="http://127.0.0.1:4096",
        workspace_path=str(ws),
        transport=httpx.MockTransport(delayed_handle),
    )
    try:
        sess = adapter.create_session(cwd=str(ws), title="Async Mock")
        progress_statuses: list[str] = []
        result = adapter.send_turn(
            sess.external_session_id,
            "Hi",
            on_progress=lambda r: progress_statuses.append(r.status),
        )
        assert result.status == "completed"
        assert result.assistant_text == "Delayed assistant reply"
        assert "running" in progress_statuses
        assert progress_statuses[-1] == "completed"

        # wait_for_completion=False returns running immediately
        async_only = adapter.send_turn(
            sess.external_session_id,
            "Fire and forget",
            wait_for_completion=False,
        )
        assert async_only.status == "running"

        # Failed turn detection via idle error outcome
        fail_sess = adapter.create_session(cwd=str(ws), title="Fail Mock")
        mock_srv.messages[fail_sess.external_session_id] = [
            {"id": "turn_oc_1", "type": "user", "time": {"created": 2000}, "text": "Boom"},
            {
                "id": "msg_asst_err",
                "type": "assistant",
                "time": {"created": 2001, "completed": 2002},
                "content": [],
                "finish": "error",
                "error": {"type": "provider.auth", "status": 401},
            },
            {
                "id": "msg_idle_err",
                "type": "idle",
                "time": {"created": 2003},
                "outcome": "failed",
                "error": {"type": "provider.auth", "status": 401},
            },
        ]
        failed = adapter.send_turn(fail_sess.external_session_id, "Boom")
        assert failed.status == "failed"
    finally:
        adapter.close()


def test_defect5_live_opencode_managed_turn_persists_user_and_assistant_reply(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    """LIVE regression test against installed opencode.exe v2.3.0 with local mock LLM."""
    opencode_exe = discover_executables().get("opencode")
    if not opencode_exe:
        pytest.skip("opencode.exe is not installed in this environment")

    factory, data_dir = db_env
    workspace = tmp_path / "live_oc_workspace"
    workspace.mkdir()
    isolated_root = tmp_path / "isolated_oc"
    for sub in (
        "home",
        "appdata",
        "localappdata",
        "xdg_data",
        "xdg_config",
        "xdg_state",
        "xdg_cache",
    ):
        (isolated_root / sub).mkdir(parents=True, exist_ok=True)

    expected_reply = "Hello from local mock LLM for Defect 5!"
    server, port, recorded_requests = _start_mock_openai_server(expected_reply)
    try:
        oc_config = {
            "permission": {"*": "deny"},
            "autoupdate": False,
            "share": "disabled",
            "mcp": {},
            "lsp": False,
            "formatter": False,
            "model": "mockprov/mock-model",
            "provider": {
                "mockprov": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "MockProv",
                    "options": {
                        "baseURL": f"http://127.0.0.1:{port}/v1",
                        "apiKey": "local-test-key",
                    },
                    "models": {"mock-model": {"name": "Mock Model"}},
                }
            },
        }
        isolated_env = {
            "HOME": str(isolated_root / "home"),
            "USERPROFILE": str(isolated_root / "home"),
            "APPDATA": str(isolated_root / "appdata"),
            "LOCALAPPDATA": str(isolated_root / "localappdata"),
            "XDG_DATA_HOME": str(isolated_root / "xdg_data"),
            "XDG_CONFIG_HOME": str(isolated_root / "xdg_config"),
            "XDG_STATE_HOME": str(isolated_root / "xdg_state"),
            "XDG_CACHE_HOME": str(isolated_root / "xdg_cache"),
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_SHARE": "true",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_CONFIG_CONTENT": json.dumps(oc_config),
        }

        with _open_session(factory, data_dir) as db:
            profile = _create_profile(
                db,
                name="Live OpenCode Isolated",
                kind="opencode",
                executable_path=opencode_exe,
                settings={"data_dir": str(isolated_root / "xdg_data" / "opencode")},
            )

            # Every call spawns & closes a fresh managed `opencode serve` process!
            registry = CatalogAdapterRegistry()
            registry.register_override(
                profile.id,
                lambda **kwargs: OpenCodeCatalogAdapter(
                    opencode_exe,
                    env=isolated_env,
                    workspace_path=str(workspace),
                    timeout=30.0,
                ),
            )

            created = native_svc.create_native_session(
                db,
                profile.id,
                cwd=str(workspace),
                title="Live Defect 5 Session",
                registry=registry,
            )
            db.commit()

            turn = native_svc.send_native_turn(
                db,
                profile.id,
                created.external_session_id,
                text="Verify persistence before server shutdown",
                model="mockprov/mock-model",
                registry=registry,
            )
            db.commit()

            assert len(recorded_requests) == 1
            assert turn.status == "completed"
            assert turn.assistant_text is not None
            assert expected_reply in turn.assistant_text

            # Reconnect lookup returns the completed turn record.
            polled = native_svc.get_native_turn(
                profile.id, created.external_session_id, turn.turn_id
            )
            assert polled.status == "completed"
            assert polled.assistant_text == turn.assistant_text

            # Re-open on a BRAND-NEW managed server process and verify BOTH messages persisted!
            reopened = native_svc.list_session_messages(
                db,
                profile.id,
                created.external_session_id,
                data_dir=data_dir,
                registry=registry,
            )
            roles_and_texts = [(m.role, m.text) for m in reopened.items]
            assert any(
                role == "user" and "Verify persistence before server shutdown" in text
                for role, text in roles_and_texts
            ), f"User message missing after reopen: {roles_and_texts}"
            assert any(
                role == "assistant" and expected_reply in text for role, text in roles_and_texts
            ), f"Assistant reply missing after reopen: {roles_and_texts}"
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------ Defect #9


def test_defect9_single_source_205_sessions_paginates_without_truncation(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    workspace = tmp_path / "big_catalog_ws"
    workspace.mkdir()
    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "cx_big"))

    base_ts = 1_765_000_000.0
    sessions = [
        CatalogSession(
            external_session_id=f"thr_{i:04d}",
            external_project_id="proj_big",
            parent_session_id=None,
            session_kind="main",
            cwd=str(workspace.resolve()),
            title=f"Chat #{i:04d}",
            archived=False,
            created_at=base_ts + i,
            updated_at=base_ts + i,
            message_count=2,
            version=1,
        )
        for i in range(205)
    ]

    with _open_session(factory, data_dir) as db:
        profile = _create_profile(
            db,
            name="Codex Big",
            kind="codex",
            executable_path="C:/fake/codex.exe",
            settings={"codex_home": str(tmp_path / "cx_big")},
        )
        adapter = FakeHarnessCatalogAdapter(kind="codex", store=codex_store, sessions=sessions)
        registry = CatalogAdapterRegistry()
        registry.register_override(profile.id, adapter)

        page_sizes: list[int] = []
        has_more_flags: list[bool] = []
        collected_ids: list[str] = []
        cursor: str | None = None

        for _ in range(10):
            page = native_svc.list_unified_sessions(
                db,
                source_filter="all",
                limit=50,
                cursor=cursor,
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            assert page.warnings == []
            page_sizes.append(len(page.items))
            has_more_flags.append(page.has_more)
            collected_ids.extend(item.external_session_id for item in page.items)
            cursor = page.next_cursor
            if not page.has_more:
                assert cursor is None
                break

        assert page_sizes == [50, 50, 50, 50, 5]
        assert has_more_flags == [True, True, True, True, False]
        assert len(collected_ids) == 205
        assert len(set(collected_ids)) == 205
        expected_order = [f"thr_{i:04d}" for i in range(204, -1, -1)]
        assert collected_ids == expected_order


def test_defect9_multi_source_branch_filter_and_duplicate_store_profiles(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    workspace = tmp_path / "multi_ws"
    workspace.mkdir()
    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "cx_shared"))
    opencode_store = compute_store_id("opencode", data_dir=str(tmp_path / "oc_store"))

    base_ts = 1_765_100_000.0
    codex_sessions: list[CatalogSession] = []
    for i in range(120):
        codex_sessions.append(
            CatalogSession(
                external_session_id=f"cx_main_{i:03d}",
                external_project_id="cx_p",
                parent_session_id=None,
                session_kind="main",
                cwd=str(workspace.resolve()),
                title=f"Codex Main {i}",
                archived=False,
                created_at=base_ts + i * 2.0,
                updated_at=base_ts + i * 2.0,
                message_count=1,
                version=1,
            )
        )
    for i in range(45):
        codex_sessions.append(
            CatalogSession(
                external_session_id=f"cx_branch_{i:03d}",
                external_project_id="cx_p",
                parent_session_id="cx_main_000",
                session_kind="branch",
                cwd=str(workspace.resolve()),
                title=f"Codex Branch {i}",
                archived=False,
                created_at=base_ts + i * 3.0 + 0.5,
                updated_at=base_ts + i * 3.0 + 0.5,
                message_count=1,
                version=1,
            )
        )

    opencode_sessions: list[CatalogSession] = []
    for i in range(110):
        opencode_sessions.append(
            CatalogSession(
                external_session_id=f"oc_main_{i:03d}",
                external_project_id="oc_p",
                parent_session_id=None,
                session_kind="main",
                cwd=str(workspace.resolve()),
                title=f"OpenCode Main {i}",
                archived=False,
                created_at=base_ts + i * 2.0 + 0.25,
                updated_at=base_ts + i * 2.0 + 0.25,
                message_count=1,
                version=1,
            )
        )
    for i in range(35):
        opencode_sessions.append(
            CatalogSession(
                external_session_id=f"oc_branch_{i:03d}",
                external_project_id="oc_p",
                parent_session_id="oc_main_000",
                session_kind="branch",
                cwd=str(workspace.resolve()),
                title=f"OpenCode Branch {i}",
                archived=False,
                created_at=base_ts + i * 3.0 + 0.75,
                updated_at=base_ts + i * 3.0 + 0.75,
                message_count=1,
                version=1,
            )
        )

    with _open_session(factory, data_dir) as db:
        local_proj = project_service.create_project(
            db, ProjectCreate(name="MultiProj", workspace_path=str(workspace))
        )
        ide_ids: set[str] = set()
        for i in range(15):
            chat = chat_service.create_chat(db, local_proj.id, ChatCreate(title=f"IDE Chat {i}"))
            ide_ids.add(chat.id)
        db.commit()

        codex_primary = _create_profile(
            db,
            name="Codex Primary",
            kind="codex",
            executable_path="C:/fake/codex.exe",
            settings={"codex_home": str(tmp_path / "cx_shared")},
        )
        # Second differently-named profile pointing to the EXACT SAME store_id!
        codex_duplicate = _create_profile(
            db,
            name="Codex Duplicate Alias",
            kind="codex",
            executable_path="C:/fake/codex.exe",
            settings={"codex_home": str(tmp_path / "cx_shared")},
        )
        opencode_profile = _create_profile(
            db,
            name="OpenCode Local",
            kind="opencode",
            executable_path="C:/fake/opencode.exe",
            settings={"data_dir": str(tmp_path / "oc_store")},
        )

        duplicate_called = {"count": 0}

        def fail_if_duplicate_queried() -> None:
            duplicate_called["count"] += 1

        codex_adapter = FakeHarnessCatalogAdapter(
            kind="codex", store=codex_store, sessions=codex_sessions
        )
        dup_adapter = FakeHarnessCatalogAdapter(
            kind="codex",
            store=codex_store,
            sessions=codex_sessions,
            active_session_probe=fail_if_duplicate_queried,
        )
        opencode_adapter = FakeHarnessCatalogAdapter(
            kind="opencode", store=opencode_store, sessions=opencode_sessions
        )

        registry = CatalogAdapterRegistry()
        registry.register_override(codex_primary.id, codex_adapter)
        registry.register_override(codex_duplicate.id, dup_adapter)
        registry.register_override(opencode_profile.id, opencode_adapter)

        # 1. Branch filter across all sources + duplicate profile -> all 80 unique branches!
        branch_ids: list[str] = []
        cursor: str | None = None
        for _ in range(20):
            page = native_svc.list_unified_sessions(
                db,
                source_filter="all",
                session_kind="branch",
                limit=15,
                cursor=cursor,
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            assert page.warnings == []
            assert all(item.session_kind == "branch" for item in page.items)
            branch_ids.extend(item.external_session_id for item in page.items)
            cursor = page.next_cursor
            if not page.has_more:
                assert cursor is None
                break

        expected_branches = {f"cx_branch_{i:03d}" for i in range(45)} | {
            f"oc_branch_{i:03d}" for i in range(35)
        }
        assert len(branch_ids) == 80
        assert set(branch_ids) == expected_branches
        assert duplicate_called["count"] == 0

        # 2. Unfiltered across IDE (15) + Codex (165) + OpenCode (145) = 325 unique sessions!
        all_ids: list[str] = []
        cursor = None
        for _ in range(20):
            page = native_svc.list_unified_sessions(
                db,
                source_filter="all",
                limit=50,
                cursor=cursor,
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            assert page.warnings == []
            all_ids.extend(item.external_session_id for item in page.items)
            cursor = page.next_cursor
            if not page.has_more:
                assert cursor is None
                break

        expected_all = (
            ide_ids
            | {s.external_session_id for s in codex_sessions}
            | {s.external_session_id for s in opencode_sessions}
        )
        assert len(all_ids) == 325
        assert len(set(all_ids)) == 325
        assert set(all_ids) == expected_all
        assert duplicate_called["count"] == 0
