"""Integration tests for Antigravity CLI (ACP) across engine, preflight, planning, and watchdog."""

from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psutil
import pytest
from sqlalchemy import select

from agents_ide.adapters.base import AgentAdapterRequest, ExternalOutcome
from agents_ide.domain.common import new_id
from agents_ide.domain.graph_preflight import preflight
from agents_ide.domain.planning_document import PlanDocument
from agents_ide.engine import antigravity_runtime
from agents_ide.engine.planning_native import (
    PlanningSupervisor,
    processes_stopped,
    run_native,
)
from agents_ide.engine.planning_worker import _prepare, claim_planning_job
from agents_ide.engine.queue import claim_next_job
from agents_ide.engine.runner import Runner
from agents_ide.engine.stream_buffer import StreamEventBuffer
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    AgentSession,
    CommandJournal,
    HarnessProfile,
    PipelineBinding,
    ProcessSupervision,
    Run,
    RunEvent,
    StepAttempt,
    StepExecution,
)
from agents_ide.security.native_credentials import fingerprint
from agents_ide.services.planning import _harness_is_read_only
from agents_ide.worker.harness_watchdog import check_harnesses
from agents_ide.worker.processes import ProcessRegistry

_MOCK_ACP_SERVER = r"""
import json
import sys
import threading

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
trace_path = sys.argv[2] if len(sys.argv) > 2 else ""

sessions = {}
session_counter = 0
cancel_events = {}
pending_responses = {}
pending_lock = threading.Lock()
write_lock = threading.Lock()
server_req_id = 1000


def record(entry):
    if not trace_path:
        return
    with write_lock:
        with open(trace_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def send(obj):
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with write_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


def notify(method, params):
    send({"jsonrpc": "2.0", "method": method, "params": params})


def server_request(method, params, timeout=15.0):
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

    if mode == "cancellable":
        ev = cancel_events.setdefault(sid, threading.Event())
        notify(
            "session/update",
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "working-on-turn"},
                },
            },
        )
        if ev.wait(timeout=15.0):
            record({"event": "cancelled_turn", "sessionId": sid})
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
                    "title": "Run workspace check",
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
        record({"event": "permission_outcome", "sessionId": sid, "chosen": chosen})
        notify(
            "session/update",
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"permission_outcome={chosen}"},
                },
            },
        )
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if mode == "planning_json":
        payload = {
            "body_text": "Antigravity verified plan",
            "steps": [{"title": "Inspect", "acceptance_criteria": ["Isolated artifacts read"]}],
            "questions": [],
        }
        notify(
            "session/update",
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": json.dumps(payload)},
                },
            },
        )
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return

    turn_num = len(sessions.get(sid, {}).get("history", [])) + 1
    notify(
        "session/update",
        {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": f"thinking-{turn_num}"},
            },
        },
    )
    reply_text = f"antigravity-turn-{turn_num}:{prompt_text[:24]}"
    notify(
        "session/update",
        {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": reply_text[:12]},
            },
        },
    )
    notify(
        "session/update",
        {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": reply_text[12:]},
            },
        },
    )
    sessions.setdefault(sid, {"history": []})["history"].append(reply_text)
    send(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"stopReason": "end_turn", "usage": {"totalTokens": 25}},
        }
    )


for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)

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
    record({"method": method, "params": params})

    if method == "initialize":
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "mock-agy", "version": "1.5.16-mock"},
                    "agentCapabilities": {
                        "loadSession": True,
                        "sessionCapabilities": {"resume": {}, "load": {}, "list": {}, "close": {}},
                    },
                    "authMethods": [{"id": "google-oauth", "name": "Google"}],
                },
            }
        )
    elif method == "session/new":
        session_counter += 1
        sid = f"agy-sess-{session_counter}"
        sessions[sid] = {"cwd": params.get("cwd"), "history": [], "mode": "default"}
        send(
            {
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
            }
        )
    elif method == "session/load":
        sid = params.get("sessionId")
        if sid not in sessions:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": f"Resource not found: {sid}"},
                }
            )
        else:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "sessionId": sid,
                        "configOptions": [{"id": "model", "name": "Model", "category": "model"}],
                    },
                }
            )
    elif method in {"session/set_mode", "session/set_config_option", "session/set_model"}:
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "session/prompt":
        threading.Thread(target=handle_prompt, args=(req_id, params), daemon=True).start()
    elif method == "session/cancel":
        sid = params.get("sessionId", "")
        cancel_events.setdefault(sid, threading.Event()).set()
    elif req_id is not None:
        send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )
"""


