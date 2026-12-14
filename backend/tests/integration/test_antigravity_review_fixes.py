"""Permanent regression tests for all 6 Antigravity review defects (2026-12-14).

Covers:
- Defect 1 (P1): Empty CLI chat preserves project cwd across reconnect (never falls back to
  server Path.cwd()); read-only lookup from conversation_summaries.db & conversations/<id>.db;
  raises antigravity_session_cwd_unknown (422) when no cwd is known.
- Defect 2 (P1): permission_mode ('plan', 'accept-edits', 'default') applied via session/set_mode
  on BOTH create_session and resumed start_turn; restrictive mode failure aborts without prompt.
- Defect 3 (P1): send_turn has no 60s kill cap; transfer send_draft hands off slow turns to a
  managed background thread without killing the ACP process, persists draft_turn_id, guards
  reconcile while running, completes cleanly, and supports explicit cancel.
- Defect 4 (P2): Tool permission requests in default/non-auto-approve mode:
  - Non-interactive calls fail closed with permission.requested + permission.denied events and
    status='permission_denied' (never silently 'completed').
  - Interactive native chats expose waiting_permission + pending_permissions and allow approving
    or denying via resolve_native_turn_permission and the HTTP API endpoint.
- Defect 5 (P2): Rejected or unsupported requested model raises CatalogError /
  CatalogUnsupportedError and NEVER dispatches session/prompt on another model.
- Defect 6 (P2): Antigravity App create_session raises CatalogUnsupportedError with zero agentapi
  invocations even when ls_address is set, and capability probes report create_session and
  first_message_draft as 'unsupported'.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agents_ide.adapters.acp import AcpClient, AcpError
from agents_ide.adapters.catalog import (
    CatalogAdapterRegistry,
    CatalogError,
    CatalogUnsupportedError,
)
from agents_ide.adapters.catalog_antigravity import (
    APP_INDEX_SUPPORTED_USER_VERSION,
    AntigravityAppCatalogAdapter,
    AntigravityCliCatalogAdapter,
)
from agents_ide.domain.common import new_id, utc_now
from agents_ide.domain.schemas import (
    ChatCreate,
    HarnessProfileCreate,
    MessageCreate,
    ProjectCreate,
)
from agents_ide.engine.transfer_worker import claim_transfer_job, dispatch_transfer_once
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    HarnessProjectBinding,
    HarnessSessionIndex,
    TransferItem,
    TransferJob,
)
from agents_ide.services import chats as chat_service
from agents_ide.services import harness as harness_service
from agents_ide.services import harness_capabilities as hc
from agents_ide.services import native_chats as native_svc
from agents_ide.services import projects as project_service
from agents_ide.services import transfers as transfer_svc
from tests.integration.test_antigravity_native_and_transfers import (
    _create_fake_exe,
    _open_db,
    _path_to_file_uri,
    _seed_app_sqlite_store,
    db_env,
)
from tests.unit.test_antigravity_catalog import _make_mock_acp_adapter


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _encode_len_delimited(field_num: int, payload: bytes) -> bytes:
    tag = (field_num << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(payload)) + payload


def _subdir(base: Path, name: str) -> Path:
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _make_permission_mock_adapter(
    tmp_path: Path,
    initial_state: dict[str, Any],
    *,
    interactive: bool = False,
    permission_mode: str = "default",
    auto_approve: bool = False,
    timeout: float = 15.0,
) -> tuple[AntigravityCliCatalogAdapter, Path]:
    script = textwrap.dedent(
        """
        import json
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
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentInfo": {"name": "PermMock", "version": "1.5.16"},
                        "agentCapabilities": {
                            "loadSession": True,
                            "sessionCapabilities": {"list": {}, "load": {}, "resume": {}},
                        },
                    },
                })
                continue

            if method == "session/list":
                st = load_state()
                sessions = [
                    s for s in st.get("sessions", []) if not s.get("hidden_until_first_turn")
                ]
                send({"jsonrpc": "2.0", "id": req_id, "result": {"sessions": sessions}})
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

            if method in ("session/set_mode", "session/set_model", "session/set_config_option"):
                st = load_state()
                st.setdefault("calls", []).append({"method": method, "params": params})
                save_state(st)
                send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                continue

            if method == "session/prompt":
                st = load_state()
                sid = params.get("sessionId")
                send({
                    "jsonrpc": "2.0",
                    "id": "perm-req-1",
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": sid,
                        "toolCall": {"toolCallId": "tc-edit-1", "title": "Edit main.py"},
                        "options": [
                            {"optionId": "allow_opt", "kind": "allow_once", "name": "Allow once"},
                            {"optionId": "deny_opt", "kind": "reject_once", "name": "Deny"},
                        ],
                    },
                })
                reply_line = sys.stdin.readline()
                reply = json.loads(reply_line) if reply_line else {}
                st["permission_reply"] = reply.get("result")
                save_state(st)
                outcome = (reply.get("result") or {}).get("outcome") or {}
                chosen = outcome.get("optionId")
                reply_text = f"Tool outcome: {chosen or outcome.get('outcome')}"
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
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
        """
    ).strip()
    tmp_path.mkdir(parents=True, exist_ok=True)
    script_path = tmp_path / "perm_mock_acp.py"
    script_path.write_text(script, encoding="utf-8")
    state_path = tmp_path / "perm_mock_state.json"
    state_path.write_text(json.dumps(initial_state), encoding="utf-8")
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")

    def _factory(_argv: list[str], cwd: str, env: dict[str, str]) -> AcpClient:
        return AcpClient.open([sys.executable, "-u", str(script_path), str(state_path)], cwd, env)

    adapter = AntigravityCliCatalogAdapter(
        str(fake_exe),
        settings={
            "gemini_dir": str(tmp_path / "gemini"),
            "app_data_dir": "antigravity-cli",
            "permission_mode": permission_mode,
            "auto_approve": auto_approve,
        },
        workspace_path=str(tmp_path),
        timeout=timeout,
        client_factory=_factory,
        interactive_permissions=interactive,
    )
    return adapter, state_path


# ----------------------------------------------------------------------------- Defect 1


def test_defect1_empty_cli_chat_preserves_project_cwd_and_store_lookup(tmp_path: Path) -> None:
    project = tmp_path / "intended-project"
    other = tmp_path / "wrong-other-dir"
    project.mkdir()
    other.mkdir()

    # 1a. Service-level reconnect preserves indexed cwd on BOTH list_session_messages and send_turn.
    base_adapter, _ = _make_mock_acp_adapter(tmp_path, {"sessions": []})
    requests: list[tuple[str, dict[str, Any] | None]] = []
    orig_factory = base_adapter._client_factory
    assert orig_factory is not None

    def _tracing_factory(argv: list[str], cwd: str, env: dict[str, str]) -> AcpClient:
        client = orig_factory(argv, cwd, env)
        orig_req = client.request

        def _trace(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            requests.append((method, params))
            return orig_req(method, params, **kwargs)

        client.request = _trace  # type: ignore[method-assign]
        return client

    env_gen = db_env.__wrapped__(tmp_path / "db")
    factory, data_dir = next(env_gen)
    try:
        native_svc.clear_native_turn_registry()
        with _open_db(factory, data_dir) as db:
            profile = harness_service.create_harness(
                db,
                HarnessProfileCreate(
                    name="Defect1 CLI",
                    harness_kind="antigravity",
                    executable_path=base_adapter._executable,
                    settings=base_adapter._settings,
                ),
            )
            db.commit()

            registry = CatalogAdapterRegistry()
            registry.register_override(
                profile.id,
                lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                    profile.executable_path or "",
                    settings=json.loads(profile.settings_json),
                    workspace_path=workspace_path,
                    timeout=timeout,
                    client_factory=_tracing_factory,
                ),
            )

            created = native_svc.create_native_session(
                db, profile.id, cwd=str(project), title="Empty CLI Chat", registry=registry
            )
            db.commit()
            assert Path(created.cwd or "") == project.resolve()

            native_svc.list_session_messages(
                db, profile.id, created.external_session_id, data_dir=data_dir, registry=registry
            )
            turn = native_svc.send_native_turn(
                db,
                profile.id,
                created.external_session_id,
                text="hello from project",
                registry=registry,
            )
            db.commit()
            assert turn.status == "completed"
    finally:
        native_svc.stop_background_turns(timeout=5.0)
        native_svc.clear_native_turn_registry()
        env_gen.close()

    load_calls = [p for m, p in requests if m in {"session/load", "session/resume"} and p]
    assert load_calls
    for call_params in load_calls:
        assert Path(call_params["cwd"]) == project.resolve()

    # 1b. Standalone adapter with workspace_path=None refuses to fall back to Path.cwd().
    no_cwd_adapter = AntigravityCliCatalogAdapter(
        base_adapter._executable,
        settings={"gemini_dir": str(tmp_path / "empty_store"), "app_data_dir": "antigravity-cli"},
        workspace_path=None,
        client_factory=orig_factory,
    )
    with no_cwd_adapter, pytest.raises(CatalogError) as unknown_err:
        no_cwd_adapter.get_session("never-indexed-session")
    assert unknown_err.value.code == "antigravity_session_cwd_unknown"
    assert unknown_err.value.status == 422

    # 1c. Read-only lookup from conversations/<sid>.db protobuf overrides wrong workspace_path.
    gemini_dir = tmp_path / "pb_store"
    store_root = gemini_dir / "antigravity-cli"
    conv_dir = store_root / "conversations"
    conv_dir.mkdir(parents=True)
    sid_pb = "pb-empty-session-01"
    conv_db = conv_dir / f"{sid_pb}.db"
    uri_bytes = _path_to_file_uri(project).encode("utf-8")
    blob = _encode_len_delimited(1, _encode_len_delimited(1, uri_bytes))
    conn = sqlite3.connect(str(conv_db))
    conn.execute("CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB)")
    conn.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (blob,))
    conn.commit()
    conn.close()
    hash_before = hashlib.sha256(conv_db.read_bytes()).hexdigest()

    pb_adapter, _ = _make_mock_acp_adapter(
        _subdir(tmp_path, "pb_mock"),
        {"sessions": [{"sessionId": sid_pb, "cwd": "", "hidden_until_first_turn": True}]},
    )
    pb_reqs: list[dict[str, Any]] = []
    pb_orig_factory = pb_adapter._client_factory
    assert pb_orig_factory is not None

    def _pb_trace_factory(argv: list[str], cwd: str, env: dict[str, str]) -> AcpClient:
        client = pb_orig_factory(argv, cwd, env)
        orig_req = client.request

        def _trace(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            if method in {"session/load", "session/resume"} and params:
                pb_reqs.append(dict(params))
            return orig_req(method, params, **kwargs)

        client.request = _trace  # type: ignore[method-assign]
        return client

    reconnected = AntigravityCliCatalogAdapter(
        pb_adapter._executable,
        settings={"gemini_dir": str(gemini_dir), "app_data_dir": "antigravity-cli"},
        workspace_path=str(other),
        client_factory=_pb_trace_factory,
    )
    with reconnected:
        found = reconnected.get_session(sid_pb)
    assert found is not None
    assert Path(found.cwd or "") == project.resolve()
    assert pb_reqs and Path(pb_reqs[0]["cwd"]) == project.resolve()
    assert hashlib.sha256(conv_db.read_bytes()).hexdigest() == hash_before


# ----------------------------------------------------------------------------- Defect 2


def test_defect2_permission_mode_enforced_on_create_and_resume_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"sessions": [{"sessionId": "s-plan", "cwd": str(tmp_path), "title": "Plan Chat"}]}
    adapter, state_path = _make_mock_acp_adapter(tmp_path, state)
    adapter._settings["permission_mode"] = "plan"

    # 2a. Resumed session applies plan BEFORE session/prompt.
    with adapter:
        res = adapter.send_turn("s-plan", "Read only task")
        assert res.status == "completed"
    calls = json.loads(state_path.read_text(encoding="utf-8")).get("calls", [])
    assert any(
        c["method"] == "session/set_mode"
        and c["params"]["sessionId"] == "s-plan"
        and c["params"]["modeId"] == "plan"
        for c in calls
    )

    # 2b. Restrictive mode failure on start_turn aborts WITHOUT dispatching session/prompt.
    adapter2, state_path2 = _make_mock_acp_adapter(_subdir(tmp_path, "fail_resume"), state)
    adapter2._settings["permission_mode"] = "plan"
    with adapter2:
        client = adapter2._ensure_connected()
        orig = client.request

        def _reject_mode(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            if method == "session/set_mode":
                raise AcpError(-32601, "Method not found: session/set_mode")
            return orig(method, params, **kwargs)

        monkeypatch.setattr(client, "request", _reject_mode)
        with pytest.raises(CatalogError) as err_resume:
            adapter2.send_turn("s-plan", "Should never run")
        assert err_resume.value.code == "antigravity_set_mode_failed"
        assert err_resume.value.status == 422

        # 2c. Restrictive mode failure on create_session is NOT suppressed!
        with pytest.raises(CatalogError) as err_create:
            adapter2.create_session(cwd=str(tmp_path), title="Plan New")
        assert err_create.value.code == "antigravity_set_mode_failed"
        assert err_create.value.status == 422

    st2 = json.loads(state_path2.read_text(encoding="utf-8"))
    assert not st2.get("replays", {}).get("s-plan")


# ----------------------------------------------------------------------------- Defect 3


def test_defect3_slow_draft_turn_background_handoff_completes_and_supports_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 3a. Direct send_turn with small RPC handshake timeout does NOT cancel healthy slow turns.
    slow_adapter, _ = _make_mock_acp_adapter(
        _subdir(tmp_path, "direct_slow"),
        {
            "sessions": [{"sessionId": "s-slow", "cwd": str(tmp_path), "title": "Slow"}],
            "prompt_delay_seconds": 0.6,
        },
        timeout=0.3,
    )
    with slow_adapter:
        res = slow_adapter.send_turn("s-slow", "Slow healthy turn")
    assert res.status == "completed"
    assert res.assistant_text == "Echo: Slow healthy turn"

    # 3b. Transfer send_draft hands off to background when exceeding _DRAFT_INITIAL_WAIT_SECONDS,
    # keeps ACP alive until completion, blocks premature reconcile, and commits verified/completed!
    monkeypatch.setattr(transfer_svc, "_DRAFT_INITIAL_WAIT_SECONDS", 0.05)

    ws = tmp_path / "ws"
    ws.mkdir()
    bg_adapter_template, _ = _make_mock_acp_adapter(
        _subdir(tmp_path, "bg_transfer"),
        {"sessions": [], "replays": {}, "prompt_delay_seconds": 0.45},
        timeout=5.0,
    )
    bg_factory = bg_adapter_template._client_factory
    assert bg_factory is not None

    env_gen = db_env.__wrapped__(tmp_path / "db_bg")
    factory, data_dir = next(env_gen)
    try:
        with _open_db(factory, data_dir) as db:
            proj = project_service.create_project(
                db, ProjectCreate(name="DraftProj", workspace_path=str(ws))
            )
            chat = chat_service.create_chat(db, proj.id, ChatCreate(title="Source Chat"))
            chat_service.add_message(db, chat.id, MessageCreate(role="user", content="Hello IDE"))
            chat_service.add_message(
                db, chat.id, MessageCreate(role="assistant", content="Hi there")
            )
            profile = harness_service.create_harness(
                db,
                HarnessProfileCreate(
                    name="Agy Slow Draft",
                    harness_kind="antigravity",
                    executable_path=bg_adapter_template._executable,
                    settings=bg_adapter_template._settings,
                ),
            )
            db.commit()

            def _isolated_probe_factory(
                _kind: str, _exe: str, _work: Path, _env: dict[str, str]
            ) -> AntigravityCliCatalogAdapter:
                return AntigravityCliCatalogAdapter(
                    profile.executable_path or "",
                    settings=dict(profile.settings),
                    workspace_path=str(_work),
                    timeout=5.0,
                    client_factory=bg_factory,
                )

            hc.probe_transfer_capabilities(db, profile.id, adapter_factory=_isolated_probe_factory)
            db.commit()

            registry = CatalogAdapterRegistry()
            registry.register_override(
                profile.id,
                lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                    profile.executable_path or "",
                    settings=json.loads(profile.settings_json),
                    workspace_path=workspace_path,
                    timeout=timeout,
                    client_factory=bg_factory,
                ),
            )

            preview = transfer_svc.preview_transfer(
                db,
                transfer_svc.TransferPreviewRequest(
                    operation="continue_in",
                    requested_mode="first_message_draft",
                    source_kind="ide",
                    source_project_id=proj.id,
                    source_cwd=str(ws),
                    session_ids=[chat.id],
                    target_kind="antigravity",
                    target_profile_id=profile.id,
                    target_workspace_path=str(ws),
                ),
                data_dir=data_dir,
                registry=registry,
            )
            job = transfer_svc.create_transfer(
                db,
                transfer_svc.TransferCreateRequest(
                    preview_id=preview.preview_id,
                    preview_checksum=preview.checksum,
                    mode="first_message_draft",
                    idempotency_key="slow-draft-handoff-1",
                ),
                data_dir=data_dir,
            )
            db.commit()

            claimed = claim_transfer_job(factory, worker_id="test-worker")
            assert claimed is not None
            dispatch_transfer_once(factory, data_dir, claimed, registry=registry)

            draft_ready = transfer_svc.get_transfer(db, job.id, data_dir=data_dir)
            assert draft_ready.state == "draft_ready"

            handed_off = transfer_svc.perform_transfer_action(
                db,
                job.id,
                action="send_draft",
                expected_version=draft_ready.state_version,
                data_dir=data_dir,
                registry=registry,
            )
            assert handed_off.state == "running"
            assert handed_off.items[0].state == "sending_draft"
            assert handed_off.items[0].verification.get("draft_turn_id")

            # Reconcile while background draft is actively running must be rejected (409).
            with pytest.raises(AppError) as rec_err:
                transfer_svc.perform_transfer_action(
                    db,
                    job.id,
                    action="reconcile",
                    expected_version=handed_off.state_version,
                    data_dir=data_dir,
                    registry=registry,
                )
            assert rec_err.value.code == "draft_turn_in_progress"
            assert rec_err.value.status == 409

            assert transfer_svc.wait_for_background_draft_turns(timeout=10.0) is True
            db.expire_all()
            finished = transfer_svc.get_transfer(db, job.id, data_dir=data_dir)
            assert finished.state == "completed"
            assert finished.items[0].state == "verified"
            assert finished.items[0].verification.get("draft_sent") is True

            # 3c. Explicit cancel during background draft cleanly cancels job!
            preview2 = transfer_svc.preview_transfer(
                db,
                transfer_svc.TransferPreviewRequest(
                    operation="continue_in",
                    requested_mode="first_message_draft",
                    source_kind="ide",
                    source_project_id=proj.id,
                    source_cwd=str(ws),
                    session_ids=[chat.id],
                    target_kind="antigravity",
                    target_profile_id=profile.id,
                    target_workspace_path=str(ws),
                ),
                data_dir=data_dir,
                registry=registry,
            )
            job2 = transfer_svc.create_transfer(
                db,
                transfer_svc.TransferCreateRequest(
                    preview_id=preview2.preview_id,
                    preview_checksum=preview2.checksum,
                    mode="first_message_draft",
                    idempotency_key="slow-draft-cancel-2",
                ),
                data_dir=data_dir,
            )
            db.commit()
            claimed2 = claim_transfer_job(factory, worker_id="test-worker")
            assert claimed2 is not None
            dispatch_transfer_once(factory, data_dir, claimed2, registry=registry)
            ready2 = transfer_svc.get_transfer(db, job2.id, data_dir=data_dir)
            running2 = transfer_svc.perform_transfer_action(
                db,
                job2.id,
                action="send_draft",
                expected_version=ready2.state_version,
                data_dir=data_dir,
                registry=registry,
            )
            assert running2.state == "running"
            transfer_svc.perform_transfer_action(
                db,
                job2.id,
                action="cancel",
                expected_version=running2.state_version,
                data_dir=data_dir,
                registry=registry,
            )
            assert transfer_svc.wait_for_background_draft_turns(timeout=10.0) is True
            db.expire_all()
            cancelled2 = transfer_svc.get_transfer(db, job2.id, data_dir=data_dir)
            assert cancelled2.state == "cancelled"
    finally:
        transfer_svc.stop_background_draft_turns(timeout=5.0)
        env_gen.close()


# ----------------------------------------------------------------------------- Defect 4


def test_defect4_permissions_non_interactive_fail_closed_and_interactive_approve_deny(
    tmp_path: Path,
    authenticated: tuple[TestClient, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_state = {
        "sessions": [{"sessionId": "s-perm", "cwd": str(tmp_path), "title": "Perm Chat"}]
    }

    # 4a. Non-interactive default mode refuses fail-closed and NEVER reports 'completed'.
    non_inter, st_path = _make_permission_mock_adapter(
        tmp_path / "non_inter", session_state, interactive=False
    )
    with non_inter:
        res = non_inter.send_turn("s-perm", "Edit file")
    assert res.status == "permission_denied"
    assert any(ev.get("type") == "permission.requested" for ev in res.events)
    assert any(
        ev.get("type") == "permission.denied"
        and ev.get("reason") == "interactive_permission_unavailable"
        for ev in res.events
    )
    st = json.loads(st_path.read_text(encoding="utf-8"))
    assert st["permission_reply"]["outcome"]["optionId"] == "deny_opt"

    # 4b. Interactive native chat + HTTP API approval & denial end-to-end (with real CSRF/auth!).
    client, headers = authenticated
    inter_template, st_approve_path = _make_permission_mock_adapter(
        tmp_path / "inter_approve", session_state, interactive=True
    )
    approve_factory = inter_template._client_factory
    assert approve_factory is not None

    try:
        native_svc.clear_native_turn_registry()
        create_prof = client.post(
            "/api/harness_profiles",
            headers=headers,
            json={
                "name": "Interactive Agy",
                "harness_kind": "antigravity",
                "executable_path": inter_template._executable,
                "settings": inter_template._settings,
            },
        )
        assert create_prof.status_code == 201, create_prof.text
        profile_id = create_prof.json()["id"]

        reg = CatalogAdapterRegistry()
        reg.register_override(
            profile_id,
            lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                profile.executable_path or "",
                settings=json.loads(profile.settings_json),
                workspace_path=workspace_path or str(tmp_path),
                timeout=timeout,
                client_factory=approve_factory,
            ),
        )
        monkeypatch.setattr(native_svc, "default_catalog_registry", reg)
        monkeypatch.setattr(native_svc, "_DEFAULT_INITIAL_TURN_WAIT_SECONDS", 0.2)

        # Start turn -> transitions to waiting_permission with pending_permissions populated!
        resp = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns",
            headers=headers,
            json={"text": "Please edit main.py"},
        )
        assert resp.status_code == 201, resp.text
        turn_body = resp.json()
        turn_id = turn_body["turn_id"]

        deadline = time.monotonic() + 5.0
        while not turn_body.get("pending_permissions") and time.monotonic() < deadline:
            time.sleep(0.05)
            poll = client.get(f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns/{turn_id}")
            assert poll.status_code == 200
            turn_body = poll.json()

        assert turn_body["status"] == "waiting_permission"
        assert len(turn_body["pending_permissions"]) == 1
        req_id = turn_body["pending_permissions"][0]["request_id"]
        assert req_id == "perm-req-1"

        # Missing CSRF header on permissions endpoint is rejected (403)!
        no_csrf = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns/{turn_id}/permissions/{req_id}",
            json={"decision": "allow"},
        )
        assert no_csrf.status_code == 403

        # Approve via HTTP API endpoint!
        res_approve = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns/{turn_id}/permissions/{req_id}",
            headers=headers,
            json={"decision": "allow"},
        )
        assert res_approve.status_code == 200, res_approve.text

        assert native_svc.wait_for_background_turns(timeout=10.0) is True
        done_resp = client.get(
            f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns/{turn_id}"
        )
        assert done_resp.status_code == 200
        done_body = done_resp.json()
        assert done_body["status"] == "completed"
        assert done_body["pending_permissions"] == []
        assert "allow_opt" in (done_body["assistant_text"] or "")

        st_approved = json.loads(st_approve_path.read_text(encoding="utf-8"))
        assert st_approved["permission_reply"]["outcome"]["optionId"] == "allow_opt"

        # Now test interactive user denial via decision="deny"!
        resp2 = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns",
            headers=headers,
            json={"text": "Please edit again"},
        )
        assert resp2.status_code == 201
        turn_body2 = resp2.json()
        turn_id2 = turn_body2["turn_id"]
        deadline2 = time.monotonic() + 5.0
        while not turn_body2.get("pending_permissions") and time.monotonic() < deadline2:
            time.sleep(0.05)
            turn_body2 = client.get(
                f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns/{turn_id2}"
            ).json()
        req_id2 = turn_body2["pending_permissions"][0]["request_id"]

        res_deny = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns/{turn_id2}/permissions/{req_id2}",
            headers=headers,
            json={"decision": "deny"},
        )
        assert res_deny.status_code == 200

        assert native_svc.wait_for_background_turns(timeout=10.0) is True
        done_body2 = client.get(
            f"/api/harness_profiles/{profile_id}/sessions/s-perm/turns/{turn_id2}"
        ).json()
        assert any(
            ev.get("type") == "permission.denied" and ev.get("denied_by_user") is True
            for ev in done_body2["events"]
        )
        st_denied = json.loads(st_approve_path.read_text(encoding="utf-8"))
        assert st_denied["permission_reply"]["outcome"]["optionId"] == "deny_opt"
    finally:
        native_svc.stop_background_turns(timeout=5.0)
        native_svc.clear_native_turn_registry()


# ----------------------------------------------------------------------------- Defect 5


def test_defect5_model_selection_errors_and_unsupported_never_dispatch_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"sessions": [{"sessionId": "s-model", "cwd": str(tmp_path), "title": "Model Chat"}]}

    # 5a. Rejected model on session/set_model (-32602) -> CatalogError (422) & 0 prompts sent.
    ad1, st1_path = _make_mock_acp_adapter(_subdir(tmp_path, "m1"), state)
    with ad1:
        client1 = ad1._ensure_connected()
        orig1 = client1.request

        def _reject_model(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            if method in {"session/set_model", "session/set_config_option"}:
                raise AcpError(-32602, "Requested model unavailable")
            return orig1(method, params, **kwargs)

        monkeypatch.setattr(client1, "request", _reject_model)
        with pytest.raises(CatalogError) as err1:
            ad1.send_turn("s-model", "Do not run on fallback", model="nonexistent-model")
        assert err1.value.code == "antigravity_model_selection_failed"
        assert err1.value.status == 422
    assert not json.loads(st1_path.read_text(encoding="utf-8")).get("replays", {}).get("s-model")

    # 5b. Unsupported model selection (-32601 on both methods) -> CatalogUnsupportedError & 0 prompt
    ad2, st2_path = _make_mock_acp_adapter(_subdir(tmp_path, "m2"), state)
    with ad2:
        client2 = ad2._ensure_connected()
        orig2 = client2.request

        def _unsupported_model(
            method: str, params: dict[str, Any] | None = None, **kwargs: Any
        ) -> Any:
            if method in {"session/set_model", "session/set_config_option"}:
                raise AcpError(-32601, "Method not found")
            return orig2(method, params, **kwargs)

        monkeypatch.setattr(client2, "request", _unsupported_model)
        with pytest.raises(CatalogUnsupportedError) as err2:
            ad2.send_turn("s-model", "Do not run silently", model="gemini-2.5-pro")
        assert err2.value.code == "antigravity_model_selection_unsupported"
    assert not json.loads(st2_path.read_text(encoding="utf-8")).get("replays", {}).get("s-model")


# ----------------------------------------------------------------------------- Defect 6


def test_defect6_app_create_session_unsupported_and_capabilities_honest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gemini_dir = tmp_path / "gemini_app"
    store_root = gemini_dir / "antigravity"
    ws = tmp_path / "app_ws"
    ws.mkdir()
    _seed_app_sqlite_store(
        store_root,
        user_version=APP_INDEX_SUPPORTED_USER_VERSION,
        conversations=[
            {
                "conversation_id": "app-1",
                "title": "Existing App Chat",
                "workspace_uris": [_path_to_file_uri(ws)],
            }
        ],
    )
    fake_ls = _create_fake_exe(tmp_path / "language_server.exe")

    adapter = AntigravityAppCatalogAdapter(
        executable=str(fake_ls),
        settings={
            "client_variant": "app",
            "gemini_dir": str(gemini_dir),
            "app_data_dir": "antigravity",
            "ls_address": "127.0.0.1:43210",
        },
    )
    invoked: list[list[str]] = []

    def _forbid_agentapi(args: list[str], **kwargs: Any) -> dict[str, Any]:
        invoked.append(args)
        return {"conversation_id": "should-never-happen"}

    monkeypatch.setattr(adapter, "_run_agentapi", _forbid_agentapi)
    with pytest.raises(CatalogUnsupportedError) as err:
        adapter.create_session(cwd=str(ws), title="My project chat")
    assert err.value.code == "antigravity_app_empty_session_unsupported"
    assert invoked == []

    # Capability probes with ls_address configured STILL report create_session &
    # first_message_draft as 'unsupported' while send_turn remains 'advertised'.
    env_gen = db_env.__wrapped__(tmp_path / "db_app_caps")
    factory, data_dir = next(env_gen)
    try:
        with _open_db(factory, data_dir) as db:
            app_profile = harness_service.create_harness(
                db,
                HarnessProfileCreate(
                    name="App With LS",
                    harness_kind="antigravity",
                    executable_path=None,
                    settings={
                        "client_variant": "app",
                        "gemini_dir": str(gemini_dir),
                        "app_data_dir": "antigravity",
                        "ls_address": "127.0.0.1:43210",
                    },
                ),
            )
            db.commit()

            cap = hc.probe(db, app_profile.id)
            db.commit()
            assert cap.capabilities["create_session"] == "unsupported"
            assert cap.capabilities["send_turn"] == "advertised"
            assert any("new-conversation" in n for n in cap.notes)

            t_cap = hc.probe_transfer_capabilities(db, app_profile.id)
            db.commit()
            assert t_cap.transfer_capabilities["create_session"] == "unsupported"
            assert t_cap.transfer_capabilities["first_message_draft"] == "unsupported"
            assert t_cap.transfer_capabilities["list_sessions"] == "verified"
            assert any("new-conversation" in n for n in t_cap.transfer_notes)
    finally:
        env_gen.close()


# ----------------------------------------------------------------------------- Recheck R1 (P1)


def test_recheck_r1_live_draft_lease_prevents_reclaim_starvation_and_recovers_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transfer_svc, "_DRAFT_INITIAL_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(transfer_svc, "_DRAFT_LEASE_HEARTBEAT_SECONDS", 0.1)

    ws = tmp_path / "ws_r1"
    ws.mkdir()
    bg_adapter_template, _ = _make_mock_acp_adapter(
        _subdir(tmp_path, "r1_acp"),
        {"sessions": [], "replays": {}, "prompt_delay_seconds": 1.2},
        timeout=5.0,
    )
    bg_factory = bg_adapter_template._client_factory
    assert bg_factory is not None

    env_gen = db_env.__wrapped__(tmp_path / "db_r1")
    factory, data_dir = next(env_gen)
    try:
        with _open_db(factory, data_dir) as db:
            proj = project_service.create_project(
                db, ProjectCreate(name="R1Proj", workspace_path=str(ws))
            )
            chat = chat_service.create_chat(db, proj.id, ChatCreate(title="Source R1"))
            chat_service.add_message(db, chat.id, MessageCreate(role="user", content="Hello R1"))
            chat_service.add_message(db, chat.id, MessageCreate(role="assistant", content="Hi R1"))
            profile = harness_service.create_harness(
                db,
                HarnessProfileCreate(
                    name="Agy R1",
                    harness_kind="antigravity",
                    executable_path=bg_adapter_template._executable,
                    settings=bg_adapter_template._settings,
                ),
            )
            db.commit()

            def _isolated_probe_factory(
                _kind: str, _exe: str, _work: Path, _env: dict[str, str]
            ) -> AntigravityCliCatalogAdapter:
                return AntigravityCliCatalogAdapter(
                    profile.executable_path or "",
                    settings=dict(profile.settings),
                    workspace_path=str(_work),
                    timeout=5.0,
                    client_factory=bg_factory,
                )

            hc.probe_transfer_capabilities(db, profile.id, adapter_factory=_isolated_probe_factory)
            db.commit()

            registry = CatalogAdapterRegistry()
            registry.register_override(
                profile.id,
                lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                    profile.executable_path or "",
                    settings=json.loads(profile.settings_json),
                    workspace_path=workspace_path,
                    timeout=timeout,
                    client_factory=bg_factory,
                ),
            )

            preview = transfer_svc.preview_transfer(
                db,
                transfer_svc.TransferPreviewRequest(
                    operation="continue_in",
                    requested_mode="first_message_draft",
                    source_kind="ide",
                    source_project_id=proj.id,
                    source_cwd=str(ws),
                    session_ids=[chat.id],
                    target_kind="antigravity",
                    target_profile_id=profile.id,
                    target_workspace_path=str(ws),
                ),
                data_dir=data_dir,
                registry=registry,
            )
            job = transfer_svc.create_transfer(
                db,
                transfer_svc.TransferCreateRequest(
                    preview_id=preview.preview_id,
                    preview_checksum=preview.checksum,
                    mode="first_message_draft",
                    idempotency_key="r1-live-draft-1",
                ),
                data_dir=data_dir,
            )
            db.commit()

            claimed = claim_transfer_job(factory, worker_id="worker-init")
            assert claimed is not None
            dispatch_transfer_once(factory, data_dir, claimed, registry=registry)
            ready = transfer_svc.get_transfer(db, job.id, data_dir=data_dir)
            assert ready.state == "draft_ready"

            handed_off = transfer_svc.perform_transfer_action(
                db,
                job.id,
                action="send_draft",
                expected_version=ready.state_version,
                data_dir=data_dir,
                registry=registry,
            )
            assert handed_off.state == "running"
            assert handed_off.items[0].state == "sending_draft"
            turn_id = handed_off.items[0].verification.get("draft_turn_id")
            assert isinstance(turn_id, str) and turn_id

            # Persisted worker-compatible lease ownership must be set on TransferJob.
            db.expire_all()
            live_row = db.get(TransferJob, job.id)
            assert live_row is not None
            assert live_row.lease_owner == transfer_svc._api_draft_lease_owner()
            assert live_row.lease_expires_at is not None
            assert live_row.lease_expires_at > utc_now()
            assert live_row.owner_pid == os.getpid()
            assert live_row.owner_create_time is not None
            initial_expiry = live_row.lease_expires_at

            # Worker must NOT reclaim the live background draft job!
            assert claim_transfer_job(factory, "worker-recheck-1") is None
            assert claim_transfer_job(factory, "worker-recheck-2") is None

            # Another queued job on independent stores MUST be claimed without starvation!
            now_ts = utc_now()
            indep_job_id = new_id()
            indep_job = TransferJob(
                id=indep_job_id,
                operation="copy_chat",
                mode="full_import",
                idempotency_key="r1-independent-job",
                request_hash="h" * 64,
                preview_id=new_id(),
                preview_checksum="c" * 64,
                source_kind="codex",
                source_profile_id=None,
                source_store_id="codex:independent-src",
                target_kind="opencode",
                target_profile_id=None,
                target_store_id="opencode:independent-tgt",
                state="queued",
                state_version=1,
                created_at=now_ts + 1.0,
                updated_at=now_ts + 1.0,
            )
            indep_item = TransferItem(
                id=new_id(),
                job_id=indep_job_id,
                ordinal=0,
                source_session_id="indep-src-1",
                source_title="Independent Chat",
                source_fingerprint="f" * 64,
                operation_marker=f"marker-{new_id()}",
                mode="full_import",
                state="pending",
            )
            db.add(indep_job)
            db.add(indep_item)
            db.commit()

            indep_claim = claim_transfer_job(factory, "worker-indep")
            assert indep_claim is not None
            assert indep_claim.job_id == indep_job_id

            # Heartbeat extends lease_expires_at while the background turn is still running.
            time.sleep(0.25)
            db.expire_all()
            renewed_row = db.get(TransferJob, job.id)
            assert renewed_row is not None
            if renewed_row.state == "running":
                assert renewed_row.lease_expires_at is not None
                assert renewed_row.lease_expires_at >= initial_expiry

            assert transfer_svc.wait_for_background_draft_turns(timeout=10.0) is True
            db.expire_all()
            finished_row = db.get(TransferJob, job.id)
            assert finished_row is not None
            assert finished_row.state == "completed"
            assert finished_row.lease_owner is None
            assert finished_row.lease_expires_at is None
            assert finished_row.owner_pid is None
            assert finished_row.owner_create_time is None

            # Crash recovery: expired lease + dead owner PID on running/sending_draft transitions
            # cleanly to needs_reconciliation instead of looping forever.
            crash_now = utc_now()
            crashed_job_id = new_id()
            crashed_item_id = new_id()
            crashed_job = TransferJob(
                id=crashed_job_id,
                operation="continue_in",
                mode="first_message_draft",
                idempotency_key="r1-crashed-draft-job",
                request_hash="a" * 64,
                preview_id=new_id(),
                preview_checksum="b" * 64,
                source_kind="ide",
                source_profile_id=None,
                source_store_id="ide:crashed-src",
                target_kind="antigravity",
                target_profile_id=profile.id,
                target_store_id="antigravity:crashed-tgt",
                state="running",
                state_version=2,
                lease_owner="api-draft:dead-turn-999",
                lease_expires_at=crash_now - 120.0,
                owner_pid=999_999_99,
                owner_create_time=1.0,
                generation=2,
                created_at=crash_now - 200.0,
                updated_at=crash_now - 120.0,
            )
            crashed_item = TransferItem(
                id=crashed_item_id,
                job_id=crashed_job_id,
                ordinal=0,
                source_session_id="crashed-src-1",
                source_title="Crashed Draft",
                source_fingerprint="d" * 64,
                operation_marker=f"marker-{new_id()}",
                mode="first_message_draft",
                target_session_id="target-session-crashed",
                state="sending_draft",
                verification_state="pending",
            )
            db.add(crashed_job)
            db.add(crashed_item)
            db.commit()

            crash_claim = claim_transfer_job(
                factory, "worker-recovery", job_id=crashed_job_id, now=crash_now
            )
            assert crash_claim is not None
            assert crash_claim.job_id == crashed_job_id
            dispatch_transfer_once(factory, data_dir, crash_claim, registry=registry)

            db.expire_all()
            recovered_job = db.get(TransferJob, crashed_job_id)
            recovered_item = db.get(TransferItem, crashed_item_id)
            assert recovered_job is not None and recovered_item is not None
            assert recovered_item.state == "needs_reconciliation"
            assert recovered_item.verification_state == "pending"
            assert recovered_item.error_code == "owner_lost_during_draft_send"
            assert recovered_job.state == "needs_reconciliation"
            assert recovered_job.lease_owner is None
            # Must not be reclaimed again in a loop!
            assert claim_transfer_job(factory, "worker-recovery-2", job_id=crashed_job_id) is None
    finally:
        transfer_svc.stop_background_draft_turns(timeout=5.0)
        env_gen.close()


# ----------------------------------------------------------------------------- Recheck R2 (P2)


def test_recheck_r2_empty_cli_chat_persists_in_catalog_and_promotes_after_first_turn(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "r2-empty-cli-project"
    project_dir.mkdir()

    base_adapter, _ = _make_mock_acp_adapter(_subdir(tmp_path, "r2_acp"), {"sessions": []})
    orig_factory = base_adapter._client_factory
    assert orig_factory is not None

    env_gen = db_env.__wrapped__(tmp_path / "db_r2")
    factory, data_dir = next(env_gen)
    try:
        native_svc.clear_native_turn_registry()
        with _open_db(factory, data_dir) as db:
            profile = harness_service.create_harness(
                db,
                HarnessProfileCreate(
                    name="R2 Agy CLI",
                    harness_kind="antigravity",
                    executable_path=base_adapter._executable,
                    settings=base_adapter._settings,
                ),
            )
            db.commit()

            registry = CatalogAdapterRegistry()
            registry.register_override(
                profile.id,
                lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                    profile.executable_path or "",
                    settings=json.loads(profile.settings_json),
                    workspace_path=workspace_path,
                    timeout=timeout,
                    client_factory=orig_factory,
                ),
            )

            # 1. Create empty Antigravity CLI chat (hidden_until_first_turn=True in metadata)
            created = native_svc.create_native_session(
                db, profile.id, cwd=str(project_dir), title="Empty R2 Chat", registry=registry
            )
            db.commit()
            assert created.metadata.get("hidden_until_first_turn") is True
            assert Path(created.cwd or "") == project_dir.resolve()

            binding = db.scalar(
                select(HarnessProjectBinding).where(
                    HarnessProjectBinding.store_id == created.store_id
                )
            )
            assert binding is not None
            assert binding.binding_status == "ide_only_until_first_message"

            # 2. Catalog refresh (list_unified_projects) keeps the project visible
            unified_projects = native_svc.list_unified_projects(
                db,
                source_filter="antigravity",
                profile_id=profile.id,
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            assert len(unified_projects.items) == 1
            assert Path(unified_projects.items[0].canonical_path) == project_dir.resolve()

            # 3. Both list_profile_sessions and list_unified_sessions surface the empty CLI chat
            profile_sessions = native_svc.list_profile_sessions(
                db,
                profile.id,
                project_id=created.external_project_id,
                cwd=str(project_dir),
                registry=registry,
            )
            db.commit()
            assert any(
                s.external_session_id == created.external_session_id for s in profile_sessions.items
            )

            unified_sessions = native_svc.list_unified_sessions(
                db,
                source_filter="antigravity",
                profile_id=profile.id,
                cwd=str(project_dir),
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            assert any(
                s.external_session_id == created.external_session_id for s in unified_sessions.items
            )

            # 4. Opening messages preserves cwd & catalog stays populated afterwards
            msg_page = native_svc.list_session_messages(
                db,
                profile.id,
                created.external_session_id,
                data_dir=data_dir,
                registry=registry,
            )
            assert msg_page.items == []
            after_open = native_svc.list_unified_projects(
                db,
                source_filter="antigravity",
                profile_id=profile.id,
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            assert len(after_open.items) == 1

            # 5. Even an already-active binding with an indexed non-archived session remains visible
            binding.binding_status = "active"
            db.commit()
            active_unsynced = native_svc.list_unified_projects(
                db,
                source_filter="antigravity",
                profile_id=profile.id,
                data_dir=data_dir,
                registry=registry,
            )
            db.commit()
            assert len(active_unsynced.items) == 1
            binding.binding_status = "ide_only_until_first_message"
            db.commit()

            # 6. First completed turn clears hidden_until_first_turn & promotes binding -> active
            turn = native_svc.send_native_turn(
                db,
                profile.id,
                created.external_session_id,
                text="First real message",
                registry=registry,
            )
            db.commit()
            assert turn.status == "completed"

            db.expire_all()
            promoted_binding = db.get(HarnessProjectBinding, binding.id)
            assert promoted_binding is not None
            assert promoted_binding.binding_status == "active"

            idx_row = db.scalar(
                select(HarnessSessionIndex).where(
                    HarnessSessionIndex.store_id == created.store_id,
                    HarnessSessionIndex.external_session_id == created.external_session_id,
                )
            )
            assert idx_row is not None
            idx_meta = json.loads(idx_row.metadata_json or "{}")
            assert "hidden_until_first_turn" not in idx_meta
    finally:
        native_svc.stop_background_turns(timeout=5.0)
        native_svc.clear_native_turn_registry()
        env_gen.close()


# ----------------------------------------------------------------------------- Recheck R3 (P2)


def test_recheck_r3_list_native_turns_endpoint_recovers_waiting_permission_after_reload(
    tmp_path: Path,
    authenticated: tuple[TestClient, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = authenticated
    session_state = {
        "sessions": [{"sessionId": "s-reload", "cwd": str(tmp_path), "title": "Reload Perm Chat"}]
    }
    inter_template, _ = _make_permission_mock_adapter(
        tmp_path / "r3_perm", session_state, interactive=True
    )
    perm_factory = inter_template._client_factory
    assert perm_factory is not None

    try:
        native_svc.clear_native_turn_registry()
        create_prof = client.post(
            "/api/harness_profiles",
            headers=headers,
            json={
                "name": "R3 Reload Agy",
                "harness_kind": "antigravity",
                "executable_path": inter_template._executable,
                "settings": inter_template._settings,
            },
        )
        assert create_prof.status_code == 201, create_prof.text
        profile_id = create_prof.json()["id"]

        reg = CatalogAdapterRegistry()
        reg.register_override(
            profile_id,
            lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
                profile.executable_path or "",
                settings=json.loads(profile.settings_json),
                workspace_path=workspace_path or str(tmp_path),
                timeout=timeout,
                client_factory=perm_factory,
            ),
        )
        monkeypatch.setattr(native_svc, "default_catalog_registry", reg)
        monkeypatch.setattr(native_svc, "_DEFAULT_INITIAL_TURN_WAIT_SECONDS", 0.2)

        # Empty initially
        empty_resp = client.get(f"/api/harness_profiles/{profile_id}/sessions/s-reload/turns")
        assert empty_resp.status_code == 200
        assert empty_resp.json() == []

        # Start turn that triggers a permission request
        start_resp = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-reload/turns",
            headers=headers,
            json={"text": "Edit file requiring permission"},
        )
        assert start_resp.status_code == 201, start_resp.text
        turn_id = start_resp.json()["turn_id"]

        # Simulate reload: discover active waiting_permission turn purely via GET .../turns
        turns_body: list[dict[str, Any]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            list_resp = client.get(f"/api/harness_profiles/{profile_id}/sessions/s-reload/turns")
            assert list_resp.status_code == 200
            turns_body = list_resp.json()
            if (
                turns_body
                and turns_body[0]["status"] == "waiting_permission"
                and turns_body[0]["pending_permissions"]
            ):
                break
            time.sleep(0.05)

        assert turns_body
        active = turns_body[0]
        assert active["turn_id"] == turn_id
        assert active["status"] == "waiting_permission"
        assert len(active["pending_permissions"]) == 1
        req_id = active["pending_permissions"][0]["request_id"]
        assert req_id == "perm-req-1"

        # Approve using recovered turn_id + request_id
        approve_resp = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-reload/turns/{turn_id}/permissions/{req_id}",
            headers=headers,
            json={"decision": "allow"},
        )
        assert approve_resp.status_code == 200, approve_resp.text
        assert native_svc.wait_for_background_turns(timeout=10.0) is True

        # Start a 2nd turn and verify most-recent-first ordering
        start_resp2 = client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-reload/turns",
            headers=headers,
            json={"text": "Second turn"},
        )
        assert start_resp2.status_code == 201
        turn_id2 = start_resp2.json()["turn_id"]

        turns_body2: list[dict[str, Any]] = []
        deadline2 = time.monotonic() + 5.0
        while time.monotonic() < deadline2:
            list_resp2 = client.get(f"/api/harness_profiles/{profile_id}/sessions/s-reload/turns")
            assert list_resp2.status_code == 200
            turns_body2 = list_resp2.json()
            if (
                len(turns_body2) >= 2
                and turns_body2[0]["turn_id"] == turn_id2
                and turns_body2[0]["pending_permissions"]
            ):
                break
            time.sleep(0.05)

        assert len(turns_body2) == 2
        assert turns_body2[0]["turn_id"] == turn_id2
        assert turns_body2[1]["turn_id"] == turn_id
        assert turns_body2[0]["status"] == "waiting_permission"
        req_id2 = turns_body2[0]["pending_permissions"][0]["request_id"]
        client.post(
            f"/api/harness_profiles/{profile_id}/sessions/s-reload/turns/{turn_id2}/permissions/{req_id2}",
            headers=headers,
            json={"decision": "deny"},
        )
        assert native_svc.wait_for_background_turns(timeout=10.0) is True
    finally:
        native_svc.stop_background_turns(timeout=5.0)
        native_svc.clear_native_turn_registry()


# ----------------------------------------------------------------------- Recheck2 P1 (Multi-draft)


def _setup_two_draft_transfer(
    db: Any,
    factory: Any,
    data_dir: Path,
    ws: Path,
    template: AntigravityCliCatalogAdapter,
    *,
    idempotency_key: str,
) -> tuple[str, CatalogAdapterRegistry]:
    acp_factory = template._client_factory
    assert acp_factory is not None
    project = project_service.create_project(
        db, ProjectCreate(name=f"MultiDraft-{idempotency_key}", workspace_path=str(ws))
    )
    chat_ids: list[str] = []
    for title in ("First Chat", "Second Chat"):
        chat = chat_service.create_chat(db, project.id, ChatCreate(title=title))
        chat_service.add_message(
            db, chat.id, MessageCreate(role="user", content=f"Initial message for {title}")
        )
        chat_ids.append(chat.id)
    profile = harness_service.create_harness(
        db,
        HarnessProfileCreate(
            name=f"MultiDraft ACP {idempotency_key}",
            harness_kind="antigravity",
            executable_path=template._executable,
            settings=template._settings,
        ),
    )
    db.commit()

    def _probe_factory(
        _kind: str, _exe: str, _work: Path, _env: dict[str, str]
    ) -> AntigravityCliCatalogAdapter:
        return AntigravityCliCatalogAdapter(
            profile.executable_path or "",
            settings=dict(profile.settings),
            workspace_path=str(_work),
            timeout=10.0,
            client_factory=acp_factory,
        )

    hc.probe_transfer_capabilities(db, profile.id, adapter_factory=_probe_factory)
    db.commit()

    registry = CatalogAdapterRegistry()
    registry.register_override(
        profile.id,
        lambda profile, workspace_path=None, timeout=30.0: AntigravityCliCatalogAdapter(
            profile.executable_path or "",
            settings=json.loads(profile.settings_json),
            workspace_path=workspace_path,
            timeout=timeout,
            client_factory=acp_factory,
        ),
    )

    preview = transfer_svc.preview_transfer(
        db,
        transfer_svc.TransferPreviewRequest(
            operation="copy_chats",
            requested_mode="first_message_draft",
            source_kind="ide",
            source_project_id=project.id,
            source_cwd=str(ws),
            session_ids=chat_ids,
            target_kind="antigravity",
            target_profile_id=profile.id,
            target_workspace_path=str(ws),
        ),
        data_dir=data_dir,
        registry=registry,
    )
    job = transfer_svc.create_transfer(
        db,
        transfer_svc.TransferCreateRequest(
            preview_id=preview.preview_id,
            preview_checksum=preview.checksum,
            mode="first_message_draft",
            idempotency_key=idempotency_key,
        ),
        data_dir=data_dir,
    )
    db.commit()

    claim = claim_transfer_job(factory, f"init-worker-{idempotency_key}")
    assert claim is not None
    dispatch_transfer_once(factory, data_dir, claim, registry=registry)
    return job.id, registry


def test_recheck2_p1_multi_draft_reverse_order_completion_keeps_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Draft #2 finishing first must NOT release the job lease while draft #1 is still running."""
    monkeypatch.setattr(transfer_svc, "_DRAFT_INITIAL_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(transfer_svc, "_DRAFT_LEASE_HEARTBEAT_SECONDS", 0.1)

    ws = tmp_path / "ws_multi_ok"
    ws.mkdir()
    acp_dir = _subdir(tmp_path, "acp_multi_ok")
    template, state_path = _make_mock_acp_adapter(acp_dir, {"sessions": [], "replays": {}})
    script = acp_dir / "mock_acp_server.py"
    script.write_text(
        script.read_text(encoding="utf-8").replace(
            'delay = float(st.get("prompt_delay_seconds", 0.0))',
            'delay = 1.4 if "slow-first" in str(params.get("prompt")) else 0.15',
        ),
        encoding="utf-8",
    )

    env_gen = db_env.__wrapped__(tmp_path / "db_multi_ok")
    factory, data_dir = next(env_gen)
    try:
        with _open_db(factory, data_dir) as db:
            job_id, registry = _setup_two_draft_transfer(
                db, factory, data_dir, ws, template, idempotency_key="rc2-reverse-order"
            )
            ready = transfer_svc.get_transfer(db, job_id, data_dir=data_dir)
            assert len(ready.items) == 2
            assert all(it.state == "draft_ready" for it in ready.items)

            # Active lease held by another process rejects send_draft with 409 transfer_lease_busy.
            job_row = db.get(TransferJob, job_id)
            assert job_row is not None
            job_row.lease_owner = "other-process-owner"
            job_row.lease_expires_at = utc_now() + 120.0
            db.commit()
            with pytest.raises(AppError) as busy_err:
                transfer_svc.perform_transfer_action(
                    db,
                    job_id,
                    action="send_draft",
                    expected_version=ready.state_version,
                    item_id=ready.items[0].id,
                    draft_text="slow-first",
                    data_dir=data_dir,
                    registry=registry,
                )
            assert busy_err.value.code == "transfer_lease_busy"
            assert busy_err.value.status == 409
            job_row.lease_owner = None
            job_row.lease_expires_at = None
            db.commit()

            # Launch slow draft #1, then fast draft #2 concurrently.
            first = transfer_svc.perform_transfer_action(
                db,
                job_id,
                action="send_draft",
                expected_version=ready.state_version,
                item_id=ready.items[0].id,
                draft_text="slow-first",
                data_dir=data_dir,
                registry=registry,
            )
            assert first.state == "running"
            assert first.items[0].state == "sending_draft"
            db.expire_all()
            row_after_first = db.get(TransferJob, job_id)
            assert row_after_first is not None
            gen_after_first = row_after_first.generation
            assert row_after_first.lease_owner == transfer_svc._api_draft_lease_owner()

            second = transfer_svc.perform_transfer_action(
                db,
                job_id,
                action="send_draft",
                expected_version=first.state_version,
                item_id=ready.items[1].id,
                draft_text="fast-second",
                data_dir=data_dir,
                registry=registry,
            )
            assert second.state == "running"
            db.expire_all()
            row_after_second = db.get(TransferJob, job_id)
            assert row_after_second is not None
            assert row_after_second.lease_owner == transfer_svc._api_draft_lease_owner()
            assert row_after_second.generation == gen_after_first

            # Wait until fast draft #2 completes while slow draft #1 is still running.
            deadline = time.monotonic() + 5.0
            current = second
            while time.monotonic() < deadline:
                db.expire_all()
                current = transfer_svc.get_transfer(db, job_id, data_dir=data_dir)
                if current.items[1].state == "verified":
                    break
                time.sleep(0.03)

            assert current.items[1].state == "verified"
            assert current.items[0].state == "sending_draft"
            assert current.state == "running"
            assert transfer_svc._has_live_background_draft_turn(current.items[0].id)

            db.expire_all()
            mid_row = db.get(TransferJob, job_id)
            assert mid_row is not None
            assert mid_row.state == "running"
            assert mid_row.lease_owner == transfer_svc._api_draft_lease_owner()
            assert mid_row.lease_expires_at is not None
            assert mid_row.finished_at is None

            # Ordinary worker must NOT steal the job while draft #1 is still sending_draft.
            assert claim_transfer_job(factory, "ordinary-worker") is None

            # Once draft #1 finishes, job transitions to completed and releases lease.
            assert transfer_svc.wait_for_background_draft_turns(timeout=10.0) is True
            db.expire_all()
            done_row = db.get(TransferJob, job_id)
            done_item0 = db.get(TransferItem, ready.items[0].id)
            done_item1 = db.get(TransferItem, ready.items[1].id)
            assert done_row is not None and done_item0 is not None and done_item1 is not None
            assert done_item0.state == "verified"
            assert done_item1.state == "verified"
            assert done_row.state == "completed"
            assert done_row.finished_at is not None
            assert done_row.lease_owner is None
            assert done_row.lease_expires_at is None
            assert done_row.owner_pid is None
            assert done_row.owner_create_time is None

            replays = json.loads(state_path.read_text(encoding="utf-8"))["replays"]
            assert any(
                row.get("content", {}).get("text") == "Echo: slow-first"
                for row in replays.get(current.items[0].target_session_id, [])
            )
    finally:
        transfer_svc.stop_background_draft_turns(timeout=10.0)
        env_gen.close()


def test_recheck2_p1_multi_draft_second_failure_and_transport_error_keep_first_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Draft #2 failing or hitting a transport error must NOT clear lease while draft #1 runs."""
    monkeypatch.setattr(transfer_svc, "_DRAFT_INITIAL_WAIT_SECONDS", 0.05)

    for scenario in ("failed", "transport_error"):
        ws = _subdir(tmp_path, f"ws_{scenario}")
        acp_dir = _subdir(tmp_path, f"acp_{scenario}")
        template, _ = _make_mock_acp_adapter(acp_dir, {"sessions": [], "replays": {}})
        script = acp_dir / "mock_acp_server.py"
        orig_script = script.read_text(encoding="utf-8")
        if scenario == "failed":
            # Make second prompt return a non-transport ACP error (-32602 -> failed item).
            patched = orig_script.replace(
                'delay = float(st.get("prompt_delay_seconds", 0.0))',
                (
                    'if "fail-second" in str(params.get("prompt")):\n'
                    "            time.sleep(0.15)\n"
                    '            send({"jsonrpc": "2.0", "id": req_id, '
                    '"error": {"code": -32602, "message": "Prompt rejected"}})\n'
                    "            continue\n"
                    '        delay = 1.4 if "slow-first" in str(params.get("prompt")) else 0.05'
                ),
            )
        else:
            # Make second prompt abruptly terminate the mock ACP subprocess -> transport error.
            patched = orig_script.replace(
                'delay = float(st.get("prompt_delay_seconds", 0.0))',
                (
                    'if "crash-second" in str(params.get("prompt")):\n'
                    "            time.sleep(0.15)\n"
                    "            sys.exit(1)\n"
                    '        delay = 1.4 if "slow-first" in str(params.get("prompt")) else 0.05'
                ),
            )
        script.write_text(patched, encoding="utf-8")

        env_gen = db_env.__wrapped__(tmp_path / f"db_{scenario}")
        factory, data_dir = next(env_gen)
        try:
            with _open_db(factory, data_dir) as db:
                job_id, registry = _setup_two_draft_transfer(
                    db, factory, data_dir, ws, template, idempotency_key=f"rc2-{scenario}"
                )
                ready = transfer_svc.get_transfer(db, job_id, data_dir=data_dir)
                assert len(ready.items) == 2

                first = transfer_svc.perform_transfer_action(
                    db,
                    job_id,
                    action="send_draft",
                    expected_version=ready.state_version,
                    item_id=ready.items[0].id,
                    draft_text="slow-first",
                    data_dir=data_dir,
                    registry=registry,
                )
                assert first.items[0].state == "sending_draft"

                second_text = "fail-second" if scenario == "failed" else "crash-second"
                with contextlib.suppress(AppError):
                    transfer_svc.perform_transfer_action(
                        db,
                        job_id,
                        action="send_draft",
                        expected_version=first.state_version,
                        item_id=ready.items[1].id,
                        draft_text=second_text,
                        data_dir=data_dir,
                        registry=registry,
                    )

                expected_item2_state = "failed" if scenario == "failed" else "needs_reconciliation"
                deadline = time.monotonic() + 5.0
                current = first
                while time.monotonic() < deadline:
                    db.expire_all()
                    current = transfer_svc.get_transfer(db, job_id, data_dir=data_dir)
                    if current.items[1].state == expected_item2_state:
                        break
                    time.sleep(0.03)

                assert current.items[1].state == expected_item2_state, current.items[1].state
                assert current.items[0].state == "sending_draft"
                assert current.state == "running"

                db.expire_all()
                mid_row = db.get(TransferJob, job_id)
                assert mid_row is not None
                assert mid_row.state == "running"
                assert mid_row.lease_owner == transfer_svc._api_draft_lease_owner()
                assert mid_row.finished_at is None

                # Worker must NOT reclaim while draft #1 is still running!
                assert claim_transfer_job(factory, f"worker-{scenario}") is None

                # After draft #1 completes, job clears lease and settles to final aggregate state.
                assert transfer_svc.wait_for_background_draft_turns(timeout=10.0) is True
                db.expire_all()
                done_row = db.get(TransferJob, job_id)
                done_item0 = db.get(TransferItem, ready.items[0].id)
                done_item1 = db.get(TransferItem, ready.items[1].id)
                assert done_row is not None and done_item0 is not None and done_item1 is not None
                assert done_item0.state == "verified"
                assert done_item1.state == expected_item2_state
                if scenario == "failed":
                    assert done_row.state == "partial_failure"
                    assert done_row.finished_at is not None
                else:
                    assert done_row.state == "needs_reconciliation"
                    assert done_row.finished_at is None
                assert done_row.lease_owner is None
                assert done_row.lease_expires_at is None
                assert done_row.owner_pid is None
                assert done_row.owner_create_time is None
        finally:
            transfer_svc.stop_background_draft_turns(timeout=10.0)
            env_gen.close()


# ------------------------------------------------------------------------ Recheck3 P2 (Orphan)


def test_recheck3_p2_owner_crash_takeover_marks_orphan_for_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dead owner + expired lease -> new API send_draft marks orphan for reconciliation."""
    monkeypatch.setattr(transfer_svc, "_DRAFT_INITIAL_WAIT_SECONDS", 0.05)

    ws = _subdir(tmp_path, "ws_rc3")
    template, _ = _make_mock_acp_adapter(
        _subdir(tmp_path, "acp_rc3"),
        {"sessions": [], "replays": {}, "prompt_delay_seconds": 0.4},
        timeout=5.0,
    )
    env_gen = db_env.__wrapped__(tmp_path / "db_rc3")
    factory, data_dir = next(env_gen)
    try:
        with _open_db(factory, data_dir) as db:
            job_id, registry = _setup_two_draft_transfer(
                db, factory, data_dir, ws, template, idempotency_key="rc3-orphan-takeover"
            )
            ready = transfer_svc.get_transfer(db, job_id, data_dir=data_dir)
            assert len(ready.items) == 2

            # Simulate dead API process leaving item #0 in sending_draft with expired lease.
            row = db.get(TransferJob, job_id)
            orphan = db.get(TransferItem, ready.items[0].id)
            assert row is not None and orphan is not None
            row.state = "running"
            row.lease_owner = "api-draft:99999999:dead-process"
            row.owner_pid = 99999999
            row.owner_create_time = 1.0
            row.lease_expires_at = utc_now() - 120.0
            orphan.state = "sending_draft"
            orphan.verification_state = "pending"
            db.commit()

            # New API process receives send_draft for item #1 BEFORE worker runs recovery.
            second = transfer_svc.perform_transfer_action(
                db,
                job_id,
                action="send_draft",
                expected_version=ready.state_version,
                item_id=ready.items[1].id,
                draft_text="Send second draft after API restart",
                data_dir=data_dir,
                registry=registry,
            )
            # Item #0 must be transitioned immediately to needs_reconciliation (never adopted!).
            assert second.items[0].state == "needs_reconciliation"
            assert second.items[0].error_code == "owner_lost_during_draft_send"
            assert second.items[1].state == "sending_draft"
            assert second.state == "running"

            # Wait for item #1 to finish; job must clear lease and settle to needs_reconciliation.
            assert transfer_svc.wait_for_background_draft_turns(timeout=10.0) is True
            db.expire_all()
            done_job = db.get(TransferJob, job_id)
            done_item0 = db.get(TransferItem, ready.items[0].id)
            done_item1 = db.get(TransferItem, ready.items[1].id)
            assert done_job is not None and done_item0 is not None and done_item1 is not None
            assert done_item0.state == "needs_reconciliation"
            assert done_item0.error_code == "owner_lost_during_draft_send"
            assert done_item1.state == "verified"
            assert done_job.state == "needs_reconciliation"
            assert done_job.lease_owner is None
            assert done_job.lease_expires_at is None
            assert done_job.owner_pid is None
            assert done_job.owner_create_time is None
            # Worker queue is not stuck holding stores or repeatedly reclaiming this job.
            assert claim_transfer_job(factory, "post-recovery-worker") is None
    finally:
        transfer_svc.stop_background_draft_turns(timeout=10.0)
        env_gen.close()
