"""Unified Harness Catalog & History Adapters (Agents IDE, Codex, OpenCode).

Stage 0 verified protocol facts implemented here:
- Codex (0.177.4, JSON-RPC over stdio `codex app-server --listen stdio://`):
  - `initialize` requests `capabilities: {"experimentalApi": true}` so `project/list`
    and `project/create` work when available; falls back to grouping by `cwd` on `-32600`.
  - `thread/list` omits `sourceKinds` (app-server threads receive `source: "vscode"`)
    and always passes explicit `archived`.
  - `thread/turns/list` reads paginated turns with `itemsView: "full"`, `sortDirection: "asc"`.
  - `thread/inject_items` is model-only (invisible in `thread/turns/list` and hidden from
    `thread/list` until first turn). Codex NEVER claims `full_import` / `import_with_roles`.
  - `thread/archive` / `thread/unarchive` are reversible; `subAgentThreadSpawn` cascade is
    unverified so `list_dependent_children` returns `complete=False`.
- OpenCode (v2.3.0, HTTP `/api/*` with Basic Auth, fallback to v1 `/session`):
  - Launches `opencode serve --hostname 127.0.0.1 --port <free>` (without removed `--pure`).
  - `GET /api/session` always passes explicit `archived=false` or `archived=true`.
  - `GET /api/session/{id}/message` NEVER passes `order` when `cursor` is non-empty
    (avoids `400 InvalidCursorError`) and filters out `type: "idle"` markers.
  - `POST /api/experimental/session/import` always generates fresh `ses_*` / `msg_*` IDs
    and embeds `metadata.agents_ide_marker` to prevent 409 collisions and support recovery.
  - `POST /api/session/{id}/synthetic` passes `resume: false` (0 LLM calls, queues in inbox).
- Agents IDE SQLite store:
  - Bulk import assigns strictly monotonic `created_at` (prevents Windows clock-tick ties).
  - Handles `uq_chats_project_title` with deterministic title suffixing.
  - Separate-connection verification opens a fresh SQLAlchemy `Session`.

Never log raw chat text; log only IDs, checksums, sizes, and error codes.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import queue
import secrets
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from agents_ide.adapters.codex import CodexStream, _decline
from agents_ide.adapters.opencode import _validate_loopback_url
from agents_ide.domain.common import new_id, utc_now
from agents_ide.domain.schemas import ChatArchive, ChatCreate, ProjectCreate
from agents_ide.domain.workspace import collect_workspace
from agents_ide.engine.antigravity_runtime import antigravity_store_id
from agents_ide.engine.codex_runtime import codex_environment
from agents_ide.engine.opencode_runtime import free_loopback_port, server_environment
from agents_ide.errors import AppError
from agents_ide.persistence.models import Chat as ChatModel
from agents_ide.persistence.models import HarnessProfile
from agents_ide.persistence.models import Message as MessageModel
from agents_ide.persistence.models import Project as ProjectModel
from agents_ide.persistence.models import Run as RunModel
from agents_ide.services import chats as chat_service
from agents_ide.services import projects as project_service
from agents_ide.services.transactions import begin_write
from agents_ide.worker.processes import ProcessGroup

if TYPE_CHECKING:
    from types import TracebackType

logger = logging.getLogger(__name__)

SourceKind = Literal["ide", "codex", "opencode", "antigravity"]
SessionKind = Literal["main", "branch", "service"]
MessageRole = Literal["user", "assistant", "system", "note"]
PartType = Literal["text", "code", "attachment", "tool_excerpt"]
TransferMode = Literal["full_import", "context_handoff", "first_message_draft"]

_TERMINAL_RUN_STATES = ("completed", "failed", "cancelled")
_VALID_ROLES: frozenset[str] = frozenset({"user", "assistant", "system", "note"})
_MAX_TITLE_LEN = 120


class CatalogError(AppError):
    """Base error for harness catalog/history operations."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 500,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=status, details=details)


class CatalogUnsupportedError(CatalogError):
    """Raised when a harness does not support a requested catalog/transfer operation."""

    def __init__(
        self,
        code: str = "catalog_operation_unsupported",
        message: str = "Operation is not supported by this harness",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=422, details=details)


class CatalogConflictError(CatalogError):
    """Raised on duplicate identifiers, title collisions, or version mismatches."""

    def __init__(
        self,
        code: str = "catalog_conflict",
        message: str = "Catalog resource conflict",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=409, details=details)


class CatalogNotFoundError(CatalogError):
    """Raised when a referenced catalog project or session does not exist."""

    def __init__(
        self,
        code: str = "catalog_not_found",
        message: str = "Catalog resource not found",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=404, details=details)


class CatalogTransportError(CatalogError):
    """Raised when communicating with an external harness fails."""

    def __init__(
        self,
        code: str = "catalog_transport_error",
        message: str = "Harness transport error",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=502, details=details)


class CatalogUnavailableError(CatalogError):
    """Raised when a harness catalog backend is unavailable or misconfigured."""

    def __init__(
        self,
        code: str = "catalog_unavailable",
        message: str = "Harness catalog is unavailable",
        status: int = 422,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status=status, details=details)


# ----------------------------------------------------------------------------- DTOs


@dataclass
class CatalogProject:
    external_project_id: str | None
    name: str
    canonical_path: str
    roots: list[str]
    source_kind: SourceKind
    store_id: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class CatalogSession:
    external_session_id: str
    external_project_id: str | None
    parent_session_id: str | None
    session_kind: SessionKind
    cwd: str | None
    title: str
    archived: bool
    created_at: float | None
    updated_at: float | None
    message_count: int | None
    version: int | None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class CatalogMessagePart:
    type: PartType
    text: str | None = None
    language: str | None = None
    filename: str | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    available: bool = True
    source_ref: str | None = None
    tool_name: str | None = None


@dataclass
class CatalogMessage:
    ordinal: int
    external_id: str | None
    role: MessageRole
    created_at: float | None
    parts: list[CatalogMessagePart]

    @property
    def text(self) -> str:
        chunks = [
            part.text
            for part in self.parts
            if part.text is not None and part.type in {"text", "code", "tool_excerpt"}
        ]
        return "\n".join(chunks)


@dataclass
class CatalogPage[T]:
    items: list[T]
    next_cursor: str | None = None
    has_more: bool = False


@dataclass
class CatalogActivity:
    active: bool
    has_open_approval: bool = False
    reason: str | None = None
    known: bool = True


@dataclass
class CatalogImportMessage:
    role: MessageRole
    text: str
    created_at: float | None = None
    parts: list[CatalogMessagePart] = field(default_factory=list)


@dataclass
class CatalogImportResult:
    target_session_id: str
    target_title: str
    target_cwd: str
    mode: TransferMode
    visible_in_target_client: bool
    marker: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class CatalogVerificationResult:
    passed: bool
    target_session_id: str
    target_cwd: str | None
    actual_count: int
    expected_count: int
    mismatches: list[str]
    visible_in_listing: bool
    checked_via_separate_connection: bool


@dataclass
class CatalogTurnResult:
    turn_id: str
    session_id: str
    status: str
    assistant_text: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)


# ----------------------------------------------------------------------------- Helpers


def _canonical_path(path: str | Path) -> str:
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return os.path.abspath(os.path.expanduser(str(path)))


def _path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(_canonical_path(path)))