def _patch_mock_acp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str = "normal") -> Path:
    script = tmp_path / f"mock_agy_{mode}.py"
    script.write_text(_MOCK_ACP_SERVER, encoding="utf-8")
    trace = tmp_path / f"trace_{mode}.jsonl"

    def _build_cmd(executable: str, settings: dict[str, Any] | None = None) -> list[str]:
        antigravity_runtime.validate_settings(dict(settings or {}), execution=True)
        return [sys.executable, str(script), mode, str(trace)]

    monkeypatch.setattr(antigravity_runtime, "build_acp_command", _build_cmd)
    return trace


def _read_trace(trace_path: Path) -> list[dict[str, Any]]:
    if not trace_path.exists():
        return []
    return [
        json.loads(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _seed_antigravity_run(
    authenticated: tuple[Any, dict[str, str]],
    tmp_path: Path,
    *,
    roles: tuple[str, ...] = ("implementer",),
    settings_override: dict[str, Any] | None = None,
    prompt: str = "inspect project",
    idempotency_key: str = "agy-run-1",
    name_suffix: str = "1",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    client, headers = authenticated

    def post(path: str, data: dict[str, Any]) -> dict[str, Any]:
        response = client.post("/api" + path, headers=headers, json=data)
        assert response.status_code in {200, 201}, response.text
        return response.json()

    workspace = tmp_path / f"workspace_{name_suffix}"
    workspace.mkdir(exist_ok=True)
    project = post(
        "/projects",
        {"name": f"agy-project-{name_suffix}", "workspace_path": str(workspace)},
    )
    profile = post(
        "/harness_profiles",
        {
            "name": f"agy-profile-{name_suffix}",
            "harness_kind": "antigravity",
            "executable_path": sys.executable,
            "settings": settings_override
            or {"client_variant": "cli", "permission_mode": "default"},
        },
    )
    template = post("/templates", {"name": f"agy-template-{name_suffix}"})
    selection = {
        "kind": "direct",
        "harness_profile_id": profile["id"],
        "model_id": "gemini-2.5-pro",
    }
    nodes = [
        {"id": "start", "type": "Start"},
        *[
            {
                "id": f"a{i}",
                "type": "AgentTask",
                "config": {
                    "role": role,
                    "prompt": f"{prompt} #{i + 1}",
                    "response_format": "text",
                    "model_selection": selection,
                },
            }
            for i, role in enumerate(roles)
        ],
        {"id": "end", "type": "End"},
    ]
    graph = {
        "nodes": nodes,
        "edges": [
            {"id": f"e{i}", "from": left["id"], "to": right["id"]}
            for i, (left, right) in enumerate(zip(nodes, nodes[1:], strict=False))
        ],
    }
    version = post(f"/templates/{template['id']}/versions", {"graph": graph})
    binding = post(
        f"/versions/{version['id']}/bindings",
        {"project_id": project["id"], "name": f"agy-binding-{name_suffix}"},
    )
    run = post(
        "/runs",
        {
            "project_id": project["id"],
            "binding_id": binding["id"],
            "execution_mode": "real",
            "idempotency_key": idempotency_key,
            "message": "start",
        },
    )
    return run, profile, binding


def _runner_for(client: Any, settings: Any, worker_id: str = "agy-worker") -> Runner:
    factory = client.app.state.session_factory
    job = claim_next_job(factory, worker_id=worker_id, lease_seconds=300)
    assert job is not None
    return Runner(
        session_factory=factory,
        worker_id=worker_id,
        generation=job.generation,
        data_dir=settings.data_dir,
        secret_store=None,
        registry=ProcessRegistry(),
    )


def _wait_until(predicate: Any, *, timeout: float = 10.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    return predicate()


def test_single_agent_antigravity_run_streams_output_and_persists_session(
    authenticated, settings, tmp_path, monkeypatch
):
    trace = _patch_mock_acp(monkeypatch, tmp_path, mode="normal")
    run, _, _ = _seed_antigravity_run(authenticated, tmp_path, roles=("implementer",))
    client, _ = authenticated
    runner = _runner_for(client, settings)

    result = runner.execute(run["id"])
    assert result.final_state == "completed", result

    factory = client.app.state.session_factory
    with factory() as db:
        agent_sessions = list(db.scalars(select(AgentSession).order_by(AgentSession.started_at)))
        assert len(agent_sessions) == 1
        assert agent_sessions[0].harness_kind == "antigravity"
        assert agent_sessions[0].external_session_id == "agy-sess-1"
        assert agent_sessions[0].resume_count == 0

        text_deltas = list(
            db.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == run["id"], RunEvent.type == "attempt.text_delta")
                .order_by(RunEvent.sequence)
            )
        )
        streamed_text = "".join(json.loads(e.payload_json)["text"] for e in text_deltas)
        assert "antigravity-turn-1:" in streamed_text

        procs = list(
            db.scalars(select(ProcessSupervision).where(ProcessSupervision.run_id == run["id"]))
        )
        assert len(procs) >= 1
        for proc in procs:
            assert (
                not psutil.pid_exists(proc.pid)
                or psutil.Process(proc.pid).status() == psutil.STATUS_ZOMBIE
            )

    methods = [row.get("method") for row in _read_trace(trace)]
    assert "initialize" in methods
    assert "session/new" in methods
    assert "session/prompt" in methods


def test_two_sequential_turns_resume_same_external_session_id(
    authenticated, settings, tmp_path, monkeypatch
):
    trace = _patch_mock_acp(monkeypatch, tmp_path, mode="normal")
    run, _, _ = _seed_antigravity_run(
        authenticated,
        tmp_path,
        roles=("implementer", "implementer"),
        idempotency_key="agy-two-turns",
        name_suffix="two-turns",
    )
    client, _ = authenticated
    runner = _runner_for(client, settings)

    result = runner.execute(run["id"])
    assert result.final_state == "completed", result

    factory = client.app.state.session_factory
    with factory() as db:
        agent_sessions = list(db.scalars(select(AgentSession).order_by(AgentSession.started_at)))
        assert len(agent_sessions) == 2
        assert agent_sessions[0].harness_kind == "antigravity"
        assert agent_sessions[1].harness_kind == "antigravity"
        assert agent_sessions[0].external_session_id == "agy-sess-1"
        assert agent_sessions[1].external_session_id == "agy-sess-1"
        assert agent_sessions[0].resume_count == 0
        assert agent_sessions[1].resume_count == 1

    records = _read_trace(trace)
    methods = [row.get("method") for row in records]
    assert methods.count("session/new") == 1
    assert methods.count("session/load") == 1
    load_req = next(row for row in records if row.get("method") == "session/load")
    assert load_req["params"]["sessionId"] == "agy-sess-1"


def test_interactive_permission_approval_through_runner_and_adapter(
    authenticated, settings, tmp_path, monkeypatch
):
    trace = _patch_mock_acp(monkeypatch, tmp_path, mode="permission")
    run, _, _ = _seed_antigravity_run(
        authenticated,
        tmp_path,
        roles=("implementer",),
        settings_override={
            "client_variant": "cli",
            "permission_mode": "default",
            "auto_approve": False,
        },
        idempotency_key="agy-permission",
        name_suffix="perm",
    )
    client, headers = authenticated
    factory = client.app.state.session_factory
    runner = _runner_for(client, settings)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(runner.execute, run["id"])

        def find_permission_event() -> RunEvent | None:
            with factory() as db:
                return db.scalar(
                    select(RunEvent).where(
                        RunEvent.run_id == run["id"],
                        RunEvent.type == "agent.permission_requested",
                    )
                )

        perm_event = _wait_until(find_permission_event, timeout=10.0)
        assert perm_event is not None, "Expected agent.permission_requested event"
        perm_payload = json.loads(perm_event.payload_json)
        permission_id = perm_payload["permission_id"]
        attempt_id = perm_event.step_attempt_id
        assert attempt_id is not None

        current = client.get(f"/api/runs/{run['id']}", headers=headers).json()
        cmd_resp = client.post(
            f"/api/runs/{run['id']}/commands",
            headers=headers,
            json={
                "command_id": "approve-perm-1",
                "command_type": "message",
                "expected_state_version": current["state_version"],
                "payload": {
                    "text": "approve once",
                    "attempt_id": attempt_id,
                    "permission_id": permission_id,
                    "permission_reply": "once",
                },
            },
        )
        assert cmd_resp.status_code == 200, cmd_resp.text

        result = future.result(timeout=15.0)
        assert result.final_state == "completed", result

    with factory() as db:
        resolved = db.scalar(
            select(RunEvent).where(
                RunEvent.run_id == run["id"],
                RunEvent.type == "agent.permission_resolved",
            )
        )
        assert resolved is not None
        assert json.loads(resolved.payload_json)["decision"] == "allow"

        deltas = list(
            db.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == run["id"], RunEvent.type == "attempt.text_delta")
                .order_by(RunEvent.sequence)
            )
        )
        output = "".join(json.loads(e.payload_json)["text"] for e in deltas)
        assert "permission_outcome=allow_once" in output

    outcomes = [row for row in _read_trace(trace) if row.get("event") == "permission_outcome"]
    assert outcomes and outcomes[0]["chosen"] == "allow_once"


