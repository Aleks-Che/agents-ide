"""Unit tests for ACP stdio client, Antigravity runtime, and AntigravityAdapter."""

from __future__ import annotations

import json
import os
import queue
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agents_ide.adapters.acp import AcpClient, AcpError
from agents_ide.adapters.antigravity import AntigravityAdapter
from agents_ide.adapters.base import AgentAdapterRequest, ExternalOutcome
from agents_ide.engine.antigravity_runtime import (
    ANTIGRAVITY_CLIENT_VARIANTS,
    ANTIGRAVITY_PERMISSION_MODES,
    AntigravityRuntime,
    antigravity_store_id,
    build_acp_command,
    probe_executable,
    resolve_store_root,
    validate_settings,
)
from agents_ide.errors import AppError

_MOCK_ACP_SERVER_SCRIPT = r"""
import json
import os
import sys
import threading
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
sessions = {}
session_counter = 0
cancel_events = {}
pending_responses = {}
pending_lock = threading.Lock()
write_lock = threading.Lock()
server_req_id = 1000


def send(obj):
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with write_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


def notify(method, params):
    send({"jsonrpc": "2.0", "method": method, "params": params})


def server_request(method, params, timeout=10.0):
    global server_req_id
    with pending_lock:
        server_req_id += 1
        rid = server_req_id
        ev = threading.Event()
        box = {}
        pending_responses[rid] = (ev, box)
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    if not ev.wait(timeout=timeout):
        with pending_lock:
            pending_responses.pop(rid, None)
        return None
    return box.get("msg")


def handle_prompt(req_id, params):
    sid = params.get("sessionId", "")
    blocks = params.get("prompt", [])
    prompt_text = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict))

    if mode == "auth_error":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32000,
                "message": "Authentication required: sk-secret-token-should-never-leak-123456",
                "data": {"access_token": "ghp_super_secret_999999"},
            },
        })
        return

    if mode == "crash_mid_turn":
        notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "partial before crash"},
            },
        })
        os._exit(2)

    if mode == "cancellable":
        ev = cancel_events.setdefault(sid, threading.Event())
        notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "working..."},
            },
        })
        if ev.wait(timeout=5.0):
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
        else:
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if mode == "permission":
        resp = server_request(
            "session/request_permission",
            {
                "sessionId": sid,
                "toolCall": {
                    "toolCallId": "tc-perm-1",
                    "title": "Run shell command",
                    "kind": "execute",
                },
                "options": [
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        )
        outcome = ((resp or {}).get("result") or {}).get("outcome") or {}
        chosen = outcome.get("optionId") or outcome.get("outcome") or "none"
        notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"permission_outcome={chosen}"},
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if mode == "json_valid":
        notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": '```json\n{"status": "ok", "count": 2}\n```'},
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if mode == "json_invalid":
        notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": '{"status": "bad_only"}'},
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if mode == "noisy_and_oversized":
        sys.stderr.write("stderr diagnostic line with api_key=sk-abc12345678901234567890\n")
        sys.stderr.flush()
        with write_lock:
            sys.stdout.write("NOT VALID JSON DIAGNOSTIC NOISE\n")
            sys.stdout.write("{" + ("x" * 20000) + "}\n")
            sys.stdout.flush()
        notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "survived noise"},
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    # Normal streaming turn with thought, tool_call, tool_call_update, plan, and message chunks.
    turn_num = len(sessions.get(sid, {}).get("history", [])) + 1
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": "thinking quietly"},
        },
    })
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "tool_call",
            "toolCallId": f"tc-{turn_num}",
            "title": "Read file",
            "kind": "read",
            "status": "in_progress",
        },
    })
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": f"tc-{turn_num}",
            "status": "completed",
        },
    })
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "plan",
            "entries": [{"content": "Inspect workspace", "status": "completed"}],
        },
    })
    reply_text = f"turn={turn_num}:echo={prompt_text[:40]}"
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": reply_text[:10]},
        },
    })
    notify("session/update", {
        "sessionId": sid,
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": reply_text[10:]},
        },
    })
    sessions.setdefault(sid, {"history": []})["history"].append(reply_text)
    send({
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"stopReason": "end_turn", "usage": {"totalTokens": 42}},
    })


for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)

    # Response to a server-initiated request
    if "id" in msg and "method" not in msg:
        rid = msg["id"]
        with pending_lock:
            entry = pending_responses.pop(rid, None)
        if entry:
            ev, box = entry
            box["msg"] = msg
            ev.set()
        continue

    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "mock-agy", "version": "1.5.16-mock"},
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": False},
                    "sessionCapabilities": {"resume": {}, "load": {}, "list": {}, "close": {}},
                },
                "authMethods": [{"id": "google-oauth", "name": "Google"}],
            },
        })
    elif method == "session/new":
        session_counter += 1
        sid = f"agy-sess-{session_counter}"
        sessions[sid] = {"cwd": params.get("cwd"), "history": [], "mode": "default"}
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "sessionId": sid,
                "modes": {
                    "availableModes": ["default", "accept-edits", "plan"],
                    "currentModeId": "default",
                },
                "configOptions": [{"id": "model", "name": "Model", "category": "model"}],
            },
        })
    elif method == "session/load":
        sid = params.get("sessionId")
        if sid not in sessions:
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": f"Resource not found: {sid}"},
            })
        else:
            # Replay previous turns like real agy.exe does on session/load!
            for old_text in sessions[sid]["history"]:
                notify("session/update", {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": old_text},
                    },
                })
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"modes": {"currentModeId": sessions[sid]["mode"]}},
            })
    elif method == "session/set_mode":
        sid = params.get("sessionId")
        if sid in sessions:
            sessions[sid]["mode"] = params.get("modeId", "default")
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method in ("session/set_config_option", "session/set_model"):
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "session/cancel":
        sid = params.get("sessionId")
        ev = cancel_events.setdefault(sid, threading.Event())
        ev.set()
    elif method == "session/prompt":
        threading.Thread(target=handle_prompt, args=(req_id, params), daemon=True).start()
    else:
        if req_id is not None:
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
"""


