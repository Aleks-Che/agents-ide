"""Antigravity CLI (ACP stdio) & App (Experimental read-only SQLite + agentapi) Catalog Adapters.

Stage 0 verified protocol & storage facts implemented here:
- Antigravity CLI (``agy.exe 1.5.16``, ACP JSON-RPC 2.0 over NDJSON stdio):
  - Launched via ``build_acp_command`` (``--stdio --disable-telemetry`` + store overrides).
  - ``session/list`` paginates with ``cursor`` / ``nextCursor``, hides 0-turn sessions until
    their first turn, and has no archive concept.
  - ``session/load`` and ``session/resume`` verify and attach sessions by explicit ``sessionId``
    across process restarts (missing ID returns ``-32002``).
  - ``session/load`` replays ``session/update`` notifications (``user_message_chunk``,
    ``agent_message_chunk``, ``agent_thought_chunk``, ``tool_call``, ``tool_call_update``).
  - ``session/fork``, ``session/delete``, ``session/archive`` are unsupported (``-32601``).
  - Full transcript import, model-free context handoff, and reversible archive are unsupported.
- Antigravity App (Experimental, read-only SQLite + optional ``agentapi``):
  - Master index ``conversation_summaries.db`` (SQLite WAL, ``user_version = 3``) is opened
    strictly read-only (``file:...?mode=ro`` + ``PRAGMA query_only = ON``).
  - ``conversations_fts`` is partial and NEVER treated as a full transcript export.
  - Per-conversation ``conversations/<id>.db`` (``user_version = 1``) stores binary Protobuf
    BLOBs (``step_format = 0``); ``read_all_messages`` always emits an explicit
    ``limited_export`` warning.
  - ``create_session`` / ``send_turn`` NEVER write to SQLite directly; they require
    ``ls_address`` (``ANTIGRAVITY_LS_ADDRESS``) and invoke ``language_server.exe agentapi``.

Never log raw chat text, prompts, or secrets; log only IDs, sizes, counts, and error codes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from agents_ide.adapters.acp import AcpClient, AcpError, AcpTimeoutError, AcpTransportError
from agents_ide.adapters.catalog import (
    CatalogActivity,
    CatalogError,
    CatalogImportMessage,
    CatalogImportResult,
    CatalogMessage,
    CatalogMessagePart,
    CatalogNotFoundError,
    CatalogPage,
    CatalogProject,
    CatalogSession,
    CatalogTransportError,
    CatalogTurnResult,
    CatalogUnavailableError,
    CatalogUnsupportedError,
    CatalogVerificationResult,
    HarnessCatalogAdapter,
    MessageRole,
    SessionKind,
    SourceKind,
    TransferMode,
    _canonical_path,
    _compare_messages,
    _decode_cursor,
    _encode_cursor,
    _path_key,
    _to_epoch_seconds,
)
from agents_ide.domain.common import new_id, utc_now
from agents_ide.engine.antigravity_runtime import (
    antigravity_environment,
    antigravity_store_id,
    build_acp_command,
    resolve_store_root,
)
from agents_ide.errors import AppError
from agents_ide.worker.processes import ProcessGroup

logger = logging.getLogger(__name__)

APP_INDEX_SUPPORTED_USER_VERSION = 3
APP_CONV_SUPPORTED_USER_VERSION = 1

_ACP_RESOURCE_NOT_FOUND_CODE = -32002
_JSON_RPC_METHOD_NOT_FOUND = -32601
_MAX_LIST_PAGES = 500
_MAX_PAGE_LIMIT = 200
_SQLITE_READ_RETRIES = 3
_SQLITE_RETRY_BASE_SECONDS = 0.05
_REQUIRED_APP_SUMMARY_COLUMNS: frozenset[str] = frozenset(
    {"conversation_id", "title", "last_modified_time", "workspace_uris"}
)
_WINDOWS_URI_DRIVE_RE = re.compile(r"^/[A-Za-z]:")
_NOT_FOUND_MARKERS = (
    "session not found",
    "unknown session",
    "resource not found",
    "no such session",
    "does not exist",
)
_TRUTHY_ARCHIVE_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})


# ----------------------------------------------------------------------------- Shared helpers


def _is_acp_not_found(exc: AcpError) -> bool:
    if exc.code == _ACP_RESOURCE_NOT_FOUND_CODE:
        return True
    msg = exc.message.lower()
    return any(marker in msg for marker in _NOT_FOUND_MARKERS)


def _is_acp_method_not_found(exc: AcpError) -> bool:
    if exc.code == _JSON_RPC_METHOD_NOT_FOUND:
        return True
    msg = exc.message.lower()
    return "method not found" in msg or "not supported" in msg


def _select_permission_option(options: list[Any], preferred_kinds: tuple[str, ...]) -> str | None:
    normalized = [opt for opt in options if isinstance(opt, dict)]
    for kind in preferred_kinds:
        for opt in normalized:
            opt_id = opt.get("optionId")
            if isinstance(opt_id, str) and opt_id and opt.get("kind") == kind:
                return opt_id
    return None


def _find_model_config_id(config_options: list[dict[str, Any]]) -> str | None:
    for item in config_options:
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


def _extract_acp_chunk_text(update: dict[str, Any]) -> str:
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


def _extract_acp_chunk_parts(update: dict[str, Any]) -> list[CatalogMessagePart]:
    content = update.get("content")
    blocks: list[Any]
    if isinstance(content, list):
        blocks = content
    elif isinstance(content, dict):
        blocks = [content]
    elif isinstance(content, str):
        return [CatalogMessagePart(type="text", text=content)] if content else []
    else:
        raw_text = update.get("text")
        if isinstance(raw_text, str) and raw_text:
            return [CatalogMessagePart(type="text", text=raw_text)]
        return []

    parts: list[CatalogMessagePart] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "text").lower()
        if btype == "text" or (btype == "" and isinstance(block.get("text"), str)):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(CatalogMessagePart(type="text", text=text))
        elif btype in {"image", "audio", "resource", "resource_link", "file", "attachment"}:
            parts.append(
                CatalogMessagePart(
                    type="attachment",
                    filename=block.get("name") or block.get("filename") or block.get("title"),
                    mime_type=block.get("mimeType") or block.get("mime_type"),
                    byte_size=block.get("byteSize") or block.get("size"),
                    available=False,
                    source_ref=block.get("uri") or block.get("path") or block.get("url"),
                )
            )
    return parts


def _format_tool_excerpt(update: dict[str, Any]) -> tuple[str, str]:
    title = str(update.get("title") or "").strip()
    kind = str(update.get("kind") or "").strip()
    status = str(update.get("status") or "").strip()
    tool_name = (kind or title or "tool")[:128]

    summary_parts: list[str] = []
    if title:
        summary_parts.append(title)
    elif kind:
        summary_parts.append(kind)
    if status:
        summary_parts.append(f"[{status}]")

    raw_content = update.get("content")
    content_text = ""
    if isinstance(raw_content, str):
        content_text = raw_content.strip()
    elif isinstance(raw_content, list):
        snippets: list[str] = []
        for entry in raw_content:
            if isinstance(entry, dict):
                nested = entry.get("content")
                if isinstance(nested, dict) and isinstance(nested.get("text"), str):
                    snippets.append(nested["text"])
                elif isinstance(entry.get("text"), str):
                    snippets.append(entry["text"])
        content_text = "\n".join(s for s in snippets if s).strip()
    elif isinstance(raw_content, dict) and isinstance(raw_content.get("text"), str):
        content_text = raw_content["text"].strip()

    header = " ".join(summary_parts) if summary_parts else tool_name
    if content_text:
        return tool_name, f"{header}\n{content_text}"
    return tool_name, header


def _decode_offset_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    decoded = _decode_cursor(cursor)
    raw_offset = decoded.get("offset")
    if type(raw_offset) is not int or raw_offset < 0:
        raise CatalogError("invalid_cursor", "Invalid pagination cursor offset", status=400)
    return raw_offset


def _safe_canonical_path(path: str | Path) -> str:
    raw = str(path).strip()
    if not raw:
        return ""
    try:
        return str(Path(raw).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return _canonical_path(raw)


def _file_uri_to_path(raw: str) -> str:
    """Convert a ``file:///...`` URI (including Windows drives) or raw path to canonical path."""
    text = raw.strip()
    if not text:
        return ""
    if not text.lower().startswith("file:"):
        return _safe_canonical_path(text)

    parsed = urlsplit(text)
    decoded_path = unquote(parsed.path or "")
    netloc = unquote(parsed.netloc or "")

    if netloc and netloc.lower() != "localhost":
        if re.fullmatch(r"[A-Za-z]:", netloc):
            # Malformed URI such as file://C:/path -> treat netloc as drive letter.
            combined = f"{netloc}{decoded_path}"
        else:
            combined = f"//{netloc}{decoded_path}"
    else:
        combined = decoded_path[1:] if _WINDOWS_URI_DRIVE_RE.match(decoded_path) else decoded_path

    if not combined:
        return ""
    return _safe_canonical_path(combined)


def _parse_workspace_uris(raw: Any) -> list[str]:
    """Parse ``workspace_uris`` JSON array or string into deduplicated canonical paths."""
    candidates: list[str] = []
    if isinstance(raw, list):
        candidates = [item for item in raw if isinstance(item, str) and item.strip()]
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    candidates = [item for item in parsed if isinstance(item, str) and item.strip()]
                else:
                    candidates = [text]
            except ValueError:
                candidates = [text]
        else:
            candidates = [text]

    roots: list[str] = []
    seen_keys: set[str] = set()
    for candidate in candidates:
        normalized = _file_uri_to_path(candidate)
        if not normalized:
            continue
        key = _path_key(normalized)
        if key not in seen_keys:
            seen_keys.add(key)
            roots.append(normalized)
    return roots


def _decode_protobuf_varint(data: bytes, pos: int) -> tuple[int, int] | None:
    """Decode a base-128 protobuf varint starting at ``pos``."""
    value = 0
    shift = 0
    end = len(data)
    while pos < end and shift <= 63:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return value, pos
        shift += 7
    return None


def _extract_file_uri_from_protobuf(data: bytes, *, depth: int = 0) -> str | None:
    """Extract the first canonical path from any ``file://`` URI in a protobuf blob."""
    if not data or depth > 4:
        return None
    pos = 0
    end = len(data)
    while pos < end:
        decoded_tag = _decode_protobuf_varint(data, pos)
        if decoded_tag is None:
            return None
        tag, pos = decoded_tag
        wire_type = tag & 0x07
        if wire_type == 0:
            decoded_val = _decode_protobuf_varint(data, pos)
            if decoded_val is None:
                return None
            _, pos = decoded_val
        elif wire_type == 1:
            if pos + 8 > end:
                return None
            pos += 8
        elif wire_type == 2:
            decoded_len = _decode_protobuf_varint(data, pos)
            if decoded_len is None:
                return None
            length, pos = decoded_len
            if length < 0 or pos + length > end:
                return None
            chunk = data[pos : pos + length]
            pos += length
            if chunk:
                try:
                    text = chunk.decode("utf-8")
                except UnicodeDecodeError:
                    text = ""
                if (
                    text
                    and text.lower().startswith("file://")
                    and all(ord(ch) >= 0x20 for ch in text)
                ):
                    resolved = _file_uri_to_path(text)
                    if resolved:
                        return resolved
                nested = _extract_file_uri_from_protobuf(chunk, depth=depth + 1)
                if nested:
                    return nested
        elif wire_type == 5:
            if pos + 4 > end:
                return None
            pos += 4
        else:
            return None
    return None