def test_cancellation_terminates_active_acp_turn_and_leaves_no_orphans(
    authenticated, settings, tmp_path, monkeypatch
):
    trace = _patch_mock_acp(monkeypatch, tmp_path, mode="cancellable")
    run, _, _ = _seed_antigravity_run(
        authenticated,
        tmp_path,
        roles=("implementer",),
        idempotency_key="agy-cancel",
        name_suffix="cancel",
    )
    client, headers = authenticated
    factory = client.app.state.session_factory
    runner = _runner_for(client, settings)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(runner.execute, run["id"])

        def session_started() -> RunEvent | None:
            with factory() as db:
                return db.scalar(
                    select(RunEvent).where(
                        RunEvent.run_id == run["id"],
                        RunEvent.type == "agent.session_created",
                    )
                )

        assert _wait_until(session_started, timeout=10.0) is not None

        current = client.get(f"/api/runs/{run['id']}", headers=headers).json()
        cancel_resp = client.post(
            f"/api/runs/{run['id']}/commands",
            headers=headers,
            json={
                "command_id": "cancel-agy-1",
                "command_type": "cancel",
                "expected_state_version": current["state_version"],
            },
        )
        assert cancel_resp.status_code == 200, cancel_resp.text

        result = future.result(timeout=15.0)
        assert result.final_state == "cancelled", result

    with factory() as db:
        procs = list(
            db.scalars(select(ProcessSupervision).where(ProcessSupervision.run_id == run["id"]))
        )
        assert len(procs) >= 1
        for proc in procs:
            assert _wait_until(
                lambda pid=proc.pid: (
                    not psutil.pid_exists(pid)
                    or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
                ),
                timeout=5.0,
            )

    records = _read_trace(trace)
    assert any(row.get("method") == "session/cancel" for row in records)
    assert any(row.get("event") == "cancelled_turn" for row in records)