@pytest.fixture
def mock_acp_script(tmp_path: Path) -> Path:
    script = tmp_path / "mock_acp_server.py"
    script.write_text(_MOCK_ACP_SERVER_SCRIPT, encoding="utf-8")
    return script


def _start_mock_runtime(
    tmp_path: Path,
    script: Path,
    mode: str = "normal",
    *,
    settings: dict[str, Any] | None = None,
) -> AntigravityRuntime:
    return AntigravityRuntime.start(
        executable=sys.executable,
        workspace_path=tmp_path,
        settings=settings or {"client_variant": "cli", "permission_mode": "default"},
        command_override=[sys.executable, "-u", str(script), mode],
        start_timeout=10.0,
    )


def test_full_acp_handshake_streaming_and_two_turn_resume(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    runtime = _start_mock_runtime(tmp_path, mock_acp_script, "normal")
    try:
        assert runtime.protocol_version == 1
        assert runtime.server_version == "1.5.16-mock"
        assert runtime.agent_capabilities.get("loadSession") is True
        assert runtime.is_alive() is True
        meta = runtime.to_dict()
        assert meta["protocol_version"] == 1
        assert meta["client_variant"] == "cli"

        adapter = AntigravityAdapter(runtime=runtime, settings={"permission_mode": "accept-edits"})

        events_t1: list[tuple[str, dict[str, Any]]] = []
        res1 = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="gemini-2.5-pro",
                prompt="hello turn one",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
                emit_event=lambda k, p: events_t1.append((k, p)),
            )
        )
        assert res1.outcome == ExternalOutcome.SUCCEEDED
        assert res1.raw_text == "turn=1:echo=hello turn one"
        assert res1.tokens_used == 42
        assert len(res1.tool_calls) == 1
        assert res1.tool_calls[0]["call_id"] == "tc-1"
        assert res1.tool_calls[0]["status"] == "completed"

        event_kinds = [k for k, _ in events_t1]
        assert "agent.session_created" in event_kinds
        assert "attempt.text_delta" in event_kinds
        assert "agent.output_delta" in event_kinds
        assert "agent.tool_call" in event_kinds
        assert "agent.plan_updated" in event_kinds
        assert "agent.native_event" in event_kinds
        # Session binding MUST be emitted before any prompt delta
        assert event_kinds.index("agent.session_created") < event_kinds.index("attempt.text_delta")

        created_payload = next(p for k, p in events_t1 if k == "agent.session_created")
        sid = created_payload["external_session_id"]
        assert sid == "agy-sess-1"
        assert created_payload["harness"] == "antigravity"
        assert created_payload["cwd"] == str(tmp_path)

        # Turn 2: resume via session/load, preserving session_id without duplicating Turn 1 replay
        events_t2: list[tuple[str, dict[str, Any]]] = []
        res2 = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="gemini-2.5-pro",
                prompt="hello turn two",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
                resume_session_id=sid,
                resume_required=True,
                emit_event=lambda k, p: events_t2.append((k, p)),
            )
        )
        assert res2.outcome == ExternalOutcome.SUCCEEDED
        assert res2.raw_text == "turn=2:echo=hello turn two"
        assert "turn=1" not in res2.raw_text  # Replayed history was cleanly suppressed
        resumed_payload = next(p for k, p in events_t2 if k == "agent.session_resumed")
        assert resumed_payload["external_session_id"] == sid
        assert adapter.external_session_id == sid
    finally:
        runtime.close()