def _strip_project_prefix(project_id: str) -> str:
    if project_id.startswith("cwd:"):
        return project_id[4:]
    return project_id


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_ARCHIVE_VALUES
    return False


# ----------------------------------------------------------------------------- ACP Replay Collector


@dataclass
class _ReplayBuilder:
    """Coalesces streamed ACP ``session/update`` notifications into CatalogMessage records."""

    messages: list[CatalogMessage] = field(default_factory=list)
    excluded: list[dict[str, Any]] = field(default_factory=list)
    _last_role: MessageRole | None = None
    _last_msg_id: str | None = None
    _tool_index: dict[str, int] = field(default_factory=dict)
    _tool_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    _thought_count: int = 0

    def ingest(self, update: dict[str, Any]) -> None:
        update_type = str(update.get("sessionUpdate") or "")
        if update_type in {"user_message_chunk", "agent_message_chunk"}:
            role: MessageRole = "user" if update_type == "user_message_chunk" else "assistant"
            raw_mid = update.get("messageId") or update.get("id")
            msg_id = str(raw_mid) if isinstance(raw_mid, str) and raw_mid else None
            ts = _to_epoch_seconds(update.get("timestamp") or update.get("createdAt"))
            parts = _extract_acp_chunk_parts(update)
            if not parts:
                return

            can_coalesce = (
                bool(self.messages)
                and self._last_role == role
                and self.messages[-1].role == role
                and (msg_id is None or self._last_msg_id is None or msg_id == self._last_msg_id)
            )
            if can_coalesce:
                target = self.messages[-1]
                for part in parts:
                    if (
                        part.type == "text"
                        and target.parts
                        and target.parts[-1].type == "text"
                        and target.parts[-1].text is not None
                        and part.text is not None
                    ):
                        target.parts[-1].text += part.text
                    else:
                        target.parts.append(part)
                if target.external_id is None and msg_id is not None:
                    target.external_id = msg_id
                if self._last_msg_id is None and msg_id is not None:
                    self._last_msg_id = msg_id
            else:
                self.messages.append(
                    CatalogMessage(
                        ordinal=len(self.messages),
                        external_id=msg_id,
                        role=role,
                        created_at=ts,
                        parts=parts,
                    )
                )
                self._last_role = role
                self._last_msg_id = msg_id
            return

        if update_type == "agent_thought_chunk":
            self._thought_count += 1
            return

        if update_type in {"tool_call", "tool_call_update"}:
            call_id = str(update.get("toolCallId") or update.get("id") or "")
            merged = dict(self._tool_meta.get(call_id, {})) if call_id else {}
            for key, val in update.items():
                if val is not None and val != "":
                    merged[key] = val
            if call_id:
                self._tool_meta[call_id] = merged
            tool_name, excerpt_text = _format_tool_excerpt(merged)
            ts = _to_epoch_seconds(merged.get("timestamp") or merged.get("createdAt"))
            part = CatalogMessagePart(
                type="tool_excerpt",
                text=excerpt_text,
                tool_name=tool_name,
            )
            if call_id and call_id in self._tool_index:
                existing_msg = self.messages[self._tool_index[call_id]]
                existing_msg.parts = [part]
                if ts is not None and existing_msg.created_at is None:
                    existing_msg.created_at = ts
            else:
                idx = len(self.messages)
                self.messages.append(
                    CatalogMessage(
                        ordinal=idx,
                        external_id=call_id or None,
                        role="note",
                        created_at=ts,
                        parts=[part],
                    )
                )
                if call_id:
                    self._tool_index[call_id] = idx
                self._last_role = "note"
                self._last_msg_id = call_id or None

    def finalize(self) -> tuple[list[CatalogMessage], list[dict[str, Any]]]:
        if self._thought_count > 0:
            self.excluded.append(
                {
                    "type": "agent_thought",
                    "count": self._thought_count,
                    "reason": "excluded_by_default",
                }
            )
        for idx, msg in enumerate(self.messages):
            msg.ordinal = idx
        return self.messages, self.excluded


# ----------------------------------------------------------------------------- Active ACP Turn


@dataclass
class _PendingPermission:
    request_id: str
    session_id: str
    turn_id: str
    tool_call: dict[str, Any]
    options: list[dict[str, Any]]
    created_at: float
    event: threading.Event = field(default_factory=threading.Event)
    resolved_option_id: str | None = None
    cancelled: bool = False
    denied_by_user: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "tool_call": dict(self.tool_call),
            "options": [dict(o) for o in self.options],
            "created_at": self.created_at,
        }


@dataclass
class _ActiveAcpTurn:
    turn_id: str
    session_id: str
    status: str = "running"
    assistant_chunks: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    error: BaseException | None = None
    done: threading.Event = field(default_factory=threading.Event)
    cond: threading.Condition = field(default_factory=threading.Condition)
    pending_permissions: dict[str, _PendingPermission] = field(default_factory=dict)
    unattended_permission_denied: bool = False
    cancelled: bool = False

    def cancel_pending_permissions(self) -> None:
        with self.cond:
            self.cancelled = True
            for perm in self.pending_permissions.values():
                perm.cancelled = True
                perm.event.set()
            self.cond.notify_all()

    def snapshot(self) -> CatalogTurnResult:
        with self.cond:
            text = "".join(self.assistant_chunks)
            return CatalogTurnResult(
                turn_id=self.turn_id,
                session_id=self.session_id,
                status=self.status,
                assistant_text=text if text else None,
                events=list(self.events),
            )


# ----------------------------------------------------------------------------- Stage 3: CLI Adapter