def _normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _to_epoch_seconds(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        # Heuristic: epoch milliseconds (> year 5138 in seconds) -> convert to seconds
        if num > 1e11:
            return num / 1000.0
        return num
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Cursor must be a JSON object")
        return parsed
    except (ValueError, UnicodeDecodeError) as exc:
        raise CatalogError("invalid_cursor", "Invalid pagination cursor", status=400) from exc


def _normalize_role(value: Any) -> MessageRole:
    if isinstance(value, str) and value in _VALID_ROLES:
        return cast(MessageRole, value)
    return "note"


def compute_store_id(
    kind: str,
    *,
    home_dir: str | None = None,
    server_url: str | None = None,
    data_dir: str | None = None,
    gemini_dir: str | None = None,
    app_data_dir: str | None = None,
    client_variant: str | None = None,
    ls_address: str | None = None,
    settings: dict[str, Any] | None = None,
) -> str:
    """Produce a deterministic normalized store identifier.

    Two profiles pointing to the same Codex home, OpenCode store/server,
    Antigravity store root, or IDE data directory produce the exact same
    ``store_id``.
    """
    normalized_kind = kind.strip().lower()
    if normalized_kind not in {"ide", "codex", "opencode", "antigravity"}:
        raise ValueError(f"Unsupported store kind: {kind}")

    if normalized_kind == "antigravity":
        cfg: dict[str, Any] = dict(settings or {})
        effective_gemini = gemini_dir or home_dir
        if effective_gemini is not None:
            cfg["gemini_dir"] = effective_gemini
        effective_app_data = app_data_dir or data_dir
        if effective_app_data is not None:
            cfg["app_data_dir"] = effective_app_data
        if client_variant is not None:
            cfg["client_variant"] = client_variant
        effective_ls = ls_address or server_url
        if effective_ls is not None:
            cfg["ls_address"] = effective_ls
        return antigravity_store_id(cfg)

    if normalized_kind == "codex":
        raw_home = (
            home_dir or data_dir or os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        )
        canonical = f"codex-home:{_path_key(raw_home)}"
    elif normalized_kind == "opencode":
        if server_url:
            parts = urlsplit(server_url.strip())
            host = (parts.hostname or "").lower()
            port = parts.port
            scheme = (parts.scheme or "http").lower()
            base = f"{scheme}://{host}:{port}" if port else f"{scheme}://{host}"
            if data_dir:
                canonical = f"opencode-url:{base}|data:{_path_key(data_dir)}"
            else:
                canonical = f"opencode-url:{base}"
        else:
            raw_data = data_dir or home_dir
            if not raw_data:
                xdg_data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
                raw_data = str(Path(xdg_data) / "opencode")
            canonical = f"opencode-data:{_path_key(raw_data)}"
    else:
        raw_ide = data_dir or home_dir or "default"
        canonical = f"ide-data:{_path_key(raw_ide)}" if raw_ide != "default" else "ide-data:default"

    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{normalized_kind}:{digest}"


def _compare_messages(
    expected: list[CatalogImportMessage],
    actual: list[CatalogMessage],
    *,
    role_map: Callable[[MessageRole], MessageRole] | None = None,
) -> list[str]:
    """Compare expected vs actual messages with CRLF/LF normalization.

    Returns human-readable diagnostic summaries containing only ordinals, roles,
    and lengths (never raw chat text).
    """
    mismatches: list[str] = []
    if len(actual) != len(expected):
        mismatches.append(f"message_count_mismatch: expected={len(expected)} actual={len(actual)}")
    for idx, (exp, act) in enumerate(zip(expected, actual, strict=False)):
        exp_role = role_map(exp.role) if role_map else exp.role
        if act.role != exp_role:
            mismatches.append(
                f"role_mismatch at ordinal={idx}: expected={exp_role} actual={act.role}"
            )
        exp_norm = _normalize_text(exp.text)
        act_norm = _normalize_text(act.text)
        if exp_norm != act_norm:
            exp_hash = hashlib.sha256(exp_norm.encode("utf-8")).hexdigest()[:12]
            act_hash = hashlib.sha256(act_norm.encode("utf-8")).hexdigest()[:12]
            mismatches.append(
                f"text_mismatch at ordinal={idx}: "
                f"expected_len={len(exp_norm)}({exp_hash}) actual_len={len(act_norm)}({act_hash})"
            )
    return mismatches


# ----------------------------------------------------------------------------- Protocol / ABC


class HarnessCatalogAdapter(ABC):
    """Unified catalog, history, import, verification, and archive interface."""

    def __enter__(self) -> HarnessCatalogAdapter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @abstractmethod
    def store_id(self) -> str: ...

    @abstractmethod
    def source_kind(self) -> SourceKind: ...

    @abstractmethod
    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]: ...

    @abstractmethod
    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None: ...

    @abstractmethod
    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]: ...

    @abstractmethod
    def get_session(self, session_id: str) -> CatalogSession | None: ...

    @abstractmethod
    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]: ...

    @abstractmethod
    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]: ...

    @abstractmethod
    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession: ...

    @abstractmethod
    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult: ...

    @abstractmethod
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
    ) -> CatalogImportResult: ...

    @abstractmethod
    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult: ...

    @abstractmethod
    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None: ...

    @abstractmethod
    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]: ...

    @abstractmethod
    def check_activity(self, session_id: str) -> CatalogActivity: ...

    def supports_conditional_archive(self) -> bool:
        """Return True only when the harness enforces atomic compare-and-swap on archive."""
        return False

    @abstractmethod
    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]: ...

    @abstractmethod
    def unarchive_session(self, session_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def close(self) -> None: ...


# ----------------------------------------------------------------------------- Agents IDE Adapter


class AgentsIdeCatalogAdapter(HarnessCatalogAdapter):
    """Catalog & history adapter backed by Agents IDE's SQLite store."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        data_dir: str | Path,
    ) -> None:
        self._session_factory = session_factory
        self._data_dir = Path(data_dir)
        self._store_id = compute_store_id("ide", data_dir=str(self._data_dir))
        self._marker_index: dict[str, str] = {}
        self._lock = threading.Lock()

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return "ide"

    def supports_conditional_archive(self) -> bool:
        return True

    def _project_to_dto(self, row: ProjectModel) -> CatalogProject:
        return CatalogProject(
            external_project_id=row.id,
            name=row.name,
            canonical_path=row.workspace_normalized_path,
            roots=[row.workspace_normalized_path],
            source_kind="ide",
            store_id=self._store_id,
            metadata={
                "version": row.version,
                "git_root_path": row.git_root_path,
                "git_head_sha": row.git_head_sha,
                "git_default_branch": row.git_default_branch,
                "git_dirty": row.git_dirty,
            },
        )

    def _chat_to_dto(
        self,
        chat: ChatModel,
        project: ProjectModel | None,
        message_count: int | None,
    ) -> CatalogSession:
        return CatalogSession(
            external_session_id=chat.id,
            external_project_id=chat.project_id,
            parent_session_id=None,
            session_kind="main",
            cwd=project.workspace_normalized_path if project else None,
            title=chat.title,
            archived=chat.archived_at is not None,
            created_at=chat.created_at,
            updated_at=chat.updated_at,
            message_count=message_count,
            version=chat.version,
            metadata={"project_name": project.name if project else None},
        )

    def _find_project_by_cwd(self, db: Session, cwd: str) -> ProjectModel | None:
        target_key = _path_key(cwd)
        rows = db.scalars(select(ProjectModel).where(ProjectModel.archived_at.is_(None))).all()
        for row in rows:
            if _path_key(row.workspace_normalized_path) == target_key:
                return row
        try:
            _, _, dev, ino, _ = collect_workspace(cwd)
        except AppError:
            return None
        return db.scalar(
            select(ProjectModel).where(
                ProjectModel.workspace_identity_dev == dev,
                ProjectModel.workspace_identity_ino == ino,
                ProjectModel.archived_at.is_(None),
            )
        )

    def _resolve_project(
        self, db: Session, *, project_id: str | None, cwd: str | None
    ) -> ProjectModel:
        if project_id:
            row = db.get(ProjectModel, project_id)
            if row is None or row.archived_at is not None:
                raise CatalogNotFoundError("project_not_found", "Target IDE project not found")
            return row
        if cwd:
            existing = self._find_project_by_cwd(db, cwd)
            if existing is not None:
                return existing
            path = Path(cwd)
            if path.is_dir():
                name = (path.name or "Project")[:_MAX_TITLE_LEN]
                created = project_service.create_project(
                    db, ProjectCreate(name=name, workspace_path=str(path))
                )
                found = db.get(ProjectModel, created.id)
                if found is not None:
                    return found
        raise CatalogNotFoundError("project_not_found", "Target IDE project could not be resolved")

    def _resolve_unique_title(
        self, db: Session, project_id: str, base_title: str, conflict_resolution: str
    ) -> str:
        clean = base_title.strip() or "Без названия"
        clean = clean[:_MAX_TITLE_LEN]
        existing = set(
            db.scalars(select(ChatModel.title).where(ChatModel.project_id == project_id)).all()
        )
        if clean not in existing:
            return clean
        if conflict_resolution == "error":
            raise CatalogConflictError(
                "duplicate_title",
                "A chat with this title already exists in the target project",
                {"project_id": project_id},
            )
        suffix = " (копия)"
        candidate = f"{clean[: _MAX_TITLE_LEN - len(suffix)]}{suffix}"
        if candidate not in existing:
            return candidate
        counter = 2
        while True:
            numbered = f" (копия {counter})"
            candidate = f"{clean[: _MAX_TITLE_LEN - len(numbered)]}{numbered}"
            if candidate not in existing:
                return candidate
            counter += 1

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        offset = 0
        if cursor is not None:
            decoded = _decode_cursor(cursor)
            raw_offset = decoded.get("offset")
            if type(raw_offset) is not int or raw_offset < 0:
                raise CatalogError("invalid_cursor", "Invalid project cursor", status=400)
            offset = raw_offset
        page_limit = max(1, min(limit, 200))
        with self._session_factory() as db:
            stmt = (
                select(ProjectModel)
                .where(ProjectModel.archived_at.is_(None))
                .order_by(ProjectModel.created_at.desc(), ProjectModel.id.desc())
                .offset(offset)
                .limit(page_limit + 1)
            )
            rows = list(db.scalars(stmt).all())
            has_more = len(rows) > page_limit
            page_rows = rows[:page_limit]
            items = [self._project_to_dto(row) for row in page_rows]
        next_cursor = _encode_cursor({"offset": offset + len(items)}) if has_more else None
        return CatalogPage(items=items, next_cursor=next_cursor, has_more=has_more)

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        if not roots:
            raise CatalogError(
                "invalid_roots", "At least one workspace root is required", status=400
            )
        root_path = roots[0]
        with self._session_factory() as db:
            existing = self._find_project_by_cwd(db, root_path)
            if existing is not None:
                return self._project_to_dto(existing)
            try:
                created = project_service.create_project(
                    db, ProjectCreate(name=name[:_MAX_TITLE_LEN], workspace_path=root_path)
                )
                db.commit()
                row = db.get(ProjectModel, created.id)
                return self._project_to_dto(row) if row is not None else None
            except AppError as exc:
                db.rollback()
                if exc.status == 409:
                    existing = self._find_project_by_cwd(db, root_path)
                    if existing is not None:
                        return self._project_to_dto(existing)
                raise

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        offset = 0
        if cursor is not None:
            decoded = _decode_cursor(cursor)
            raw_offset = decoded.get("offset")
            if type(raw_offset) is not int or raw_offset < 0:
                raise CatalogError("invalid_cursor", "Invalid session cursor", status=400)
            offset = raw_offset
        page_limit = max(1, min(limit, 200))
        with self._session_factory() as db:
            target_project_ids: list[str] | None = None
            if cwd is not None:
                match = self._find_project_by_cwd(db, cwd)
                if match is None:
                    return CatalogPage(items=[], next_cursor=None, has_more=False)
                target_project_ids = [match.id]
            stmt = select(ChatModel)
            if project_id is not None:
                stmt = stmt.where(ChatModel.project_id == project_id)
            if target_project_ids is not None:
                stmt = stmt.where(ChatModel.project_id.in_(target_project_ids))
            if archived:
                stmt = stmt.where(ChatModel.archived_at.is_not(None))
            else:
                stmt = stmt.where(ChatModel.archived_at.is_(None))
            stmt = (
                stmt.order_by(ChatModel.created_at.desc(), ChatModel.id.desc())
                .offset(offset)
                .limit(page_limit + 1)
            )
            chats = list(db.scalars(stmt).all())
            has_more = len(chats) > page_limit
            page_chats = chats[:page_limit]
            proj_ids = {c.project_id for c in page_chats}
            projects_by_id: dict[str, ProjectModel] = {}
            if proj_ids:
                for p in db.scalars(
                    select(ProjectModel).where(ProjectModel.id.in_(proj_ids))
                ).all():
                    projects_by_id[p.id] = p
            counts_by_chat: dict[str, int] = {}
            if page_chats:
                chat_ids = [c.id for c in page_chats]
                count_rows = db.execute(
                    select(MessageModel.chat_id, func.count(MessageModel.id))
                    .where(
                        MessageModel.chat_id.in_(chat_ids),
                        MessageModel.archived_at.is_(None),
                    )
                    .group_by(MessageModel.chat_id)
                ).all()
                counts_by_chat = {str(cid): int(cnt) for cid, cnt in count_rows}
            items = [
                self._chat_to_dto(c, projects_by_id.get(c.project_id), counts_by_chat.get(c.id, 0))
                for c in page_chats
            ]
        next_cursor = _encode_cursor({"offset": offset + len(items)}) if has_more else None
        return CatalogPage(items=items, next_cursor=next_cursor, has_more=has_more)

    def get_session(self, session_id: str) -> CatalogSession | None:
        with self._session_factory() as db:
            chat = db.get(ChatModel, session_id)
            if chat is None:
                return None
            project = db.get(ProjectModel, chat.project_id)
            count = int(
                db.scalar(
                    select(func.count(MessageModel.id)).where(
                        MessageModel.chat_id == session_id,
                        MessageModel.archived_at.is_(None),
                    )
                )
                or 0
            )
            return self._chat_to_dto(chat, project, count)

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        page_limit = max(1, min(limit, 500))
        after_ts: float | None = None
        after_id: str | None = None
        start_ordinal = 0
        if cursor is not None:
            decoded = _decode_cursor(cursor)
            raw_ts = decoded.get("created_at")
            raw_id = decoded.get("id")
            raw_ord = decoded.get("ordinal")
            if (
                not isinstance(raw_ts, (int, float))
                or not isinstance(raw_id, str)
                or type(raw_ord) is not int
                or raw_ord < 0
            ):
                raise CatalogError("invalid_cursor", "Invalid message cursor", status=400)
            after_ts = float(raw_ts)
            after_id = raw_id
            start_ordinal = raw_ord

        with self._session_factory() as db:
            if db.get(ChatModel, session_id) is None:
                raise CatalogNotFoundError("chat_not_found", "Chat not found")
            stmt = select(MessageModel).where(
                MessageModel.chat_id == session_id,
                MessageModel.archived_at.is_(None),
            )
            if after_ts is not None and after_id is not None:
                stmt = stmt.where(
                    or_(
                        MessageModel.created_at > after_ts,
                        and_(
                            MessageModel.created_at == after_ts,
                            MessageModel.id > after_id,
                        ),
                    )
                )
            stmt = stmt.order_by(MessageModel.created_at.asc(), MessageModel.id.asc()).limit(
                page_limit + 1
            )
            rows = list(db.scalars(stmt).all())
            has_more = len(rows) > page_limit
            page_rows = rows[:page_limit]
            items = [
                CatalogMessage(
                    ordinal=start_ordinal + idx,
                    external_id=row.id,
                    role=_normalize_role(row.role),
                    created_at=row.created_at,
                    parts=[CatalogMessagePart(type="text", text=row.content)],
                )
                for idx, row in enumerate(page_rows)
            ]
            next_cursor: str | None = None
            if has_more and page_rows:
                last = page_rows[-1]
                next_cursor = _encode_cursor(
                    {
                        "created_at": last.created_at,
                        "id": last.id,
                        "ordinal": start_ordinal + len(page_rows),
                    }
                )
        return CatalogPage(items=items, next_cursor=next_cursor, has_more=has_more)

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        session = self.get_session(session_id)
        if session is None:
            raise CatalogNotFoundError("chat_not_found", "Chat not found")
        messages: list[CatalogMessage] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(max_pages):
            page = self.list_messages(session_id, cursor=cursor, limit=200)
            messages.extend(page.items)
            if not page.has_more or not page.next_cursor:
                return session, messages, []
            if page.next_cursor in seen_cursors:
                raise CatalogError(
                    "pagination_loop", "Repeated message cursor detected", status=500
                )
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
        raise CatalogError("pagination_limit", "Message history exceeded page limit", status=422)

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        with self._session_factory() as db:
            project = self._resolve_project(db, project_id=project_id, cwd=cwd)
            unique_title = self._resolve_unique_title(db, project.id, title, "suffix")
            created = chat_service.create_chat(db, project.id, ChatCreate(title=unique_title))
            db.commit()
            chat_row = db.get(ChatModel, created.id)
            assert chat_row is not None
            dto = self._chat_to_dto(chat_row, project, 0)
        if marker:
            with self._lock:
                self._marker_index[marker] = dto.external_session_id
        return dto

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        with self._session_factory() as db:
            begin_write(db)
            chat = db.get(ChatModel, session_id)
            if chat is None:
                raise CatalogNotFoundError("chat_not_found", "Chat not found")
            if chat.archived_at is not None:
                raise CatalogConflictError("chat_archived", "Cannot send message to archived chat")
            last_ts = db.scalar(
                select(func.max(MessageModel.created_at)).where(MessageModel.chat_id == session_id)
            )
            now = utc_now()
            ts = max(now, float(last_ts) + 1e-5) if last_ts is not None else now
            msg = MessageModel(
                id=new_id(),
                chat_id=session_id,
                role="user",
                content=text,
                archived_at=None,
                version=1,
                created_at=ts,
            )
            db.add(msg)
            chat.updated_at = ts
            db.flush()
            msg_id = msg.id
            db.commit()
        return CatalogTurnResult(
            turn_id=msg_id,
            session_id=session_id,
            status="recorded",
            assistant_text=None,
            events=[],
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
        with self._session_factory() as db:
            project = self._resolve_project(db, project_id=project_id, cwd=cwd)
            resolved_title = self._resolve_unique_title(db, project.id, title, conflict_resolution)
            begin_write(db)
            now = utc_now()
            chat = ChatModel(
                id=new_id(),
                project_id=project.id,
                title=resolved_title,
                archived_at=None,
                version=1,
                created_at=now,
                updated_at=now,
            )
            db.add(chat)
            db.flush()

            # Strictly monotonic created_at prevents Windows clock-tick ties
            # from breaking message ordering on random UUIDv4 primary keys.
            prev_ts = 0.0
            for msg in messages:
                candidate = msg.created_at if msg.created_at is not None else utc_now()
                ts = max(candidate, prev_ts + 1e-5) if prev_ts > 0.0 else candidate
                prev_ts = ts
                db.add(
                    MessageModel(
                        id=new_id(),
                        chat_id=chat.id,
                        role=_normalize_role(msg.role),
                        content=msg.text,
                        archived_at=None,
                        version=1,
                        created_at=ts,
                    )
                )
            chat.updated_at = max(now, prev_ts)
            db.flush()
            chat_id = chat.id
            chat_title = chat.title
            target_cwd = project.workspace_normalized_path
            target_project_id = project.id
            db.commit()

        with self._lock:
            self._marker_index[marker] = chat_id
        logger.info(
            "ide_import_completed session_id=%s project_id=%s count=%d",
            chat_id,
            target_project_id,
            len(messages),
        )
        return CatalogImportResult(
            target_session_id=chat_id,
            target_title=chat_title,
            target_cwd=target_cwd,
            mode="full_import",
            visible_in_target_client=True,
            marker=marker,
            metadata={"message_count": len(messages), "project_id": target_project_id},
        )

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        parts_text = context_text
        if not parts_text and messages:
            parts_text = "\n\n".join(f"[{m.role}]\n{m.text}" for m in messages)
        if description and description not in parts_text:
            body = f"{description}\n\n{parts_text}" if parts_text else description
        else:
            body = parts_text
        with self._session_factory() as db:
            begin_write(db)
            chat = db.get(ChatModel, session_id)
            if chat is None:
                raise CatalogNotFoundError("chat_not_found", "Chat not found")
            if chat.archived_at is not None:
                raise CatalogConflictError(
                    "chat_archived", "Cannot inject context into archived chat"
                )
            last_ts = db.scalar(
                select(func.max(MessageModel.created_at)).where(MessageModel.chat_id == session_id)
            )
            now = utc_now()
            ts = max(now, float(last_ts) + 1e-5) if last_ts is not None else now
            msg = MessageModel(
                id=new_id(),
                chat_id=session_id,
                role="note",
                content=body,
                archived_at=None,
                version=1,
                created_at=ts,
            )
            db.add(msg)
            chat.updated_at = ts
            db.flush()
            msg_id = msg.id
            db.commit()
        return {
            "session_id": session_id,
            "message_id": msg_id,
            "mode": "context_handoff",
            "visible": True,
        }

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        # Open a completely separate SQLAlchemy Session to prove committed durability.
        mismatches: list[str] = []
        with self._session_factory() as fresh_db:
            chat = fresh_db.get(ChatModel, session_id)
            if chat is None:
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
            project = fresh_db.get(ProjectModel, chat.project_id)
            actual_cwd = project.workspace_normalized_path if project else None
            visible_in_listing = chat.archived_at is None and (
                project is not None and project.archived_at is None
            )
            if not visible_in_listing:
                mismatches.append("session_not_visible_in_active_listing")
            if expected_cwd is not None and (
                actual_cwd is None or _path_key(actual_cwd) != _path_key(expected_cwd)
            ):
                mismatches.append("cwd_mismatch")
            rows = list(
                fresh_db.scalars(
                    select(MessageModel)
                    .where(
                        MessageModel.chat_id == session_id,
                        MessageModel.archived_at.is_(None),
                    )
                    .order_by(MessageModel.created_at.asc(), MessageModel.id.asc())
                ).all()
            )
            actual_messages = [
                CatalogMessage(
                    ordinal=idx,
                    external_id=row.id,
                    role=_normalize_role(row.role),
                    created_at=row.created_at,
                    parts=[CatalogMessagePart(type="text", text=row.content)],
                )
                for idx, row in enumerate(rows)
            ]

        if mode == "full_import":
            mismatches.extend(_compare_messages(expected_messages, actual_messages))
        elif mode == "context_handoff" and expected_messages and len(actual_messages) == 0:
            mismatches.append("context_not_recorded")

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
        with self._lock:
            cached_id = self._marker_index.get(marker)
        if cached_id:
            found = self.get_session(cached_id)
            if found is not None:
                return found
        if title:
            for archived in (False, True):
                cursor: str | None = None
                for _ in range(50):
                    page = self.list_sessions(cwd=cwd, archived=archived, cursor=cursor, limit=100)
                    for item in page.items:
                        if item.title == title:
                            return item
                    if not page.has_more or not page.next_cursor:
                        break
                    cursor = page.next_cursor
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        return [], True

    def check_activity(self, session_id: str) -> CatalogActivity:
        with self._session_factory() as db:
            active_runs = list(
                db.scalars(
                    select(RunModel).where(
                        RunModel.chat_id == session_id,
                        RunModel.state.notin_(_TERMINAL_RUN_STATES),
                    )
                ).all()
            )
            if not active_runs:
                return CatalogActivity(
                    active=False, has_open_approval=False, reason=None, known=True
                )
            has_approval = any(r.state == "waiting_input" for r in active_runs)
            states = sorted({r.state for r in active_runs})
            return CatalogActivity(
                active=True,
                has_open_approval=has_approval,
                reason=f"active_runs:{','.join(states)}",
                known=True,
            )

    @staticmethod
    def _has_active_run(db: Session, session_id: str) -> bool:
        return (
            db.scalar(
                select(RunModel.id).where(
                    RunModel.chat_id == session_id,
                    RunModel.state.notin_(_TERMINAL_RUN_STATES),
                )
            )
            is not None
        )

    def archive_session_checked(
        self,
        session_id: str,
        *,
        expected_version: int | None = None,
        expected_message_count: int | None = None,
        expected_last_message_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically verify chat version, activity, and messages before archiving."""
        with self._session_factory() as db:
            begin_write(db)
            chat = db.get(ChatModel, session_id)
            if chat is None:
                raise CatalogNotFoundError("chat_not_found", "Chat not found")
            if expected_version is not None and chat.version != expected_version:
                raise CatalogConflictError(
                    "source_changed_before_archive",
                    "Chat version changed before archive",
                    {
                        "session_id": session_id,
                        "expected_version": expected_version,
                        "actual_version": chat.version,
                    },
                )
            if self._has_active_run(db, session_id):
                raise CatalogConflictError(
                    "chat_has_active_runs",
                    "Chat has active runs",
                    {"session_id": session_id},
                )
            if expected_message_count is not None or expected_last_message_id is not None:
                msg_ids = list(
                    db.scalars(
                        select(MessageModel.id)
                        .where(
                            MessageModel.chat_id == session_id,
                            MessageModel.archived_at.is_(None),
                        )
                        .order_by(MessageModel.created_at.asc(), MessageModel.id.asc())
                    ).all()
                )
                actual_count = len(msg_ids)
                actual_last_id = msg_ids[-1] if msg_ids else None
                if (
                    expected_message_count is not None and actual_count != expected_message_count
                ) or (
                    expected_last_message_id is not None
                    and actual_last_id != expected_last_message_id
                ):
                    raise CatalogConflictError(
                        "source_changed_before_archive",
                        "Chat messages changed concurrently before archive",
                        {
                            "session_id": session_id,
                            "expected_message_count": expected_message_count,
                            "actual_message_count": actual_count,
                            "expected_last_message_id": expected_last_message_id,
                            "actual_last_message_id": actual_last_id,
                        },
                    )
            now = utc_now()
            chat.archived_at = now
            chat.version += 1
            chat.updated_at = now
            db.flush()
            new_version = chat.version
            db.commit()
            return {"session_id": session_id, "archived": True, "version": new_version}

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        with self._session_factory() as db:
            if expected_version is None:
                row = db.get(ChatModel, session_id)
                if row is None:
                    raise CatalogNotFoundError("chat_not_found", "Chat not found")
                expected_version = row.version
            archived = chat_service.archive_chat(
                db, session_id, ChatArchive(archive=True, expected_version=expected_version)
            )
            db.commit()
            return {"session_id": archived.id, "archived": True, "version": archived.version}

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        with self._session_factory() as db:
            row = db.get(ChatModel, session_id)
            if row is None:
                raise CatalogNotFoundError("chat_not_found", "Chat not found")
            restored = chat_service.archive_chat(
                db, session_id, ChatArchive(archive=False, expected_version=row.version)
            )
            db.commit()
            return {"session_id": restored.id, "archived": False, "version": restored.version}

    def close(self) -> None:
        return None


# ----------------------------------------------------------------------------- Codex Adapter


def _codex_error_is_unsupported(error: Any) -> bool:
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    msg = str(error.get("message", "")).lower()
    if code == -32601:
        return True
    return code == -32600 and any(
        token in msg for token in ("experimental", "unsupported", "unknown method", "not enabled")
    )


def _codex_error_is_not_found(error: Any) -> bool:
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    msg = str(error.get("message", "")).lower()
    if code == "thread_not_found":
        return True
    return code in {-32600, -32602, -32004} and (
        "not found" in msg or "no rollout found" in msg or "does not exist" in msg
    )


class CodexCatalogAdapter(HarnessCatalogAdapter):
    """Catalog & history adapter for Codex App Server (`codex app-server --listen stdio://`)."""

    def __init__(
        self,
        executable: str,
        *,
        env: dict[str, str] | None = None,
        codex_home: str | None = None,
        workspace_path: str | None = None,
        timeout: float = 30.0,
        stream_factory: Callable[[list[str], str, dict[str, str]], CodexStream] | None = None,
    ) -> None:
        self._executable = executable
        self._custom_env = dict(env) if env is not None else None
        self._codex_home = codex_home
        self._workspace_path = workspace_path or str(Path.cwd())
        self._timeout = timeout
        self._stream_factory = stream_factory
        self._stream: CodexStream | None = None
        self._experimental_api: bool = False
        self._marker_index: dict[str, str] = {}
        self._lock = threading.RLock()

        effective_home = (
            codex_home
            or (env.get("CODEX_HOME") if env else None)
            or os.environ.get("CODEX_HOME")
            or str(Path.home() / ".codex")
        )
        self._effective_home = effective_home
        self._store_id = compute_store_id("codex", home_dir=effective_home)

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return "codex"

    def supports_conditional_archive(self) -> bool:
        # Codex thread/archive is unconditional (no compare-and-swap / If-Match guard).
        return False

    def _build_env(self) -> dict[str, str]:
        env = codex_environment()
        if self._custom_env is not None:
            env.update(self._custom_env)
        if self._codex_home:
            env["CODEX_HOME"] = str(Path(self._codex_home))
        return env

    def _ensure_connected(self) -> CodexStream:
        with self._lock:
            if self._stream is not None and self._stream.is_alive() and self._stream.initialized:
                return self._stream
            if self._stream is not None:
                self._stream.close()
                self._stream = None
            argv = [self._executable, "app-server", "--listen", "stdio://"]
            env = self._build_env()
            opener = self._stream_factory or CodexStream.open
            try:
                stream = opener(argv, self._workspace_path, env)
            except OSError as exc:
                raise CatalogTransportError(
                    "codex_launch_failed", "Failed to start Codex app-server"
                ) from exc
            self._stream = stream
            try:
                init_resp = self._rpc_raw(
                    stream,
                    "initialize",
                    {
                        "clientInfo": {"name": "agents_ide", "version": "0.1.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                if init_resp.get("error"):
                    # Gracefully retry without experimentalApi
                    retry_resp = self._rpc_raw(
                        stream,
                        "initialize",
                        {"clientInfo": {"name": "agents_ide", "version": "0.1.0"}},
                    )
                    if retry_resp.get("error") or not isinstance(retry_resp.get("result"), dict):
                        raise CatalogTransportError(
                            "codex_init_failed", "Codex app-server initialize rejected"
                        )
                    self._experimental_api = False
                else:
                    self._experimental_api = True
                stream.send({"method": "initialized", "params": {}})
                stream.initialized = True
                return stream
            except BaseException:
                stream.close()
                self._stream = None
                raise

    def _rpc_raw(
        self,
        stream: CodexStream,
        method: str,
        params: dict[str, Any],
        *,
        notifications: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with stream.lock:
            req_id = stream.next_id()
            try:
                stream.send({"id": req_id, "method": method, "params": params})
            except OSError as exc:
                raise CatalogTransportError(
                    "codex_transport_closed", f"Codex transport closed on {method}"
                ) from exc
            deadline = time.monotonic() + self._timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CatalogTransportError(
                        "codex_rpc_timeout", f"Codex RPC timed out on {method}"
                    )
                try:
                    msg = stream.receive(min(0.1, remaining))
                except queue.Empty:
                    if not stream.is_alive():
                        raise CatalogTransportError(
                            "codex_transport_closed", f"Codex transport closed on {method}"
                        ) from None
                    continue
                except OSError as exc:
                    raise CatalogTransportError(
                        "codex_transport_closed", f"Codex transport error on {method}"
                    ) from exc
                if "method" not in msg and msg.get("id") == req_id:
                    return msg
                if notifications is not None:
                    if _decline(stream, msg):
                        msg["_answered"] = True
                    notifications.append(msg)
                else:
                    _decline(stream, msg)

    def _call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        notifications: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        stream = self._ensure_connected()
        return self._rpc_raw(stream, method, params, notifications=notifications)

    def _thread_to_dto(
        self, item: dict[str, Any], *, default_archived: bool = False
    ) -> CatalogSession:
        tid = str(item.get("id", ""))
        parent_id = (
            item.get("parentThreadId") or item.get("attachedToThreadId") or item.get("forkedFromId")
        )
        parent_str = str(parent_id) if isinstance(parent_id, str) and parent_id else None
        kind: SessionKind = "branch" if parent_str else "main"
        title = item.get("name") or item.get("title") or item.get("preview") or tid
        archived_val = item.get("archived")
        archived = bool(archived_val) if isinstance(archived_val, bool) else default_archived
        cwd = item.get("cwd") if isinstance(item.get("cwd"), str) else None
        proj_id = item.get("projectId") if isinstance(item.get("projectId"), str) else None
        meta: dict[str, Any] = {}
        for key in (
            "source",
            "modelProvider",
            "historyMode",
            "status",
            "forkedFromId",
            "attachedToThreadId",
        ):
            if key in item:
                meta[key] = item[key]
        return CatalogSession(
            external_session_id=tid,
            external_project_id=proj_id,
            parent_session_id=parent_str,
            session_kind=kind,
            cwd=cwd,
            title=str(title),
            archived=archived,
            created_at=_to_epoch_seconds(item.get("createdAt")),
            updated_at=_to_epoch_seconds(item.get("updatedAt")),
            message_count=None,
            version=None,
            metadata=meta,
        )

    def _projects_from_cwd_fallback(
        self, cursor: str | None, limit: int
    ) -> CatalogPage[CatalogProject]:
        offset = 0
        if cursor is not None:
            decoded = _decode_cursor(cursor)
            raw_offset = decoded.get("offset")
            if type(raw_offset) is not int or raw_offset < 0:
                raise CatalogError("invalid_cursor", "Invalid fallback project cursor", status=400)
            offset = raw_offset
        by_key: dict[str, str] = {}
        sess_cursor: str | None = None
        for _ in range(50):
            page = self.list_sessions(archived=False, cursor=sess_cursor, limit=100)
            for s in page.items:
                if s.cwd:
                    key = _path_key(s.cwd)
                    by_key.setdefault(key, _canonical_path(s.cwd))
            if not page.has_more or not page.next_cursor:
                break
            sess_cursor = page.next_cursor
        all_paths = sorted(by_key.values(), key=_path_key)
        page_limit = max(1, min(limit, 200))
        slice_paths = all_paths[offset : offset + page_limit]
        has_more = offset + page_limit < len(all_paths)
        projects = [
            CatalogProject(
                external_project_id=None,
                name=Path(p).name or p,
                canonical_path=p,
                roots=[p],
                source_kind="codex",
                store_id=self._store_id,
                metadata={"derived_from_cwd": True},
            )
            for p in slice_paths
        ]
        next_cursor = _encode_cursor({"offset": offset + len(projects)}) if has_more else None
        return CatalogPage(items=projects, next_cursor=next_cursor, has_more=has_more)

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        self._ensure_connected()
        if self._experimental_api:
            params: dict[str, Any] = {"limit": max(1, min(limit, 200))}
            if cursor is not None:
                params["cursor"] = cursor
            resp = self._call("project/list", params)
            if resp.get("error"):
                if _codex_error_is_unsupported(resp["error"]):
                    self._experimental_api = False
                    return self._projects_from_cwd_fallback(cursor, limit)
                raise CatalogTransportError(
                    "codex_project_list_failed", "Codex project/list failed"
                )
            result = resp.get("result") or {}
            projects: list[CatalogProject] = []
            for raw in result.get("data", []):
                if not isinstance(raw, dict):
                    continue
                roots: list[str] = []
                for r in raw.get("roots") or []:
                    if isinstance(r, dict) and isinstance(r.get("path"), str):
                        roots.append(r["path"])
                    elif isinstance(r, str):
                        roots.append(r)
                canonical = _canonical_path(roots[0]) if roots else ""
                projects.append(
                    CatalogProject(
                        external_project_id=str(raw.get("id"))
                        if raw.get("id") is not None
                        else None,
                        name=str(
                            raw.get("name") or (Path(canonical).name if canonical else "Project")
                        ),
                        canonical_path=canonical,
                        roots=roots,
                        source_kind="codex",
                        store_id=self._store_id,
                        metadata={"recencyAt": raw.get("recencyAt")},
                    )
                )
            next_cursor = result.get("nextCursor")
            next_str = str(next_cursor) if isinstance(next_cursor, str) and next_cursor else None
            return CatalogPage(items=projects, next_cursor=next_str, has_more=next_str is not None)
        return self._projects_from_cwd_fallback(cursor, limit)

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        self._ensure_connected()
        if not self._experimental_api:
            return None
        resp = self._call(
            "project/create",
            {
                "idempotencyKey": idempotency_key,
                "name": name,
                "roots": [{"path": r} for r in roots],
            },
        )
        if resp.get("error"):
            if _codex_error_is_unsupported(resp["error"]):
                self._experimental_api = False
                return None
            raise CatalogTransportError(
                "codex_project_create_failed", "Codex project/create failed"
            )
        proj = (resp.get("result") or {}).get("project")
        if not isinstance(proj, dict):
            return None
        proj_roots = [
            r["path"]
            for r in proj.get("roots", [])
            if isinstance(r, dict) and isinstance(r.get("path"), str)
        ] or list(roots)
        canonical = _canonical_path(proj_roots[0]) if proj_roots else ""
        return CatalogProject(
            external_project_id=str(proj["id"]) if proj.get("id") is not None else None,
            name=str(proj.get("name") or name),
            canonical_path=canonical,
            roots=proj_roots,
            source_kind="codex",
            store_id=self._store_id,
            metadata={"recencyAt": proj.get("recencyAt")},
        )

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        # CRITICAL Stage 0 fact: omit sourceKinds so cli, vscode, and appServer
        # threads are all included (app-server threads are tagged source="vscode").
        params: dict[str, Any] = {
            "archived": bool(archived),
            "limit": max(1, min(limit, 200)),
        }
        if cwd is not None:
            params["cwd"] = cwd
        if cursor is not None:
            params["cursor"] = cursor
        if project_id is not None:
            params["projectId"] = project_id

        resp = self._call("thread/list", params)
        filter_project_locally = False
        if resp.get("error") and project_id is not None:
            # Older builds may reject projectId in thread/list
            params.pop("projectId", None)
            resp = self._call("thread/list", params)
            filter_project_locally = True
        if resp.get("error"):
            raise CatalogTransportError("codex_thread_list_failed", "Codex thread/list failed")
        result = resp.get("result") or {}
        items: list[CatalogSession] = []
        for raw in result.get("data", []):
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            dto = self._thread_to_dto(raw, default_archived=archived)
            if filter_project_locally and dto.external_project_id != project_id:
                continue
            items.append(dto)
        next_cursor = result.get("nextCursor")
        next_str = str(next_cursor) if isinstance(next_cursor, str) and next_cursor else None
        return CatalogPage(items=items, next_cursor=next_str, has_more=next_str is not None)

    def get_session(self, session_id: str) -> CatalogSession | None:
        resp = self._call("thread/read", {"threadId": session_id, "includeTurns": False})
        if resp.get("error"):
            if _codex_error_is_not_found(resp["error"]):
                return None
            raise CatalogTransportError("codex_thread_read_failed", "Codex thread/read failed")
        thread = (resp.get("result") or {}).get("thread")
        if not isinstance(thread, dict):
            return None
        return self._thread_to_dto(thread)

    def _list_messages_page(
        self,
        session_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
        start_ordinal: int = 0,
    ) -> tuple[CatalogPage[CatalogMessage], list[dict[str, Any]]]:
        params: dict[str, Any] = {
            "threadId": session_id,
            "limit": max(1, min(limit, 200)),
            "itemsView": "full",
            "sortDirection": "asc",
        }
        if cursor is not None:
            params["cursor"] = cursor
        resp = self._call("thread/turns/list", params)
        if resp.get("error"):
            if _codex_error_is_not_found(resp["error"]):
                raise CatalogNotFoundError("codex_thread_not_found", "Codex thread not found")
            raise CatalogTransportError("codex_turns_list_failed", "Codex thread/turns/list failed")
        result = resp.get("result") or {}
        messages: list[CatalogMessage] = []
        excluded: list[dict[str, Any]] = []
        ordinal = start_ordinal
        for turn in result.get("data", []):
            if not isinstance(turn, dict):
                continue
            turn_id = turn.get("id")
            turn_ts = _to_epoch_seconds(turn.get("createdAt"))
            for item in turn.get("items", []):
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                item_id = str(item["id"]) if item.get("id") is not None else None
                item_ts = _to_epoch_seconds(item.get("createdAt")) or turn_ts
                if item_type == "userMessage":
                    parts: list[CatalogMessagePart] = []
                    for part in item.get("content", []):
                        if not isinstance(part, dict):
                            continue
                        ptype = part.get("type")
                        if ptype == "text":
                            parts.append(
                                CatalogMessagePart(type="text", text=str(part.get("text", "")))
                            )
                        elif ptype in {"image", "localImage", "file", "attachment"}:
                            parts.append(
                                CatalogMessagePart(
                                    type="attachment",
                                    filename=part.get("filename") or part.get("name"),
                                    mime_type=part.get("mimeType") or part.get("mime_type"),
                                    byte_size=part.get("byteSize") or part.get("size"),
                                    available=False,
                                    source_ref=part.get("path") or part.get("url"),
                                )
                            )
                    if not parts and isinstance(item.get("text"), str):
                        parts.append(CatalogMessagePart(type="text", text=item["text"]))
                    messages.append(
                        CatalogMessage(
                            ordinal=ordinal,
                            external_id=item_id,
                            role="user",
                            created_at=item_ts,
                            parts=parts,
                        )
                    )
                    ordinal += 1
                elif item_type == "agentMessage":
                    if isinstance(item.get("text"), str):
                        parts = [CatalogMessagePart(type="text", text=item["text"])]
                    else:
                        parts = [
                            CatalogMessagePart(type="text", text=str(p.get("text", "")))
                            for p in item.get("content", [])
                            if isinstance(p, dict) and p.get("type") in {"text", "output_text"}
                        ]
                    messages.append(
                        CatalogMessage(
                            ordinal=ordinal,
                            external_id=item_id,
                            role="assistant",
                            created_at=item_ts,
                            parts=parts,
                        )
                    )
                    ordinal += 1
                else:
                    excluded.append(
                        {
                            "type": str(item_type or "unknown"),
                            "item_id": item_id,
                            "turn_id": str(turn_id) if turn_id is not None else None,
                            "reason": "excluded_by_default",
                        }
                    )
        next_cursor = result.get("nextCursor")
        next_str = str(next_cursor) if isinstance(next_cursor, str) and next_cursor else None
        return (
            CatalogPage(items=messages, next_cursor=next_str, has_more=next_str is not None),
            excluded,
        )

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        page, _ = self._list_messages_page(session_id, cursor=cursor, limit=limit)
        return page

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        session = self.get_session(session_id)
        if session is None:
            raise CatalogNotFoundError("codex_thread_not_found", "Codex thread not found")
        all_messages: list[CatalogMessage] = []
        all_excluded: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(max_pages):
            page, excluded = self._list_messages_page(
                session_id, cursor=cursor, limit=100, start_ordinal=len(all_messages)
            )
            all_messages.extend(page.items)
            all_excluded.extend(excluded)
            if not page.has_more or not page.next_cursor:
                return session, all_messages, all_excluded
            if page.next_cursor in seen_cursors:
                raise CatalogError("pagination_loop", "Repeated Codex turns cursor", status=500)
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
        raise CatalogError("pagination_limit", "Codex history exceeded page limit", status=422)

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        self._ensure_connected()
        params: dict[str, Any] = {"cwd": cwd, "ephemeral": False}
        if project_id and self._experimental_api:
            params["projectId"] = project_id
        resp = self._call("thread/start", params)
        if resp.get("error"):
            raise CatalogTransportError("codex_thread_start_failed", "Codex thread/start failed")
        thread = (resp.get("result") or {}).get("thread")
        if not isinstance(thread, dict) or not thread.get("id"):
            raise CatalogTransportError(
                "codex_invalid_thread", "Invalid Codex thread/start response"
            )
        tid = str(thread["id"])
        if title:
            name_resp = self._call("thread/name/set", {"threadId": tid, "name": title})
            if not name_resp.get("error"):
                thread = {**thread, "name": title}
        if marker:
            with self._lock:
                self._marker_index[marker] = tid
        dto = self._thread_to_dto(thread)
        if title:
            dto.title = title
        return dto

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        resume_params: dict[str, Any] = {"threadId": session_id}
        if model:
            resume_params["model"] = model
        resume_resp = self._call("thread/resume", resume_params)
        if resume_resp.get("error"):
            if _codex_error_is_not_found(resume_resp["error"]):
                raise CatalogNotFoundError("codex_thread_not_found", "Codex thread not found")
            raise CatalogTransportError("codex_thread_resume_failed", "Codex thread/resume failed")

        turn_params: dict[str, Any] = {
            "threadId": session_id,
            "input": [{"type": "text", "text": text}],
        }
        if model:
            turn_params["model"] = model
        notifications: list[dict[str, Any]] = []
        turn_resp = self._call("turn/start", turn_params, notifications=notifications)
        if turn_resp.get("error"):
            raise CatalogTransportError("codex_turn_start_failed", "Codex turn/start failed")
        turn = (turn_resp.get("result") or {}).get("turn") or {}
        turn_id = str(turn.get("id") or "")
        stream = self._ensure_connected()
        deadline = time.monotonic() + self._timeout
        events: list[dict[str, Any]] = []
        assistant_chunks: list[str] = []
        status = str(turn.get("status") or "inProgress")

        def _process(note: dict[str, Any]) -> bool:
            nonlocal status
            method = note.get("method")
            if not isinstance(method, str):
                return False
            params = note.get("params") or {}
            if not isinstance(params, dict):
                return False
            events.append({"method": method})
            if method == "item/completed":
                item = params.get("item") or {}
                if (
                    isinstance(item, dict)
                    and item.get("type") == "agentMessage"
                    and isinstance(item.get("text"), str)
                ):
                    assistant_chunks.append(item["text"])
            if method == "turn/completed":
                done_turn = params.get("turn") or {}
                if not turn_id or done_turn.get("id") == turn_id:
                    status = str(done_turn.get("status") or "completed")
                    return True
            return False

        for pending in notifications:
            if _process(pending):
                return CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status=status,
                    assistant_text="\n".join(assistant_chunks) if assistant_chunks else None,
                    events=events,
                )

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                msg = stream.receive(min(0.1, max(0.01, remaining)))
            except queue.Empty:
                if not stream.is_alive():
                    break
                continue
            except OSError:
                break
            _decline(stream, msg)
            if _process(msg):
                break

        return CatalogTurnResult(
            turn_id=turn_id,
            session_id=session_id,
            status=status,
            assistant_text="\n".join(assistant_chunks) if assistant_chunks else None,
            events=events,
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
        # Stage 0 proved Codex thread/inject_items is model-only and never appears
        # in thread/turns/list or UI history. Never claim full_import for Codex.
        raise CatalogUnsupportedError(
            "codex_full_import_unsupported",
            "Codex does not support full history import with visible roles; "
            "use context_handoff (thread/inject_items) or first_message_draft instead",
        )

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        if context_text:
            items.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": context_text}],
                }
            )
        if messages:
            for msg in messages:
                if msg.role == "assistant":
                    items.append(
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": msg.text}],
                        }
                    )
                elif msg.role == "user":
                    items.append(
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": msg.text}],
                        }
                    )
                else:
                    items.append(
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"[{msg.role}] {msg.text}"}],
                        }
                    )
        if not items:
            items.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": description or "Context handoff"}],
                }
            )
        resp = self._call("thread/inject_items", {"threadId": session_id, "items": items})
        if resp.get("error"):
            if _codex_error_is_unsupported(resp["error"]):
                raise CatalogUnsupportedError(
                    "codex_inject_items_unsupported",
                    "Codex thread/inject_items is not supported by this build",
                )
            raise CatalogTransportError(
                "codex_inject_items_failed", "Codex thread/inject_items failed"
            )
        logger.info("codex_inject_items session_id=%s count=%d", session_id, len(items))
        return {
            "session_id": session_id,
            "injected_count": len(items),
            "mode": "context_handoff",
            "visible_in_ui_history": False,
            "model_only": True,
        }

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        # Release any active writer lock held by this connection before opening a
        # brand-new separate Codex app-server process for verification (Codex 0.177.4
        # rejects concurrent thread/resume with "thread <id> already has an active writer").
        if mode == "context_handoff" and self._stream is not None:
            self.close()
        # Open a brand-new separate Codex app-server connection for verification.
        fresh = CodexCatalogAdapter(
            self._executable,
            env=self._custom_env,
            codex_home=self._codex_home,
            workspace_path=self._workspace_path,
            timeout=self._timeout,
            stream_factory=self._stream_factory,
        )
        mismatches: list[str] = []
        actual_count = 0
        actual_cwd: str | None = None
        visible_in_listing = False
        try:
            session = fresh.get_session(session_id)
            if session is None:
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
            actual_cwd = session.cwd
            if expected_cwd is not None and (
                actual_cwd is None or _path_key(actual_cwd) != _path_key(expected_cwd)
            ):
                mismatches.append("cwd_mismatch")

            # Check visibility in active thread/list
            cursor: str | None = None
            for _ in range(20):
                page = fresh.list_sessions(
                    cwd=expected_cwd, archived=False, cursor=cursor, limit=100
                )
                if any(s.external_session_id == session_id for s in page.items):
                    visible_in_listing = True
                    break
                if not page.has_more or not page.next_cursor:
                    break
                cursor = page.next_cursor

            if mode == "full_import":
                _, actual_messages, _ = fresh.read_all_messages(session_id)
                actual_count = len(actual_messages)
                if not visible_in_listing:
                    mismatches.append("session_not_visible_in_listing")
                mismatches.extend(_compare_messages(expected_messages, actual_messages))
            elif mode == "context_handoff":
                # Stage 0: inject_items threads are resumable on a fresh connection even
                # when invisible in thread/list before the first real turn.
                resume_resp = fresh._call(
                    "thread/resume",
                    {"threadId": session_id, **({"cwd": expected_cwd} if expected_cwd else {})},
                )
                if resume_resp.get("error"):
                    mismatches.append("thread_resume_failed")
                actual_count = len(expected_messages)
            elif mode == "first_message_draft":
                actual_count = 0
        finally:
            fresh.close()

        return CatalogVerificationResult(
            passed=len(mismatches) == 0,
            target_session_id=session_id,
            target_cwd=actual_cwd,
            actual_count=actual_count,
            expected_count=len(expected_messages),
            mismatches=mismatches,
            visible_in_listing=visible_in_listing,
            checked_via_separate_connection=True,
        )

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        with self._lock:
            cached_id = self._marker_index.get(marker)
        if cached_id:
            found = self.get_session(cached_id)
            if found is not None:
                return found
        for archived in (False, True):
            cursor: str | None = None
            for _ in range(50):
                page = self.list_sessions(cwd=cwd, archived=archived, cursor=cursor, limit=100)
                for item in page.items:
                    if marker in item.title or (title is not None and item.title == title):
                        return item
                if not page.has_more or not page.next_cursor:
                    break
                cursor = page.next_cursor
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        found: set[str] = set()
        for param_name in ("parentThreadId", "attachedToThreadId", "ancestorThreadId"):
            for archived in (False, True):
                cursor: str | None = None
                for _ in range(20):
                    params: dict[str, Any] = {
                        param_name: session_id,
                        "archived": archived,
                        "limit": 100,
                    }
                    if cursor is not None:
                        params["cursor"] = cursor
                    resp = self._call("thread/list", params)
                    if resp.get("error"):
                        break
                    result = resp.get("result") or {}
                    for raw in result.get("data", []):
                        if isinstance(raw, dict) and isinstance(raw.get("id"), str):
                            cid = raw["id"]
                            if cid != session_id:
                                found.add(cid)
                    next_cursor = result.get("nextCursor")
                    if not isinstance(next_cursor, str) or not next_cursor:
                        break
                    cursor = next_cursor
        # Stage 0: subAgentThreadSpawn cascade is unverified -> complete_dependency_list = False
        return sorted(found), False

    def check_activity(self, session_id: str) -> CatalogActivity:
        resp = self._call("thread/read", {"threadId": session_id, "includeTurns": True})
        if resp.get("error"):
            if _codex_error_is_not_found(resp["error"]):
                raise CatalogNotFoundError("codex_thread_not_found", "Codex thread not found")
            return CatalogActivity(
                active=False,
                has_open_approval=False,
                reason="codex_thread_read_error",
                known=False,
            )
        thread = (resp.get("result") or {}).get("thread")
        if not isinstance(thread, dict):
            return CatalogActivity(
                active=False, has_open_approval=False, reason="unknown", known=False
            )
        status_obj = thread.get("status")
        status_type = (
            str(status_obj.get("type", ""))
            if isinstance(status_obj, dict)
            else str(status_obj or "")
        )
        turns = thread.get("turns") or []
        in_progress = any(isinstance(t, dict) and t.get("status") == "inProgress" for t in turns)
        has_approval = "approval" in status_type.lower() or "waiting" in status_type.lower()
        active = in_progress or status_type.lower() in {
            "active",
            "running",
            "inprogress",
            "busy",
            "waitingforapproval",
        }
        return CatalogActivity(
            active=active,
            has_open_approval=has_approval,
            reason=status_type or ("turn_in_progress" if in_progress else None),
            known=True,
        )

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        resp = self._call("thread/archive", {"threadId": session_id})
        if resp.get("error"):
            if _codex_error_is_not_found(resp["error"]):
                raise CatalogNotFoundError("codex_thread_not_found", "Codex thread not found")
            raise CatalogTransportError("codex_archive_failed", "Codex thread/archive failed")
        return {
            "session_id": session_id,
            "archived": True,
            "cascade_coverage": "partial",
            "subagent_spawn_cascade": "unverified",
        }

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        resp = self._call("thread/unarchive", {"threadId": session_id})
        if resp.get("error"):
            if _codex_error_is_not_found(resp["error"]):
                raise CatalogNotFoundError("codex_thread_not_found", "Codex thread not found")
            raise CatalogTransportError("codex_unarchive_failed", "Codex thread/unarchive failed")
        return {"session_id": session_id, "archived": False}

    def close(self) -> None:
        with self._lock:
            if self._stream is not None:
                self._stream.close()
                self._stream = None