def test_resume_required_missing_session_never_creates_new(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    runtime = _start_mock_runtime(tmp_path, mock_acp_script, "normal")
    try:
        adapter = AntigravityAdapter(runtime=runtime)
        events: list[tuple[str, dict[str, Any]]] = []
        res = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="default",
                prompt="should fail before prompt",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
                resume_session_id="missing-session-999",
                resume_required=True,
                emit_event=lambda k, p: events.append((k, p)),
            )
        )
        assert res.outcome == ExternalOutcome.CONFIRMED_FAILURE
        assert res.no_effect is True
        assert res.error is not None
        assert res.error.code == "session_not_found"
        assert all(k != "agent.session_created" for k, _ in events)
        assert any(k == "agent.session_invalidated" for k, _ in events)
    finally:
        runtime.close()


def test_interactive_permission_approval_and_denial_bound_to_request(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    runtime = _start_mock_runtime(tmp_path, mock_acp_script, "permission")
    try:
        adapter = AntigravityAdapter(runtime=runtime, settings={"auto_approve": False})

        # 1. Approval (with a mismatched message ignored first!)
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        events_allow: list[tuple[str, dict[str, Any]]] = []

        def on_event_allow(kind: str, payload: dict[str, Any]) -> None:
            events_allow.append((kind, payload))
            if kind == "agent.input_requested":
                # Wrong permission_id must be rejected
                inbox.put(
                    {
                        "command_id": "cmd-wrong",
                        "permission_id": "wrong-session:999",
                        "permission_reply": "once",
                    }
                )
                # Exact match must be accepted
                inbox.put(
                    {
                        "command_id": "cmd-ok",
                        "permission_id": payload["permission_id"],
                        "session_id": payload["session_id"],
                        "request_id": payload["request_id"],
                        "permission_reply": "once",
                    }
                )

        def poll_inbox() -> dict[str, Any] | None:
            try:
                return inbox.get_nowait()
            except queue.Empty:
                return None

        res_allow = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="default",
                prompt="run cmd",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
                emit_event=on_event_allow,
                receive_message=poll_inbox,
            )
        )
        assert res_allow.outcome == ExternalOutcome.SUCCEEDED
        assert res_allow.raw_text == "permission_outcome=allow_once"
        statuses = [p for k, p in events_allow if k == "agent.user_message_status"]
        assert any(s["command_id"] == "cmd-wrong" and s["delivered"] is False for s in statuses)
        assert any(s["command_id"] == "cmd-ok" and s["delivered"] is True for s in statuses)
        assert any(k == "agent.permission_resolved" for k, _ in events_allow)
        assert any(k == "agent.input_closed" for k, _ in events_allow)

        # 2. Denial via receive_message
        inbox_deny: queue.Queue[dict[str, Any]] = queue.Queue()
        events_deny: list[tuple[str, dict[str, Any]]] = []

        def on_event_deny(kind: str, payload: dict[str, Any]) -> None:
            events_deny.append((kind, payload))
            if kind == "agent.input_requested":
                inbox_deny.put(
                    {
                        "command_id": "cmd-deny",
                        "permission_id": payload["permission_id"],
                        "session_id": payload["session_id"],
                        "permission_reply": "reject",
                    }
                )

        def poll_deny() -> dict[str, Any] | None:
            try:
                return inbox_deny.get_nowait()
            except queue.Empty:
                return None

        res_deny = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="default",
                prompt="run dangerous cmd",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
                emit_event=on_event_deny,
                receive_message=poll_deny,
            )
        )
        assert res_deny.outcome == ExternalOutcome.SUCCEEDED
        assert res_deny.raw_text == "permission_outcome=reject_once"
        resolved = next(p for k, p in events_deny if k == "agent.permission_resolved")
        assert resolved["decision"] == "reject"
    finally:
        runtime.close()