def test_graph_preflight_antigravity_cli_vs_app_and_preserves_codex_opencode(
    authenticated, tmp_path
):
    client, headers = authenticated
    factory = client.app.state.session_factory

    def post(path: str, data: dict[str, Any]) -> dict[str, Any]:
        response = client.post("/api" + path, headers=headers, json=data)
        assert response.status_code in {200, 201}, response.text
        return response.json()

    workspace = tmp_path / "preflight_ws"
    workspace.mkdir()
    project = post("/projects", {"name": "pf-project", "workspace_path": str(workspace)})

    cli_profile = post(
        "/harness_profiles",
        {
            "name": "agy-cli-pf",
            "harness_kind": "antigravity",
            "executable_path": sys.executable,
            "settings": {"client_variant": "cli", "permission_mode": "default"},
        },
    )
    app_profile = post(
        "/harness_profiles",
        {
            "name": "agy-app-pf",
            "harness_kind": "antigravity",
            "executable_path": sys.executable,
            "settings": {"client_variant": "app", "permission_mode": "default"},
        },
    )
    codex_profile = post(
        "/harness_profiles",
        {
            "name": "codex-pf",
            "harness_kind": "codex",
            "executable_path": sys.executable,
            "settings": {"permission_mode": "read_only"},
        },
    )
    opencode_profile = post(
        "/harness_profiles",
        {
            "name": "opencode-pf",
            "harness_kind": "opencode",
            "executable_path": sys.executable,
            "settings": {"permission_mode": "no_tools"},
        },
    )

    def make_binding(name: str, profile_id: str, model_id: str) -> str:
        tpl = post("/templates", {"name": f"tpl-{name}"})
        graph = {
            "nodes": [
                {"id": "start", "type": "Start"},
                {
                    "id": "a0",
                    "type": "AgentTask",
                    "config": {
                        "role": "implementer",
                        "prompt": "do work",
                        "response_format": "text",
                        "model_selection": {
                            "kind": "direct",
                            "harness_profile_id": profile_id,
                            "model_id": model_id,
                        },
                    },
                },
                {"id": "end", "type": "End"},
            ],
            "edges": [
                {"id": "e0", "from": "start", "to": "a0"},
                {"id": "e1", "from": "a0", "to": "end"},
            ],
        }
        ver = post(f"/templates/{tpl['id']}/versions", {"graph": graph})
        bnd = post(
            f"/versions/{ver['id']}/bindings",
            {"project_id": project["id"], "name": f"bnd-{name}"},
        )
        return str(bnd["id"])

    cli_bnd = make_binding("agy-cli", cli_profile["id"], "gemini-2.5-pro")
    app_bnd = make_binding("agy-app", app_profile["id"], "gemini-2.5-pro")
    codex_bnd = make_binding("codex", codex_profile["id"], "gpt-5")
    opencode_bnd = make_binding("opencode", opencode_profile["id"], "anthropic/claude-sonnet")

    with factory() as db:
        cli_report = preflight(db, db.get(PipelineBinding, cli_bnd), execution_mode="real")
        assert cli_report.ok, cli_report.errors

        app_report = preflight(db, db.get(PipelineBinding, app_bnd), execution_mode="real")
        assert not app_report.ok
        assert any(err.code == "antigravity_app_execution_unsupported" for err in app_report.errors)

        codex_report = preflight(db, db.get(PipelineBinding, codex_bnd), execution_mode="real")
        assert codex_report.ok, codex_report.errors

        opencode_report = preflight(
            db, db.get(PipelineBinding, opencode_bnd), execution_mode="real"
        )
        assert opencode_report.ok, opencode_report.errors

        # Verify _harness_is_read_only semantics for Antigravity
        assert _harness_is_read_only(
            HarnessProfile(
                id="p1",
                name="p1",
                harness_kind="antigravity",
                settings_json=json.dumps({"client_variant": "cli", "permission_mode": "plan"}),
            )
        )
        assert _harness_is_read_only(
            HarnessProfile(
                id="p2",
                name="p2",
                harness_kind="antigravity",
                settings_json=json.dumps(
                    {
                        "client_variant": "cli",
                        "permission_mode": "default",
                        "sandbox": True,
                        "auto_approve": False,
                    }
                ),
            )
        )
        assert not _harness_is_read_only(
            HarnessProfile(
                id="p3",
                name="p3",
                harness_kind="antigravity",
                settings_json=json.dumps({"client_variant": "cli", "permission_mode": "default"}),
            )
        )
        assert not _harness_is_read_only(
            HarnessProfile(
                id="p4",
                name="p4",
                harness_kind="antigravity",
                settings_json=json.dumps(
                    {
                        "client_variant": "cli",
                        "permission_mode": "default",
                        "sandbox": True,
                        "auto_approve": True,
                    }
                ),
            )
        )
        assert not _harness_is_read_only(
            HarnessProfile(
                id="p5",
                name="p5",
                harness_kind="antigravity",
                settings_json=json.dumps({"client_variant": "app", "permission_mode": "plan"}),
            )
        )