class AntigravityCliCatalogAdapter(HarnessCatalogAdapter):
    """Catalog & history adapter for Antigravity CLI (ACP JSON-RPC over NDJSON stdio)."""

    def __init__(
        self,
        executable: str,
        *,
        settings: dict[str, Any] | None = None,
        workspace_path: str | None = None,
        timeout: float = 30.0,
        client_factory: Callable[[list[str], str, dict[str, str]], AcpClient] | None = None,
        interactive_permissions: bool = False,
    ) -> None:
        cfg = dict(settings or {})
        cfg["client_variant"] = "cli"
        self._executable = executable
        self._settings = cfg
        canonical_ws = (
            _safe_canonical_path(workspace_path)
            if isinstance(workspace_path, str) and workspace_path.strip()
            else None
        )
        self._explicit_workspace_path: str | None = canonical_ws or None
        self._process_cwd: str = self._explicit_workspace_path or str(Path.cwd())
        self._timeout = timeout
        self._client_factory = client_factory
        self._store_id = antigravity_store_id(cfg)
        self._interactive_permissions: bool = bool(interactive_permissions)

        self._lock = threading.RLock()
        self._client: AcpClient | None = None
        self._agent_info: dict[str, Any] = {}
        self._agent_capabilities: dict[str, Any] = {}
        self._loaded_sessions: set[str] = set()
        self._session_cwds: dict[str, str] = {}
        self._session_config_options: dict[str, list[dict[str, Any]]] = {}

        self._listener_lock = threading.Lock()
        self._notification_listeners: list[Callable[[str, dict[str, Any]], None]] = []

        self._turns_lock = threading.Lock()
        self._active_turns: dict[str, _ActiveAcpTurn] = {}

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return "antigravity"

    def supports_conditional_archive(self) -> bool:
        return False

    def set_interactive_permissions(self, enabled: bool) -> None:
        with self._lock:
            self._interactive_permissions = bool(enabled)

    def pending_permissions(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._turns_lock:
            turns = list(self._active_turns.values())
        items: list[dict[str, Any]] = []
        for turn in turns:
            if session_id is not None and turn.session_id != session_id:
                continue
            with turn.cond:
                for perm in turn.pending_permissions.values():
                    if not perm.event.is_set():
                        items.append(perm.to_public_dict())
        return items

    def resolve_permission(
        self,
        session_id: str,
        request_id: str,
        *,
        decision: str | None = None,
        option_id: str | None = None,
    ) -> bool:
        req_key = str(request_id)
        with self._turns_lock:
            turns = [t for t in self._active_turns.values() if t.session_id == session_id]
        for turn in turns:
            with turn.cond:
                perm = turn.pending_permissions.get(req_key)
                if perm is None or perm.event.is_set():
                    continue
                chosen_opt: str | None = None
                cancelled = False
                denied_by_user = False

                if isinstance(option_id, str) and option_id.strip():
                    wanted = option_id.strip()
                    matched = next(
                        (opt for opt in perm.options if opt.get("optionId") == wanted),
                        None,
                    )
                    if matched is None:
                        raise CatalogError(
                            "invalid_permission_option",
                            f"Неизвестный вариант разрешения: '{wanted}'.",
                            status=422,
                        )
                    chosen_opt = wanted
                    kind = str(matched.get("kind") or "")
                    if kind in {"reject_once", "reject_always"}:
                        denied_by_user = True
                else:
                    norm_decision = str(decision or "").strip().lower()
                    if norm_decision in {"allow", "approve", "allow_once"}:
                        chosen_opt = _select_permission_option(
                            perm.options, ("allow_once", "allow_always")
                        )
                        if chosen_opt is None:
                            cancelled = True
                    elif norm_decision == "allow_always":
                        chosen_opt = _select_permission_option(
                            perm.options, ("allow_always", "allow_once")
                        )
                        if chosen_opt is None:
                            cancelled = True
                    elif norm_decision in {"deny", "reject", "reject_once"}:
                        denied_by_user = True
                        chosen_opt = _select_permission_option(
                            perm.options, ("reject_once", "reject_always")
                        )
                        if chosen_opt is None:
                            cancelled = True
                    elif norm_decision == "reject_always":
                        denied_by_user = True
                        chosen_opt = _select_permission_option(
                            perm.options, ("reject_always", "reject_once")
                        )
                        if chosen_opt is None:
                            cancelled = True
                    elif norm_decision == "cancel":
                        denied_by_user = True
                        cancelled = True
                    else:
                        raise CatalogError(
                            "invalid_permission_decision",
                            f"Неизвестное решение по разрешению: '{decision or ''}'.",
                            status=422,
                        )

                perm.resolved_option_id = chosen_opt
                perm.cancelled = cancelled
                perm.denied_by_user = denied_by_user
                perm.event.set()
                turn.cond.notify_all()
                return True
        return False

    def _find_active_turn_for_session(self, session_id: str) -> _ActiveAcpTurn | None:
        with self._turns_lock:
            candidates = [
                turn
                for turn in self._active_turns.values()
                if (not session_id or turn.session_id == session_id) and not turn.done.is_set()
            ]
        return candidates[-1] if candidates else None

    def _build_command(self) -> list[str]:
        try:
            return build_acp_command(self._executable, self._settings)
        except AppError as exc:
            raise CatalogUnavailableError(
                exc.code,
                exc.message,
                status=exc.status,
                details=exc.details,
            ) from exc

    def _dispatch_notification(self, method: str, params: dict[str, Any]) -> None:
        with self._listener_lock:
            listeners = list(self._notification_listeners)
        for listener in listeners:
            try:
                listener(method, params)
            except Exception:
                logger.warning(
                    "antigravity_cli_notification_listener_error method=%s",
                    method,
                )

    def _add_listener(self, listener: Callable[[str, dict[str, Any]], None]) -> None:
        with self._listener_lock:
            self._notification_listeners.append(listener)

    def _remove_listener(self, listener: Callable[[str, dict[str, Any]], None]) -> None:
        with self._listener_lock, contextlib.suppress(ValueError):
            self._notification_listeners.remove(listener)

    def _handle_server_request(self, req_id: Any, method: str, params: dict[str, Any]) -> Any:
        if method != "session/request_permission":
            raise AcpError(_JSON_RPC_METHOD_NOT_FOUND, f"Unsupported client method: {method}")
        session_id = str(params.get("sessionId") or "")
        req_key = str(req_id)
        raw_options = params.get("options")
        options = (
            [dict(opt) for opt in raw_options if isinstance(opt, dict)]
            if isinstance(raw_options, list)
            else []
        )
        raw_tool_call = params.get("toolCall") or params.get("tool_call")
        tool_call = dict(raw_tool_call) if isinstance(raw_tool_call, dict) else {}

        turn = self._find_active_turn_for_session(session_id)
        if turn is not None:
            with turn.cond:
                turn.events.append(
                    {
                        "type": "permission.requested",
                        "turn_id": turn.turn_id,
                        "session_id": session_id or turn.session_id,
                        "request_id": req_key,
                        "tool_call": tool_call,
                        "options": options,
                    }
                )
                turn.cond.notify_all()

        permission_mode = str(self._settings.get("permission_mode") or "default").strip()
        auto_approve = self._settings.get("auto_approve") is True
        if auto_approve and permission_mode != "plan":
            chosen = _select_permission_option(options, ("allow_once", "allow_always"))
            if turn is not None:
                with turn.cond:
                    turn.events.append(
                        {
                            "type": "permission.resolved",
                            "turn_id": turn.turn_id,
                            "session_id": session_id or turn.session_id,
                            "request_id": req_key,
                            "option_id": chosen,
                            "auto_approved": True,
                            "outcome": "selected" if chosen is not None else "cancelled",
                        }
                    )
                    turn.cond.notify_all()
            if chosen is not None:
                return {"outcome": {"outcome": "selected", "optionId": chosen}}
            return {"outcome": {"outcome": "cancelled"}}

        if self._interactive_permissions and turn is not None and not turn.done.is_set():
            pending = _PendingPermission(
                request_id=req_key,
                session_id=session_id or turn.session_id,
                turn_id=turn.turn_id,
                tool_call=tool_call,
                options=options,
                created_at=utc_now(),
            )
            with turn.cond:
                turn.pending_permissions[req_key] = pending
                turn.status = "waiting_permission"
                turn.cond.notify_all()

            while not pending.event.is_set() and not turn.done.is_set() and not turn.cancelled:
                pending.event.wait(timeout=0.05)

            with turn.cond:
                turn.pending_permissions.pop(req_key, None)
                if not turn.done.is_set() and not turn.pending_permissions:
                    turn.status = "running"
                if pending.denied_by_user:
                    turn.events.append(
                        {
                            "type": "permission.denied",
                            "turn_id": turn.turn_id,
                            "session_id": session_id or turn.session_id,
                            "request_id": req_key,
                            "tool_call": tool_call,
                            "option_id": pending.resolved_option_id,
                            "denied_by_user": True,
                        }
                    )
                outcome_kind = (
                    "cancelled"
                    if (
                        pending.cancelled
                        or not pending.resolved_option_id
                        or turn.cancelled
                        or turn.done.is_set()
                    )
                    else "selected"
                )
                turn.events.append(
                    {
                        "type": "permission.resolved",
                        "turn_id": turn.turn_id,
                        "session_id": session_id or turn.session_id,
                        "request_id": req_key,
                        "option_id": pending.resolved_option_id
                        if outcome_kind == "selected"
                        else None,
                        "auto_approved": False,
                        "denied_by_user": pending.denied_by_user,
                        "outcome": outcome_kind,
                    }
                )
                turn.cond.notify_all()

            if outcome_kind == "selected" and pending.resolved_option_id is not None:
                return {"outcome": {"outcome": "selected", "optionId": pending.resolved_option_id}}
            return {"outcome": {"outcome": "cancelled"}}

        # Non-interactive fail-closed fallback: refuse tool execution and mark turn explicitly.
        reject_opt = _select_permission_option(options, ("reject_once", "reject_always"))
        if turn is not None:
            with turn.cond:
                turn.unattended_permission_denied = True
                turn.events.append(
                    {
                        "type": "permission.denied",
                        "turn_id": turn.turn_id,
                        "session_id": session_id or turn.session_id,
                        "request_id": req_key,
                        "tool_call": tool_call,
                        "option_id": reject_opt,
                        "reason": "interactive_permission_unavailable",
                    }
                )
                turn.cond.notify_all()
        if reject_opt is not None:
            return {"outcome": {"outcome": "selected", "optionId": reject_opt}}
        return {"outcome": {"outcome": "cancelled"}}

    def _open_and_initialize_client(
        self,
        *,
        on_notification: Callable[[str, dict[str, Any]], None] | None = None,
        on_server_request: Callable[[Any, str, dict[str, Any]], Any] | None = None,
    ) -> tuple[AcpClient, dict[str, Any], dict[str, Any]]:
        argv = self._build_command()
        env = antigravity_environment()
        try:
            if self._client_factory is not None:
                client = self._client_factory(argv, self._process_cwd, env)
            else:
                client = AcpClient.open(argv, self._process_cwd, env)
        except OSError as exc:
            raise CatalogTransportError(
                "antigravity_launch_failed",
                "Failed to launch Antigravity CLI ACP process",
            ) from exc

        client.set_handlers(
            on_notification=on_notification,
            on_server_request=on_server_request or self._handle_server_request,
        )
        try:
            init_result = client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "agents_ide", "version": "0.1.0"},
                    "clientCapabilities": {},
                },
                timeout=self._timeout,
            )
        except (AcpError, OSError) as exc:
            client.close()
            raise CatalogTransportError(
                "antigravity_init_failed",
                f"Antigravity ACP initialize failed: {exc}",
            ) from exc

        if not isinstance(init_result, dict):
            client.close()
            raise CatalogTransportError(
                "antigravity_init_invalid",
                "Antigravity ACP initialize returned an invalid payload",
            )
        raw_info = init_result.get("agentInfo")
        raw_caps = init_result.get("agentCapabilities")
        agent_info = dict(raw_info) if isinstance(raw_info, dict) else {}
        agent_caps = dict(raw_caps) if isinstance(raw_caps, dict) else {}
        return client, agent_info, agent_caps

    def _ensure_connected(self) -> AcpClient:
        with self._lock:
            if self._client is not None and self._client.is_alive():
                return self._client
            if self._client is not None:
                with contextlib.suppress(Exception):
                    self._client.close()
                self._client = None
                self._loaded_sessions.clear()
            client, agent_info, agent_caps = self._open_and_initialize_client(
                on_notification=self._dispatch_notification,
                on_server_request=self._handle_server_request,
            )
            self._client = client
            self._agent_info = agent_info
            self._agent_capabilities = agent_caps
            return client

    def _supports_load_session(self, caps: dict[str, Any]) -> bool:
        if "loadSession" in caps:
            return bool(caps["loadSession"])
        if "load_session" in caps:
            return bool(caps["load_session"])
        sess_caps = caps.get("sessionCapabilities") or caps.get("session_capabilities")
        if isinstance(sess_caps, dict) and "load" in sess_caps:
            return sess_caps["load"] is not False
        # Default True if server didn't explicitly advertise loadSession=False.
        return True

    def _fetch_all_raw_sessions(
        self,
        *,
        client: AcpClient | None = None,
        cwd: str | None = None,
    ) -> list[dict[str, Any]]:
        active_client = client or self._ensure_connected()
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None

        for _ in range(_MAX_LIST_PAGES):
            params: dict[str, Any] = {}
            if cwd is not None:
                params["cwd"] = cwd
            if cursor is not None:
                params["cursor"] = cursor
            try:
                result = active_client.request("session/list", params, timeout=self._timeout)
            except AcpTimeoutError as exc:
                raise CatalogTransportError(
                    "antigravity_session_list_timeout",
                    "Antigravity ACP session/list timed out",
                ) from exc
            except AcpError as exc:
                if _is_acp_method_not_found(exc):
                    return collected
                raise CatalogTransportError(
                    "antigravity_session_list_failed",
                    f"Antigravity ACP session/list failed: {exc.message}",
                ) from exc

            if not isinstance(result, dict):
                break
            raw_list = result.get("sessions")
            if not isinstance(raw_list, list):
                raw_list = result.get("data")
            if isinstance(raw_list, list):
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    sid = str(item.get("sessionId") or item.get("id") or "").strip()
                    if not sid or sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                    collected.append(item)

            raw_next = result.get("nextCursor") or result.get("next_cursor")
            next_cursor = str(raw_next) if isinstance(raw_next, str) and raw_next else None
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return collected

    def _session_to_dto(
        self,
        raw: dict[str, Any],
        *,
        hidden_until_first_turn: bool = False,
    ) -> CatalogSession:
        sid = str(raw.get("sessionId") or raw.get("id") or "")
        raw_cwd = raw.get("cwd")
        cwd = (
            _safe_canonical_path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd.strip() else None
        )
        if sid and cwd:
            with self._lock:
                self._session_cwds[sid] = cwd
        title = str(raw.get("title") or raw.get("name") or sid)
        raw_msg_count = raw.get("messageCount")
        if raw_msg_count is None:
            raw_msg_count = raw.get("message_count")
        msg_count = raw_msg_count if type(raw_msg_count) is int else None
        meta: dict[str, Any] = {
            "client_variant": "cli",
            "resume_command": f"agy --resume {sid}",
        }
        if hidden_until_first_turn:
            meta["hidden_until_first_turn"] = True
        raw_meta = raw.get("_meta")
        if isinstance(raw_meta, dict):
            for key, val in raw_meta.items():
                if key not in meta and isinstance(val, (str, int, float, bool)):
                    meta[key] = val

        return CatalogSession(
            external_session_id=sid,
            external_project_id=f"cwd:{_path_key(cwd)}" if cwd else None,
            parent_session_id=None,
            session_kind="main",
            cwd=cwd,
            title=title,
            archived=False,
            created_at=_to_epoch_seconds(raw.get("createdAt") or raw.get("created_at")),
            updated_at=_to_epoch_seconds(raw.get("updatedAt") or raw.get("updated_at")),
            message_count=msg_count,
            version=None,
            metadata=meta,
        )

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        offset = _decode_offset_cursor(cursor)
        raw_sessions = self._fetch_all_raw_sessions()

        by_key: dict[str, str] = {}
        counts: dict[str, int] = {}
        for item in raw_sessions:
            raw_cwd = item.get("cwd")
            if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                continue
            canonical = _safe_canonical_path(raw_cwd)
            if not canonical:
                continue
            key = _path_key(canonical)
            by_key.setdefault(key, canonical)
            counts[key] = counts.get(key, 0) + 1

        all_paths = sorted(by_key.values(), key=_path_key)
        page_limit = max(1, min(limit, _MAX_PAGE_LIMIT))
        slice_paths = all_paths[offset : offset + page_limit]
        has_more = offset + page_limit < len(all_paths)

        projects = [
            CatalogProject(
                external_project_id=f"cwd:{_path_key(path)}",
                name=Path(path).name or path,
                canonical_path=path,
                roots=[path],
                source_kind="antigravity",
                store_id=self._store_id,
                metadata={
                    "origin": "derived_from_sessions",
                    "client_variant": "cli",
                    "session_count": counts.get(_path_key(path), 0),
                },
            )
            for path in slice_paths
        ]
        next_cursor = _encode_cursor({"offset": offset + len(projects)}) if has_more else None
        return CatalogPage(items=projects, next_cursor=next_cursor, has_more=has_more)

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        # Antigravity CLI ACP has no standalone project object; native_chats persists
        # an ide_only_until_first_message binding until the first session/turn.
        return None

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        if archived:
            return CatalogPage(items=[], next_cursor=None, has_more=False)

        offset = _decode_offset_cursor(cursor)
        filter_target: str | None = None
        if cwd is not None and cwd.strip():
            filter_target = cwd.strip()
        elif project_id is not None and project_id.strip():
            filter_target = _strip_project_prefix(project_id.strip())

        raw_sessions = self._fetch_all_raw_sessions(cwd=cwd if cwd and cwd.strip() else None)
        # Fallback if case-insensitive Windows path differs from the server's cwd filter.
        if not raw_sessions and cwd and cwd.strip():
            raw_sessions = self._fetch_all_raw_sessions(cwd=None)

        target_key = _path_key(filter_target) if filter_target else None
        filtered: list[CatalogSession] = []
        for raw in raw_sessions:
            dto = self._session_to_dto(raw)
            if target_key is not None and (not dto.cwd or _path_key(dto.cwd) != target_key):
                continue
            filtered.append(dto)

        page_limit = max(1, min(limit, _MAX_PAGE_LIMIT))
        page_items = filtered[offset : offset + page_limit]
        has_more = offset + page_limit < len(filtered)
        next_cursor = _encode_cursor({"offset": offset + len(page_items)}) if has_more else None
        return CatalogPage(items=page_items, next_cursor=next_cursor, has_more=has_more)

    def _lookup_session_cwd_from_store(self, session_id: str) -> str | None:
        """Strictly read-only lookup of a session's true project cwd from Antigravity's store.

        Checks ``conversation_summaries.db`` first, then ``conversations/<session_id>.db``
        (where 0-turn CLI sessions store their workspace URI in ``trajectory_metadata_blob``).
        Never creates or modifies any SQLite file.
        """
        sid = session_id.strip()
        if not sid:
            return None
        try:
            store_root = resolve_store_root(self._settings)
        except (AppError, OSError, ValueError):
            return None

        index_db = store_root / "conversation_summaries.db"
        if index_db.is_file():
            conn: sqlite3.Connection | None = None
            try:
                encoded = quote(index_db.resolve().as_posix(), safe="/:")
                conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=2.0)
                conn.execute("PRAGMA query_only = ON;")
                row = conn.execute(
                    "SELECT workspace_uris FROM conversation_summaries "
                    "WHERE conversation_id = ? LIMIT 1",
                    (sid,),
                ).fetchone()
                if row is not None:
                    roots = _parse_workspace_uris(row[0])
                    if roots:
                        return roots[0]
            except (sqlite3.Error, OSError):
                pass
            finally:
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()

        # 0-turn CLI sessions are not yet in conversation_summaries.db, but agy.exe
        # persists their workspace URI inside conversations/<session_id>.db.
        if "/" not in sid and "\\" not in sid and ".." not in sid:
            conv_dir = store_root / "conversations"
            conv_db = conv_dir / f"{sid}.db"
            try:
                is_safe_child = conv_db.is_file() and conv_db.resolve().parent == conv_dir.resolve()
            except OSError:
                is_safe_child = False
            if is_safe_child:
                conn = None
                try:
                    encoded = quote(conv_db.resolve().as_posix(), safe="/:")
                    conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=2.0)
                    conn.execute("PRAGMA query_only = ON;")
                    row = conn.execute(
                        "SELECT data FROM trajectory_metadata_blob WHERE id = 'main' LIMIT 1"
                    ).fetchone()
                    if row is None:
                        row = conn.execute(
                            "SELECT data FROM trajectory_metadata_blob LIMIT 1"
                        ).fetchone()
                    if row is not None and isinstance(row[0], (bytes, bytearray)):
                        extracted = _extract_file_uri_from_protobuf(bytes(row[0]))
                        if extracted:
                            return extracted
                except (sqlite3.Error, OSError):
                    pass
                finally:
                    if conn is not None:
                        with contextlib.suppress(sqlite3.Error):
                            conn.close()
        return None

    def _resolve_session_cwd(self, session_id: str, explicit_cwd: str | None = None) -> str:
        if isinstance(explicit_cwd, str) and explicit_cwd.strip():
            canonical = _safe_canonical_path(explicit_cwd)
            if canonical:
                return canonical
        with self._lock:
            cached = self._session_cwds.get(session_id)
        if cached:
            return cached
        from_store = self._lookup_session_cwd_from_store(session_id)
        if from_store:
            return from_store
        if self._explicit_workspace_path:
            return self._explicit_workspace_path
        raise CatalogError(
            "antigravity_session_cwd_unknown",
            "Не удалось определить рабочую папку сессии Antigravity; укажите папку проекта.",
            status=422,
        )

    def _probe_session_by_id(
        self,
        client: AcpClient,
        session_id: str,
        *,
        cwd: str | None = None,
        caps: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        effective_cwd = self._resolve_session_cwd(session_id, explicit_cwd=cwd)
        effective_caps = caps if caps is not None else self._agent_capabilities
        params = {"sessionId": session_id, "cwd": effective_cwd, "mcpServers": []}

        methods = (
            ("session/load", "session/resume")
            if self._supports_load_session(effective_caps)
            else ("session/resume", "session/load")
        )
        for idx, method in enumerate(methods):
            try:
                res = client.request(method, params, timeout=self._timeout)
                payload = dict(res) if isinstance(res, dict) else {}
                raw_res_cwd = payload.get("cwd")
                final_cwd = (
                    _safe_canonical_path(raw_res_cwd)
                    if isinstance(raw_res_cwd, str) and raw_res_cwd.strip()
                    else effective_cwd
                )
                with self._lock:
                    self._session_cwds[session_id] = final_cwd
                payload.setdefault("cwd", final_cwd)
                return payload
            except AcpError as exc:
                if _is_acp_not_found(exc):
                    return None
                if _is_acp_method_not_found(exc) and idx + 1 < len(methods):
                    continue
                raise CatalogTransportError(
                    "antigravity_session_lookup_failed",
                    f"Antigravity ACP {method} failed: {exc.message}",
                ) from exc
        return None

    def get_session(self, session_id: str) -> CatalogSession | None:
        client = self._ensure_connected()
        raw_sessions = self._fetch_all_raw_sessions(client=client)
        for raw in raw_sessions:
            if str(raw.get("sessionId") or raw.get("id") or "") == session_id:
                return self._session_to_dto(raw)

        # Stage 0 quirk: agy.exe hides 0-turn sessions from session/list, so verify
        # explicit existence via session/load / session/resume.
        probed = self._probe_session_by_id(client, session_id)
        if probed is None:
            return None

        with self._lock:
            self._loaded_sessions.add(session_id)
            known_cwd = self._session_cwds.get(session_id)
            config_opts = probed.get("configOptions")
            if isinstance(config_opts, list):
                self._session_config_options[session_id] = [
                    o for o in config_opts if isinstance(o, dict)
                ]

        resolved_cwd = (
            _safe_canonical_path(str(probed["cwd"]))
            if isinstance(probed.get("cwd"), str) and probed["cwd"].strip()
            else known_cwd
        )
        if not resolved_cwd:
            resolved_cwd = self._resolve_session_cwd(session_id)
        with self._lock:
            self._session_cwds[session_id] = resolved_cwd

        raw_stub: dict[str, Any] = {
            "sessionId": session_id,
            "cwd": resolved_cwd,
            "title": probed.get("title") or session_id,
            "createdAt": probed.get("createdAt"),
            "updatedAt": probed.get("updatedAt"),
        }
        return self._session_to_dto(raw_stub, hidden_until_first_turn=True)

    def _load_session_messages_with_client(
        self,
        client: AcpClient,
        caps: dict[str, Any],
        session_id: str,
        *,
        cwd: str | None = None,
        use_adapter_dispatcher: bool = True,
    ) -> tuple[list[CatalogMessage], list[dict[str, Any]], dict[str, Any]]:
        effective_cwd = self._resolve_session_cwd(session_id, explicit_cwd=cwd)
        params = {"sessionId": session_id, "cwd": effective_cwd, "mcpServers": []}
        warnings: list[dict[str, Any]] = []

        if not self._supports_load_session(caps):
            # Verify session still exists via session/resume before emitting limited_export.
            try:
                res = client.request("session/resume", params, timeout=self._timeout)
            except AcpError as exc:
                if _is_acp_not_found(exc):
                    raise CatalogNotFoundError(
                        "antigravity_session_not_found",
                        "Antigravity session not found",
                    ) from exc
                raise CatalogTransportError(
                    "antigravity_session_resume_failed",
                    f"Antigravity ACP session/resume failed: {exc.message}",
                ) from exc
            with self._lock:
                self._session_cwds[session_id] = effective_cwd
            warnings.append(
                {
                    "code": "limited_export",
                    "reason": "load_session_unsupported",
                    "message": (
                        "Antigravity ACP server does not advertise loadSession capability; "
                        "history replay is unavailable."
                    ),
                }
            )
            return [], warnings, dict(res) if isinstance(res, dict) else {}

        builder = _ReplayBuilder()

        def _capture(method: str, notif_params: dict[str, Any]) -> None:
            if method != "session/update":
                return
            if notif_params.get("sessionId") != session_id:
                return
            update = notif_params.get("update")
            if isinstance(update, dict):
                builder.ingest(update)

        if use_adapter_dispatcher:
            self._add_listener(_capture)
        else:
            client.set_handlers(
                on_notification=_capture,
                on_server_request=self._handle_server_request,
            )

        try:
            res = client.request("session/load", params, timeout=self._timeout)
        except AcpError as exc:
            if _is_acp_not_found(exc):
                raise CatalogNotFoundError(
                    "antigravity_session_not_found",
                    "Antigravity session not found",
                ) from exc
            if _is_acp_method_not_found(exc):
                # Fallback to session/resume and emit explicit limited_export warning.
                try:
                    resume_res = client.request("session/resume", params, timeout=self._timeout)
                except AcpError as resume_exc:
                    if _is_acp_not_found(resume_exc):
                        raise CatalogNotFoundError(
                            "antigravity_session_not_found",
                            "Antigravity session not found",
                        ) from resume_exc
                    raise CatalogTransportError(
                        "antigravity_session_load_failed",
                        f"Antigravity ACP session/load failed: {exc.message}",
                    ) from exc
                with self._lock:
                    self._session_cwds[session_id] = effective_cwd
                warnings.append(
                    {
                        "code": "limited_export",
                        "reason": "session_load_unsupported",
                        "message": (
                            "Antigravity ACP server rejected session/load; history replay "
                            "is unavailable."
                        ),
                    }
                )
                return [], warnings, dict(resume_res) if isinstance(resume_res, dict) else {}
            raise CatalogTransportError(
                "antigravity_session_load_failed",
                f"Antigravity ACP session/load failed: {exc.message}",
            ) from exc
        finally:
            if use_adapter_dispatcher:
                self._remove_listener(_capture)
            else:
                client.set_handlers(
                    on_notification=None,
                    on_server_request=self._handle_server_request,
                )

        with self._lock:
            self._session_cwds[session_id] = effective_cwd
        messages, excluded = builder.finalize()
        if isinstance(res, dict) and res.get("truncated") is True:
            warnings.append(
                {
                    "code": "limited_export",
                    "reason": "replay_truncated",
                    "message": "Antigravity ACP session/load replay was truncated by the server.",
                }
            )
        return messages, [*excluded, *warnings], dict(res) if isinstance(res, dict) else {}

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        offset = _decode_offset_cursor(cursor)
        client = self._ensure_connected()
        messages, _, _ = self._load_session_messages_with_client(
            client,
            self._agent_capabilities,
            session_id,
        )
        with self._lock:
            self._loaded_sessions.add(session_id)
        page_limit = max(1, min(limit, _MAX_PAGE_LIMIT))
        page_items = messages[offset : offset + page_limit]
        has_more = offset + page_limit < len(messages)
        next_cursor = _encode_cursor({"offset": offset + len(page_items)}) if has_more else None
        return CatalogPage(items=page_items, next_cursor=next_cursor, has_more=has_more)

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        client = self._ensure_connected()
        session = self.get_session(session_id)
        if session is None:
            raise CatalogNotFoundError(
                "antigravity_session_not_found",
                "Antigravity session not found",
            )
        messages, warnings_and_excluded, _ = self._load_session_messages_with_client(
            client,
            self._agent_capabilities,
            session_id,
            cwd=session.cwd,
        )
        with self._lock:
            self._loaded_sessions.add(session_id)
        if max_pages > 0 and len(messages) > max_pages * _MAX_PAGE_LIMIT:
            raise CatalogError(
                "pagination_limit",
                "Antigravity history exceeded page limit",
                status=422,
            )
        return session, messages, warnings_and_excluded

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        client = self._ensure_connected()
        canonical_cwd = _safe_canonical_path(cwd) or cwd
        try:
            result = client.request(
                "session/new",
                {"cwd": canonical_cwd, "mcpServers": []},
                timeout=self._timeout,
            )
        except AcpError as exc:
            raise CatalogTransportError(
                "antigravity_session_new_failed",
                f"Antigravity ACP session/new failed: {exc.message}",
            ) from exc

        if not isinstance(result, dict):
            raise CatalogTransportError(
                "antigravity_invalid_session",
                "Antigravity ACP session/new returned an invalid payload",
            )
        sid = str(result.get("sessionId") or result.get("id") or "").strip()
        if not sid:
            raise CatalogTransportError(
                "antigravity_invalid_session",
                "Antigravity ACP session/new missing sessionId",
            )

        with self._lock:
            self._loaded_sessions.add(sid)
            self._session_cwds[sid] = canonical_cwd
            config_opts = result.get("configOptions")
            if isinstance(config_opts, list):
                self._session_config_options[sid] = [o for o in config_opts if isinstance(o, dict)]

        self._apply_permission_mode(client, sid)

        now = utc_now()
        return CatalogSession(
            external_session_id=sid,
            external_project_id=project_id or f"cwd:{_path_key(canonical_cwd)}",
            parent_session_id=None,
            session_kind="main",
            cwd=canonical_cwd,
            title=title or sid,
            archived=False,
            created_at=now,
            updated_at=now,
            message_count=0,
            version=None,
            metadata={
                "client_variant": "cli",
                "hidden_until_first_turn": True,
                "resume_command": f"agy --resume {sid}",
            },
        )

    def _ensure_session_loaded(self, client: AcpClient, session_id: str) -> None:
        with self._lock:
            if session_id in self._loaded_sessions:
                return
            known_cwd = self._session_cwds.get(session_id)
        probed = self._probe_session_by_id(client, session_id, cwd=known_cwd)
        if probed is None:
            raise CatalogNotFoundError(
                "antigravity_session_not_found",
                "Antigravity session not found",
            )
        with self._lock:
            self._loaded_sessions.add(session_id)
            config_opts = probed.get("configOptions")
            if isinstance(config_opts, list):
                self._session_config_options[session_id] = [
                    o for o in config_opts if isinstance(o, dict)
                ]

    def _apply_permission_mode(self, client: AcpClient, session_id: str) -> None:
        mode = str(self._settings.get("permission_mode") or "default").strip()
        if mode not in {"default", "accept-edits", "plan"}:
            return
        try:
            client.request(
                "session/set_mode",
                {"sessionId": session_id, "modeId": mode},
                timeout=self._timeout,
            )
        except (AcpTimeoutError, AcpTransportError) as exc:
            raise CatalogTransportError(
                "antigravity_set_mode_transport_error",
                f"Сбой связи при применении режима Antigravity '{mode}': {exc.message}",
            ) from exc
        except AcpError as exc:
            if _is_acp_method_not_found(exc) and mode == "default":
                return
            raise CatalogError(
                "antigravity_set_mode_failed",
                f"Не удалось применить режим Antigravity '{mode}': {exc.message}",
                status=422,
            ) from exc

    def _apply_requested_model(self, client: AcpClient, session_id: str, model: str) -> None:
        with self._lock:
            config_opts = list(self._session_config_options.get(session_id, []))
        model_config_id = _find_model_config_id(config_opts)
        if model_config_id is not None:
            try:
                client.request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": model_config_id, "value": model},
                    timeout=self._timeout,
                )
                return
            except (AcpTimeoutError, AcpTransportError) as exc:
                raise CatalogTransportError(
                    "antigravity_model_selection_transport_error",
                    f"Сбой связи при выборе модели Antigravity '{model}': {exc.message}",
                ) from exc
            except AcpError as exc:
                if not _is_acp_method_not_found(exc):
                    raise CatalogError(
                        "antigravity_model_selection_failed",
                        f"Модель '{model}' отклонена клиентом Antigravity: {exc.message}",
                        status=422,
                    ) from exc

        try:
            client.request(
                "session/set_model",
                {"sessionId": session_id, "modelId": model},
                timeout=self._timeout,
            )
        except (AcpTimeoutError, AcpTransportError) as exc:
            raise CatalogTransportError(
                "antigravity_model_selection_transport_error",
                f"Сбой связи при выборе модели Antigravity '{model}': {exc.message}",
            ) from exc
        except AcpError as exc:
            if _is_acp_method_not_found(exc):
                raise CatalogUnsupportedError(
                    "antigravity_model_selection_unsupported",
                    f"Клиент Antigravity не поддерживает выбор модели '{model}'.",
                ) from exc
            raise CatalogError(
                "antigravity_model_selection_failed",
                f"Модель '{model}' отклонена клиентом Antigravity: {exc.message}",
                status=422,
            ) from exc

    def start_turn(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
    ) -> tuple[str, set[str], Any, CatalogTurnResult | None]:
        """Dispatch an ACP ``session/prompt`` on a worker thread without blocking HTTP."""
        client = self._ensure_connected()
        self._ensure_session_loaded(client, session_id)
        self._apply_permission_mode(client, session_id)
        if model and model.strip():
            self._apply_requested_model(client, session_id, model.strip())

        turn_id = new_id()
        turn = _ActiveAcpTurn(
            turn_id=turn_id,
            session_id=session_id,
            events=[{"type": "turn.started", "turn_id": turn_id}],
        )
        with self._turns_lock:
            self._active_turns[turn_id] = turn

        def _worker() -> None:
            def _on_update(method: str, params: dict[str, Any]) -> None:
                if method != "session/update":
                    return
                if params.get("sessionId") != session_id:
                    return
                update = params.get("update")
                if not isinstance(update, dict):
                    return
                utype = str(update.get("sessionUpdate") or "")
                with turn.cond:
                    if utype == "agent_message_chunk":
                        delta = _extract_acp_chunk_text(update)
                        if delta:
                            turn.assistant_chunks.append(delta)
                            turn.events.append(
                                {
                                    "type": "message.assistant_delta",
                                    "turn_id": turn_id,
                                    "bytes": len(delta.encode("utf-8")),
                                }
                            )
                            turn.cond.notify_all()
                    elif utype in {"tool_call", "tool_call_update"}:
                        turn.events.append(
                            {
                                "type": "agent.tool_call",
                                "turn_id": turn_id,
                                "tool_call_id": update.get("toolCallId") or update.get("id"),
                                "status": update.get("status"),
                            }
                        )
                        turn.cond.notify_all()

            self._add_listener(_on_update)
            try:
                result = client.request(
                    "session/prompt",
                    {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": text}],
                    },
                    timeout=None,
                )
                stop_reason = (
                    str(result.get("stopReason") or "end_turn")
                    if isinstance(result, dict)
                    else "end_turn"
                )
                with turn.cond:
                    if not turn.assistant_chunks and isinstance(result, dict):
                        fallback_text = _extract_acp_chunk_text(result)
                        if fallback_text:
                            turn.assistant_chunks.append(fallback_text)
                    if stop_reason.lower() in {"cancelled", "canceled", "error", "failed"}:
                        turn.status = "failed"
                        turn.events.append(
                            {
                                "type": "turn.failed",
                                "turn_id": turn_id,
                                "status": "failed",
                                "stop_reason": stop_reason,
                            }
                        )
                    elif turn.unattended_permission_denied:
                        turn.status = "permission_denied"
                        turn.events.append(
                            {
                                "type": "turn.permission_denied",
                                "turn_id": turn_id,
                                "status": "permission_denied",
                                "stop_reason": stop_reason,
                                "reason": "interactive_permission_unavailable",
                            }
                        )
                    else:
                        turn.status = "completed"
                        turn.events.append(
                            {
                                "type": "turn.completed",
                                "turn_id": turn_id,
                                "status": "completed",
                                "stop_reason": stop_reason,
                            }
                        )
                    turn.done.set()
                    turn.cond.notify_all()
            except BaseException as exc:
                with turn.cond:
                    turn.status = "failed"
                    turn.error = exc
                    err_event: dict[str, Any] = {
                        "type": "turn.failed",
                        "turn_id": turn_id,
                        "status": "failed",
                        "error_type": type(exc).__name__,
                    }
                    if isinstance(exc, AcpError) and exc.code is not None:
                        err_event["error_code"] = exc.code
                    turn.events.append(err_event)
                    turn.done.set()
                    turn.cond.notify_all()
            finally:
                turn.cancel_pending_permissions()
                self._remove_listener(_on_update)

        worker = threading.Thread(
            target=_worker,
            name=f"agy-catalog-turn-{turn_id[:8]}",
            daemon=True,
        )
        worker.start()
        return turn_id, set(), None, None

    def wait_for_turn_completion(
        self,
        *,
        session_id: str,
        turn_id: str,
        baseline_ids: set[str] | None = None,
        baseline_idle: Any = None,
        timeout: float | None = None,
        on_progress: Callable[[CatalogTurnResult], None] | None = None,
        stop_event: threading.Event | None = None,
        fail_on_timeout: bool = False,
    ) -> CatalogTurnResult:
        """Wait for an active ACP prompt turn to complete, fail, be interrupted, or time out."""
        del baseline_ids, baseline_idle
        with self._turns_lock:
            turn = self._active_turns.get(turn_id)
        if turn is None or turn.session_id != session_id:
            raise CatalogNotFoundError("antigravity_turn_not_found", "Antigravity turn not found")

        deadline: float | None = (
            (time.monotonic() + max(0.0, timeout)) if timeout is not None else None
        )
        last_sig: tuple[str, int, int, int] = ("", -1, -1, -1)

        while True:
            if stop_event is not None and stop_event.is_set():
                turn.cancel_pending_permissions()
                with contextlib.suppress(AcpError, OSError):
                    client = self._client
                    if client is not None and client.is_alive():
                        client.notify("session/cancel", {"sessionId": session_id})
                snap = turn.snapshot()
                interrupted = CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="failed",
                    assistant_text=snap.assistant_text,
                    events=[
                        *snap.events,
                        {
                            "type": "turn.failed",
                            "turn_id": turn_id,
                            "status": "failed",
                            "reason": "interrupted",
                        },
                    ],
                )
                with self._turns_lock:
                    self._active_turns.pop(turn_id, None)
                if on_progress is not None:
                    on_progress(interrupted)
                return interrupted

            snap = turn.snapshot()
            if turn.done.is_set():
                with self._turns_lock:
                    self._active_turns.pop(turn_id, None)
                if on_progress is not None:
                    on_progress(snap)
                return snap

            pending_count = len(self.pending_permissions(session_id))
            sig = (snap.status, len(snap.events), len(snap.assistant_text or ""), pending_count)
            if on_progress is not None and sig != last_sig:
                last_sig = sig
                on_progress(snap)

            waiting_for_user = snap.status == "waiting_permission"
            if deadline is not None:
                now_mono = time.monotonic()
                remaining = deadline - now_mono
                if remaining <= 0:
                    if waiting_for_user and fail_on_timeout:
                        # Do not kill or time out a background turn waiting on user approval.
                        deadline = now_mono + 0.5
                        remaining = 0.5
                    elif fail_on_timeout:
                        turn.cancel_pending_permissions()
                        with contextlib.suppress(AcpError, OSError):
                            client = self._client
                            if client is not None and client.is_alive():
                                client.notify("session/cancel", {"sessionId": session_id})
                        timed_out = CatalogTurnResult(
                            turn_id=turn_id,
                            session_id=session_id,
                            status="failed",
                            assistant_text=snap.assistant_text,
                            events=[
                                *snap.events,
                                {
                                    "type": "turn.failed",
                                    "turn_id": turn_id,
                                    "status": "failed",
                                    "reason": "turn_wait_timeout",
                                },
                            ],
                        )
                        with self._turns_lock:
                            self._active_turns.pop(turn_id, None)
                        if on_progress is not None:
                            on_progress(timed_out)
                        return timed_out
                    else:
                        return snap
                wait_slice = min(0.05, max(0.001, remaining))
            else:
                wait_slice = 0.05

            before_wait = time.monotonic()
            with turn.cond:
                if not turn.done.is_set():
                    turn.cond.wait(timeout=wait_slice)
            if waiting_for_user and fail_on_timeout and deadline is not None:
                deadline += max(0.0, time.monotonic() - before_wait)

    def send_turn(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
        wait_for_completion: bool = True,
        on_progress: Callable[[CatalogTurnResult], None] | None = None,
        turn_timeout: float | None = None,
    ) -> CatalogTurnResult:
        turn_id, baseline_ids, baseline_idle, immediate = self.start_turn(
            session_id, text, model=model
        )
        if immediate is not None:
            if on_progress is not None:
                on_progress(immediate)
            return immediate
        if not wait_for_completion:
            running = CatalogTurnResult(
                turn_id=turn_id,
                session_id=session_id,
                status="running",
                assistant_text=None,
                events=[{"type": "turn.started", "turn_id": turn_id}],
            )
            if on_progress is not None:
                on_progress(running)
            return running
        return self.wait_for_turn_completion(
            session_id=session_id,
            turn_id=turn_id,
            baseline_ids=baseline_ids,
            baseline_idle=baseline_idle,
            timeout=turn_timeout,
            on_progress=on_progress,
            fail_on_timeout=turn_timeout is not None,
        )

    def import_transcript(
        self,
        *,
        cwd: str,
        title: str,
        messages: list[CatalogImportMessage],
        marker: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        conflict_resolution: str = "suffix",
    ) -> CatalogImportResult:
        raise CatalogUnsupportedError(
            "antigravity_full_import_unsupported",
            "Antigravity CLI ACP does not support full transcript import",
        )

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        raise CatalogUnsupportedError(
            "antigravity_context_handoff_unsupported",
            "Antigravity CLI ACP does not support model-free context handoff",
        )

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        """Open a fresh separate ACP process to verify persistence across restarts."""
        fresh_client, _, fresh_caps = self._open_and_initialize_client()
        mismatches: list[str] = []
        actual_cwd: str | None = None
        actual_messages: list[CatalogMessage] = []
        visible_in_listing = False

        try:
            listed = self._fetch_all_raw_sessions(client=fresh_client)
            for item in listed:
                if str(item.get("sessionId") or item.get("id") or "") == session_id:
                    visible_in_listing = True
                    raw_cwd = item.get("cwd")
                    if isinstance(raw_cwd, str) and raw_cwd.strip():
                        actual_cwd = _safe_canonical_path(raw_cwd)
                    break

            lookup_cwd = actual_cwd or expected_cwd or self._session_cwds.get(session_id)
            try:
                actual_messages, _, load_meta = self._load_session_messages_with_client(
                    fresh_client,
                    fresh_caps,
                    session_id,
                    cwd=lookup_cwd,
                    use_adapter_dispatcher=False,
                )
            except CatalogNotFoundError:
                return CatalogVerificationResult(
                    passed=False,
                    target_session_id=session_id,
                    target_cwd=None,
                    actual_count=0,
                    expected_count=len(expected_messages),
                    mismatches=["session_not_found"],
                    visible_in_listing=False,
                    checked_via_separate_connection=True,
                )

            if actual_cwd is None:
                meta_cwd = load_meta.get("cwd")
                if isinstance(meta_cwd, str) and meta_cwd.strip():
                    actual_cwd = _safe_canonical_path(meta_cwd)
                elif lookup_cwd:
                    actual_cwd = _safe_canonical_path(lookup_cwd)

            if expected_cwd and actual_cwd and _path_key(actual_cwd) != _path_key(expected_cwd):
                mismatches.append("cwd_mismatch")

            if mode != "first_message_draft" and expected_messages:
                mismatches.extend(_compare_messages(expected_messages, actual_messages))
        finally:
            fresh_client.close()

        return CatalogVerificationResult(
            passed=len(mismatches) == 0,
            target_session_id=session_id,
            target_cwd=actual_cwd,
            actual_count=len(actual_messages),
            expected_count=len(expected_messages),
            mismatches=mismatches,
            visible_in_listing=visible_in_listing,
            checked_via_separate_connection=True,
        )

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        # ACP session/new has no custom marker storage; reconciliation uses persisted
        # target_session_id + draft_text_sha256.
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        # ACP has no fork/child session hierarchy.
        return [], True

    def check_activity(self, session_id: str) -> CatalogActivity:
        with self._turns_lock:
            turns = [
                turn
                for turn in self._active_turns.values()
                if turn.session_id == session_id and not turn.done.is_set()
            ]
        is_active = bool(turns)
        has_open_approval = False
        for turn in turns:
            with turn.cond:
                if any(not p.event.is_set() for p in turn.pending_permissions.values()):
                    has_open_approval = True
                    break
        return CatalogActivity(
            active=is_active,
            has_open_approval=has_open_approval,
            reason=(
                "waiting_permission"
                if has_open_approval
                else ("turn_in_progress" if is_active else None)
            ),
            known=True,
        )

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        raise CatalogUnsupportedError(
            "antigravity_archive_unsupported",
            "Antigravity CLI ACP does not support archiving sessions",
        )

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        raise CatalogUnsupportedError(
            "antigravity_archive_unsupported",
            "Antigravity CLI ACP does not support unarchiving sessions",
        )

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
            self._loaded_sessions.clear()
        with self._turns_lock:
            turns = list(self._active_turns.values())
            self._active_turns.clear()
        for turn in turns:
            turn.cancel_pending_permissions()
            with turn.cond:
                if not turn.done.is_set():
                    turn.status = "failed"
                    turn.events.append(
                        {
                            "type": "turn.failed",
                            "turn_id": turn.turn_id,
                            "status": "failed",
                            "reason": "adapter_closed",
                        }
                    )
                    turn.done.set()
                    turn.cond.notify_all()
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()