def test_auto_approve_permission_mode(tmp_path: Path, mock_acp_script: Path) -> None:
    runtime = _start_mock_runtime(
        tmp_path,
        mock_acp_script,
        "permission",
        settings={"client_variant": "cli", "permission_mode": "default", "auto_approve": True},
    )
    try:
        adapter = AntigravityAdapter(runtime=runtime)
        events: list[tuple[str, dict[str, Any]]] = []
        res = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="default",
                prompt="auto approve",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
                emit_event=lambda k, p: events.append((k, p)),
            )
        )
        assert res.outcome == ExternalOutcome.SUCCEEDED
        assert res.raw_text == "permission_outcome=allow_once"
        resolved = next(p for k, p in events if k == "agent.permission_resolved")
        assert resolved["automatic"] is True
        assert resolved["option_id"] == "allow_once"
    finally:
        runtime.close()


def test_cancellation_via_stop_event_confirms_interruption(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    runtime = _start_mock_runtime(tmp_path, mock_acp_script, "cancellable")
    try:
        adapter = AntigravityAdapter(runtime=runtime)
        stop_event = threading.Event()
        events: list[tuple[str, dict[str, Any]]] = []

        def on_event(kind: str, payload: dict[str, Any]) -> None:
            events.append((kind, payload))
            if kind == "attempt.text_delta":
                stop_event.set()

        res = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="default",
                prompt="long running",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
                stop_event=stop_event,
                emit_event=on_event,
            )
        )
        assert res.outcome == ExternalOutcome.UNKNOWN
        assert res.error is not None
        assert res.error.code == "interrupted"
        assert res.error.details.get("interruption_confirmed") is True
        assert res.error.details.get("external_session_id") == "agy-sess-1"
        assert any(k == "agent.session_aborted" for k, _ in events)
    finally:
        runtime.close()


def test_process_crash_mid_turn_returns_unknown_with_session_id(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    runtime = _start_mock_runtime(tmp_path, mock_acp_script, "crash_mid_turn")
    try:
        adapter = AntigravityAdapter(runtime=runtime)
        res = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="default",
                prompt="crash now",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
            )
        )
        assert res.outcome == ExternalOutcome.UNKNOWN
        assert res.no_effect is False
        assert res.error is not None
        assert res.error.code == "unknown_external_result"
        assert res.error.details.get("external_session_id") == "agy-sess-1"
        assert res.error.details.get("reason") == "transport_dropped"
    finally:
        runtime.close()