def test_planning_native_gates_antigravity_structured_output_capability(
    authenticated, tmp_path, monkeypatch
):
    _patch_mock_acp(monkeypatch, tmp_path, mode="planning_json")
    client, headers = authenticated
    factory = client.app.state.session_factory

    workspace = tmp_path / "plan_ws"
    workspace.mkdir()
    project = client.post(
        "/api/projects",
        headers=headers,
        json={"name": "plan-agy", "workspace_path": str(workspace)},
    ).json()
    profile = client.post(
        "/api/harness_profiles",
        headers=headers,
        json={
            "name": "agy-council",
            "harness_kind": "antigravity",
            "executable_path": sys.executable,
            "settings": {"client_variant": "cli", "permission_mode": "plan"},
        },
    ).json()

    job_resp = client.post(
        "/api/planning_jobs",
        headers=headers,
        json={
            "idempotency_key": "agy-plan-gate-1",
            "project_id": project["id"],
            "task_text": "Create an implementation plan",
            "participants": [
                {
                    "role": "participant",
                    "selection": {
                        "kind": "direct",
                        "model_id": "gemini-2.5-pro",
                        "harness_profile_id": profile["id"],
                    },
                },
                {
                    "role": "participant",
                    "selection": {
                        "kind": "direct",
                        "model_id": "gemini-2.5-flash",
                        "harness_profile_id": profile["id"],
                    },
                },
                {
                    "role": "merger",
                    "selection": {
                        "kind": "direct",
                        "model_id": "gemini-2.5-pro",
                        "harness_profile_id": profile["id"],
                    },
                },
            ],
        },
    )
    assert job_resp.status_code == 201, job_resp.text
    job = job_resp.json()

    claim = claim_planning_job(factory, "agy-planner", job["id"])
    assert claim is not None
    prepared = _prepare(factory, claim)
    assert prepared is not None
    attempt_id, candidate, adapter_request = prepared
    assert isinstance(adapter_request, AgentAdapterRequest)
    supervisor = PlanningSupervisor(
        factory, ProcessRegistry(), job["id"], claim.owner, claim.generation
    )

    # 1. Blocked when capability_report_json is missing / unverified
    with pytest.raises(AppError) as exc_missing:
        run_native(candidate, adapter_request, supervisor, attempt_id)
    assert exc_missing.value.code == "antigravity_planning_capability_unverified"

    # 2. Blocked when structured_output is explicitly unsupported
    with factory() as db:
        row = db.get(HarnessProfile, profile["id"])
        assert row is not None
        row.capability_report_json = json.dumps(
            {
                "status": "ok",
                "transport": "antigravity_acp",
                "capabilities": {"initialize": "verified", "structured_output": "unsupported"},
            }
        )
        db.commit()

    with pytest.raises(AppError) as exc_unsupported:
        run_native(candidate, adapter_request, supervisor, attempt_id)
    assert exc_unsupported.value.code == "antigravity_planning_capability_unverified"

    # 3. Blocked when client_variant is app
    app_candidate = {
        **candidate,
        "harness": {
            **candidate["harness"],
            "settings": {"client_variant": "app", "permission_mode": "plan"},
            "native_fingerprint": fingerprint("antigravity", sys.executable),
        },
    }
    with pytest.raises(AppError) as exc_app:
        run_native(app_candidate, adapter_request, supervisor, attempt_id)
    assert exc_app.value.code == "antigravity_planning_capability_unverified"

    # 4. Succeeds when structured_output is verified
    with factory() as db:
        row = db.get(HarnessProfile, profile["id"])
        assert row is not None
        row.capability_report_json = json.dumps(
            {
                "status": "ok",
                "transport": "antigravity_acp",
                "capabilities": {"initialize": "verified", "structured_output": "verified"},
            }
        )
        db.commit()

    result = run_native(candidate, adapter_request, supervisor, attempt_id)
    assert result.outcome == ExternalOutcome.SUCCEEDED, result
    parsed = PlanDocument.model_validate_json(result.raw_text)
    assert parsed.body_text == "Antigravity verified plan"
    with factory() as db:
        assert processes_stopped(db, job["id"])


