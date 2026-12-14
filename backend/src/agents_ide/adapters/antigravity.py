"""Antigravity CLI (ACP) execution adapter.

Speaks ACP JSON-RPC 2.0 over NDJSON stdio via :class:`AcpClient` and
:class:`AntigravityRuntime`. Translates all protocol, permission, auth,
cancellation, and transport outcomes into :class:`AgentResult` without
raising uncaught exceptions.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from agents_ide.adapters.acp import AcpClient, AcpError, AcpTimeoutError, AcpTransportError
from agents_ide.adapters.activity import ActivityPulse
from agents_ide.adapters.base import (
    AdapterError,
    AgentAdapter,
    AgentAdapterRequest,
    AgentResult,
    ExternalOutcome,
)
from agents_ide.adapters.history import OMITTED_HISTORY_EVENTS
from agents_ide.adapters.native_events import archive_native
from agents_ide.engine.antigravity_runtime import AntigravityRuntime, validate_settings
from agents_ide.engine.artifacts import sanitize
from agents_ide.errors import AppError

_JSON_RPC_METHOD_NOT_FOUND = -32601
_ACP_AUTH_REQUIRED_CODE = -32000
_ACP_RESOURCE_NOT_FOUND_CODE = -32002
_ACP_REQUEST_CANCELLED_CODE = -32800
_CANCEL_GRACE_SECONDS = 5.0
_PERMISSION_POLL_INTERVAL = 0.05
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n\s*```\s*$", re.DOTALL | re.IGNORECASE)

_AUTH_MARKERS = (
    "auth_required",
    "authentication required",
    "unauthenticated",
    "not authenticated",
    "unauthorized",
    "login required",
    "sign in required",
    "invalid credentials",
    "missing credentials",
)
_SESSION_NOT_FOUND_MARKERS = (
    "session not found",
    "unknown session",
    "resource not found",
    "no such session",
    "does not exist",
)
_CANCEL_MARKERS = ("cancelled", "canceled", "aborted", "interrupted")


@dataclass(frozen=True)
class AntigravityCapabilities:
    transport: str = "acp_stdio"
    stream_events: bool = True
    resume_session: bool = True
    native_interrupt: bool = True
    permissions: bool = True
    structured_output: bool = False
    list_models: bool = True
    autonomous_write: bool = False


def capabilities_for_kind() -> AntigravityCapabilities:
    return AntigravityCapabilities()


def _is_auth_error(exc: AcpError) -> bool:
    if exc.code == _ACP_AUTH_REQUIRED_CODE:
        return True
    parts = [exc.message.lower()]
    if isinstance(exc.data, str):
        parts.append(exc.data.lower())
    elif isinstance(exc.data, dict):
        for key in ("code", "reason", "error", "type", "message"):
            val = exc.data.get(key)
            if isinstance(val, str):
                parts.append(val.lower())
    joined = " ".join(parts)
    return any(marker in joined for marker in _AUTH_MARKERS)


def _is_session_not_found(exc: AcpError) -> bool:
    if exc.code == _ACP_RESOURCE_NOT_FOUND_CODE:
        return True
    msg = exc.message.lower()
    return any(marker in msg for marker in _SESSION_NOT_FOUND_MARKERS)


def _is_cancelled_error(exc: AcpError) -> bool:
    if exc.code == _ACP_REQUEST_CANCELLED_CODE:
        return True
    msg = exc.message.lower()
    return any(marker in msg for marker in _CANCEL_MARKERS)


def _extract_chunk_text(update: dict[str, Any]) -> str:
    content = update.get("content")
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, list):
        chunks = [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        return "".join(chunks)
    if isinstance(content, str):
        return content
    text = update.get("text")
    return text if isinstance(text, str) else ""


def _extract_usage_tokens(result: dict[str, Any]) -> int | None:
    for container in (result.get("usage"), (result.get("_meta") or {}).get("usage")):
        if not isinstance(container, dict):
            continue
        total = container.get("totalTokens") or container.get("total_tokens")
        if type(total) is int and total >= 0:
            return total
        inp = container.get("inputTokens") or container.get("input_tokens")
        out = container.get("outputTokens") or container.get("output_tokens")
        if type(inp) is int and type(out) is int and inp >= 0 and out >= 0:
            return inp + out
    return None


def _select_permission_option(options: list[Any], preferred_kinds: tuple[str, ...]) -> str | None:
    normalized: list[dict[str, Any]] = [opt for opt in options if isinstance(opt, dict)]
    for kind in preferred_kinds:
        for opt in normalized:
            opt_id = opt.get("optionId")
            if isinstance(opt_id, str) and opt_id and opt.get("kind") == kind:
                return opt_id
    return None


def _parse_structured_json(raw_text: str) -> Any:
    candidate = raw_text.strip()
    fence = _CODE_FENCE_RE.match(candidate)
    if fence:
        candidate = fence.group(1).strip()
    return json.loads(candidate)


def _find_model_config_id(session_meta: dict[str, Any]) -> str | None:
    options = session_meta.get("configOptions")
    if not isinstance(options, list):
        return None
    for item in options:
        if not isinstance(item, dict):
            continue
        cid = item.get("id")
        category = str(item.get("category") or "").lower()
        name = str(item.get("name") or "").lower()
        if (
            isinstance(cid, str)
            and cid
            and (category == "model" or cid.lower() == "model" or name == "model")
        ):
            return cid
    return None


class AntigravityAdapter(AgentAdapter):
    """AgentAdapter implementation backed by Antigravity CLI ACP."""

    name = "antigravity"

    def __init__(
        self,
        *,
        runtime: AntigravityRuntime | None = None,
        runtime_factory: Callable[[], AntigravityRuntime] | None = None,
        executable: str | None = None,
        workspace_path: str | Path | None = None,
        settings: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        request_timeout: float | None = 30.0,
    ) -> None:
        self._runtime = runtime
        self._runtime_factory = runtime_factory
        self._executable = executable
        self._workspace_path = Path(workspace_path) if workspace_path is not None else None
        self._settings: dict[str, Any] = dict(
            settings if settings is not None else (runtime.settings if runtime is not None else {})
        )
        self.timeout_seconds = timeout_seconds
        self.request_timeout = request_timeout
        self._owns_runtime = runtime is None
        self._dispatch_lock = threading.Lock()
        self._session_id: str | None = None
        self._resume_count = 0

    @property
    def external_session_id(self) -> str | None:
        return self._session_id

    @property
    def runtime(self) -> AntigravityRuntime | None:
        return self._runtime

    def close(self) -> None:
        if self._owns_runtime and self._runtime is not None:
            self._runtime.close()
            self._runtime = None

    def interrupt(self, session_id: str) -> None:
        runtime = self._runtime
        if runtime is None or not session_id:
            return
        with contextlib.suppress(AcpError, OSError):
            runtime.acp_client.notify("session/cancel", {"sessionId": session_id})

    def _ensure_runtime(
        self,
        workspace_path: str,
        settings: dict[str, Any],
        *,
        check_owned: Callable[[], None] | None,
        stop_event: threading.Event | None,
    ) -> AntigravityRuntime:
        if self._runtime is not None and self._runtime.is_alive():
            return self._runtime
        if self._runtime_factory is not None:
            self._runtime = self._runtime_factory()
            self._owns_runtime = True
            return self._runtime
        if self._executable:
            ws = self._workspace_path or Path(workspace_path)
            self._runtime = AntigravityRuntime.start(
                executable=self._executable,
                workspace_path=ws,
                settings=settings,
                start_timeout=self.request_timeout,
                check_owned=check_owned,
                stop_event=stop_event,
            )
            self._owns_runtime = True
            return self._runtime
        if self._runtime is not None:
            raise AcpTransportError("Antigravity runtime transport is not alive")
        raise AppError(
            "configuration_invalid",
            "AntigravityAdapter requires a runtime, runtime_factory, or executable",
            409,
        )

    def run(self, request: AgentAdapterRequest) -> AgentResult:
        with self._dispatch_lock:
            return self._run(request)

    def _run(self, request: AgentAdapterRequest) -> AgentResult:
        started = time.monotonic()
        activity = ActivityPulse(request.emit_event)
        record_tool_history = getattr(request, "record_tool_history", True)
        resume_required = getattr(request, "resume_required", False)
        effective_settings = dict(self._settings)

        deadline = request.deadline_at or (
            time.time() + self.timeout_seconds if self.timeout_seconds is not None else float("inf")
        )

        sent = False
        session_id: str | None = None
        assistant_chunks: list[str] = []
        tool_calls_by_id: dict[str, dict[str, Any]] = {}
        state_lock = threading.Lock()
        turn_done = threading.Event()
        auto_denied = False
        interrupt_sent = False
        interrupt_started: float | None = None
        replaying = False
        client: AcpClient | None = None

        def emit(kind: str, payload: dict[str, Any]) -> None:
            if kind in OMITTED_HISTORY_EVENTS and kind != "agent.native_event":
                activity()
            if not record_tool_history and kind in OMITTED_HISTORY_EVENTS:
                return
            if request.emit_event is not None:
                request.emit_event(kind, payload)

        def snapshot_text() -> str:
            with state_lock:
                return "".join(assistant_chunks)

        def snapshot_tools() -> tuple[dict[str, Any], ...]:
            with state_lock:
                return tuple(tool_calls_by_id.values())

        def make_failure(
            code: str,
            message: str,
            outcome: ExternalOutcome,
            *,
            safe: bool = False,
            can_handoff: bool = False,
            details: dict[str, Any] | None = None,
        ) -> AgentResult:
            merged_details = dict(details or {})
            if session_id and "external_session_id" not in merged_details:
                merged_details["external_session_id"] = session_id
            return AgentResult(
                outcome=outcome,
                raw_text=snapshot_text()[-8000:],
                validated_result=None,
                decision=None,
                tool_calls=snapshot_tools(),
                error=AdapterError(
                    code=code,
                    message=message,
                    retry_safety="safe" if safe else "unknown",
                    details=merged_details,
                ),
                elapsed_seconds=time.monotonic() - started,
                no_effect=safe,
                can_handoff=can_handoff,
            )

        def pre_dispatch_check() -> None:
            if request.check_owned is not None:
                request.check_owned()
            if (request.stop_event is not None and request.stop_event.is_set()) or (
                time.time() >= deadline
            ):
                raise InterruptedError("Antigravity turn interrupted before dispatch")

        def prompt_cancel_check() -> None:
            nonlocal interrupt_sent, interrupt_started
            if request.check_owned is not None:
                request.check_owned()
            should_stop = (
                request.stop_event is not None and request.stop_event.is_set()
            ) or time.time() >= deadline
            if not should_stop:
                return
            if not interrupt_sent:
                interrupt_sent = True
                interrupt_started = time.monotonic()
                if session_id:
                    self.interrupt(session_id)
            if interrupt_started is not None and (
                time.monotonic() - interrupt_started < _CANCEL_GRACE_SECONDS
            ):
                return
            raise InterruptedError("Antigravity turn interruption unconfirmed")

        def handle_notification(method: str, params: dict[str, Any]) -> None:
            if method != "session/update" or replaying:
                return
            if session_id is None or params.get("sessionId") != session_id:
                return
            update = params.get("update")
            if not isinstance(update, dict):
                return
            update_type = str(update.get("sessionUpdate") or "unknown")
            archive_native(
                request.emit_event if record_tool_history else None,
                "antigravity",
                update_type,
                params,
                session_id,
            )

            if update_type == "agent_message_chunk":
                delta = _extract_chunk_text(update)
                if delta:
                    with state_lock:
                        assistant_chunks.append(delta)
                    emit(
                        "attempt.text_delta",
                        {
                            "harness": "antigravity",
                            "session_id": session_id,
                            "external_session_id": session_id,
                            "text": delta,
                            "role": "assistant",
                        },
                    )
                    emit(
                        "agent.output_delta",
                        {
                            "harness": "antigravity",
                            "session_id": session_id,
                            "external_session_id": session_id,
                            "native_type": update_type,
                            "text": delta,
                        },
                    )
            elif update_type == "agent_thought_chunk":
                thought = _extract_chunk_text(update)
                if thought:
                    emit(
                        "agent.output_delta",
                        {
                            "harness": "antigravity",
                            "session_id": session_id,
                            "external_session_id": session_id,
                            "native_type": update_type,
                            "text": thought,
                        },
                    )
            elif update_type in {"tool_call", "tool_call_update"}:
                call_id = str(update.get("toolCallId") or update.get("id") or "")
                if not call_id:
                    call_id = f"tool-{len(tool_calls_by_id) + 1}"
                with state_lock:
                    existing = dict(tool_calls_by_id.get(call_id, {}))
                    title = update.get("title") or existing.get("title") or ""
                    kind = update.get("kind") or existing.get("kind") or ""
                    status = update.get("status") or existing.get("status") or "in_progress"
                    tool_name = str(kind or title or "tool")[:128]
                    entry = {
                        "session_id": session_id,
                        "external_session_id": session_id,
                        "call_id": call_id,
                        "tool": tool_name,
                        "title": str(title)[:500],
                        "kind": str(kind)[:128],
                        "status": str(status)[:64],
                        "summary": str(title or kind)[:500],
                    }
                    tool_calls_by_id[call_id] = entry
                    if not record_tool_history and len(tool_calls_by_id) > 20:
                        tool_calls_by_id.pop(next(iter(tool_calls_by_id)))
                emit("agent.tool_call", entry)
            elif update_type == "plan":
                entries = update.get("entries")
                safe_entries = entries if isinstance(entries, list) else []
                emit(
                    "agent.plan_updated",
                    {
                        "harness": "antigravity",
                        "session_id": session_id,
                        "external_session_id": session_id,
                        "native_type": "plan",
                        "entries": sanitize(safe_entries),
                        "details": sanitize(update),
                    },
                )
            elif update_type == "current_mode_update":
                emit(
                    "attempt.progress",
                    {
                        "harness": "antigravity",
                        "session_id": session_id,
                        "external_session_id": session_id,
                        "native_type": update_type,
                        "mode_id": update.get("currentModeId"),
                    },
                )
            else:
                activity()

        def handle_server_request(
            req_id: Any, method: str, params: dict[str, Any]
        ) -> dict[str, Any]:
            nonlocal auto_denied
            if method != "session/request_permission":
                raise AcpError(_JSON_RPC_METHOD_NOT_FOUND, f"Unsupported client method: {method}")

            req_sid = params.get("sessionId")
            if session_id is None or req_sid != session_id:
                return {"outcome": {"outcome": "cancelled"}}

            raw_tc = params.get("toolCall")
            tool_call: dict[str, Any] = raw_tc if isinstance(raw_tc, dict) else {}
            raw_opts = params.get("options")
            raw_options: list[Any] = raw_opts if isinstance(raw_opts, list) else []
            permission_id = f"{session_id}:{req_id}"
            safe_tool = sanitize(tool_call)
            safe_options = sanitize(raw_options)

            emit(
                "agent.permission_requested",
                {
                    "harness": "antigravity",
                    "session_id": session_id,
                    "external_session_id": session_id,
                    "permission_id": permission_id,
                    "request_id": req_id,
                    "tool_call": safe_tool,
                    "options": safe_options,
                },
            )

            permission_mode = effective_settings.get("permission_mode", "default")
            auto_approve = effective_settings.get("auto_approve") is True

            # Automatic approval when explicitly opted in and not restricted to plan mode.
            if auto_approve and permission_mode != "plan":
                chosen = _select_permission_option(raw_options, ("allow_once", "allow_always"))
                if chosen is not None:
                    emit(
                        "agent.permission_resolved",
                        {
                            "harness": "antigravity",
                            "session_id": session_id,
                            "external_session_id": session_id,
                            "permission_id": permission_id,
                            "request_id": req_id,
                            "option_id": chosen,
                            "decision": "allow",
                            "automatic": True,
                        },
                    )
                    return {"outcome": {"outcome": "selected", "optionId": chosen}}
                emit(
                    "agent.permission_resolved",
                    {
                        "harness": "antigravity",
                        "session_id": session_id,
                        "external_session_id": session_id,
                        "permission_id": permission_id,
                        "request_id": req_id,
                        "decision": "cancelled",
                        "automatic": True,
                    },
                )
                return {"outcome": {"outcome": "cancelled"}}

            # Interactive approval via receive_message bound to (session_id, req_id).
            if request.receive_message is not None:
                question_id = f"permission:{permission_id}"
                title_label = str(tool_call.get("title") or tool_call.get("kind") or "tool_call")[
                    :500
                ]
                emit(
                    "agent.input_requested",
                    {
                        "kind": "permission",
                        "harness": "antigravity",
                        "session_id": session_id,
                        "external_session_id": session_id,
                        "question_id": question_id,
                        "permission_id": permission_id,
                        "request_id": req_id,
                        "permission": title_label,
                        "patterns": [title_label],
                        "metadata": {"toolCall": safe_tool, "options": safe_options},
                        "options": safe_options,
                        "questions": [],
                    },
                )
                valid_option_ids = {
                    opt["optionId"]
                    for opt in raw_options
                    if isinstance(opt, dict) and isinstance(opt.get("optionId"), str)
                }
                while True:
                    if (
                        turn_done.is_set()
                        or (request.stop_event is not None and request.stop_event.is_set())
                        or time.time() >= deadline
                    ):
                        emit(
                            "agent.permission_resolved",
                            {
                                "harness": "antigravity",
                                "session_id": session_id,
                                "external_session_id": session_id,
                                "permission_id": permission_id,
                                "request_id": req_id,
                                "decision": "cancelled",
                            },
                        )
                        emit(
                            "agent.input_closed",
                            {
                                "session_id": session_id,
                                "external_session_id": session_id,
                                "question_id": question_id,
                            },
                        )
                        return {"outcome": {"outcome": "cancelled"}}

                    if request.check_owned is not None:
                        try:
                            request.check_owned()
                        except Exception:
                            emit(
                                "agent.permission_resolved",
                                {
                                    "harness": "antigravity",
                                    "session_id": session_id,
                                    "external_session_id": session_id,
                                    "permission_id": permission_id,
                                    "request_id": req_id,
                                    "decision": "cancelled",
                                },
                            )
                            emit(
                                "agent.input_closed",
                                {
                                    "session_id": session_id,
                                    "external_session_id": session_id,
                                    "question_id": question_id,
                                },
                            )
                            return {"outcome": {"outcome": "cancelled"}}

                    incoming = request.receive_message()
                    if not incoming:
                        turn_done.wait(timeout=_PERMISSION_POLL_INTERVAL)
                        continue

                    inc_pid = incoming.get("permission_id")
                    inc_sid = incoming.get("session_id") or incoming.get("external_session_id")
                    inc_req_id = incoming.get("request_id")
                    if (
                        inc_pid != permission_id
                        or (inc_sid is not None and inc_sid != session_id)
                        or (inc_req_id is not None and inc_req_id != req_id)
                    ):
                        if "command_id" in incoming:
                            emit(
                                "agent.user_message_status",
                                {
                                    "session_id": session_id,
                                    "command_id": incoming["command_id"],
                                    "delivered": False,
                                    "reason": "permission_mismatch",
                                },
                            )
                        continue

                    explicit_option = incoming.get("option_id") or incoming.get("optionId")
                    reply_token = incoming.get("permission_reply")
                    response_outcome: dict[str, Any] | None = None
                    resolved_option: str | None = None
                    decision_label = "cancelled"

                    if isinstance(explicit_option, str) and explicit_option in valid_option_ids:
                        resolved_option = explicit_option
                        response_outcome = {"outcome": "selected", "optionId": resolved_option}
                        opt_kind = next(
                            (
                                str(o.get("kind", ""))
                                for o in raw_options
                                if isinstance(o, dict) and o.get("optionId") == resolved_option
                            ),
                            "",
                        )
                        decision_label = "reject" if "reject" in opt_kind else "allow"
                    elif isinstance(reply_token, str):
                        token = reply_token.strip().lower()
                        if token in {"once", "allow", "accept", "allow_once"}:
                            resolved_option = _select_permission_option(
                                raw_options, ("allow_once", "allow_always")
                            )
                            if resolved_option is not None:
                                response_outcome = {
                                    "outcome": "selected",
                                    "optionId": resolved_option,
                                }
                                decision_label = "allow"
                        elif token in {"always", "allow_always"}:
                            resolved_option = _select_permission_option(
                                raw_options, ("allow_always", "allow_once")
                            )
                            if resolved_option is not None:
                                response_outcome = {
                                    "outcome": "selected",
                                    "optionId": resolved_option,
                                }
                                decision_label = "allow"
                        elif token in {"reject", "deny", "reject_once", "reject_always"}:
                            resolved_option = _select_permission_option(
                                raw_options, ("reject_once", "reject_always")
                            )
                            if resolved_option is not None:
                                response_outcome = {
                                    "outcome": "selected",
                                    "optionId": resolved_option,
                                }
                            else:
                                response_outcome = {"outcome": "cancelled"}
                            decision_label = "reject"
                        elif token in {"cancel", "cancelled"}:
                            response_outcome = {"outcome": "cancelled"}
                            decision_label = "cancelled"

                    if response_outcome is None:
                        if "command_id" in incoming:
                            emit(
                                "agent.user_message_status",
                                {
                                    "session_id": session_id,
                                    "command_id": incoming["command_id"],
                                    "delivered": False,
                                    "reason": "invalid_permission_reply",
                                },
                            )
                        continue

                    emit(
                        "agent.permission_resolved",
                        {
                            "harness": "antigravity",
                            "session_id": session_id,
                            "external_session_id": session_id,
                            "permission_id": permission_id,
                            "request_id": req_id,
                            "option_id": resolved_option,
                            "decision": decision_label,
                        },
                    )
                    emit(
                        "agent.input_closed",
                        {
                            "session_id": session_id,
                            "external_session_id": session_id,
                            "question_id": question_id,
                        },
                    )
                    if "command_id" in incoming:
                        emit(
                            "agent.user_message_status",
                            {
                                "session_id": session_id,
                                "command_id": incoming["command_id"],
                                "delivered": True,
                                "reason": None,
                            },
                        )
                    return {"outcome": response_outcome}

            # Fail-closed when neither auto_approve nor an interactive channel is available.
            auto_denied = True
            reject_opt = _select_permission_option(raw_options, ("reject_once", "reject_always"))
            emit(
                "agent.permission_resolved",
                {
                    "harness": "antigravity",
                    "session_id": session_id,
                    "external_session_id": session_id,
                    "permission_id": permission_id,
                    "request_id": req_id,
                    "option_id": reject_opt,
                    "decision": "reject",
                },
            )
            if reject_opt is not None:
                return {"outcome": {"outcome": "selected", "optionId": reject_opt}}
            return {"outcome": {"outcome": "cancelled"}}

        try:
            validate_settings(effective_settings, execution=True)
            pre_dispatch_check()

            if resume_required and not request.resume_session_id:
                return make_failure(
                    "session_not_found",
                    "Resume required but no external_session_id was provided",
                    ExternalOutcome.CONFIRMED_FAILURE,
                    safe=True,
                )

            runtime = self._ensure_runtime(
                request.workspace_path,
                effective_settings,
                check_owned=request.check_owned,
                stop_event=request.stop_event,
            )
            client = runtime.acp_client
            client.set_handlers(
                on_notification=handle_notification,
                on_server_request=handle_server_request,
            )

            target_sid = request.resume_session_id
            resumed = False
            session_meta: dict[str, Any] = {}

            if target_sid:
                replaying = True
                try:
                    load_params = {
                        "sessionId": target_sid,
                        "cwd": request.workspace_path,
                        "mcpServers": [],
                    }
                    try:
                        loaded = client.request(
                            "session/load",
                            load_params,
                            timeout=self.request_timeout,
                            stop_event=request.stop_event,
                            cancel_check=pre_dispatch_check,
                        )
                    except AcpError as exc:
                        if exc.code == _JSON_RPC_METHOD_NOT_FOUND:
                            loaded = client.request(
                                "session/resume",
                                load_params,
                                timeout=self.request_timeout,
                                stop_event=request.stop_event,
                                cancel_check=pre_dispatch_check,
                            )
                        else:
                            raise
                    if isinstance(loaded, dict):
                        returned_sid = loaded.get("sessionId")
                        if isinstance(returned_sid, str) and returned_sid != target_sid:
                            return make_failure(
                                "session_identity_mismatch",
                                "Antigravity returned a mismatched sessionId on resume",
                                ExternalOutcome.CONFIRMED_FAILURE,
                                safe=True,
                            )
                        session_meta = loaded
                    session_id = target_sid
                    resumed = True
                except AcpError as exc:
                    if _is_auth_error(exc):
                        return make_failure(
                            "auth_required",
                            "Antigravity authentication required",
                            ExternalOutcome.PERMISSION_DENIED,
                            safe=True,
                        )
                    if _is_session_not_found(exc):
                        emit(
                            "agent.session_invalidated",
                            {
                                "harness": "antigravity",
                                "session_id": target_sid,
                                "external_session_id": target_sid,
                                "reason": "session_not_found",
                            },
                        )
                        if resume_required:
                            return make_failure(
                                "session_not_found",
                                "Requested Antigravity session was not found",
                                ExternalOutcome.CONFIRMED_FAILURE,
                                safe=True,
                                details={"external_session_id": target_sid},
                            )
                        target_sid = None
                    else:
                        if resume_required:
                            return make_failure(
                                "session_not_found",
                                "Failed to resume required Antigravity session",
                                ExternalOutcome.CONFIRMED_FAILURE,
                                safe=True,
                                details={"external_session_id": target_sid},
                            )
                        return make_failure(
                            "session_resume_failed",
                            "Failed to resume Antigravity session",
                            ExternalOutcome.UNAVAILABLE,
                            safe=True,
                            details={"external_session_id": target_sid},
                        )
                finally:
                    replaying = False

            if not session_id:
                resumed = False
                created = client.request(
                    "session/new",
                    {"cwd": request.workspace_path, "mcpServers": []},
                    timeout=self.request_timeout,
                    stop_event=request.stop_event,
                    cancel_check=pre_dispatch_check,
                )
                if (
                    not isinstance(created, dict)
                    or not isinstance(created.get("sessionId"), str)
                    or not created["sessionId"].strip()
                ):
                    return make_failure(
                        "session_create_failed",
                        "Antigravity session/new did not return a valid sessionId",
                        ExternalOutcome.CONFIRMED_FAILURE,
                        safe=True,
                    )
                session_id = created["sessionId"].strip()
                session_meta = created

            self._session_id = session_id
            self._resume_count = self._resume_count + 1 if resumed else 0
            permission_mode = str(effective_settings.get("permission_mode") or "default")

            # Emit session_created / session_resumed BEFORE dispatching session/prompt.
            emit(
                "agent.session_resumed" if resumed else "agent.session_created",
                {
                    "harness": "antigravity",
                    "external_session_id": session_id,
                    "session_id": session_id,
                    "cwd": request.workspace_path,
                    "server_version": runtime.server_version,
                    "resume_count": self._resume_count,
                    "permission_mode": permission_mode,
                },
            )

            pre_dispatch_check()

            # Apply permission mode via session/set_mode when applicable.
            if permission_mode in {"default", "accept-edits", "plan"}:
                try:
                    client.request(
                        "session/set_mode",
                        {"sessionId": session_id, "modeId": permission_mode},
                        timeout=self.request_timeout,
                        stop_event=request.stop_event,
                        cancel_check=pre_dispatch_check,
                    )
                except AcpError as exc:
                    if exc.code != _JSON_RPC_METHOD_NOT_FOUND:
                        if _is_auth_error(exc):
                            return make_failure(
                                "auth_required",
                                "Antigravity authentication required",
                                ExternalOutcome.PERMISSION_DENIED,
                                safe=True,
                            )
                        return make_failure(
                            "configuration_invalid",
                            "Antigravity rejected permission_mode",
                            ExternalOutcome.CONFIRMED_FAILURE,
                            safe=True,
                        )

            # Apply model selection if requested; gracefully ignore -32601.
            if request.model_id and request.model_id != "default":
                model_config_id = _find_model_config_id(session_meta)
                if model_config_id is not None:
                    try:
                        client.request(
                            "session/set_config_option",
                            {
                                "sessionId": session_id,
                                "configId": model_config_id,
                                "value": request.model_id,
                            },
                            timeout=self.request_timeout,
                            stop_event=request.stop_event,
                            cancel_check=pre_dispatch_check,
                        )
                    except AcpError as exc:
                        if exc.code != _JSON_RPC_METHOD_NOT_FOUND:
                            if _is_auth_error(exc):
                                return make_failure(
                                    "auth_required",
                                    "Antigravity authentication required",
                                    ExternalOutcome.PERMISSION_DENIED,
                                    safe=True,
                                )
                            return make_failure(
                                "configuration_invalid",
                                "Antigravity rejected model configuration option",
                                ExternalOutcome.CONFIRMED_FAILURE,
                                safe=True,
                            )
                else:
                    try:
                        client.request(
                            "session/set_model",
                            {"sessionId": session_id, "modelId": request.model_id},
                            timeout=self.request_timeout,
                            stop_event=request.stop_event,
                            cancel_check=pre_dispatch_check,
                        )
                    except AcpError as exc:
                        if exc.code != _JSON_RPC_METHOD_NOT_FOUND:
                            if _is_auth_error(exc):
                                return make_failure(
                                    "auth_required",
                                    "Antigravity authentication required",
                                    ExternalOutcome.PERMISSION_DENIED,
                                    safe=True,
                                )
                            return make_failure(
                                "configuration_invalid",
                                "Antigravity rejected model selection",
                                ExternalOutcome.CONFIRMED_FAILURE,
                                safe=True,
                            )

            # Build standard ACP session/prompt payload.
            output_schema = request.capabilities.get("output_schema")
            if not isinstance(output_schema, dict) and isinstance(
                request.params.get("output_schema"), dict
            ):
                output_schema = request.params["output_schema"]

            prompt_blocks: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
            if request.context_package:
                prompt_blocks.append(
                    {
                        "type": "text",
                        "text": "Context and evidence (JSON):\n"
                        + json.dumps(request.context_package, ensure_ascii=False),
                    }
                )
            if request.feedback:
                prompt_blocks.append({"type": "text", "text": "Feedback:\n" + request.feedback})
            if isinstance(output_schema, dict):
                prompt_blocks.append(
                    {
                        "type": "text",
                        "text": "Return only a JSON object matching this output schema:\n"
                        + json.dumps(output_schema, ensure_ascii=False),
                    }
                )

            pre_dispatch_check()
            sent = True
            prompt_timeout = (
                max(0.1, (deadline - time.time()) + _CANCEL_GRACE_SECONDS)
                if math.isfinite(deadline)
                else None
            )
            prompt_result = client.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt_blocks},
                timeout=prompt_timeout,
                cancel_check=prompt_cancel_check,
            )

            result_dict = prompt_result if isinstance(prompt_result, dict) else {}
            stop_reason = str(result_dict.get("stopReason") or "end_turn")

            if stop_reason == "cancelled" or interrupt_sent:
                emit(
                    "agent.session_aborted",
                    {
                        "harness": "antigravity",
                        "session_id": session_id,
                        "external_session_id": session_id,
                    },
                )
                return make_failure(
                    "interrupted",
                    "Antigravity turn interrupted",
                    ExternalOutcome.UNKNOWN,
                    details={
                        "interruption_confirmed": stop_reason == "cancelled",
                        "external_session_id": session_id,
                    },
                )

            if auto_denied:
                return make_failure(
                    "permission_denied",
                    "Antigravity tool permission was denied",
                    ExternalOutcome.PERMISSION_DENIED,
                )

            if stop_reason == "max_tokens":
                return make_failure(
                    "response_truncated",
                    "Antigravity response truncated at token limit",
                    ExternalOutcome.INVALID_FORMAT,
                )

            raw_text = snapshot_text()
            if not raw_text and isinstance(result_dict.get("text"), str):
                raw_text = result_dict["text"]

            validated_result: dict[str, Any]
            if isinstance(output_schema, dict):
                try:
                    parsed = _parse_structured_json(raw_text)
                except ValueError:
                    return make_failure(
                        "schema_mismatch",
                        "Antigravity response was not valid JSON",
                        ExternalOutcome.INVALID_FORMAT,
                    )
                if not isinstance(parsed, dict) or not Draft202012Validator(output_schema).is_valid(
                    parsed
                ):
                    return make_failure(
                        "schema_mismatch",
                        "Antigravity JSON output did not satisfy output_schema",
                        ExternalOutcome.INVALID_FORMAT,
                    )
                validated_result = parsed
                raw_text = json.dumps(parsed, ensure_ascii=False, allow_nan=False)
            else:
                validated_result = {"text": raw_text}

            tokens = _extract_usage_tokens(result_dict)
            return AgentResult(
                outcome=ExternalOutcome.SUCCEEDED,
                raw_text=raw_text,
                validated_result=validated_result,
                decision=None,
                tool_calls=snapshot_tools(),
                elapsed_seconds=time.monotonic() - started,
                tokens_used=tokens,
                cost_estimated=None,
                budget_quality="unknown",
            )

        except AppError as exc:
            return make_failure(
                exc.code,
                exc.message,
                ExternalOutcome.CONFIRMED_FAILURE,
                safe=not sent,
            )
        except InterruptedError:
            if sent:
                return make_failure(
                    "interrupted",
                    "Antigravity turn interruption unconfirmed",
                    ExternalOutcome.UNKNOWN,
                    safe=False,
                    details={
                        "interruption_confirmed": False,
                        "external_session_id": session_id,
                    },
                )
            return make_failure(
                "interrupted",
                "Antigravity turn interrupted before dispatch",
                ExternalOutcome.RETRYABLE_FAILURE,
                safe=True,
                details={"interruption_confirmed": True},
            )
        except AcpTimeoutError:
            if sent and session_id:
                self.interrupt(session_id)
                return make_failure(
                    "interrupted",
                    "Antigravity turn timed out",
                    ExternalOutcome.UNKNOWN,
                    safe=False,
                    details={
                        "interruption_confirmed": False,
                        "external_session_id": session_id,
                    },
                )
            return make_failure(
                "request_timeout",
                "Antigravity ACP request timed out",
                ExternalOutcome.RETRYABLE_FAILURE,
                safe=True,
            )
        except AcpTransportError:
            if sent:
                return make_failure(
                    "unknown_external_result",
                    "Antigravity transport dropped mid-turn",
                    ExternalOutcome.UNKNOWN,
                    safe=False,
                    can_handoff=True,
                    details={
                        "reason": "transport_dropped",
                        "external_session_id": session_id,
                    },
                )
            return make_failure(
                "transport_closed",
                "Antigravity transport closed before dispatch",
                ExternalOutcome.RETRYABLE_FAILURE,
                safe=True,
            )
        except AcpError as exc:
            if _is_auth_error(exc):
                return make_failure(
                    "auth_required",
                    "Antigravity authentication required",
                    ExternalOutcome.PERMISSION_DENIED,
                    safe=True,
                )
            if sent and interrupt_sent and _is_cancelled_error(exc):
                emit(
                    "agent.session_aborted",
                    {
                        "harness": "antigravity",
                        "session_id": session_id,
                        "external_session_id": session_id,
                    },
                )
                return make_failure(
                    "interrupted",
                    "Antigravity turn interrupted",
                    ExternalOutcome.UNKNOWN,
                    details={
                        "interruption_confirmed": True,
                        "external_session_id": session_id,
                    },
                )
            if sent:
                from agents_ide.adapters.provider_limits import limit_error_code

                limit_code = limit_error_code({"code": exc.code, "message": exc.message})
                return make_failure(
                    limit_code or "provider_unavailable",
                    "Antigravity turn failed",
                    ExternalOutcome.UNAVAILABLE,
                    safe=False,
                    can_handoff=True,
                )
            return make_failure(
                "acp_error",
                "Antigravity ACP call failed",
                ExternalOutcome.CONFIRMED_FAILURE,
                safe=True,
            )
        except OSError:
            if sent:
                return make_failure(
                    "unknown_external_result",
                    "Antigravity transport error mid-turn",
                    ExternalOutcome.UNKNOWN,
                    safe=False,
                    can_handoff=True,
                    details={
                        "reason": "transport_dropped",
                        "external_session_id": session_id,
                    },
                )
            return make_failure(
                "transport_closed",
                "Antigravity transport error before dispatch",
                ExternalOutcome.RETRYABLE_FAILURE,
                safe=True,
            )
        except Exception:
            if sent:
                return make_failure(
                    "unknown_external_result",
                    "Unexpected Antigravity adapter failure mid-turn",
                    ExternalOutcome.UNKNOWN,
                    safe=False,
                    can_handoff=True,
                    details={"external_session_id": session_id},
                )
            return make_failure(
                "server_transport_error",
                "Unexpected Antigravity adapter failure",
                ExternalOutcome.CONFIRMED_FAILURE,
                safe=True,
            )
        finally:
            turn_done.set()
            if client is not None:
                client.set_handlers(on_notification=None, on_server_request=None)