def test_auth_failure_returns_auth_required_without_leaking_secrets(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    runtime = _start_mock_runtime(tmp_path, mock_acp_script, "auth_error")
    try:
        adapter = AntigravityAdapter(runtime=runtime)
        res = adapter.run(
            AgentAdapterRequest(
                role="coder",
                model_id="default",
                prompt="need auth",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={},
                params={},
            )
        )
        assert res.outcome == ExternalOutcome.PERMISSION_DENIED
        assert res.no_effect is True
        assert res.error is not None
        assert res.error.code == "auth_required"
        serialized = json.dumps({"message": res.error.message, "details": res.error.details})
        assert "sk-secret" not in serialized
        assert "ghp_super_secret" not in serialized
    finally:
        runtime.close()


def test_structured_output_validation(tmp_path: Path, mock_acp_script: Path) -> None:
    schema = {
        "type": "object",
        "properties": {"status": {"type": "string"}, "count": {"type": "integer"}},
        "required": ["status", "count"],
    }
    rt_ok = _start_mock_runtime(tmp_path, mock_acp_script, "json_valid")
    try:
        adapter = AntigravityAdapter(runtime=rt_ok)
        res = adapter.run(
            AgentAdapterRequest(
                role="reviewer",
                model_id="default",
                prompt="return json",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={"output_schema": schema},
                params={},
            )
        )
        assert res.outcome == ExternalOutcome.SUCCEEDED
        assert res.validated_result == {"status": "ok", "count": 2}
    finally:
        rt_ok.close()

    rt_bad = _start_mock_runtime(tmp_path, mock_acp_script, "json_invalid")
    try:
        adapter_bad = AntigravityAdapter(runtime=rt_bad)
        res_bad = adapter_bad.run(
            AgentAdapterRequest(
                role="reviewer",
                model_id="default",
                prompt="return json",
                context_package={},
                workspace_path=str(tmp_path),
                capabilities={"output_schema": schema},
                params={},
            )
        )
        assert res_bad.outcome == ExternalOutcome.INVALID_FORMAT
        assert res_bad.error is not None
        assert res_bad.error.code == "schema_mismatch"
    finally:
        rt_bad.close()


def test_stdout_stderr_separation_and_oversized_line_protection(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    client = AcpClient.open(
        [sys.executable, "-u", str(mock_acp_script), "noisy_and_oversized"],
        tmp_path,
        max_line_bytes=4096,
    )
    try:
        init = client.request(
            "initialize", {"protocolVersion": 1, "clientCapabilities": {}}, timeout=5.0
        )
        assert init["protocolVersion"] == 1
        sess = client.request("session/new", {"cwd": str(tmp_path), "mcpServers": []}, timeout=5.0)
        sid = sess["sessionId"]

        chunks: list[str] = []
        client.set_handlers(
            on_notification=lambda m, p: (
                chunks.append(p.get("update", {}).get("content", {}).get("text", ""))
                if m == "session/update"
                else None
            )
        )
        res = client.request(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]},
            timeout=5.0,
        )
        assert res["stopReason"] == "end_turn"
        assert "".join(chunks) == "survived noise"
        assert client.malformed_line_count >= 1
        assert client.oversized_line_count >= 1

        # Wait briefly for stderr thread to drain
        deadline = time.monotonic() + 2.0
        while not client.stderr_tail() and time.monotonic() < deadline:
            time.sleep(0.02)
        tail = client.stderr_tail()
        assert "stderr diagnostic line" in tail
        assert "sk-abc12345678901234567890" not in tail  # Redacted!

        # Verify protocol remains healthy after noise + oversized line
        with pytest.raises(AcpError) as exc_info:
            client.request("unknown/method", {}, timeout=5.0)
        assert exc_info.value.code == -32601
    finally:
        client.close()