def test_harness_watchdog_recognizes_antigravity_sessions(authenticated, tmp_path):
    run, _, _ = _seed_antigravity_run(
        authenticated,
        tmp_path,
        roles=("implementer",),
        idempotency_key="agy-watchdog-1",
        name_suffix="watchdog",
    )
    factory = authenticated[0].app.state.session_factory

    with factory() as db:
        execution = StepExecution(
            id=new_id(),
            run_id=run["id"],
            node_id="a0",
            visit_index=1,
            cycle_id=1,
            status="running",
            started_at=100,
        )
        db.add(execution)
        db.flush()
        attempt = StepAttempt(
            id=new_id(),
            execution_id=execution.id,
            attempt_index=1,
            status="running",
            started_at=100,
            heartbeat_at=99999,
        )
        db.add(attempt)
        db.flush()
        db.add(
            AgentSession(
                id=new_id(),
                attempt_id=attempt.id,
                harness_kind="antigravity",
                role="implementer",
                started_at=100,
                last_external_event_at=100,
            )
        )
        row = db.get(Run, run["id"])
        assert row is not None
        row.state = "running"
        row.current_node_id = "a0"
        row.current_execution_id = execution.id
        row.current_attempt_id = attempt.id
        db.commit()

    check_harnesses(factory, now=1899)
    with factory() as db:
        assert db.get(Run, run["id"]).state == "running"

    check_harnesses(factory, now=1900)
    with factory() as db:
        row = db.get(Run, run["id"])
        assert row is not None
        assert row.state == "pause_requested"
        cmds = list(db.scalars(select(CommandJournal).where(CommandJournal.run_id == run["id"])))
        assert len(cmds) == 1
        assert cmds[0].command_type == "pause"

        # Simulate confirmed pause with saved continuation session, then verify watchdog resumes
        row.state = "paused"
        attempt_row = db.get(StepAttempt, row.current_attempt_id)
        assert attempt_row is not None
        attempt_row.status = "interrupted"
        row.runtime_json = json.dumps(
            {
                "agent_continuation": {
                    "session_id": "agy-sess-saved",
                    "execution_id": row.current_execution_id,
                }
            }
        )
        cmds[0].status = "applied"
        db.commit()

    check_harnesses(factory, now=2001)
    with factory() as db:
        assert db.get(Run, run["id"]).state == "queued"
        cmds = list(
            db.scalars(
                select(CommandJournal)
                .where(CommandJournal.run_id == run["id"])
                .order_by(CommandJournal.sequence)
            )
        )
        assert [c.command_type for c in cmds] == ["pause", "resume"]


def test_stream_buffer_coalesces_antigravity_native_and_output_chunks():
    flushed: list[list[tuple[str, dict[str, Any]]]] = []
    buf = StreamEventBuffer(lambda batch: flushed.append(batch), record_tool_history=True)

    for piece in ("hello ", "world"):
        buf.emit(
            "agent.native_event",
            {
                "harness": "antigravity",
                "native_type": "agent_message_chunk",
                "session_id": "agy-1",
                "payload": {
                    "sessionId": "agy-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": piece},
                    },
                },
            },
        )
        buf.emit(
            "agent.output_delta",
            {
                "harness": "antigravity",
                "session_id": "agy-1",
                "native_type": "agent_message_chunk",
                "text": piece,
            },
        )
    buf.close()

    assert len(flushed) == 1
    by_kind = dict(flushed[0])
    assert by_kind["agent.native_event"]["payload"]["update"]["content"]["text"] == "hello world"
    assert by_kind["agent.native_event"]["coalesced_chunks"] == 2
    assert by_kind["agent.output_delta"]["text"] == "hello world"
    assert by_kind["agent.output_delta"]["coalesced_chunks"] == 2