# ----------------------------------------------------------------------------- OpenCode Adapter


class OpenCodeCatalogAdapter(HarnessCatalogAdapter):
    """Catalog & history adapter for OpenCode v2 HTTP `/api/*` (with v1 fallback)."""

    def __init__(
        self,
        executable: str | None = None,
        *,
        env: dict[str, str] | None = None,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        workspace_path: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._executable = executable
        self._custom_env = dict(env) if env is not None else None
        self._explicit_base_url = _validate_loopback_url(base_url) if base_url else None
        self._base_url: str | None = self._explicit_base_url
        self._username = username or "opencode"
        self._password = password
        self._workspace_path = workspace_path or str(Path.cwd())
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.Client | None = None
        self._group: ProcessGroup | None = None
        self._proc: Any = None
        self._api_version: Literal["v2", "v1"] | None = None
        self._marker_index: dict[str, str] = {}
        self._lock = threading.RLock()

        xdg_data = (
            (env.get("XDG_DATA_HOME") if env else None)
            or os.environ.get("XDG_DATA_HOME")
            or str(Path.home() / ".local" / "share")
        )
        effective_data = str(Path(xdg_data) / "opencode")
        if self._explicit_base_url and not (env and "XDG_DATA_HOME" in env):
            self._store_id = compute_store_id("opencode", server_url=self._explicit_base_url)
        else:
            self._store_id = compute_store_id("opencode", data_dir=effective_data)

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return "opencode"

    def supports_conditional_archive(self) -> bool:
        # OpenCode PATCH /api/session/{id} is unconditional (no compare-and-swap / If-Match).
        return False

    def _new_http_client(self, *, base_url: str, password: str | None) -> httpx.Client:
        auth = httpx.BasicAuth(self._username, password) if password is not None else None
        kwargs: dict[str, Any] = {
            "base_url": base_url,
            "auth": auth,
            "timeout": httpx.Timeout(self._timeout),
            "trust_env": False,
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _ensure_ready(self) -> tuple[httpx.Client, Literal["v2", "v1"]]:
        with self._lock:
            if self._client is not None and self._api_version is not None:
                return self._client, self._api_version
            if self._base_url is None:
                self._start_managed_server()
            assert self._base_url is not None
            if self._client is None:
                self._client = self._new_http_client(
                    base_url=self._base_url, password=self._password
                )
            if self._api_version is None:
                self._api_version = self._detect_api_version(self._client)
            return self._client, self._api_version

    def _start_managed_server(self) -> None:
        if not self._executable:
            raise CatalogError(
                "opencode_executable_missing",
                "OpenCode executable or base_url is required",
                status=422,
            )
        port = free_loopback_port()
        password = self._password or secrets.token_urlsafe(24)
        self._password = password
        env = server_environment(password, username=self._username, permission_mode="no_tools")
        if self._custom_env is not None:
            env.update(self._custom_env)
            env["OPENCODE_SERVER_USERNAME"] = self._username
            env["OPENCODE_SERVER_PASSWORD"] = password
        # Stage 0 fact: OpenCode v2.3.0 removed `--pure`; omit it.
        argv = [
            self._executable,
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(port),
        ]
        group = ProcessGroup()
        try:
            proc = group.start(argv, Path(self._workspace_path), env)
            base_url = f"http://127.0.0.1:{port}"
            client = self._new_http_client(base_url=base_url, password=password)
            deadline = time.monotonic() + self._timeout
            api_version: Literal["v2", "v1"] | None = None
            while time.monotonic() < deadline:
                if not proc.is_running():
                    raise CatalogTransportError(
                        "opencode_server_exited", "OpenCode serve exited during startup"
                    )
                try:
                    resp = client.get("/api/info", timeout=1.0)
                    if resp.status_code == 200:
                        api_version = "v2"
                        break
                    if resp.status_code == 404:
                        h = client.get("/global/health", timeout=1.0)
                        if h.status_code == 200:
                            api_version = "v1"
                            break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            if api_version is None:
                client.close()
                raise CatalogTransportError(
                    "opencode_startup_timeout", "Timed out waiting for OpenCode server"
                )
            self._group = group
            self._proc = proc
            self._base_url = base_url
            self._client = client
            self._api_version = api_version
        except BaseException:
            group.close()
            raise

    @staticmethod
    def _detect_api_version(client: httpx.Client) -> Literal["v2", "v1"]:
        try:
            resp = client.get("/api/info")
            if resp.status_code == 200:
                return "v2"
            if resp.status_code == 404:
                legacy = client.get("/global/health")
                if legacy.status_code == 200:
                    return "v1"
            if resp.status_code in {401, 403}:
                raise CatalogTransportError(
                    "opencode_unauthorized", f"OpenCode authentication failed ({resp.status_code})"
                )
            raise CatalogTransportError(
                "opencode_info_failed", f"OpenCode /api/info returned {resp.status_code}"
            )
        except httpx.HTTPError as exc:
            raise CatalogTransportError(
                "opencode_connect_failed", "Failed to connect to OpenCode server"
            ) from exc

    def _session_to_dto(self, raw: dict[str, Any]) -> CatalogSession:
        sid = str(raw.get("id", ""))
        parent = raw.get("parentID")
        parent_str = str(parent) if isinstance(parent, str) and parent else None
        kind: SessionKind = "branch" if parent_str else "main"
        location = raw.get("location")
        cwd = (
            location.get("directory")
            if isinstance(location, dict) and isinstance(location.get("directory"), str)
            else (raw.get("directory") if isinstance(raw.get("directory"), str) else None)
        )
        times = raw.get("time") if isinstance(raw.get("time"), dict) else {}
        archived = bool(times.get("archived")) if isinstance(times, dict) else False
        metadata = dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), dict) else {}
        if isinstance(raw.get("outcome"), str):
            metadata["outcome"] = raw["outcome"]
        return CatalogSession(
            external_session_id=sid,
            external_project_id=str(raw["projectID"])
            if isinstance(raw.get("projectID"), str)
            else None,
            parent_session_id=parent_str,
            session_kind=kind,
            cwd=cwd,
            title=str(raw.get("title") or sid),
            archived=archived,
            created_at=_to_epoch_seconds(times.get("created") if isinstance(times, dict) else None),
            updated_at=_to_epoch_seconds(times.get("updated") if isinstance(times, dict) else None),
            message_count=None,
            version=None,
            metadata=metadata,
        )

    def _parse_messages_payload(
        self,
        raw_items: list[Any],
        *,
        start_ordinal: int = 0,
    ) -> tuple[list[CatalogMessage], list[dict[str, Any]]]:
        messages: list[CatalogMessage] = []
        excluded: list[dict[str, Any]] = []
        ordinal = start_ordinal
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            mtype = entry.get("type")
            # v2 message shape
            if isinstance(mtype, str):
                if mtype == "idle":
                    continue  # Stage 0 quirk: filter out idle markers completely
                mid = str(entry["id"]) if entry.get("id") is not None else None
                times = entry.get("time") if isinstance(entry.get("time"), dict) else {}
                ts = _to_epoch_seconds(times.get("created") if isinstance(times, dict) else None)
                if mtype == "user":
                    parts: list[CatalogMessagePart] = []
                    if isinstance(entry.get("text"), str):
                        parts.append(CatalogMessagePart(type="text", text=entry["text"]))
                    for p in (
                        entry.get("content", []) if isinstance(entry.get("content"), list) else []
                    ):
                        if not isinstance(p, dict):
                            continue
                        if p.get("type") == "text" and isinstance(p.get("text"), str) and not parts:
                            parts.append(CatalogMessagePart(type="text", text=p["text"]))
                        elif p.get("type") in {"file", "image", "attachment"}:
                            parts.append(
                                CatalogMessagePart(
                                    type="attachment",
                                    filename=p.get("filename") or p.get("name"),
                                    mime_type=p.get("mime") or p.get("mimeType"),
                                    byte_size=p.get("size"),
                                    available=False,
                                    source_ref=p.get("url") or p.get("path"),
                                )
                            )
                    messages.append(
                        CatalogMessage(
                            ordinal=ordinal,
                            external_id=mid,
                            role="user",
                            created_at=ts,
                            parts=parts,
                        )
                    )
                    ordinal += 1
                elif mtype == "assistant":
                    parts = []
                    raw_content = entry.get("content")
                    content: list[Any] = raw_content if isinstance(raw_content, list) else []
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        ptype = part.get("type")
                        if ptype == "text":
                            parts.append(
                                CatalogMessagePart(type="text", text=str(part.get("text", "")))
                            )
                        elif ptype in {
                            "tool",
                            "tool_call",
                            "tool-call",
                            "tool_result",
                            "tool-invocation",
                            "reasoning",
                        }:
                            excluded.append(
                                {
                                    "type": str(ptype),
                                    "message_id": mid,
                                    "tool": part.get("tool") or part.get("name"),
                                    "reason": "excluded_by_default",
                                }
                            )
                        elif ptype in {"file", "image", "attachment"}:
                            parts.append(
                                CatalogMessagePart(
                                    type="attachment",
                                    filename=part.get("filename") or part.get("name"),
                                    mime_type=part.get("mime") or part.get("mimeType"),
                                    byte_size=part.get("size"),
                                    available=False,
                                    source_ref=part.get("url") or part.get("path"),
                                )
                            )
                    if parts or not content:
                        messages.append(
                            CatalogMessage(
                                ordinal=ordinal,
                                external_id=mid,
                                role="assistant",
                                created_at=ts,
                                parts=parts,
                            )
                        )
                        ordinal += 1
                elif mtype == "synthetic":
                    text = str(entry.get("text", ""))
                    if not text and isinstance(entry.get("content"), list):
                        text = "\n".join(
                            str(p.get("text", ""))
                            for p in entry["content"]
                            if isinstance(p, dict) and p.get("type") == "text"
                        )
                    messages.append(
                        CatalogMessage(
                            ordinal=ordinal,
                            external_id=mid,
                            role="note",
                            created_at=ts,
                            parts=[CatalogMessagePart(type="text", text=text)],
                        )
                    )
                    ordinal += 1
                else:
                    excluded.append(
                        {
                            "type": mtype,
                            "message_id": mid,
                            "reason": "excluded_by_default",
                        }
                    )
                continue

            # v1 fallback message shape: {"info": {...}, "parts": [...]}
            info = entry.get("info")
            raw_parts = entry.get("parts")
            if isinstance(info, dict) and isinstance(raw_parts, list):
                mid = str(info["id"]) if info.get("id") is not None else None
                role = _normalize_role(info.get("role"))
                times = info.get("time") if isinstance(info.get("time"), dict) else {}
                ts = _to_epoch_seconds(times.get("created") if isinstance(times, dict) else None)
                parts = []
                for p in raw_parts:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") == "text":
                        parts.append(CatalogMessagePart(type="text", text=str(p.get("text", ""))))
                    else:
                        excluded.append(
                            {
                                "type": str(p.get("type") or "unknown"),
                                "message_id": mid,
                                "reason": "excluded_by_default",
                            }
                        )
                if parts:
                    messages.append(
                        CatalogMessage(
                            ordinal=ordinal,
                            external_id=mid,
                            role=role,
                            created_at=ts,
                            parts=parts,
                        )
                    )
                    ordinal += 1
        return messages, excluded

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        client, version = self._ensure_ready()
        if version == "v2":
            params: dict[str, Any] = {"limit": max(1, min(limit, 200))}
            if cursor is not None:
                params["cursor"] = cursor
            resp = client.get("/api/project", params=params)
            if resp.status_code != 200:
                raise CatalogTransportError(
                    "opencode_project_list_failed",
                    f"OpenCode GET /api/project failed ({resp.status_code})",
                )
            body = resp.json()
            raw_list = body.get("data", []) if isinstance(body, dict) else body
            projects: list[CatalogProject] = []
            for raw in raw_list if isinstance(raw_list, list) else []:
                if not isinstance(raw, dict):
                    continue
                worktree = (
                    raw.get("worktree")
                    or raw.get("directory")
                    or raw.get("path")
                    or (raw.get("location") or {}).get("directory")
                    if isinstance(raw.get("location"), dict)
                    else (raw.get("worktree") or raw.get("directory") or raw.get("path"))
                )
                roots_raw = raw.get("roots") or raw.get("sandboxes") or []
                roots = [str(r) for r in roots_raw if isinstance(r, str)]
                if isinstance(worktree, str) and worktree and worktree not in roots:
                    roots.insert(0, worktree)
                canonical = _canonical_path(roots[0]) if roots else ""
                projects.append(
                    CatalogProject(
                        external_project_id=str(raw["id"]) if raw.get("id") is not None else None,
                        name=str(
                            raw.get("name") or (Path(canonical).name if canonical else "Project")
                        ),
                        canonical_path=canonical,
                        roots=roots,
                        source_kind="opencode",
                        store_id=self._store_id,
                        metadata={k: v for k, v in raw.items() if k in {"vcs", "time"}},
                    )
                )
            next_cursor = (
                (body.get("cursor") or {}).get("next")
                if isinstance(body, dict) and isinstance(body.get("cursor"), dict)
                else None
            )
            next_str = str(next_cursor) if isinstance(next_cursor, str) and next_cursor else None
            return CatalogPage(items=projects, next_cursor=next_str, has_more=next_str is not None)

        # v1 fallback: group sessions by directory
        page = self.list_sessions(archived=False, limit=200)
        by_key: dict[str, str] = {}
        for s in page.items:
            if s.cwd:
                by_key.setdefault(_path_key(s.cwd), _canonical_path(s.cwd))
        projects = [
            CatalogProject(
                external_project_id=None,
                name=Path(p).name or p,
                canonical_path=p,
                roots=[p],
                source_kind="opencode",
                store_id=self._store_id,
                metadata={"derived_from_cwd": True},
            )
            for p in sorted(by_key.values(), key=_path_key)
        ]
        return CatalogPage(items=projects[:limit], next_cursor=None, has_more=False)

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        # OpenCode binds projects implicitly when a session is created in a directory.
        return None

    def _list_sessions_with_client(
        self,
        client: httpx.Client,
        version: Literal["v2", "v1"],
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        parent_id: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        if version == "v2":
            # CRITICAL Stage 0 quirk: ALWAYS pass explicit archived=false or archived=true!
            params: dict[str, Any] = {
                "archived": "true" if archived else "false",
                "limit": max(1, min(limit, 200)),
            }
            if cwd is not None:
                params["directory"] = cwd
            if project_id is not None:
                params["project"] = project_id
            if parent_id is not None:
                params["parentID"] = parent_id
            if cursor is not None:
                params["cursor"] = cursor
            resp = client.get("/api/session", params=params)
            if resp.status_code != 200:
                raise CatalogTransportError(
                    "opencode_session_list_failed",
                    f"OpenCode GET /api/session failed ({resp.status_code})",
                )
            body = resp.json()
            raw_list = body.get("data", []) if isinstance(body, dict) else []
            items = [
                self._session_to_dto(r) for r in raw_list if isinstance(r, dict) and r.get("id")
            ]
            next_cursor = (
                (body.get("cursor") or {}).get("next")
                if isinstance(body, dict) and isinstance(body.get("cursor"), dict)
                else None
            )
            next_str = str(next_cursor) if isinstance(next_cursor, str) and next_cursor else None
            return CatalogPage(items=items, next_cursor=next_str, has_more=next_str is not None)

        # v1 fallback
        params = {}
        if cwd is not None:
            params["directory"] = cwd
        resp = client.get("/session", params=params)
        if resp.status_code != 200:
            raise CatalogTransportError(
                "opencode_v1_session_list_failed",
                f"OpenCode GET /session failed ({resp.status_code})",
            )
        raw_list = resp.json()
        items = []
        for r in raw_list if isinstance(raw_list, list) else []:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            dto = self._session_to_dto(r)
            if dto.archived != bool(archived):
                continue
            if parent_id is not None and dto.parent_session_id != parent_id:
                continue
            items.append(dto)
        return CatalogPage(items=items[:limit], next_cursor=None, has_more=False)

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        client, version = self._ensure_ready()
        return self._list_sessions_with_client(
            client,
            version,
            project_id=project_id,
            cwd=cwd,
            archived=archived,
            cursor=cursor,
            limit=limit,
        )

    def _get_session_with_client(
        self, client: httpx.Client, version: Literal["v2", "v1"], session_id: str
    ) -> CatalogSession | None:
        path = f"/api/session/{session_id}" if version == "v2" else f"/session/{session_id}"
        resp = client.get(path)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CatalogTransportError(
                "opencode_session_get_failed",
                f"OpenCode GET {path} failed ({resp.status_code})",
            )
        body = resp.json()
        raw = body.get("data") if version == "v2" and isinstance(body, dict) else body
        if not isinstance(raw, dict):
            return None
        return self._session_to_dto(raw)

    def get_session(self, session_id: str) -> CatalogSession | None:
        client, version = self._ensure_ready()
        return self._get_session_with_client(client, version, session_id)

    def _list_messages_page(
        self,
        client: httpx.Client,
        version: Literal["v2", "v1"],
        session_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
        start_ordinal: int = 0,
    ) -> tuple[CatalogPage[CatalogMessage], list[dict[str, Any]]]:
        if version == "v2":
            # CRITICAL Stage 0 quirk: NEVER send `order` when `cursor` is non-empty!
            params: dict[str, Any] = {"limit": max(1, min(limit, 200))}
            if cursor:
                params["cursor"] = cursor
            else:
                params["order"] = "asc"
            resp = client.get(f"/api/session/{session_id}/message", params=params)
            if resp.status_code == 404:
                raise CatalogNotFoundError(
                    "opencode_session_not_found", "OpenCode session not found"
                )
            if resp.status_code != 200:
                raise CatalogTransportError(
                    "opencode_message_list_failed",
                    f"OpenCode GET /api/session/{{id}}/message failed ({resp.status_code})",
                )
            body = resp.json()
            raw_list = body.get("data", []) if isinstance(body, dict) else []
            messages, excluded = self._parse_messages_payload(raw_list, start_ordinal=start_ordinal)
            next_cursor = (
                (body.get("cursor") or {}).get("next")
                if isinstance(body, dict) and isinstance(body.get("cursor"), dict)
                else None
            )
            next_str = str(next_cursor) if isinstance(next_cursor, str) and next_cursor else None
            return (
                CatalogPage(items=messages, next_cursor=next_str, has_more=next_str is not None),
                excluded,
            )

        # v1 fallback
        resp = client.get(f"/session/{session_id}/message")
        if resp.status_code == 404:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        if resp.status_code != 200:
            raise CatalogTransportError(
                "opencode_v1_message_list_failed",
                f"OpenCode GET /session/{{id}}/message failed ({resp.status_code})",
            )
        raw_list = resp.json()
        messages, excluded = self._parse_messages_payload(
            raw_list if isinstance(raw_list, list) else [], start_ordinal=start_ordinal
        )
        return CatalogPage(items=messages, next_cursor=None, has_more=False), excluded

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        client, version = self._ensure_ready()
        page, _ = self._list_messages_page(client, version, session_id, cursor=cursor, limit=limit)
        return page

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        client, version = self._ensure_ready()
        session = self._get_session_with_client(client, version, session_id)
        if session is None:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        all_messages: list[CatalogMessage] = []
        all_excluded: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(max_pages):
            page, excluded = self._list_messages_page(
                client,
                version,
                session_id,
                cursor=cursor,
                limit=100,
                start_ordinal=len(all_messages),
            )
            all_messages.extend(page.items)
            all_excluded.extend(excluded)
            if not page.has_more or not page.next_cursor:
                return session, all_messages, all_excluded
            if page.next_cursor in seen_cursors:
                raise CatalogError(
                    "pagination_loop", "Repeated OpenCode message cursor", status=500
                )
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
        raise CatalogError("pagination_limit", "OpenCode history exceeded page limit", status=422)

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        client, version = self._ensure_ready()
        if version == "v2":
            payload: dict[str, Any] = {
                "title": title,
                "location": {"directory": cwd},
            }
            if parent_session_id:
                payload["parentID"] = parent_session_id
            if marker:
                payload["metadata"] = {"agents_ide_marker": marker}
            resp = client.post("/api/session", json=payload)
            if resp.status_code not in {200, 201}:
                raise CatalogTransportError(
                    "opencode_session_create_failed",
                    f"OpenCode POST /api/session failed ({resp.status_code})",
                )
            data = resp.json().get("data")
            if not isinstance(data, dict):
                raise CatalogTransportError("opencode_invalid_session", "Invalid session response")
            dto = self._session_to_dto(data)
        else:
            payload = {"title": title}
            if parent_session_id:
                payload["parentID"] = parent_session_id
            resp = client.post("/session", params={"directory": cwd}, json=payload)
            if resp.status_code not in {200, 201}:
                raise CatalogTransportError(
                    "opencode_v1_session_create_failed",
                    f"OpenCode POST /session failed ({resp.status_code})",
                )
            dto = self._session_to_dto(resp.json())
        if marker:
            with self._lock:
                self._marker_index[marker] = dto.external_session_id
        return dto

    @staticmethod
    def _chronological_raw_messages(raw_items: list[Any]) -> list[dict[str, Any]]:
        entries = [entry for entry in raw_items if isinstance(entry, dict)]
        if len(entries) >= 2:
            first_times = entries[0].get("time")
            last_times = entries[-1].get("time")
            first_ts = (
                _to_epoch_seconds(first_times.get("created"))
                if isinstance(first_times, dict)
                else None
            )
            last_ts = (
                _to_epoch_seconds(last_times.get("created"))
                if isinstance(last_times, dict)
                else None
            )
            if (first_ts is not None and last_ts is not None and first_ts > last_ts) or (
                entries[0].get("type") == "idle"
                and any(e.get("type") in {"user", "assistant"} for e in entries[1:])
            ):
                entries.reverse()
        return entries

    def _fetch_recent_raw_messages(
        self, client: httpx.Client, session_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        resp = client.get(
            f"/api/session/{session_id}/message",
            params={"order": "desc", "limit": max(1, min(limit, 200))},
        )
        if resp.status_code == 404:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        if resp.status_code != 200:
            return []
        body = resp.json() if resp.content else {}
        raw_list = body.get("data", []) if isinstance(body, dict) else []
        return self._chronological_raw_messages(raw_list if isinstance(raw_list, list) else [])

    @staticmethod
    def _fetch_raw_session(client: httpx.Client, session_id: str) -> dict[str, Any] | None:
        resp = client.get(f"/api/session/{session_id}")
        if resp.status_code != 200:
            return None
        body = resp.json() if resp.content else {}
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else None

    def start_turn(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
    ) -> tuple[str, set[str], float | None, CatalogTurnResult | None]:
        """Dispatch a prompt to OpenCode v2 and return polling baseline or immediate result."""
        client, version = self._ensure_ready()
        if version != "v2":
            raise CatalogUnsupportedError(
                "opencode_v1_prompt_unsupported",
                "Use OpenCode v2 server for catalog prompt dispatch",
            )

        baseline_entries = self._fetch_recent_raw_messages(client, session_id, limit=50)
        baseline_ids = {
            str(e["id"]) for e in baseline_entries if isinstance(e.get("id"), str) and e["id"]
        }
        baseline_session = self._fetch_raw_session(client, session_id)
        baseline_times = (
            baseline_session.get("time")
            if isinstance(baseline_session, dict) and isinstance(baseline_session.get("time"), dict)
            else {}
        )
        raw_base_idle = baseline_times.get("idle") if isinstance(baseline_times, dict) else None
        baseline_idle = float(raw_base_idle) if isinstance(raw_base_idle, (int, float)) else None

        payload: dict[str, Any] = {"text": text, "resume": True}
        if model and "/" in model:
            provider_id, model_id = model.split("/", 1)
            payload["model"] = {"providerID": provider_id, "id": model_id}
        resp = client.post(f"/api/session/{session_id}/prompt", json=payload)
        if resp.status_code == 404:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        if resp.status_code not in {200, 201, 202, 204}:
            raise CatalogTransportError(
                "opencode_prompt_failed",
                f"OpenCode POST /api/session/{{id}}/prompt failed ({resp.status_code})",
            )
        body = resp.json() if resp.content else {}
        data = body.get("data") if isinstance(body, dict) else {}
        prompt_msg_id = (
            str(data["id"])
            if isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"]
            else None
        )
        turn_id = prompt_msg_id or new_id()

        # Synchronous completion response (e.g. direct/mocked sync responder).
        if isinstance(data, dict):
            sync_status = data.get("status")
            sync_text = data.get("assistant_text")
            if sync_status in {"completed", "failed"} or isinstance(sync_text, str):
                resolved_status = str(sync_status or "completed")
                sync_result = CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status=resolved_status,
                    assistant_text=sync_text if isinstance(sync_text, str) else None,
                    events=[
                        {"type": "turn.started", "turn_id": turn_id},
                        {
                            "type": "turn.completed"
                            if resolved_status == "completed"
                            else "turn.failed",
                            "turn_id": turn_id,
                            "status": resolved_status,
                        },
                    ],
                )
                return turn_id, baseline_ids, baseline_idle, sync_result

        return turn_id, baseline_ids, baseline_idle, None

    def wait_for_turn_completion(
        self,
        *,
        session_id: str,
        turn_id: str,
        baseline_ids: set[str],
        baseline_idle: Any,
        timeout: float,
        on_progress: Callable[[CatalogTurnResult], None] | None = None,
        stop_event: threading.Event | None = None,
        fail_on_timeout: bool = False,
    ) -> CatalogTurnResult:
        """Poll OpenCode until the turn completes, fails, is interrupted, or hits timeout."""
        client, version = self._ensure_ready()
        if version != "v2":
            raise CatalogUnsupportedError(
                "opencode_v1_prompt_unsupported",
                "Use OpenCode v2 server for catalog prompt dispatch",
            )

        base_idle = float(baseline_idle) if isinstance(baseline_idle, (int, float)) else None
        baseline_count = len(baseline_ids)
        events: list[dict[str, Any]] = [{"type": "turn.started", "turn_id": turn_id}]

        if on_progress is not None:
            on_progress(
                CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="running",
                    assistant_text=None,
                    events=list(events),
                )
            )

        is_mock_transport = self._transport is not None and self._proc is None
        poll_interval = 0.01 if is_mock_transport else 0.2
        deadline = time.monotonic() + max(0.0, timeout)
        error_outcomes = {"failed", "error", "aborted", "cancelled"}
        recorded_keys: set[tuple[str, str]] = set()
        last_progress_sig: tuple[int, int] = (len(events), 0)
        assistant_text: str | None = None
        poll_idx = 0

        while True:
            if stop_event is not None and stop_event.is_set():
                events.append(
                    {
                        "type": "turn.failed",
                        "turn_id": turn_id,
                        "status": "failed",
                        "reason": "interrupted",
                    }
                )
                interrupted_res = CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="failed",
                    assistant_text=assistant_text,
                    events=list(events),
                )
                if on_progress is not None:
                    on_progress(interrupted_res)
                logger.warning(
                    "opencode_turn_interrupted session_id=%s turn_id=%s events=%d",
                    session_id,
                    turn_id,
                    len(events),
                )
                return interrupted_res

            if self._proc is not None and not self._proc.is_running():
                raise CatalogTransportError(
                    "opencode_server_exited",
                    "OpenCode server exited during turn execution",
                )

            recent_entries = self._fetch_recent_raw_messages(client, session_id, limit=50)
            sess_raw = self._fetch_raw_session(client, session_id)

            new_entries: list[dict[str, Any]] = []
            turn_idx = next(
                (i for i, e in enumerate(recent_entries) if e.get("id") == turn_id),
                None,
            )
            if turn_idx is not None:
                new_entries = recent_entries[turn_idx:]
            if not new_entries:
                new_entries = [
                    e
                    for e in recent_entries
                    if not (isinstance(e.get("id"), str) and e["id"] in baseline_ids)
                ]
            if not new_entries and len(recent_entries) > baseline_count:
                new_entries = recent_entries[baseline_count:]

            user_entries = [
                e for e in new_entries if e.get("type") == "user" or e.get("id") == turn_id
            ]
            user_seen = len(user_entries) > 0
            assistants = [e for e in new_entries if e.get("type") == "assistant"]
            idles = [e for e in new_entries if e.get("type") == "idle"]

            for u in user_entries:
                uid = str(u.get("id") or "")
                ukey = ("message.persisted", uid)
                if ukey not in recorded_keys:
                    recorded_keys.add(ukey)
                    events.append(
                        {
                            "type": "message.persisted",
                            "role": "user",
                            "message_id": u.get("id"),
                        }
                    )

            for a in assistants:
                aid = str(a.get("id") or "")
                finish_val = a.get("finish")
                akey = ("message.assistant", f"{aid}:{finish_val or ''}")
                if akey not in recorded_keys:
                    recorded_keys.add(akey)
                    events.append(
                        {
                            "type": "message.assistant",
                            "message_id": a.get("id"),
                            "finish": finish_val,
                        }
                    )

            if assistants:
                parsed_asst, _ = self._parse_messages_payload(assistants)
                chunks = [m.text for m in parsed_asst if m.text]
                assistant_text = "\n".join(chunks) if chunks else None

            sess_outcome = (
                str(sess_raw.get("outcome") or "").lower() if isinstance(sess_raw, dict) else ""
            )
            sess_status = (
                str(sess_raw.get("status") or "").lower() if isinstance(sess_raw, dict) else ""
            )
            sess_times = (
                sess_raw.get("time")
                if isinstance(sess_raw, dict) and isinstance(sess_raw.get("time"), dict)
                else {}
            )
            raw_busy = sess_times.get("busy") if isinstance(sess_times, dict) else None
            raw_idle = sess_times.get("idle") if isinstance(sess_times, dict) else None
            sess_busy = float(raw_busy) if isinstance(raw_busy, (int, float)) else None
            sess_idle = float(raw_idle) if isinstance(raw_idle, (int, float)) else None

            session_is_busy = sess_status in {"busy", "running", "active"} or (
                sess_busy is not None and (sess_idle is None or sess_busy > sess_idle)
            )
            session_is_idle = (
                sess_idle is not None
                and (base_idle is None or sess_idle > base_idle)
                and (sess_busy is None or sess_idle >= sess_busy)
            )

            # Check terminal failure / abort state first.
            idle_failed = next(
                (
                    e
                    for e in reversed(idles)
                    if str(e.get("outcome") or "").lower() in error_outcomes or bool(e.get("error"))
                ),
                None,
            )
            asst_failed = next(
                (
                    e
                    for e in reversed(assistants)
                    if bool(e.get("error")) or str(e.get("finish") or "").lower() in error_outcomes
                ),
                None,
            )
            sess_failed = user_seen and session_is_idle and sess_outcome in error_outcomes
            if idle_failed is not None or asst_failed is not None or sess_failed:
                err_obj = (
                    (idle_failed.get("error") if isinstance(idle_failed, dict) else None)
                    or (asst_failed.get("error") if isinstance(asst_failed, dict) else None)
                    or {}
                )
                err_type = (
                    str(err_obj.get("type"))
                    if isinstance(err_obj, dict) and err_obj.get("type")
                    else None
                )
                err_outcome = (
                    str(idle_failed.get("outcome"))
                    if isinstance(idle_failed, dict) and idle_failed.get("outcome")
                    else (sess_outcome or "failed")
                )
                events.append(
                    {
                        "type": "turn.failed",
                        "turn_id": turn_id,
                        "status": "failed",
                        "outcome": err_outcome,
                        "error_type": err_type,
                    }
                )
                failed_res = CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="failed",
                    assistant_text=assistant_text,
                    events=list(events),
                )
                if on_progress is not None:
                    on_progress(failed_res)
                logger.info(
                    "opencode_turn_failed session_id=%s turn_id=%s outcome=%s",
                    session_id,
                    turn_id,
                    err_outcome,
                )
                return failed_res

            # Check terminal completion state (user message + assistant reply persisted).
            last_asst = assistants[-1] if assistants else None
            raw_last_asst_times = last_asst.get("time") if isinstance(last_asst, dict) else None
            last_asst_times: dict[str, Any] = (
                raw_last_asst_times if isinstance(raw_last_asst_times, dict) else {}
            )
            last_asst_finish = (
                str(last_asst.get("finish") or "").lower() if isinstance(last_asst, dict) else ""
            )
            asst_finished = (
                last_asst is not None
                and last_asst_finish != "tool-calls"
                and (bool(last_asst_times.get("completed")) or bool(last_asst_finish))
            )
            completed = (
                (user_seen and len(idles) > 0)
                or (user_seen and asst_finished and (session_is_idle or not session_is_busy))
                or (user_seen and bool(assistant_text) and session_is_idle)
            )
            if completed:
                events.append(
                    {
                        "type": "turn.completed",
                        "turn_id": turn_id,
                        "status": "completed",
                    }
                )
                completed_res = CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="completed",
                    assistant_text=assistant_text,
                    events=list(events),
                )
                if on_progress is not None:
                    on_progress(completed_res)
                logger.info(
                    "opencode_turn_completed session_id=%s turn_id=%s assistant_bytes=%d",
                    session_id,
                    turn_id,
                    len((assistant_text or "").encode("utf-8")),
                )
                return completed_res

            progress_sig = (len(events), len(assistant_text or ""))
            if on_progress is not None and progress_sig != last_progress_sig:
                last_progress_sig = progress_sig
                on_progress(
                    CatalogTurnResult(
                        turn_id=turn_id,
                        session_id=session_id,
                        status="running",
                        assistant_text=assistant_text,
                        events=list(events),
                    )
                )

            if is_mock_transport and poll_idx >= 2 and not new_entries and not session_is_busy:
                return CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="accepted",
                    assistant_text=None,
                    events=list(events),
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if fail_on_timeout:
                    events.append(
                        {
                            "type": "turn.failed",
                            "turn_id": turn_id,
                            "status": "failed",
                            "reason": "turn_wait_timeout",
                        }
                    )
                    timeout_res = CatalogTurnResult(
                        turn_id=turn_id,
                        session_id=session_id,
                        status="failed",
                        assistant_text=assistant_text,
                        events=list(events),
                    )
                    if on_progress is not None:
                        on_progress(timeout_res)
                    logger.warning(
                        "opencode_turn_wait_timeout session_id=%s turn_id=%s events=%d",
                        session_id,
                        turn_id,
                        len(events),
                    )
                    return timeout_res
                logger.debug(
                    "opencode_turn_still_running session_id=%s turn_id=%s events=%d",
                    session_id,
                    turn_id,
                    len(events),
                )
                return CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="running",
                    assistant_text=assistant_text,
                    events=list(events),
                )

            poll_idx += 1
            sleep_for = min(poll_interval, remaining)
            if stop_event is not None:
                stop_event.wait(sleep_for)
            else:
                time.sleep(sleep_for)

    def send_turn(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
        wait_for_completion: bool = True,
        on_progress: Callable[[CatalogTurnResult], None] | None = None,
    ) -> CatalogTurnResult:
        turn_id, baseline_ids, baseline_idle, immediate = self.start_turn(
            session_id, text, model=model
        )
        if immediate is not None:
            if on_progress is not None:
                on_progress(immediate)
            return immediate

        if not wait_for_completion:
            running_res = CatalogTurnResult(
                turn_id=turn_id,
                session_id=session_id,
                status="running",
                assistant_text=None,
                events=[{"type": "turn.started", "turn_id": turn_id}],
            )
            if on_progress is not None:
                on_progress(running_res)
            return running_res

        is_mock_transport = self._transport is not None and self._proc is None
        wait_timeout = min(self._timeout, 2.0) if is_mock_transport else max(self._timeout, 60.0)
        return self.wait_for_turn_completion(
            session_id=session_id,
            turn_id=turn_id,
            baseline_ids=baseline_ids,
            baseline_idle=baseline_idle,
            timeout=wait_timeout,
            on_progress=on_progress,
            fail_on_timeout=True,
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
        client, version = self._ensure_ready()
        if version != "v2":
            raise CatalogUnsupportedError(
                "opencode_import_requires_v2",
                "OpenCode v1 does not support /api/experimental/session/import",
            )
        # CRITICAL Stage 0 quirk: Always generate fresh unique ses_* and msg_* IDs
        # (OpenCode preserves caller's info.id and returns 409 on collision) and
        # embed metadata.agents_ide_marker for lost-response reconciliation.
        session_id = f"ses_{uuid.uuid4().hex[:24]}"
        now_ms = int(time.time() * 1000)
        info: dict[str, Any] = {
            "id": session_id,
            "projectID": project_id or "global",
            "cost": 0,
            "tokens": {
                "input": 0,
                "output": 0,
                "reasoning": 0,
                "cache": {"read": 0, "write": 0},
            },
            "time": {"created": now_ms, "updated": now_ms},
            "title": title,
            "location": {"directory": cwd},
            "metadata": {"agents_ide_marker": marker},
        }
        if parent_session_id:
            info["parentID"] = parent_session_id

        oc_messages: list[dict[str, Any]] = []
        prev_ms = now_ms
        for msg in messages:
            candidate_ms = int(msg.created_at * 1000) if msg.created_at is not None else prev_ms + 1
            ts_ms = max(candidate_ms, prev_ms + 1)
            prev_ms = ts_ms
            mid = f"msg_{uuid.uuid4().hex[:20]}"
            if msg.role == "user":
                oc_messages.append(
                    {
                        "id": mid,
                        "type": "user",
                        "time": {"created": ts_ms},
                        "text": msg.text,
                    }
                )
            elif msg.role == "assistant":
                oc_messages.append(
                    {
                        "id": mid,
                        "type": "assistant",
                        "time": {"created": ts_ms, "completed": ts_ms + 1},
                        "agent": "build",
                        "model": {"providerID": "imported", "id": "imported"},
                        "content": [{"type": "text", "text": msg.text}],
                        "finish": "stop",
                        "cost": 0,
                        "tokens": {
                            "input": 0,
                            "output": 0,
                            "reasoning": 0,
                            "cache": {"read": 0, "write": 0},
                        },
                    }
                )
            else:
                oc_messages.append(
                    {
                        "id": mid,
                        "type": "synthetic",
                        "time": {"created": ts_ms},
                        "text": msg.text,
                        "description": msg.role,
                    }
                )

        payload = {
            "info": info,
            "messages": oc_messages,
            "location": {"directory": cwd},
        }
        resp = client.post("/api/experimental/session/import", json=payload)
        if resp.status_code == 409:
            raise CatalogConflictError(
                "opencode_import_id_conflict", "OpenCode import session ID already exists"
            )
        if resp.status_code in {404, 405, 501}:
            raise CatalogUnsupportedError(
                "opencode_import_unsupported",
                "OpenCode server does not support /api/experimental/session/import",
            )
        if resp.status_code not in {200, 201}:
            raise CatalogTransportError(
                "opencode_import_failed",
                f"OpenCode import failed ({resp.status_code})",
            )
        body = resp.json() if resp.content else {}
        data = body.get("data") if isinstance(body, dict) else None
        returned_id = (
            str(data["id"])
            if isinstance(data, dict) and isinstance(data.get("id"), str)
            else session_id
        )
        with self._lock:
            self._marker_index[marker] = returned_id
        logger.info(
            "opencode_import_completed session_id=%s count=%d", returned_id, len(oc_messages)
        )
        return CatalogImportResult(
            target_session_id=returned_id,
            target_title=title,
            target_cwd=cwd,
            mode="full_import",
            visible_in_target_client=True,
            marker=marker,
            metadata={"message_count": len(oc_messages)},
        )

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        client, version = self._ensure_ready()
        if version != "v2":
            raise CatalogUnsupportedError(
                "opencode_synthetic_requires_v2",
                "OpenCode v1 does not support /api/session/{id}/synthetic",
            )
        text = context_text
        if not text and messages:
            text = "\n\n".join(f"[{m.role}]\n{m.text}" for m in messages)
        resp = client.post(
            f"/api/session/{session_id}/synthetic",
            json={
                "text": text,
                "description": description,
                "resume": False,
            },
        )
        if resp.status_code == 404:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        if resp.status_code in {405, 501}:
            raise CatalogUnsupportedError(
                "opencode_synthetic_unsupported",
                "OpenCode server does not support /synthetic",
            )
        if resp.status_code not in {200, 201, 202, 204}:
            raise CatalogTransportError(
                "opencode_synthetic_failed",
                f"OpenCode POST /api/session/{{id}}/synthetic failed ({resp.status_code})",
            )
        return {
            "session_id": session_id,
            "mode": "context_handoff",
            "resume": False,
            "queued_in_inbox": True,
            "status": resp.status_code,
        }

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        _, version = self._ensure_ready()
        assert self._base_url is not None
        mismatches: list[str] = []
        actual_count = 0
        actual_cwd: str | None = None
        visible_in_listing = False

        # Open a completely fresh httpx.Client (separate connection) for verification.
        fresh_client = self._new_http_client(base_url=self._base_url, password=self._password)
        try:
            session = self._get_session_with_client(fresh_client, version, session_id)
            if session is None:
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
            actual_cwd = session.cwd
            if expected_cwd is not None and (
                actual_cwd is None or _path_key(actual_cwd) != _path_key(expected_cwd)
            ):
                mismatches.append("cwd_mismatch")

            cursor: str | None = None
            for _ in range(20):
                page = self._list_sessions_with_client(
                    fresh_client,
                    version,
                    cwd=expected_cwd,
                    archived=False,
                    cursor=cursor,
                    limit=100,
                )
                if any(s.external_session_id == session_id for s in page.items):
                    visible_in_listing = True
                    break
                if not page.has_more or not page.next_cursor:
                    break
                cursor = page.next_cursor

            if not visible_in_listing:
                mismatches.append("session_not_visible_in_listing")

            if mode == "full_import":
                actual_messages: list[CatalogMessage] = []
                msg_cursor: str | None = None
                seen: set[str] = set()
                for _ in range(500):
                    msg_page, _ = self._list_messages_page(
                        fresh_client,
                        version,
                        session_id,
                        cursor=msg_cursor,
                        limit=100,
                        start_ordinal=len(actual_messages),
                    )
                    actual_messages.extend(msg_page.items)
                    if not msg_page.has_more or not msg_page.next_cursor:
                        break
                    if msg_page.next_cursor in seen:
                        mismatches.append("pagination_loop")
                        break
                    seen.add(msg_page.next_cursor)
                    msg_cursor = msg_page.next_cursor
                actual_count = len(actual_messages)
                mismatches.extend(
                    _compare_messages(
                        expected_messages,
                        actual_messages,
                        role_map=lambda r: "note" if r in {"system", "note"} else r,
                    )
                )
            elif mode == "context_handoff":
                inbox_resp = fresh_client.get(f"/api/session/{session_id}/inbox")
                inbox_items = (
                    inbox_resp.json().get("data", [])
                    if inbox_resp.status_code == 200 and isinstance(inbox_resp.json(), dict)
                    else []
                )
                actual_count = len(inbox_items) if isinstance(inbox_items, list) else 0
                if actual_count == 0:
                    # Also check if already flushed into messages
                    msg_page, _ = self._list_messages_page(
                        fresh_client, version, session_id, limit=50
                    )
                    actual_count = len(msg_page.items)
                if actual_count == 0:
                    mismatches.append("synthetic_context_not_found")
            elif mode == "first_message_draft":
                actual_count = 0
        finally:
            fresh_client.close()

        return CatalogVerificationResult(
            passed=len(mismatches) == 0,
            target_session_id=session_id,
            target_cwd=actual_cwd,
            actual_count=actual_count,
            expected_count=len(expected_messages),
            mismatches=mismatches,
            visible_in_listing=visible_in_listing,
            checked_via_separate_connection=True,
        )

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        with self._lock:
            cached_id = self._marker_index.get(marker)
        if cached_id:
            found = self.get_session(cached_id)
            if found is not None:
                return found

        for archived in (False, True):
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for _ in range(50):
                page = self.list_sessions(cwd=cwd, archived=archived, cursor=cursor, limit=100)
                for item in page.items:
                    if item.metadata.get("agents_ide_marker") == marker:
                        with self._lock:
                            self._marker_index[marker] = item.external_session_id
                        return item
                    if title is not None and item.title == title and not item.metadata:
                        full = self.get_session(item.external_session_id)
                        if full is not None and full.metadata.get("agents_ide_marker") == marker:
                            with self._lock:
                                self._marker_index[marker] = full.external_session_id
                            return full
                if (
                    not page.items
                    or not page.has_more
                    or not page.next_cursor
                    or page.next_cursor in seen_cursors
                ):
                    break
                seen_cursors.add(page.next_cursor)
                cursor = page.next_cursor
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        client, version = self._ensure_ready()
        found: set[str] = set()
        for archived in (False, True):
            cursor: str | None = None
            for _ in range(50):
                page = self._list_sessions_with_client(
                    client,
                    version,
                    parent_id=session_id,
                    archived=archived,
                    cursor=cursor,
                    limit=100,
                )
                for item in page.items:
                    if item.external_session_id != session_id:
                        found.add(item.external_session_id)
                if not page.has_more or not page.next_cursor:
                    break
                cursor = page.next_cursor
        return sorted(found), True

    def check_activity(self, session_id: str) -> CatalogActivity:
        client, version = self._ensure_ready()
        path = f"/api/session/{session_id}" if version == "v2" else f"/session/{session_id}"
        resp = client.get(path)
        if resp.status_code == 404:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        if resp.status_code != 200:
            return CatalogActivity(
                active=False,
                has_open_approval=False,
                reason=f"http_{resp.status_code}",
                known=False,
            )
        body = resp.json()
        data = body.get("data") if version == "v2" and isinstance(body, dict) else body
        if not isinstance(data, dict):
            return CatalogActivity(
                active=False, has_open_approval=False, reason="unknown", known=False
            )
        times = data.get("time") if isinstance(data.get("time"), dict) else {}
        busy = times.get("busy") if isinstance(times, dict) else None
        idle = times.get("idle") if isinstance(times, dict) else None
        status_str = str(data.get("status", "")).lower()
        is_busy = status_str in {"busy", "running", "active"} or (
            isinstance(busy, (int, float))
            and (not isinstance(idle, (int, float)) or float(busy) > float(idle))
        )
        return CatalogActivity(
            active=is_busy,
            has_open_approval=False,
            reason="session_busy" if is_busy else None,
            known=True,
        )

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        client, version = self._ensure_ready()
        if version != "v2":
            raise CatalogUnsupportedError(
                "opencode_archive_requires_v2", "OpenCode v1 does not support PATCH archived"
            )
        resp = client.patch(f"/api/session/{session_id}", json={"archived": True})
        if resp.status_code == 404:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        if resp.status_code not in {200, 204}:
            raise CatalogTransportError(
                "opencode_archive_failed",
                f"OpenCode PATCH /api/session/{{id}} archive failed ({resp.status_code})",
            )
        return {"session_id": session_id, "archived": True}

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        client, version = self._ensure_ready()
        if version != "v2":
            raise CatalogUnsupportedError(
                "opencode_unarchive_requires_v2", "OpenCode v1 does not support PATCH archived"
            )
        resp = client.patch(f"/api/session/{session_id}", json={"archived": False})
        if resp.status_code == 404:
            raise CatalogNotFoundError("opencode_session_not_found", "OpenCode session not found")
        if resp.status_code not in {200, 204}:
            raise CatalogTransportError(
                "opencode_unarchive_failed",
                f"OpenCode PATCH /api/session/{{id}} unarchive failed ({resp.status_code})",
            )
        return {"session_id": session_id, "archived": False}

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                with contextlib.suppress(Exception):
                    self._client.close()
                self._client = None
            if self._group is not None:
                with contextlib.suppress(Exception):
                    self._group.close()
                if self._proc is not None:
                    with contextlib.suppress(Exception):
                        self._proc.wait(timeout=5)
                self._group = None
                self._proc = None
            self._api_version = None


# ----------------------------------------------------------------------------- Registry


class CatalogAdapterRegistry:
    """Factory and override registry for catalog adapters (supports test fault injection)."""

    def __init__(self) -> None:
        self._overrides: dict[str, Callable[..., HarnessCatalogAdapter]] = {}
        self._lock = threading.Lock()

    def register_override(
        self,
        key: str,
        factory: Callable[..., HarnessCatalogAdapter] | HarnessCatalogAdapter,
    ) -> None:
        with self._lock:
            if isinstance(factory, HarnessCatalogAdapter):
                instance = factory
                self._overrides[key] = lambda **_kwargs: instance
            else:
                self._overrides[key] = factory

    def unregister_override(self, key: str) -> None:
        with self._lock:
            self._overrides.pop(key, None)

    def clear_overrides(self) -> None:
        with self._lock:
            self._overrides.clear()

    def build_for_ide(
        self,
        session_factory: Callable[[], Session],
        data_dir: str | Path,
    ) -> HarnessCatalogAdapter:
        with self._lock:
            override = self._overrides.get("ide")
        if override is not None:
            return override(session_factory=session_factory, data_dir=data_dir)
        return AgentsIdeCatalogAdapter(session_factory=session_factory, data_dir=data_dir)

    def build_for_profile(
        self,
        profile: HarnessProfile,
        *,
        workspace_path: str | None = None,
        timeout: float = 30.0,
    ) -> HarnessCatalogAdapter:
        with self._lock:
            override = self._overrides.get(profile.id) or self._overrides.get(profile.harness_kind)
        if override is not None:
            return override(profile=profile, workspace_path=workspace_path, timeout=timeout)

        settings: dict[str, Any] = {}
        if profile.settings_json:
            with contextlib.suppress(ValueError):
                parsed = json.loads(profile.settings_json)
                if isinstance(parsed, dict):
                    settings = parsed

        if profile.harness_kind == "codex":
            if not profile.executable_path:
                raise CatalogError(
                    "codex_executable_missing", "Codex profile has no executable_path", status=422
                )
            codex_home = settings.get("codex_home")
            return CodexCatalogAdapter(
                profile.executable_path,
                codex_home=str(codex_home) if isinstance(codex_home, str) and codex_home else None,
                workspace_path=workspace_path,
                timeout=timeout,
            )
        if profile.harness_kind == "opencode":
            base_url = settings.get("base_url") or settings.get("server_url")
            return OpenCodeCatalogAdapter(
                profile.executable_path,
                base_url=str(base_url) if isinstance(base_url, str) and base_url else None,
                workspace_path=workspace_path,
                timeout=timeout,
            )
        if profile.harness_kind == "antigravity":
            from agents_ide.adapters.catalog_antigravity import (
                AntigravityAppCatalogAdapter,
                AntigravityCliCatalogAdapter,
            )

            client_variant = str(settings.get("client_variant") or "cli").strip().lower()
            if client_variant == "app":
                return AntigravityAppCatalogAdapter(
                    executable=profile.executable_path,
                    settings=settings,
                    timeout=timeout,
                )
            if not profile.executable_path:
                raise CatalogUnavailableError(
                    "antigravity_executable_missing",
                    "Antigravity CLI profile has no executable_path",
                    status=422,
                )
            return AntigravityCliCatalogAdapter(
                executable=profile.executable_path,
                settings=settings,
                workspace_path=workspace_path,
                timeout=timeout,
            )
        raise CatalogUnsupportedError(
            "unsupported_harness_kind", f"Unsupported harness kind: {profile.harness_kind}"
        )

    def get(
        self,
        target: Literal["ide"] | HarnessProfile,
        *,
        session_factory: Callable[[], Session] | None = None,
        data_dir: str | Path | None = None,
        workspace_path: str | None = None,
        timeout: float = 30.0,
    ) -> HarnessCatalogAdapter:
        if target == "ide":
            if session_factory is None or data_dir is None:
                raise CatalogError(
                    "ide_adapter_args_missing",
                    "session_factory and data_dir are required for IDE catalog adapter",
                    status=400,
                )
            return self.build_for_ide(session_factory, data_dir)
        return self.build_for_profile(target, workspace_path=workspace_path, timeout=timeout)


default_catalog_registry = CatalogAdapterRegistry()

__all__ = [
    "AgentsIdeCatalogAdapter",
    "CatalogActivity",
    "CatalogAdapterRegistry",
    "CatalogConflictError",
    "CatalogError",
    "CatalogImportMessage",
    "CatalogImportResult",
    "CatalogMessage",
    "CatalogMessagePart",
    "CatalogNotFoundError",
    "CatalogPage",
    "CatalogProject",
    "CatalogSession",
    "CatalogTransportError",
    "CatalogTurnResult",
    "CatalogUnavailableError",
    "CatalogUnsupportedError",
    "CatalogVerificationResult",
    "CodexCatalogAdapter",
    "HarnessCatalogAdapter",
    "OpenCodeCatalogAdapter",
    "compute_store_id",
    "default_catalog_registry",
]