def test_settings_validation_store_root_and_store_id(tmp_path: Path) -> None:
    assert ANTIGRAVITY_CLIENT_VARIANTS == ("cli", "app")
    assert ANTIGRAVITY_PERMISSION_MODES == ("default", "accept-edits", "plan", "bypass")

    # Valid defaults
    validate_settings({})
    validate_settings({"client_variant": "cli", "permission_mode": "accept-edits", "sandbox": True})
    validate_settings({"client_variant": "app"}, execution=False)

    # App execution strictly rejected
    with pytest.raises(AppError) as exc:
        validate_settings({"client_variant": "app"}, execution=True)
    assert exc.value.code == "antigravity_app_execution_unsupported"

    # Invalid permission_mode / bools / traversal
    with pytest.raises(AppError):
        validate_settings({"permission_mode": "invalid"})
    with pytest.raises(AppError):
        validate_settings({"auto_approve": 1})
    with pytest.raises(AppError):
        validate_settings({"sandbox": "yes"})
    with pytest.raises(AppError):
        validate_settings({"app_data_dir": "../escape"})
    with pytest.raises(AppError):
        validate_settings({"cloud_code_endpoint": "ftp://bad.host"})

    # Command building
    cmd = build_acp_command(
        "/usr/bin/agy",
        {
            "gemini_dir": str(tmp_path / "gem"),
            "app_data_dir": "custom-cli",
            "sandbox": True,
            "permission_mode": "bypass",
            "cloud_code_endpoint": "http://127.0.0.1:9999",
            "extra_args": ["--verbose"],
        },
    )
    assert cmd[:4] == ["/usr/bin/agy", "acp", "--stdio", "--disable-telemetry"]
    assert "--gemini-dir" in cmd
    assert "--app-data-dir" in cmd
    assert "--sandbox" in cmd
    assert "--dangerously-skip-permissions" in cmd
    assert "--cloud_code_endpoint" in cmd
    assert "--verbose" in cmd

    # Store roots: CLI default vs App default are distinct
    cli_root = resolve_store_root({"client_variant": "cli", "gemini_dir": str(tmp_path)})
    app_root = resolve_store_root({"client_variant": "app", "gemini_dir": str(tmp_path)})
    assert cli_root != app_root
    assert cli_root.name == "antigravity-cli"
    assert app_root.name == "antigravity"

    cli_id = antigravity_store_id({"client_variant": "cli", "gemini_dir": str(tmp_path)})
    app_id = antigravity_store_id({"client_variant": "app", "gemini_dir": str(tmp_path)})
    assert cli_id.startswith("antigravity:")
    assert cli_id != app_id

    # Same physical store produces identical store_id regardless of variant label
    same_id = antigravity_store_id(
        {"client_variant": "cli", "gemini_dir": str(tmp_path), "app_data_dir": "antigravity"}
    )
    assert same_id == app_id

    # Loopback ls_address does not alter store_id, remote non-loopback does
    loopback_id = antigravity_store_id(
        {"client_variant": "app", "gemini_dir": str(tmp_path), "ls_address": "127.0.0.1:4242"}
    )
    remote_id = antigravity_store_id(
        {
            "client_variant": "app",
            "gemini_dir": str(tmp_path),
            "ls_address": "https://ls.example.internal:8443",
        }
    )
    assert loopback_id == app_id
    assert remote_id != app_id


def test_app_probe_readonly_db_check(tmp_path: Path) -> None:
    app_store = tmp_path / "antigravity"
    app_store.mkdir(parents=True)
    db_path = app_store / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 3")
    conn.execute("CREATE TABLE summaries (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    before_bytes = db_path.read_bytes()

    # Probe with sys.executable (`python --help` succeeds with exit 0)
    version, models = probe_executable(
        sys.executable,
        settings={"client_variant": "app", "gemini_dir": str(tmp_path)},
        workspace_path=str(tmp_path),
    )
    assert models == []
    assert db_path.read_bytes() == before_bytes  # Strictly read-only

    # Unsupported DB schema version must be rejected
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    with pytest.raises(AppError) as exc:
        probe_executable(
            sys.executable,
            settings={"client_variant": "app", "gemini_dir": str(tmp_path)},
            workspace_path=str(tmp_path),
        )
    assert exc.value.code == "antigravity_unsupported_schema"


@pytest.mark.skipif(
    not (Path(os.environ.get("USERPROFILE", "")) / ".gemini" / "bin" / "agy.exe").is_file(),
    reason="Live agy.exe binary not installed on host",
)
def test_live_agy_offline_isolated_probe(tmp_path: Path) -> None:
    agy_exe = Path(os.environ["USERPROFILE"]) / ".gemini" / "bin" / "agy.exe"
    isolated_gemini = tmp_path / "isolated_gemini"
    isolated_gemini.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()

    version, models = probe_executable(
        str(agy_exe),
        settings={
            "client_variant": "cli",
            "gemini_dir": str(isolated_gemini),
            "cloud_code_endpoint": "http://127.0.0.1:1",
        },
        workspace_path=str(ws),
    )
    assert version is not None and len(version) > 0
    assert isinstance(models, list)