# ----------------------------------------------------------------------------- Stage 5: App Adapter


@dataclass
class _AppIndexSchema:
    valid: bool
    user_version: int | None
    summary_columns: frozenset[str] = field(default_factory=frozenset)
    has_parents_table: bool = False
    has_fts_table: bool = False
    fts_has_archived: bool = False


class AntigravityAppCatalogAdapter(HarnessCatalogAdapter):
    """Experimental Antigravity App catalog adapter (read-only SQLite + optional agentapi)."""

    def __init__(
        self,
        executable: str | None = None,
        *,
        settings: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> None:
        cfg = dict(settings or {})
        cfg["client_variant"] = "app"
        self._executable = executable
        self._settings = cfg
        self._timeout = timeout
        self._store_root = resolve_store_root(cfg)
        self._index_db_path = self._store_root / "conversation_summaries.db"
        self._conversations_dir = self._store_root / "conversations"
        self._store_id = antigravity_store_id(cfg)
        self._lock = threading.RLock()
        self._diagnostics: list[dict[str, Any]] = []

    @property
    def diagnostics(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._diagnostics]

    def _record_diagnostic(self, entry: dict[str, Any]) -> None:
        with self._lock:
            code = entry.get("code")
            if not any(existing.get("code") == code for existing in self._diagnostics):
                self._diagnostics.append(entry)

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return "antigravity"

    def supports_conditional_archive(self) -> bool:
        return False

    def _open_readonly_db(self, path: Path) -> sqlite3.Connection:
        """Open a SQLite database strictly read-only without creating or mutating any file."""
        if not path.is_file():
            raise FileNotFoundError(str(path))
        encoded = quote(path.resolve().as_posix(), safe="/:")
        uri = f"file:{encoded}?mode=ro"

        last_exc: sqlite3.OperationalError | None = None
        for attempt in range(_SQLITE_READ_RETRIES):
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=5.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                return conn
            except sqlite3.OperationalError as exc:
                last_exc = exc
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt + 1 < _SQLITE_READ_RETRIES:
                    time.sleep(_SQLITE_RETRY_BASE_SECONDS * (attempt + 1))
                    continue
                raise CatalogTransportError(
                    "antigravity_app_db_locked"
                    if "locked" in msg or "busy" in msg
                    else "antigravity_app_db_error",
                    f"Failed to open Antigravity App SQLite database read-only: {exc}",
                ) from exc
        raise CatalogTransportError(
            "antigravity_app_db_locked",
            f"Antigravity App SQLite database is locked: {last_exc}",
        )

    def _inspect_index_schema(self, conn: sqlite3.Connection) -> _AppIndexSchema:
        ver_row = conn.execute("PRAGMA user_version").fetchone()
        user_version = int(ver_row[0]) if ver_row is not None else 0
        if user_version != APP_INDEX_SUPPORTED_USER_VERSION:
            self._record_diagnostic(
                {
                    "code": "schema_version_mismatch",
                    "expected_user_version": APP_INDEX_SUPPORTED_USER_VERSION,
                    "actual_user_version": user_version,
                    "message": (
                        f"Unsupported Antigravity App conversation_summaries.db "
                        f"user_version={user_version} "
                        f"(supported: {APP_INDEX_SUPPORTED_USER_VERSION})."
                    ),
                }
            )
            return _AppIndexSchema(valid=False, user_version=user_version)

        table_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
        tables = {str(r[0]) for r in table_rows}
        if "conversation_summaries" not in tables:
            self._record_diagnostic(
                {
                    "code": "schema_table_missing",
                    "table": "conversation_summaries",
                    "message": (
                        "Antigravity App index missing required conversation_summaries table."
                    ),
                }
            )
            return _AppIndexSchema(valid=False, user_version=user_version)

        col_rows = conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
        cols = frozenset(str(r[1]) for r in col_rows)
        missing_cols = _REQUIRED_APP_SUMMARY_COLUMNS - cols
        if missing_cols:
            self._record_diagnostic(
                {
                    "code": "schema_columns_missing",
                    "missing_columns": sorted(missing_cols),
                    "message": (
                        "Antigravity App conversation_summaries missing required columns: "
                        + ", ".join(sorted(missing_cols))
                    ),
                }
            )
            return _AppIndexSchema(valid=False, user_version=user_version, summary_columns=cols)

        has_parents = "conversation_parents" in tables
        has_fts = "conversations_fts" in tables
        fts_has_archived = False
        if has_fts:
            try:
                fts_cols = {
                    str(r[1])
                    for r in conn.execute("PRAGMA table_info(conversations_fts)").fetchall()
                }
                fts_has_archived = "archived" in fts_cols and "conversation_id" in fts_cols
            except sqlite3.OperationalError:
                has_fts = False

        return _AppIndexSchema(
            valid=True,
            user_version=user_version,
            summary_columns=cols,
            has_parents_table=has_parents,
            has_fts_table=has_fts,
            fts_has_archived=fts_has_archived,
        )

    def _load_parents_map(
        self, conn: sqlite3.Connection, schema: _AppIndexSchema
    ) -> dict[str, str]:
        if not schema.has_parents_table:
            return {}
        try:
            rows = conn.execute(
                "SELECT conversation_id, parent_id FROM conversation_parents"
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        result: dict[str, str] = {}
        for row in rows:
            cid = str(row[0] or "").strip()
            pid = str(row[1] or "").strip()
            if cid and pid:
                result[cid] = pid
        return result

    def _load_archived_map(
        self, conn: sqlite3.Connection, schema: _AppIndexSchema
    ) -> dict[str, bool]:
        if not schema.has_fts_table or not schema.fts_has_archived:
            return {}
        try:
            rows = conn.execute(
                "SELECT conversation_id, archived FROM conversations_fts"
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        archived_map: dict[str, bool] = {}
        for row in rows:
            cid = str(row[0] or "").strip()
            if not cid:
                continue
            if _is_truthy_flag(row[1]):
                archived_map[cid] = True
            else:
                archived_map.setdefault(cid, False)
        return archived_map

    def _select_summary_columns_sql(self, schema: _AppIndexSchema) -> str:
        desired = (
            "conversation_id",
            "title",
            "preview",
            "step_count",
            "last_modified_time",
            "workspace_uris",
            "status",
            "source",
            "project_id",
            "agent_name",
            "parent_conversation_id",
            "nesting_depth",
            "not_fully_idle",
            "killed",
            "last_user_input_time",
            "group_id",
        )
        present = [col for col in desired if col in schema.summary_columns]
        return ", ".join(present)

    def _row_to_session(
        self,
        row: sqlite3.Row,
        *,
        schema: _AppIndexSchema,
        parents_map: dict[str, str],
        archived_map: dict[str, bool],
    ) -> CatalogSession:
        keys = set(row.keys())

        def _get(col: str, default: Any = None) -> Any:
            return row[col] if col in keys else default

        cid = str(_get("conversation_id") or "").strip()
        title = str(_get("title") or "").strip() or cid
        roots = _parse_workspace_uris(_get("workspace_uris"))
        primary_cwd = roots[0] if roots else None

        native_project_id = str(_get("project_id") or "").strip() or None
        ext_project_id = native_project_id or (
            f"cwd:{_path_key(primary_cwd)}" if primary_cwd else None
        )

        raw_parent = str(_get("parent_conversation_id") or "").strip()
        parent_id = raw_parent or parents_map.get(cid) or None
        raw_depth = _get("nesting_depth")
        nesting_depth = int(raw_depth) if isinstance(raw_depth, (int, float)) else 0
        session_kind: SessionKind = "branch" if (parent_id or nesting_depth > 0) else "main"

        status = str(_get("status") or "").strip()
        not_fully_idle = _is_truthy_flag(_get("not_fully_idle"))
        killed = _is_truthy_flag(_get("killed"))
        is_active = status == "CASCADE_RUN_STATUS_RUNNING" or not_fully_idle
        archived = bool(archived_map.get(cid, False))

        raw_step_count = _get("step_count")
        step_count = int(raw_step_count) if isinstance(raw_step_count, int) else None
        updated_at = _to_epoch_seconds(_get("last_modified_time"))
        last_input_at = _to_epoch_seconds(_get("last_user_input_time"))
        preview = _get("preview")

        meta: dict[str, Any] = {
            "client_variant": "app",
            "experimental": True,
            "schema_user_version": schema.user_version,
            "status": status or None,
            "is_active": is_active,
            "not_fully_idle": not_fully_idle,
            "killed": killed,
            "nesting_depth": nesting_depth,
            "workspace_uris": roots,
            "native_project_id": native_project_id,
            "source": str(_get("source") or "").strip() or None,
            "agent_name": str(_get("agent_name") or "").strip() or None,
            "group_id": str(_get("group_id") or "").strip() or None,
            "fts_is_partial": True,
            "archived_source": "conversations_fts" if schema.fts_has_archived else None,
            "preview_available": bool(isinstance(preview, str) and preview.strip()),
        }

        return CatalogSession(
            external_session_id=cid,
            external_project_id=ext_project_id,
            parent_session_id=parent_id,
            session_kind=session_kind,
            cwd=primary_cwd,
            title=title,
            archived=archived,
            created_at=last_input_at or updated_at,
            updated_at=updated_at,
            message_count=step_count,
            version=None,
            metadata=meta,
        )

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        offset = _decode_offset_cursor(cursor)
        if not self._index_db_path.is_file():
            return CatalogPage(items=[], next_cursor=None, has_more=False)

        conn = self._open_readonly_db(self._index_db_path)
        try:
            schema = self._inspect_index_schema(conn)
            if not schema.valid:
                return CatalogPage(items=[], next_cursor=None, has_more=False)
            proj_col = (
                "project_id" if "project_id" in schema.summary_columns else "'' AS project_id"
            )
            rows = conn.execute(
                f"SELECT workspace_uris, {proj_col} FROM conversation_summaries"
            ).fetchall()
        finally:
            conn.close()

        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            roots = _parse_workspace_uris(row[0])
            native_pid = str(row[1] or "").strip() or None
            if not roots and not native_pid:
                continue

            if roots:
                primary = roots[0]
                key = f"path:{_path_key(primary)}"
            else:
                primary = ""
                key = f"pid:{native_pid}"

            entry = grouped.get(key)
            if entry is None:
                grouped[key] = {
                    "canonical_path": primary,
                    "roots": list(roots),
                    "root_keys": {_path_key(r) for r in roots},
                    "native_project_id": native_pid,
                    "session_count": 1,
                }
            else:
                entry["session_count"] += 1
                if entry["native_project_id"] is None and native_pid is not None:
                    entry["native_project_id"] = native_pid
                for r in roots:
                    rk = _path_key(r)
                    if rk not in entry["root_keys"]:
                        entry["root_keys"].add(rk)
                        entry["roots"].append(r)

        sorted_entries = sorted(
            grouped.values(),
            key=lambda e: (
                _path_key(e["canonical_path"]) if e["canonical_path"] else "",
                e["native_project_id"] or "",
            ),
        )
        page_limit = max(1, min(limit, _MAX_PAGE_LIMIT))
        page_entries = sorted_entries[offset : offset + page_limit]
        has_more = offset + page_limit < len(sorted_entries)

        projects: list[CatalogProject] = []
        for entry in page_entries:
            canonical = str(entry["canonical_path"])
            native_pid = entry["native_project_id"]
            ext_id = native_pid or (f"cwd:{_path_key(canonical)}" if canonical else None)
            name = (Path(canonical).name or canonical) if canonical else (native_pid or "Project")
            projects.append(
                CatalogProject(
                    external_project_id=ext_id,
                    name=name,
                    canonical_path=canonical,
                    roots=list(entry["roots"]),
                    source_kind="antigravity",
                    store_id=self._store_id,
                    metadata={
                        "client_variant": "app",
                        "experimental": True,
                        "schema_user_version": schema.user_version,
                        "native_project_id": native_pid,
                        "session_count": entry["session_count"],
                    },
                )
            )
        next_cursor = _encode_cursor({"offset": offset + len(projects)}) if has_more else None
        return CatalogPage(items=projects, next_cursor=next_cursor, has_more=has_more)

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        return None

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        offset = _decode_offset_cursor(cursor)
        if not self._index_db_path.is_file():
            return CatalogPage(items=[], next_cursor=None, has_more=False)

        conn = self._open_readonly_db(self._index_db_path)
        try:
            schema = self._inspect_index_schema(conn)
            if not schema.valid:
                return CatalogPage(items=[], next_cursor=None, has_more=False)
            parents_map = self._load_parents_map(conn, schema)
            archived_map = self._load_archived_map(conn, schema)
            cols_sql = self._select_summary_columns_sql(schema)
            rows = conn.execute(
                f"SELECT {cols_sql} FROM conversation_summaries "
                "ORDER BY last_modified_time DESC, conversation_id ASC"
            ).fetchall()
        finally:
            conn.close()

        cwd_key = _path_key(cwd) if cwd and cwd.strip() else None
        proj_raw = project_id.strip() if project_id and project_id.strip() else None
        proj_path_key = _path_key(_strip_project_prefix(proj_raw)) if proj_raw else None

        matched: list[CatalogSession] = []
        for row in rows:
            dto = self._row_to_session(
                row, schema=schema, parents_map=parents_map, archived_map=archived_map
            )
            if bool(dto.archived) != bool(archived):
                continue

            root_paths = dto.metadata.get("workspace_uris") or []
            root_keys = {_path_key(r) for r in root_paths if isinstance(r, str) and r}

            if cwd_key is not None and cwd_key not in root_keys:
                continue

            if proj_raw is not None:
                native_pid = dto.metadata.get("native_project_id")
                matches_native = isinstance(native_pid, str) and native_pid == proj_raw
                matches_ext = dto.external_project_id == proj_raw
                matches_root = proj_path_key is not None and proj_path_key in root_keys
                if not (matches_native or matches_ext or matches_root):
                    continue

            matched.append(dto)

        page_limit = max(1, min(limit, _MAX_PAGE_LIMIT))
        page_items = matched[offset : offset + page_limit]
        has_more = offset + page_limit < len(matched)
        next_cursor = _encode_cursor({"offset": offset + len(page_items)}) if has_more else None
        return CatalogPage(items=page_items, next_cursor=next_cursor, has_more=has_more)

    def _has_agentapi(self) -> bool:
        ls_addr = self._settings.get("ls_address")
        return (
            isinstance(ls_addr, str)
            and bool(ls_addr.strip())
            and isinstance(self._executable, str)
            and bool(self._executable.strip())
            and Path(self._executable).is_file()
        )

    def _require_agentapi(self) -> tuple[str, dict[str, str]]:
        ls_addr = self._settings.get("ls_address")
        if not isinstance(ls_addr, str) or not ls_addr.strip():
            raise CatalogUnsupportedError(
                "antigravity_app_ls_address_required",
                "Antigravity App write operations require ls_address (ANTIGRAVITY_LS_ADDRESS)",
            )
        if not self._executable or not Path(self._executable).is_file():
            raise CatalogUnavailableError(
                "antigravity_app_executable_missing",
                "Antigravity App language_server executable is not configured or missing",
                status=422,
            )
        env = antigravity_environment()
        env["ANTIGRAVITY_LS_ADDRESS"] = ls_addr.strip()
        csrf = self._settings.get("ls_csrf_token")
        if isinstance(csrf, str) and csrf.strip():
            env["ANTIGRAVITY_CSRF_TOKEN"] = csrf.strip()
        return self._executable, env

    def _run_agentapi(
        self,
        subcommand_args: list[str],
        *,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        executable, env = self._require_agentapi()
        argv = [executable, "agentapi", *subcommand_args]
        run_cwd = Path(cwd) if cwd and Path(cwd).is_dir() else Path(executable).parent
        group = ProcessGroup()
        try:
            proc = group.popen_stdio(argv, run_cwd, env)
            try:
                stdout, stderr = proc.communicate(timeout=self._timeout)
            except subprocess.TimeoutExpired as exc:
                raise CatalogTransportError(
                    "antigravity_app_agentapi_timeout",
                    "Antigravity App agentapi command timed out",
                ) from exc
        except OSError as exc:
            raise CatalogTransportError(
                "antigravity_app_agentapi_launch_failed",
                "Failed to launch Antigravity App agentapi command",
            ) from exc
        finally:
            group.close()

        if proc.returncode != 0:
            raise CatalogTransportError(
                "antigravity_app_agentapi_failed",
                f"Antigravity App agentapi exited with code {proc.returncode}",
                details={"exit_code": proc.returncode, "stderr_len": len(stderr or "")},
            )
        text = (stdout or "").strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
            return {"data": parsed}
        except ValueError:
            return {"raw_len": len(text)}

    def get_session(self, session_id: str) -> CatalogSession | None:
        if not self._index_db_path.is_file():
            return None

        conn = self._open_readonly_db(self._index_db_path)
        try:
            schema = self._inspect_index_schema(conn)
            if not schema.valid:
                return None
            parents_map = self._load_parents_map(conn, schema)
            archived_map = self._load_archived_map(conn, schema)
            cols_sql = self._select_summary_columns_sql(schema)
            row = conn.execute(
                f"SELECT {cols_sql} FROM conversation_summaries WHERE conversation_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            return None

        dto = self._row_to_session(
            row, schema=schema, parents_map=parents_map, archived_map=archived_map
        )
        if self._has_agentapi():
            with contextlib.suppress(CatalogError):
                live_meta = self._run_agentapi(["get-conversation-metadata", session_id])
                if live_meta:
                    dto.metadata["agentapi_metadata_fetched"] = True
                    live_status = live_meta.get("status")
                    if isinstance(live_status, str) and live_status:
                        dto.metadata["status"] = live_status
                        if live_status == "CASCADE_RUN_STATUS_RUNNING":
                            dto.metadata["is_active"] = True
        return dto

    def _inspect_conversation_db(self, session_id: str) -> dict[str, Any]:
        """Inspect conversations/<session_id>.db strictly read-only for schema & step format."""
        conv_path = self._conversations_dir / f"{session_id}.db"
        info: dict[str, Any] = {
            "conversation_db_exists": conv_path.is_file(),
            "conversation_user_version": None,
            "step_count": None,
            "step_format": None,
        }
        if not conv_path.is_file():
            return info

        conn = self._open_readonly_db(conv_path)
        try:
            ver_row = conn.execute("PRAGMA user_version").fetchone()
            info["conversation_user_version"] = int(ver_row[0]) if ver_row is not None else 0
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "steps" in tables:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(steps)").fetchall()}
                if "step_format" in cols:
                    stats = conn.execute(
                        "SELECT COUNT(*), MIN(step_format), MAX(step_format) FROM steps"
                    ).fetchone()
                    if stats is not None:
                        info["step_count"] = int(stats[0])
                        info["step_format"] = int(stats[1]) if stats[1] is not None else None
                else:
                    stats = conn.execute("SELECT COUNT(*) FROM steps").fetchone()
                    if stats is not None:
                        info["step_count"] = int(stats[0])
        finally:
            conn.close()
        return info

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        _decode_offset_cursor(cursor)
        session = self.get_session(session_id)
        if session is None:
            raise CatalogNotFoundError(
                "antigravity_app_session_not_found",
                "Antigravity App session not found",
            )
        # Stage 5 rule: binary Protobuf step_payload export is unverified and
        # conversations_fts is NEVER treated as full history.
        return CatalogPage(items=[], next_cursor=None, has_more=False)

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        del max_pages
        session = self.get_session(session_id)
        if session is None:
            raise CatalogNotFoundError(
                "antigravity_app_session_not_found",
                "Antigravity App session not found",
            )

        conv_info = self._inspect_conversation_db(session_id)
        warnings: list[dict[str, Any]] = [
            {
                "code": "limited_export",
                "reason": "app_protobuf_history_unverified",
                "message": (
                    "История Antigravity App хранится в бинарном Protobuf-формате "
                    "(step_format=0); полный экспорт истории не подтверждён и ограничен."
                ),
                **conv_info,
            }
        ]
        conv_ver = conv_info.get("conversation_user_version")
        if isinstance(conv_ver, int) and conv_ver != APP_CONV_SUPPORTED_USER_VERSION:
            warnings.append(
                {
                    "code": "schema_version_mismatch",
                    "expected_user_version": APP_CONV_SUPPORTED_USER_VERSION,
                    "actual_user_version": conv_ver,
                    "message": (
                        f"Unsupported Antigravity App conversation DB user_version={conv_ver} "
                        f"(supported: {APP_CONV_SUPPORTED_USER_VERSION})."
                    ),
                }
            )
        return session, [], warnings

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        del cwd, title, parent_session_id, project_id, marker
        raise CatalogUnsupportedError(
            "antigravity_app_empty_session_unsupported",
            "Antigravity App agentapi не поддерживает создание пустого диалога "
            "без отправки первого сообщения модели.",
        )

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        del model
        result = self._run_agentapi(["send-message", session_id, text])
        turn_id = str(
            result.get("turn_id") or result.get("message_id") or result.get("id") or new_id()
        )
        raw_reply = (
            result.get("assistant_text")
            or result.get("reply")
            or result.get("response")
            or result.get("text")
        )
        assistant_text = raw_reply if isinstance(raw_reply, str) else None
        status = str(result.get("status") or "completed")
        return CatalogTurnResult(
            turn_id=turn_id,
            session_id=session_id,
            status=status,
            assistant_text=assistant_text,
            events=[
                {"type": "turn.started", "turn_id": turn_id, "via": "agentapi"},
                {"type": "turn.completed", "turn_id": turn_id, "status": status, "via": "agentapi"},
            ],
        )

    def import_transcript(
        self,
        *,
        cwd: str,
        title: str,
        messages: list[CatalogImportMessage],
        marker: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        conflict_resolution: str = "suffix",
    ) -> CatalogImportResult:
        raise CatalogUnsupportedError(
            "antigravity_app_full_import_unsupported",
            "Antigravity App does not support full transcript import",
        )

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        raise CatalogUnsupportedError(
            "antigravity_app_context_handoff_unsupported",
            "Antigravity App does not support context handoff",
        )

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        del mode
        found = self.get_session(session_id)
        if found is None:
            return CatalogVerificationResult(
                passed=False,
                target_session_id=session_id,
                target_cwd=None,
                actual_count=0,
                expected_count=len(expected_messages),
                mismatches=["session_not_found"],
                visible_in_listing=False,
                checked_via_separate_connection=True,
            )
        mismatches: list[str] = []
        if expected_cwd and found.cwd and _path_key(found.cwd) != _path_key(expected_cwd):
            mismatches.append("cwd_mismatch")
        return CatalogVerificationResult(
            passed=len(mismatches) == 0,
            target_session_id=session_id,
            target_cwd=found.cwd,
            actual_count=0,
            expected_count=len(expected_messages),
            mismatches=mismatches,
            visible_in_listing=True,
            checked_via_separate_connection=True,
        )

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        if not self._index_db_path.is_file():
            return [], False
        conn = self._open_readonly_db(self._index_db_path)
        try:
            schema = self._inspect_index_schema(conn)
            if not schema.valid:
                return [], False
            children: set[str] = set()
            if "parent_conversation_id" in schema.summary_columns:
                rows = conn.execute(
                    "SELECT conversation_id FROM conversation_summaries "
                    "WHERE parent_conversation_id = ?",
                    (session_id,),
                ).fetchall()
                for row in rows:
                    cid = str(row[0] or "").strip()
                    if cid and cid != session_id:
                        children.add(cid)
            if schema.has_parents_table:
                with contextlib.suppress(sqlite3.OperationalError):
                    rows = conn.execute(
                        "SELECT conversation_id FROM conversation_parents WHERE parent_id = ?",
                        (session_id,),
                    ).fetchall()
                    for row in rows:
                        cid = str(row[0] or "").strip()
                        if cid and cid != session_id:
                            children.add(cid)
            return sorted(children), True
        finally:
            conn.close()

    def check_activity(self, session_id: str) -> CatalogActivity:
        if not self._index_db_path.is_file():
            raise CatalogNotFoundError(
                "antigravity_app_session_not_found",
                "Antigravity App index database not found",
            )
        conn = self._open_readonly_db(self._index_db_path)
        try:
            schema = self._inspect_index_schema(conn)
            if not schema.valid:
                return CatalogActivity(
                    active=False,
                    has_open_approval=False,
                    reason="schema_version_mismatch",
                    known=False,
                )
            status_expr = "status" if "status" in schema.summary_columns else "'' AS status"
            idle_expr = (
                "not_fully_idle"
                if "not_fully_idle" in schema.summary_columns
                else "0 AS not_fully_idle"
            )
            row = conn.execute(
                f"SELECT {status_expr}, {idle_expr} "
                "FROM conversation_summaries WHERE conversation_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise CatalogNotFoundError(
                "antigravity_app_session_not_found",
                "Antigravity App session not found",
            )
        status = str(row[0] or "").strip()
        not_fully_idle = _is_truthy_flag(row[1])
        is_active = status == "CASCADE_RUN_STATUS_RUNNING" or not_fully_idle
        return CatalogActivity(
            active=is_active,
            has_open_approval=False,
            reason=status or ("not_fully_idle" if not_fully_idle else None) if is_active else None,
            known=True,
        )

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        raise CatalogUnsupportedError(
            "antigravity_app_archive_unsupported",
            "Antigravity App does not support archiving sessions",
        )

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        raise CatalogUnsupportedError(
            "antigravity_app_archive_unsupported",
            "Antigravity App does not support unarchiving sessions",
        )

    def close(self) -> None:
        return None


AntigravityCatalogAdapter = AntigravityCliCatalogAdapter

__all__ = [
    "APP_CONV_SUPPORTED_USER_VERSION",
    "APP_INDEX_SUPPORTED_USER_VERSION",
    "AntigravityAppCatalogAdapter",
    "AntigravityCatalogAdapter",
    "AntigravityCliCatalogAdapter",
]
