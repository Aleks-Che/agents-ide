"""Native Harness Catalog & Chats Service (Stage 1).

Provides workspace/Git inspection, per-profile and unified ("Все") project catalogs,
native session listing/indexing without creating local Chat rows, paginated message
reading with saved-history snapshot hydration, native session creation, and native
turn execution with bounded in-memory reconnect recovery.

Invariants:
- All external harness RPC/HTTP/CLI calls execute strictly OUTSIDE SQLite write
  transactions (and after releasing any clean read snapshot).
- Raw chat text is NEVER written to application logs; only IDs, checksums, sizes,
  counts, and error codes are logged.
- Session access is strictly scoped to the selected profile's store_id.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast, runtime_checkable

from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    CatalogAdapterRegistry,
    CatalogError,
    CatalogMessage,
    CatalogNotFoundError,
    CatalogPage,
    CatalogProject,
    CatalogSession,
    CatalogTurnResult,
    HarnessCatalogAdapter,
    MessageRole,
    OpenCodeCatalogAdapter,
    PartType,
    SessionKind,
    SourceKind,
    compute_store_id,
    default_catalog_registry,
)
from agents_ide.adapters.catalog_antigravity import (
    AntigravityAppCatalogAdapter,
    AntigravityCliCatalogAdapter,
)
from agents_ide.domain.common import new_id, to_json, utc_now
from agents_ide.domain.schemas import ApiOutput
from agents_ide.domain.workspace import GitMetadata, detect_git, normalize_path
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    Chat as ChatModel,
)
from agents_ide.persistence.models import (
    HarnessProfile as HarnessProfileModel,
)
from agents_ide.persistence.models import (
    HarnessProjectBinding as HarnessProjectBindingModel,
)
from agents_ide.persistence.models import (
    HarnessSessionIndex as HarnessSessionIndexModel,
)
from agents_ide.persistence.models import (
    Message as MessageModel,
)
from agents_ide.persistence.models import (
    Project as ProjectModel,
)
from agents_ide.persistence.models import (
    TranscriptSnapshot as TranscriptSnapshotModel,
)
from agents_ide.persistence.models import (
    WorkspaceReservation as WorkspaceReservationModel,
)
from agents_ide.security.filesystem import directory_identity
from agents_ide.security.transfer_blobs import TransferBlobStore
from agents_ide.services.mapping import get_or_404
from agents_ide.services.transactions import begin_write

logger = logging.getLogger(__name__)

SourceFilter = Literal["all", "ide", "codex", "opencode", "antigravity"]
BindingStatus = Literal["active", "ide_only_until_first_message", "hidden"]

_VALID_ROLES: frozenset[str] = frozenset({"user", "assistant", "system", "note"})
_VALID_PART_TYPES: frozenset[str] = frozenset({"text", "code", "attachment", "tool_excerpt"})
_VALID_SESSION_KINDS: frozenset[str] = frozenset({"main", "branch", "service"})
_VALID_BINDING_STATUSES: frozenset[str] = frozenset(
    {"active", "ide_only_until_first_message", "hidden"}
)
_MAX_UNIFIED_PAGES_PER_PROFILE = 50
_UNIFIED_PAGE_SIZE = 200
_MAX_TURN_REGISTRY_ENTRIES = 512


# ----------------------------------------------------------------------------- DTOs


class WorkspaceInspection(ApiOutput):
    entered_path: str
    canonical_path: str
    exists: bool
    identity_dev: int | None = None
    identity_ino: int | None = None
    git_root: str | None = None
    git_branch: str | None = None
    git_head_sha: str | None = None
    git_dirty: bool = False
    is_worktree: bool = False
    occupied_worktrees: list[str] = Field(default_factory=list)
    matched_local_project_id: str | None = None
    matched_local_project_name: str | None = None


class WorkspaceComparison(ApiOutput):
    same_directory: bool
    root_differs: bool
    head_differs: bool
    branch_differs: bool
    source_inspection: WorkspaceInspection
    target_inspection: WorkspaceInspection


class ProfileProjectItem(ApiOutput):
    binding_id: str
    source_kind: SourceKind
    profile_id: str | None = None
    profile_name: str | None = None
    store_id: str
    external_project_id: str | None = None
    name: str
    canonical_path: str
    roots: list[str] = Field(default_factory=list)
    local_project_id: str | None = None
    binding_status: BindingStatus = "active"
    workspace: WorkspaceInspection


class ProfileProjectPage(ApiOutput):
    items: list[ProfileProjectItem] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


class UnifiedProjectSource(ApiOutput):
    source_kind: SourceKind
    profile_id: str | None = None
    profile_name: str | None = None
    store_id: str
    binding_id: str | None = None
    external_project_id: str | None = None
    binding_status: BindingStatus = "active"


class UnifiedProjectItem(ApiOutput):
    id: str
    name: str
    canonical_path: str
    roots: list[str] = Field(default_factory=list)
    local_project_id: str | None = None
    workspace: WorkspaceInspection
    sources: list[UnifiedProjectSource] = Field(default_factory=list)


class UnifiedProjectList(ApiOutput):
    items: list[UnifiedProjectItem] = Field(default_factory=list)
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class NativeSessionItem(ApiOutput):
    external_session_id: str
    external_project_id: str | None = None
    parent_session_id: str | None = None
    session_kind: SessionKind = "main"
    cwd: str | None = None
    title: str
    archived: bool = False
    created_at: float | None = None
    updated_at: float | None = None
    message_count: int | None = None
    version: int | None = None
    source_kind: SourceKind
    profile_id: str | None = None
    profile_name: str | None = None
    store_id: str
    provenance: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class NativeSessionPage(ApiOutput):
    items: list[NativeSessionItem] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class NativeMessagePart(ApiOutput):
    type: PartType = "text"
    text: str | None = None
    language: str | None = None
    filename: str | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    available: bool = True
    source_ref: str | None = None
    tool_name: str | None = None


class NativeMessageItem(ApiOutput):
    ordinal: int
    external_id: str | None = None
    role: MessageRole = "note"
    created_at: float | None = None
    text: str = ""
    parts: list[NativeMessagePart] = Field(default_factory=list)


class NativeMessagePage(ApiOutput):
    session_id: str
    profile_id: str
    store_id: str
    source_kind: SourceKind
    items: list[NativeMessageItem] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    provenance: dict[str, Any] | None = None
    saved_history_snapshot_id: str | None = None
    saved_history_messages: list[NativeMessageItem] | None = None
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class NativeTurnRecord(ApiOutput):
    turn_id: str
    profile_id: str
    store_id: str
    source_kind: SourceKind
    session_id: str
    status: str
    assistant_text: str | None = None
    events: list[dict[str, Any]] = Field(default_factory=list)
    pending_permissions: list[dict[str, Any]] = Field(default_factory=list)
    created_at: float
    updated_at: float


# ----------------------------------------------------------------------------- Internal helpers


@dataclass(frozen=True)
class _FsWorkspaceProbe:
    entered_path: str
    canonical_path: str
    exists: bool
    identity_dev: int | None
    identity_ino: int | None
    git_root: str | None
    git_branch: str | None
    git_head_sha: str | None
    git_dirty: bool
    is_worktree: bool
    git_common_identity: tuple[int, int] | None


@dataclass(frozen=True)
class _ProfileSnapshot:
    id: str
    name: str
    harness_kind: SourceKind
    model: HarnessProfileModel


class _NativeTurnRegistry:
    """Bounded thread-safe in-memory registry for native turn reconnect/polling."""

    def __init__(self, max_entries: int = _MAX_TURN_REGISTRY_ENTRIES) -> None:
        self._max_entries = max(1, max_entries)
        self._entries: OrderedDict[tuple[str, str, str], NativeTurnRecord] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, record: NativeTurnRecord) -> None:
        key = (record.profile_id, record.session_id, record.turn_id)
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
            self._entries[key] = record.model_copy(deep=True)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def get(self, profile_id: str, session_id: str, turn_id: str) -> NativeTurnRecord | None:
        key = (profile_id, session_id, turn_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            return entry.model_copy(deep=True)

    def list_for_session(self, profile_id: str, session_id: str) -> list[NativeTurnRecord]:
        with self._lock:
            return [
                entry.model_copy(deep=True)
                for (pid, sid, _), entry in self._entries.items()
                if pid == profile_id and sid == session_id
            ]

    def delete(self, profile_id: str, session_id: str, turn_id: str) -> None:
        key = (profile_id, session_id, turn_id)
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_turn_registry = _NativeTurnRegistry()
_DEFAULT_INITIAL_TURN_WAIT_SECONDS = 2.0
_background_turns: dict[str, threading.Thread] = {}
_background_turns_lock = threading.Lock()
_background_stop_event = threading.Event()
_active_turn_adapters: dict[tuple[str, str, str], AntigravityCliCatalogAdapter] = {}
_active_turn_adapters_lock = threading.Lock()


@runtime_checkable
class _BackgroundTurnAdapter(Protocol):
    def start_turn(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
    ) -> tuple[str, set[str], Any, CatalogTurnResult | None]: ...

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
    ) -> CatalogTurnResult: ...

    def close(self) -> None: ...


def _session_factory_for(session: Session) -> sessionmaker[Session]:
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    return sessionmaker(bind=engine, expire_on_commit=False)


def wait_for_background_turns(timeout: float = 10.0) -> bool:
    """Wait up to ``timeout`` seconds for active background turn threads to finish."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        with _background_turns_lock:
            threads = [t for t in _background_turns.values() if t.is_alive()]
        if not threads:
            return True
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            thread.join(timeout=remaining)
        if time.monotonic() >= deadline:
            with _background_turns_lock:
                return not any(t.is_alive() for t in _background_turns.values())


def stop_background_turns(timeout: float = 5.0) -> bool:
    """Signal all background turn threads to stop, wait for exit, and reset stop flag."""
    _background_stop_event.set()
    drained = wait_for_background_turns(timeout=timeout)
    if drained:
        _background_stop_event.clear()
    return drained


def clear_native_turn_registry() -> None:
    """Clear the in-memory native turn registry (primarily for test isolation)."""
    _turn_registry.clear()
    with _background_turns_lock:
        has_live = any(t.is_alive() for t in _background_turns.values())
    if not has_live:
        _background_stop_event.clear()
        with _active_turn_adapters_lock:
            _active_turn_adapters.clear()


def _profile_store_id(profile: HarnessProfileModel) -> str | None:
    settings = _parse_json_dict(profile.settings_json) or {}
    kind = profile.harness_kind.strip().lower()
    if kind == "antigravity":
        return compute_store_id("antigravity", settings=settings)
    if kind == "codex":
        codex_home = settings.get("codex_home")
        return compute_store_id(
            "codex",
            home_dir=str(codex_home) if isinstance(codex_home, str) and codex_home else None,
        )
    if kind == "opencode":
        server_url = settings.get("base_url") or settings.get("server_url")
        return compute_store_id(
            "opencode",
            server_url=str(server_url) if isinstance(server_url, str) and server_url else None,
        )
    return None


def _indexed_session_cwd(session: Session, store_id: str, session_id: str) -> str | None:
    cwd = session.scalar(
        select(HarnessSessionIndexModel.cwd).where(
            HarnessSessionIndexModel.store_id == store_id,
            HarnessSessionIndexModel.external_session_id == session_id,
        )
    )
    if isinstance(cwd, str) and cwd.strip():
        return _fallback_canonical(cwd)
    return None


def _fallback_canonical(path: str) -> str:
    if not path:
        return ""
    try:
        return str(Path(path).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return os.path.normpath(path)


def _path_key(path: str | Path) -> str:
    raw = str(path)
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(_fallback_canonical(raw)))


def _parse_json_dict(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str) and item]


def _normalize_session_kind(value: str | None) -> SessionKind:
    if value in _VALID_SESSION_KINDS:
        return cast(SessionKind, value)
    return "main"


def _normalize_binding_status(value: str | None) -> BindingStatus:
    if value in _VALID_BINDING_STATUSES:
        return cast(BindingStatus, value)
    return "active"


def _normalize_source_kind(value: str) -> SourceKind:
    if value in {"ide", "codex", "opencode", "antigravity"}:
        return cast(SourceKind, value)
    return "ide"


def _normalize_role(value: Any) -> MessageRole:
    if isinstance(value, str) and value in _VALID_ROLES:
        return cast(MessageRole, value)
    return "note"


def _normalize_part_type(value: Any) -> PartType:
    if isinstance(value, str) and value in _VALID_PART_TYPES:
        return cast(PartType, value)
    return "text"


def _release_read_snapshot(session: Session) -> None:
    """End an idle SQLite read transaction before external I/O or BEGIN IMMEDIATE."""
    if session.in_transaction() and not (session.new or session.dirty or session.deleted):
        session.rollback()


def _resolve_data_dir(session: Session, explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    from_info = session.info.get("data_dir")
    if isinstance(from_info, (str, Path)):
        return Path(from_info)
    try:
        storage_settings = session.connection().info.get("storage_settings")
    except Exception:
        storage_settings = None
    if storage_settings is not None:
        candidate = getattr(storage_settings, "data_dir", None)
        if isinstance(candidate, (str, Path)):
            return Path(candidate)
    return None


@dataclass(frozen=True)
class _SourceCursorState:
    cursor: str | None = None
    skip: int = 0
    eof: bool = False
    page_size: int | None = None


@dataclass(frozen=True)
class _StreamCandidate:
    item: NativeSessionItem
    origin_cursor: str | None
    origin_raw_index: int
    origin_page_size: int | None


@dataclass
class _MergeStream:
    key: str
    kind: Literal["ide", "harness", "hidden"]
    candidates: list[_StreamCandidate]
    exhausted: bool
    next_page_cursor: str | None
    initial_state: _SourceCursorState
    pos: int = 0
    errored: bool = False


def _unified_session_sort_key(item: NativeSessionItem) -> tuple[float, float, str, str]:
    primary_ts = item.updated_at if item.updated_at is not None else (item.created_at or 0.0)
    created_ts = item.created_at if item.created_at is not None else 0.0
    return (-primary_ts, -created_ts, item.store_id, item.external_session_id)


def _encode_unified_cursor(sources: dict[str, _SourceCursorState]) -> str:
    payload: dict[str, Any] = {
        "v": 2,
        "sources": {
            key: {
                "cursor": st.cursor,
                "skip": st.skip,
                "eof": st.eof,
                **({"page_size": st.page_size} if st.page_size is not None else {}),
            }
            for key, st in sorted(sources.items())
        },
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_unified_cursor(cursor: str) -> dict[str, _SourceCursorState]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict) or parsed.get("v") != 2:
            raise ValueError("Cursor must be v2 JSON object")
        raw_sources = parsed.get("sources")
        if not isinstance(raw_sources, dict):
            raise ValueError("Invalid sources map")
        result: dict[str, _SourceCursorState] = {}
        for key, entry in raw_sources.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                raise ValueError("Invalid source cursor entry")
            src_cursor = entry.get("cursor")
            if src_cursor is not None and not isinstance(src_cursor, str):
                raise ValueError("Invalid source cursor token")
            skip = entry.get("skip", 0)
            if type(skip) is not int or skip < 0:
                raise ValueError("Invalid source skip")
            eof = entry.get("eof", False)
            if type(eof) is not bool:
                raise ValueError("Invalid source eof")
            page_size = entry.get("page_size")
            if page_size is not None and (type(page_size) is not int or page_size <= 0):
                raise ValueError("Invalid source page_size")
            result[key] = _SourceCursorState(
                cursor=src_cursor,
                skip=skip,
                eof=eof,
                page_size=page_size,
            )
        return result
    except (ValueError, UnicodeDecodeError) as exc:
        raise CatalogError("invalid_cursor", "Invalid pagination cursor", status=400) from exc


def _load_active_profile(session: Session, profile_id: str) -> _ProfileSnapshot:
    model = get_or_404(session, HarnessProfileModel, profile_id)
    if model.archived_at is not None:
        raise AppError("harness_archived", "Архивный профиль недоступен", 409)
    return _ProfileSnapshot(
        id=model.id,
        name=model.name,
        harness_kind=_normalize_source_kind(model.harness_kind),
        model=model,
    )


def _warning_from_error(
    *,
    profile_id: str,
    profile_name: str,
    source_kind: SourceKind,
    exc: BaseException,
) -> dict[str, Any]:
    if isinstance(exc, AppError):
        code = exc.code
        message = exc.message
    else:
        code = type(exc).__name__
        message = "Harness catalog unavailable"
    logger.warning(
        "native_chats.profile_degraded profile_id=%s source_kind=%s code=%s",
        profile_id,
        source_kind,
        code,
    )
    return {
        "profile_id": profile_id,
        "profile_name": profile_name,
        "source_kind": source_kind,
        "code": code,
        "message": message,
    }


def _is_git_worktree(git: GitMetadata) -> bool:
    root_git_entry = Path(git.root_path) / ".git"
    if root_git_entry.is_file():
        return True
    return _path_key(git.common_path) != _path_key(root_git_entry)


def _probe_filesystem_workspace(path: str) -> _FsWorkspaceProbe:
    """Probe filesystem existence, directory identity, and Git metadata outside DB locks."""
    if not path or not path.strip():
        return _FsWorkspaceProbe(
            entered_path=path,
            canonical_path="",
            exists=False,
            identity_dev=None,
            identity_ino=None,
            git_root=None,
            git_branch=None,
            git_head_sha=None,
            git_dirty=False,
            is_worktree=False,
            git_common_identity=None,
        )

    try:
        normalized = normalize_path(path)
    except AppError:
        return _FsWorkspaceProbe(
            entered_path=path,
            canonical_path=_fallback_canonical(path),
            exists=False,
            identity_dev=None,
            identity_ino=None,
            git_root=None,
            git_branch=None,
            git_head_sha=None,
            git_dirty=False,
            is_worktree=False,
            git_common_identity=None,
        )

    canonical_str = str(normalized)
    identity_dev: int | None = None
    identity_ino: int | None = None
    with contextlib.suppress(AppError, OSError):
        identity_dev, identity_ino = directory_identity(normalized)

    git: GitMetadata | None = None
    with contextlib.suppress(AppError, OSError):
        git = detect_git(normalized)

    git_common_identity: tuple[int, int] | None = None
    is_worktree = False
    if git is not None:
        is_worktree = _is_git_worktree(git)
        with contextlib.suppress(AppError, OSError):
            git_common_identity = directory_identity(Path(git.common_path))

    return _FsWorkspaceProbe(
        entered_path=path,
        canonical_path=canonical_str,
        exists=True,
        identity_dev=identity_dev,
        identity_ino=identity_ino,
        git_root=git.root_path if git is not None else None,
        git_branch=git.default_branch if git is not None else None,
        git_head_sha=(git.head_sha or None) if git is not None else None,
        git_dirty=git.dirty if git is not None else False,
        is_worktree=is_worktree,
        git_common_identity=git_common_identity,
    )


def _build_workspace_inspection(
    probe: _FsWorkspaceProbe,
    projects: list[ProjectModel],
    reservations: list[WorkspaceReservationModel],
) -> WorkspaceInspection:
    matched: ProjectModel | None = None
    if probe.identity_dev is not None and probe.identity_ino is not None:
        for proj in projects:
            if (
                proj.workspace_identity_dev == probe.identity_dev
                and proj.workspace_identity_ino == probe.identity_ino
            ):
                matched = proj
                break

    probe_key = _path_key(probe.canonical_path)
    if matched is None and probe_key:
        for proj in projects:
            if _path_key(proj.workspace_normalized_path) == probe_key:
                matched = proj
                break
        if matched is None:
            for proj in projects:
                if _path_key(proj.workspace_entered_path) == probe_key:
                    matched = proj
                    break

    occupied_set: set[str] = set()
    probe_identity = (
        [probe.identity_dev, probe.identity_ino]
        if probe.identity_dev is not None and probe.identity_ino is not None
        else None
    )
    probe_git_common = (
        [probe.git_common_identity[0], probe.git_common_identity[1]]
        if probe.git_common_identity is not None
        else None
    )

    for res in reservations:
        scope = _parse_json_dict(res.workspace_json)
        res_path: str | None = None
        if scope is not None:
            raw_wt = scope.get("worktree_path")
            raw_norm = scope.get("normalized_path")
            if isinstance(raw_wt, str) and raw_wt:
                res_path = raw_wt
            elif isinstance(raw_norm, str) and raw_norm:
                res_path = raw_norm

        same_identity = (
            probe.identity_dev is not None
            and probe.identity_ino is not None
            and res.workspace_identity_dev == probe.identity_dev
            and res.workspace_identity_ino == probe.identity_ino
        )
        same_scope_identity = (
            probe_identity is not None
            and scope is not None
            and scope.get("identity") == probe_identity
        )
        same_git_common = (
            probe_git_common is not None
            and scope is not None
            and scope.get("git_common_identity") == probe_git_common
        )
        same_path = bool(res_path and probe_key and _path_key(res_path) == probe_key)

        if same_identity or same_scope_identity or same_git_common or same_path:
            if res_path:
                occupied_set.add(res_path)
            elif probe.canonical_path:
                occupied_set.add(probe.canonical_path)

    return WorkspaceInspection(
        entered_path=probe.entered_path,
        canonical_path=probe.canonical_path,
        exists=probe.exists,
        identity_dev=probe.identity_dev,
        identity_ino=probe.identity_ino,
        git_root=probe.git_root,
        git_branch=probe.git_branch,
        git_head_sha=probe.git_head_sha,
        git_dirty=probe.git_dirty,
        is_worktree=probe.is_worktree,
        occupied_worktrees=sorted(occupied_set),
        matched_local_project_id=matched.id if matched is not None else None,
        matched_local_project_name=matched.name if matched is not None else None,
    )


def _load_inspection_context(
    session: Session,
) -> tuple[list[ProjectModel], list[WorkspaceReservationModel]]:
    projects = list(
        session.scalars(select(ProjectModel).where(ProjectModel.archived_at.is_(None))).all()
    )
    reservations = list(
        session.scalars(
            select(WorkspaceReservationModel).where(WorkspaceReservationModel.released_at.is_(None))
        ).all()
    )
    return projects, reservations


# ----------------------------------------------------------------------------- 1. Workspace & Git


def inspect_workspace_path(path: str, session: Session) -> WorkspaceInspection:
    """Inspect a path for existence, identity, Git state, reservations, and Project match."""
    probe = _probe_filesystem_workspace(path)
    projects, reservations = _load_inspection_context(session)
    return _build_workspace_inspection(probe, projects, reservations)


def compare_workspaces(
    source_path: str,
    target_path: str,
    session: Session,
) -> WorkspaceComparison:
    """Compare source and target workspaces for directory, Git root, HEAD, and branch diffs."""
    source_probe = _probe_filesystem_workspace(source_path)
    target_probe = _probe_filesystem_workspace(target_path)
    projects, reservations = _load_inspection_context(session)
    source_inspection = _build_workspace_inspection(source_probe, projects, reservations)
    target_inspection = _build_workspace_inspection(target_probe, projects, reservations)

    if (
        source_inspection.exists
        and target_inspection.exists
        and source_inspection.identity_dev is not None
        and source_inspection.identity_ino is not None
        and target_inspection.identity_dev is not None
        and target_inspection.identity_ino is not None
    ):
        same_directory = (
            source_inspection.identity_dev == target_inspection.identity_dev
            and source_inspection.identity_ino == target_inspection.identity_ino
        )
    else:
        same_directory = bool(
            source_inspection.canonical_path
            and _path_key(source_inspection.canonical_path)
            == _path_key(target_inspection.canonical_path)
        )

    if source_inspection.git_root is not None and target_inspection.git_root is not None:
        root_differs = _path_key(source_inspection.git_root) != _path_key(
            target_inspection.git_root
        )
    elif (source_inspection.git_root is None) != (target_inspection.git_root is None):
        root_differs = True
    else:
        root_differs = not same_directory

    head_differs = source_inspection.git_head_sha != target_inspection.git_head_sha
    branch_differs = source_inspection.git_branch != target_inspection.git_branch

    return WorkspaceComparison(
        same_directory=same_directory,
        root_differs=root_differs,
        head_differs=head_differs,
        branch_differs=branch_differs,
        source_inspection=source_inspection,
        target_inspection=target_inspection,
    )


# ----------------------------------------------------------------------------- 2. Profile Projects


def _find_matching_binding(
    existing_bindings: list[HarnessProjectBindingModel],
    canonical_path: str,
    identity_dev: int | None,
    identity_ino: int | None,
) -> HarnessProjectBindingModel | None:
    target_key = _path_key(canonical_path)
    for row in existing_bindings:
        if row.canonical_path == canonical_path:
            return row
    if target_key:
        for row in existing_bindings:
            if _path_key(row.canonical_path) == target_key:
                return row
    if identity_dev is not None and identity_ino is not None:
        for row in existing_bindings:
            if (
                row.workspace_identity_dev == identity_dev
                and row.workspace_identity_ino == identity_ino
            ):
                return row
    return None


def _sync_profile_project_bindings(
    session: Session,
    *,
    profile_id: str,
    profile_name: str,
    source_kind: SourceKind,
    store_id: str,
    adapter_projects: list[CatalogProject],
    inspections_by_key: dict[str, WorkspaceInspection],
    include_hidden: bool,
    include_ide_only: bool,
) -> list[ProfileProjectItem]:
    """Upsert HarnessProjectBinding rows inside an active write tx and build response items."""
    existing_rows = list(
        session.scalars(
            select(HarnessProjectBindingModel).where(
                HarnessProjectBindingModel.store_id == store_id
            )
        ).all()
    )
    now = utc_now()
    synced_binding_ids: set[str] = set()
    items: list[ProfileProjectItem] = []

    for proj in adapter_projects:
        raw_path = proj.canonical_path or (proj.roots[0] if proj.roots else "")
        key = _path_key(raw_path)
        inspection = inspections_by_key[key]
        canonical = inspection.canonical_path or raw_path
        roots = list(proj.roots) if proj.roots else ([canonical] if canonical else [])

        row = _find_matching_binding(
            existing_rows,
            canonical,
            inspection.identity_dev,
            inspection.identity_ino,
        )
        if row is not None:
            row.harness_profile_id = profile_id
            if proj.external_project_id is not None:
                row.external_project_id = proj.external_project_id
            if proj.name:
                row.name = proj.name
            row.roots_json = to_json(roots)
            if inspection.identity_dev is not None:
                row.workspace_identity_dev = inspection.identity_dev
            if inspection.identity_ino is not None:
                row.workspace_identity_ino = inspection.identity_ino
            row.local_project_id = inspection.matched_local_project_id
            row.metadata_json = to_json(proj.metadata)
            if row.binding_status == "ide_only_until_first_message":
                row.binding_status = "active"
                row.version += 1
            row.updated_at = now
        else:
            row = HarnessProjectBindingModel(
                id=new_id(),
                source_kind=source_kind,
                harness_profile_id=profile_id,
                store_id=store_id,
                external_project_id=proj.external_project_id,
                name=proj.name or Path(canonical).name or canonical,
                canonical_path=canonical,
                roots_json=to_json(roots),
                workspace_identity_dev=inspection.identity_dev,
                workspace_identity_ino=inspection.identity_ino,
                local_project_id=inspection.matched_local_project_id,
                binding_status="active",
                hidden_at=None,
                hidden_by_transfer_id=None,
                metadata_json=to_json(proj.metadata),
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            existing_rows.append(row)

        synced_binding_ids.add(row.id)
        status = _normalize_binding_status(row.binding_status)
        if status == "hidden" and not include_hidden:
            continue

        items.append(
            ProfileProjectItem(
                binding_id=row.id,
                source_kind=source_kind,
                profile_id=profile_id,
                profile_name=profile_name,
                store_id=store_id,
                external_project_id=row.external_project_id,
                name=row.name,
                canonical_path=row.canonical_path,
                roots=_parse_json_str_list(row.roots_json) or [row.canonical_path],
                local_project_id=row.local_project_id,
                binding_status=status,
                workspace=inspection,
            )
        )

    if include_ide_only:
        indexed_session_cwd_keys = {
            _path_key(sess_cwd)
            for sess_cwd in session.scalars(
                select(HarnessSessionIndexModel.cwd).where(
                    HarnessSessionIndexModel.store_id == store_id,
                    HarnessSessionIndexModel.archived.is_(False),
                    HarnessSessionIndexModel.cwd.is_not(None),
                )
            ).all()
            if sess_cwd
        }
        for row in existing_rows:
            if row.id in synced_binding_ids:
                continue
            status = _normalize_binding_status(row.binding_status)
            row_key = _path_key(row.canonical_path)
            keep_unsynced = (
                status == "ide_only_until_first_message"
                or (include_hidden and status == "hidden")
                or (status == "active" and row_key in indexed_session_cwd_keys)
            )
            if keep_unsynced:
                row_inspection = inspections_by_key.get(row_key)
                if row_inspection is None:
                    continue
                if row.local_project_id != row_inspection.matched_local_project_id:
                    row.local_project_id = row_inspection.matched_local_project_id
                    row.updated_at = now
                if row_inspection.identity_dev is not None and row.workspace_identity_dev is None:
                    row.workspace_identity_dev = row_inspection.identity_dev
                    row.workspace_identity_ino = row_inspection.identity_ino
                items.append(
                    ProfileProjectItem(
                        binding_id=row.id,
                        source_kind=_normalize_source_kind(row.source_kind),
                        profile_id=profile_id,
                        profile_name=profile_name,
                        store_id=row.store_id,
                        external_project_id=row.external_project_id,
                        name=row.name,
                        canonical_path=row.canonical_path,
                        roots=_parse_json_str_list(row.roots_json) or [row.canonical_path],
                        local_project_id=row.local_project_id,
                        binding_status=status,
                        workspace=row_inspection,
                    )
                )

    session.flush()
    return items


def list_profile_projects(
    session: Session,
    profile_id: str,
    *,
    cursor: str | None = None,
    limit: int = 50,
    include_hidden: bool = False,
    registry: CatalogAdapterRegistry | None = None,
) -> ProfileProjectPage:
    """List projects for a harness profile and sync HarnessProjectBinding rows."""
    reg = registry or default_catalog_registry
    snap = _load_active_profile(session, profile_id)
    adapter = reg.build_for_profile(snap.model)
    store_id = adapter.store_id()
    source_kind = adapter.source_kind()

    # Load pre-existing binding paths before releasing snapshot to probe outside write tx.
    existing_paths = list(
        session.scalars(
            select(HarnessProjectBindingModel.canonical_path).where(
                HarnessProjectBindingModel.store_id == store_id
            )
        ).all()
    )
    _release_read_snapshot(session)

    # External harness call strictly outside SQLite write transaction.
    with adapter:
        page: CatalogPage[CatalogProject] = adapter.list_projects(cursor=cursor, limit=limit)

    # Probe all candidate workspace paths strictly outside BEGIN IMMEDIATE.
    raw_paths: list[str] = [
        proj.canonical_path or (proj.roots[0] if proj.roots else "") for proj in page.items
    ]
    if cursor is None:
        raw_paths.extend(existing_paths)

    probes_by_key: dict[str, _FsWorkspaceProbe] = {}
    for raw_path in raw_paths:
        key = _path_key(raw_path)
        if key not in probes_by_key:
            probes_by_key[key] = _probe_filesystem_workspace(raw_path)

    local_projects, reservations = _load_inspection_context(session)
    inspections_by_key = {
        key: _build_workspace_inspection(probe, local_projects, reservations)
        for key, probe in probes_by_key.items()
    }

    _release_read_snapshot(session)
    begin_write(session)
    items = _sync_profile_project_bindings(
        session,
        profile_id=snap.id,
        profile_name=snap.name,
        source_kind=source_kind,
        store_id=store_id,
        adapter_projects=page.items,
        inspections_by_key=inspections_by_key,
        include_hidden=include_hidden,
        include_ide_only=cursor is None,
    )

    logger.debug(
        "native_chats.list_profile_projects profile_id=%s store_id=%s count=%d has_more=%s",
        snap.id,
        store_id,
        len(items),
        page.has_more,
    )
    return ProfileProjectPage(
        items=items,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


# ----------------------------------------------------------------------------- 3. Unified Projects


def _fetch_all_adapter_projects(adapter: HarnessCatalogAdapter) -> list[CatalogProject]:
    collected: list[CatalogProject] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_MAX_UNIFIED_PAGES_PER_PROFILE):
        page = adapter.list_projects(cursor=cursor, limit=_UNIFIED_PAGE_SIZE)
        collected.extend(page.items)
        if not page.has_more or not page.next_cursor:
            break
        if page.next_cursor in seen_cursors:
            break
        seen_cursors.add(page.next_cursor)
        cursor = page.next_cursor
    return collected


def _unified_dedup_key(
    *,
    canonical_path: str,
    identity_dev: int | None,
    identity_ino: int | None,
    local_project_id: str | None,
) -> tuple[str, Any]:
    if identity_dev is not None and identity_ino is not None:
        return ("id", (identity_dev, identity_ino))
    if local_project_id is not None:
        return ("local", local_project_id)
    return ("path", _path_key(canonical_path))


def list_unified_projects(
    session: Session,
    *,
    source_filter: SourceFilter = "all",
    profile_id: str | None = None,
    include_hidden: bool = False,
    data_dir: Path | None = None,
    registry: CatalogAdapterRegistry | None = None,
) -> UnifiedProjectList:
    """Merge local Agents IDE projects and active harness profile projects.

    In ``"all"`` mode, projects referencing the same canonical directory or ``(dev, ino)``
    identity are merged into a single entry with all attached sources. Distinct worktrees
    remain separate entries, missing folders are preserved with ``exists=False``, and
    per-profile adapter failures are reported in ``warnings``.
    """
    reg = registry or default_catalog_registry
    resolved_data_dir = _resolve_data_dir(session, data_dir)
    ide_store_id = compute_store_id(
        "ide",
        data_dir=str(resolved_data_dir) if resolved_data_dir is not None else None,
    )

    include_ide = source_filter in {"all", "ide"} and profile_id is None
    include_harnesses = source_filter in {"all", "codex", "opencode", "antigravity"}

    # 1. Read local projects, active profiles, and existing bindings before releasing snapshot.
    local_projects, reservations = _load_inspection_context(session)
    local_projects_by_id = {p.id: p for p in local_projects}

    profile_snaps: list[_ProfileSnapshot] = []
    if profile_id is not None:
        snap = _load_active_profile(session, profile_id)
        if source_filter == "all" or source_filter == snap.harness_kind:
            profile_snaps.append(snap)
    elif include_harnesses:
        stmt = select(HarnessProfileModel).where(HarnessProfileModel.archived_at.is_(None))
        if source_filter != "all":
            stmt = stmt.where(HarnessProfileModel.harness_kind == source_filter)
        stmt = stmt.order_by(HarnessProfileModel.created_at.asc(), HarnessProfileModel.id.asc())
        for row in session.scalars(stmt).all():
            profile_snaps.append(
                _ProfileSnapshot(
                    id=row.id,
                    name=row.name,
                    harness_kind=_normalize_source_kind(row.harness_kind),
                    model=row,
                )
            )

    existing_binding_paths: list[str] = []
    if profile_snaps:
        existing_binding_paths = list(
            session.scalars(select(HarnessProjectBindingModel.canonical_path)).all()
        )

    _release_read_snapshot(session)

    # 2. Run ALL external adapter calls strictly OUTSIDE any SQLite transaction.
    warnings: list[dict[str, Any]] = []
    fetched_profiles: list[tuple[_ProfileSnapshot, SourceKind, str, list[CatalogProject]]] = []
    for snap in profile_snaps:
        try:
            adapter = reg.build_for_profile(snap.model)
            with adapter:
                store_id = adapter.store_id()
                source_kind = adapter.source_kind()
                adapter_projects = _fetch_all_adapter_projects(adapter)
                if isinstance(adapter, AntigravityAppCatalogAdapter):
                    for diag in adapter.diagnostics:
                        warnings.append(
                            {
                                "profile_id": snap.id,
                                "profile_name": snap.name,
                                "source_kind": source_kind,
                                **diag,
                            }
                        )
            fetched_profiles.append((snap, source_kind, store_id, adapter_projects))
        except (CatalogError, AppError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(
                _warning_from_error(
                    profile_id=snap.id,
                    profile_name=snap.name,
                    source_kind=snap.harness_kind,
                    exc=exc,
                )
            )

    # 3. Probe ALL workspace paths strictly OUTSIDE BEGIN IMMEDIATE.
    all_raw_paths: list[str] = []
    if include_ide:
        all_raw_paths.extend(p.workspace_normalized_path for p in local_projects)
    for _, _, _, adapter_projects in fetched_profiles:
        all_raw_paths.extend(
            proj.canonical_path or (proj.roots[0] if proj.roots else "")
            for proj in adapter_projects
        )
    all_raw_paths.extend(existing_binding_paths)

    probes_by_key: dict[str, _FsWorkspaceProbe] = {}
    for raw_path in all_raw_paths:
        key = _path_key(raw_path)
        if key not in probes_by_key:
            probes_by_key[key] = _probe_filesystem_workspace(raw_path)

    # Reload inspection context to build fresh WorkspaceInspection DTOs.
    local_projects, reservations = _load_inspection_context(session)
    local_projects_by_id = {p.id: p for p in local_projects}
    inspections_by_key = {
        key: _build_workspace_inspection(probe, local_projects, reservations)
        for key, probe in probes_by_key.items()
    }

    # 4. Perform ONE short SQLite write tx to sync bindings for all fetched profiles.
    synced_profile_items: list[ProfileProjectItem] = []
    if fetched_profiles:
        _release_read_snapshot(session)
        begin_write(session)
        for snap, source_kind, store_id, adapter_projects in fetched_profiles:
            synced_profile_items.extend(
                _sync_profile_project_bindings(
                    session,
                    profile_id=snap.id,
                    profile_name=snap.name,
                    source_kind=source_kind,
                    store_id=store_id,
                    adapter_projects=adapter_projects,
                    inspections_by_key=inspections_by_key,
                    include_hidden=include_hidden,
                    include_ide_only=True,
                )
            )

    # 5. Merge and deduplicate into UnifiedProjectItem list.
    merged: OrderedDict[tuple[str, Any], UnifiedProjectItem] = OrderedDict()
    # Secondary index by path key and local_project_id to unify missing folders with local projects.
    key_by_path: dict[str, tuple[str, Any]] = {}
    key_by_local_id: dict[str, tuple[str, Any]] = {}

    def _resolve_bucket(
        *,
        canonical_path: str,
        identity_dev: int | None,
        identity_ino: int | None,
        local_project_id: str | None,
    ) -> tuple[str, Any]:
        primary = _unified_dedup_key(
            canonical_path=canonical_path,
            identity_dev=identity_dev,
            identity_ino=identity_ino,
            local_project_id=local_project_id,
        )
        if primary in merged:
            return primary
        if local_project_id and local_project_id in key_by_local_id:
            return key_by_local_id[local_project_id]
        pkey = _path_key(canonical_path)
        if pkey and pkey in key_by_path:
            return key_by_path[pkey]
        return primary

    def _register_bucket(
        bucket_key: tuple[str, Any],
        item: UnifiedProjectItem,
    ) -> None:
        merged[bucket_key] = item
        pkey = _path_key(item.canonical_path)
        if pkey:
            key_by_path[pkey] = bucket_key
        if item.local_project_id:
            key_by_local_id[item.local_project_id] = bucket_key

    def _attach_source(
        item: UnifiedProjectItem,
        source: UnifiedProjectSource,
        extra_roots: list[str],
    ) -> None:
        for existing in item.sources:
            if (
                existing.source_kind == source.source_kind
                and existing.profile_id == source.profile_id
                and existing.store_id == source.store_id
            ):
                return
        item.sources.append(source)
        existing_root_keys = {_path_key(r) for r in item.roots}
        for root in extra_roots:
            rk = _path_key(root)
            if root and rk not in existing_root_keys:
                item.roots.append(root)
                existing_root_keys.add(rk)

    if include_ide:
        for proj in local_projects:
            pkey = _path_key(proj.workspace_normalized_path)
            inspection = inspections_by_key.get(pkey)
            if inspection is None:
                inspection = _build_workspace_inspection(
                    _probe_filesystem_workspace(proj.workspace_normalized_path),
                    local_projects,
                    reservations,
                )
            # Ensure matched_local_project_id is populated even if directory is missing.
            if inspection.matched_local_project_id is None:
                inspection = inspection.model_copy(
                    update={
                        "matched_local_project_id": proj.id,
                        "matched_local_project_name": proj.name,
                    }
                )
            ide_source = UnifiedProjectSource(
                source_kind="ide",
                profile_id=None,
                profile_name="Agents IDE",
                store_id=ide_store_id,
                binding_id=None,
                external_project_id=proj.id,
                binding_status="active",
            )
            bucket_key = _resolve_bucket(
                canonical_path=inspection.canonical_path or proj.workspace_normalized_path,
                identity_dev=inspection.identity_dev,
                identity_ino=inspection.identity_ino,
                local_project_id=proj.id,
            )
            if bucket_key not in merged:
                canonical = inspection.canonical_path or proj.workspace_normalized_path
                _register_bucket(
                    bucket_key,
                    UnifiedProjectItem(
                        id=proj.id,
                        name=proj.name,
                        canonical_path=canonical,
                        roots=[canonical] if canonical else [],
                        local_project_id=proj.id,
                        workspace=inspection,
                        sources=[ide_source],
                    ),
                )
            else:
                _attach_source(merged[bucket_key], ide_source, [proj.workspace_normalized_path])

    for p_item in synced_profile_items:
        source_entry = UnifiedProjectSource(
            source_kind=p_item.source_kind,
            profile_id=p_item.profile_id,
            profile_name=p_item.profile_name,
            store_id=p_item.store_id,
            binding_id=p_item.binding_id,
            external_project_id=p_item.external_project_id,
            binding_status=p_item.binding_status,
        )
        local_id = p_item.local_project_id or p_item.workspace.matched_local_project_id
        bucket_key = _resolve_bucket(
            canonical_path=p_item.canonical_path,
            identity_dev=p_item.workspace.identity_dev,
            identity_ino=p_item.workspace.identity_ino,
            local_project_id=local_id,
        )
        if bucket_key not in merged:
            local_model = local_projects_by_id.get(local_id) if local_id else None
            _register_bucket(
                bucket_key,
                UnifiedProjectItem(
                    id=local_id or p_item.binding_id,
                    name=local_model.name if local_model is not None else p_item.name,
                    canonical_path=p_item.canonical_path,
                    roots=list(p_item.roots) or [p_item.canonical_path],
                    local_project_id=local_id,
                    workspace=p_item.workspace,
                    sources=[source_entry],
                ),
            )
        else:
            existing_item = merged[bucket_key]
            if existing_item.local_project_id is None and local_id is not None:
                existing_item.local_project_id = local_id
            _attach_source(existing_item, source_entry, p_item.roots)

    return UnifiedProjectList(items=list(merged.values()), warnings=warnings)


# ----------------------------------------------------------------------------- 4. Sessions


def _upsert_session_index_rows(
    session: Session,
    *,
    store_id: str,
    source_kind: SourceKind,
    sessions: list[CatalogSession],
) -> dict[str, HarnessSessionIndexModel]:
    """Upsert HarnessSessionIndex metadata rows inside an active write tx (never creates Chats)."""
    if not sessions:
        return {}
    ext_ids = [s.external_session_id for s in sessions]
    existing_rows = list(
        session.scalars(
            select(HarnessSessionIndexModel).where(
                HarnessSessionIndexModel.store_id == store_id,
                HarnessSessionIndexModel.external_session_id.in_(ext_ids),
            )
        ).all()
    )
    by_ext_id = {row.external_session_id: row for row in existing_rows}
    now = utc_now()

    for item in sessions:
        row = by_ext_id.get(item.external_session_id)
        if row is not None:
            if item.external_project_id is not None:
                row.external_project_id = item.external_project_id
            if item.parent_session_id is not None:
                row.parent_external_session_id = item.parent_session_id
            row.session_kind = item.session_kind
            if item.cwd is not None:
                row.cwd = item.cwd
            row.title = item.title
            row.archived = item.archived
            if item.message_count is not None:
                row.message_count = item.message_count
            if item.updated_at is not None:
                row.source_updated_at = item.updated_at
            row.metadata_json = to_json(item.metadata)
            row.last_synced_at = now
            row.updated_at = now
        else:
            row = HarnessSessionIndexModel(
                id=new_id(),
                store_id=store_id,
                harness_kind=source_kind,
                external_session_id=item.external_session_id,
                external_project_id=item.external_project_id,
                parent_external_session_id=item.parent_session_id,
                session_kind=item.session_kind,
                cwd=item.cwd,
                title=item.title,
                archived=item.archived,
                message_count=item.message_count,
                source_updated_at=item.updated_at,
                provenance_json=None,
                metadata_json=to_json(item.metadata),
                last_synced_at=now,
                created_at=item.created_at if item.created_at is not None else now,
                updated_at=now,
            )
            session.add(row)
            by_ext_id[item.external_session_id] = row

    session.flush()
    return by_ext_id


def _session_item_from_catalog(
    item: CatalogSession,
    *,
    source_kind: SourceKind,
    profile_id: str | None,
    profile_name: str | None,
    store_id: str,
    provenance: dict[str, Any] | None,
) -> NativeSessionItem:
    return NativeSessionItem(
        external_session_id=item.external_session_id,
        external_project_id=item.external_project_id,
        parent_session_id=item.parent_session_id,
        session_kind=item.session_kind,
        cwd=item.cwd,
        title=item.title,
        archived=item.archived,
        created_at=item.created_at,
        updated_at=item.updated_at,
        message_count=item.message_count,
        version=item.version,
        source_kind=source_kind,
        profile_id=profile_id,
        profile_name=profile_name,
        store_id=store_id,
        provenance=provenance,
        metadata=dict(item.metadata),
    )


def _session_item_from_index(
    row: HarnessSessionIndexModel,
    *,
    profile_id: str | None,
    profile_name: str | None,
    provenance: dict[str, Any] | None,
) -> NativeSessionItem:
    return NativeSessionItem(
        external_session_id=row.external_session_id,
        external_project_id=row.external_project_id,
        parent_session_id=row.parent_external_session_id,
        session_kind=_normalize_session_kind(row.session_kind),
        cwd=row.cwd,
        title=row.title,
        archived=row.archived,
        created_at=row.created_at,
        updated_at=row.source_updated_at or row.updated_at,
        message_count=row.message_count,
        version=None,
        source_kind=_normalize_source_kind(row.harness_kind),
        profile_id=profile_id,
        profile_name=profile_name,
        store_id=row.store_id,
        provenance=provenance,
        metadata=_parse_json_dict(row.metadata_json) or {},
    )


def _merge_hidden_until_first_turn_sessions(
    session: Session,
    *,
    store_id: str,
    profile_id: str,
    profile_name: str,
    project_id: str | None,
    cwd: str | None,
    archived: bool,
    session_kind: SessionKind | None,
    already_present_ids: set[str],
) -> list[NativeSessionItem]:
    """Surface pre-first-turn sessions marked hidden_until_first_turn in provenance or metadata."""
    rows = list(
        session.scalars(
            select(HarnessSessionIndexModel)
            .where(
                HarnessSessionIndexModel.store_id == store_id,
                HarnessSessionIndexModel.archived == archived,
            )
            .order_by(HarnessSessionIndexModel.created_at.desc())
        ).all()
    )
    if not rows:
        return []

    project_cwd_key: str | None = None
    if project_id is not None:
        binding = session.scalar(
            select(HarnessProjectBindingModel).where(
                HarnessProjectBindingModel.store_id == store_id,
                (HarnessProjectBindingModel.external_project_id == project_id)
                | (HarnessProjectBindingModel.id == project_id),
            )
        )
        if binding is not None:
            project_cwd_key = _path_key(binding.canonical_path)

    cwd_key = _path_key(cwd) if cwd else None
    merged_items: list[NativeSessionItem] = []

    for row in rows:
        if row.external_session_id in already_present_ids:
            continue
        prov = _parse_json_dict(row.provenance_json)
        meta = _parse_json_dict(row.metadata_json)
        is_hidden_until_first_turn = (
            prov is not None and prov.get("hidden_until_first_turn") is True
        ) or (meta is not None and meta.get("hidden_until_first_turn") is True)
        if not is_hidden_until_first_turn:
            continue
        row_kind = _normalize_session_kind(row.session_kind)
        if session_kind is not None and row_kind != session_kind:
            continue
        if cwd_key is not None and (not row.cwd or _path_key(row.cwd) != cwd_key):
            continue
        if project_id is not None:
            matches_proj_id = row.external_project_id == project_id
            matches_proj_cwd = bool(
                project_cwd_key and row.cwd and _path_key(row.cwd) == project_cwd_key
            )
            if not (matches_proj_id or matches_proj_cwd):
                continue
        merged_items.append(
            _session_item_from_index(
                row,
                profile_id=profile_id,
                profile_name=profile_name,
                provenance=prov,
            )
        )

    return merged_items


def list_profile_sessions(
    session: Session,
    profile_id: str,
    *,
    project_id: str | None = None,
    cwd: str | None = None,
    archived: bool = False,
    session_kind: SessionKind | None = None,
    cursor: str | None = None,
    limit: int = 50,
    registry: CatalogAdapterRegistry | None = None,
) -> NativeSessionPage:
    """List sessions for a harness profile, index metadata in HarnessSessionIndex (no Chats)."""
    reg = registry or default_catalog_registry
    snap = _load_active_profile(session, profile_id)
    adapter = reg.build_for_profile(snap.model)
    store_id = adapter.store_id()
    source_kind = adapter.source_kind()

    _release_read_snapshot(session)

    # External harness call strictly outside SQLite write transaction.
    with adapter:
        page: CatalogPage[CatalogSession] = adapter.list_sessions(
            project_id=project_id,
            cwd=cwd,
            archived=archived,
            cursor=cursor,
            limit=limit,
        )

    begin_write(session)
    indexed_by_ext_id = _upsert_session_index_rows(
        session,
        store_id=store_id,
        source_kind=source_kind,
        sessions=page.items,
    )

    items: list[NativeSessionItem] = []
    present_ids: set[str] = set()
    for s in page.items:
        present_ids.add(s.external_session_id)
        if session_kind is not None and s.session_kind != session_kind:
            continue
        idx_row = indexed_by_ext_id.get(s.external_session_id)
        prov = _parse_json_dict(idx_row.provenance_json) if idx_row is not None else None
        items.append(
            _session_item_from_catalog(
                s,
                source_kind=source_kind,
                profile_id=snap.id,
                profile_name=snap.name,
                store_id=store_id,
                provenance=prov,
            )
        )

    if cursor is None:
        extra = _merge_hidden_until_first_turn_sessions(
            session,
            store_id=store_id,
            profile_id=snap.id,
            profile_name=snap.name,
            project_id=project_id,
            cwd=cwd,
            archived=archived,
            session_kind=session_kind,
            already_present_ids=present_ids,
        )
        items.extend(extra)

    logger.debug(
        "native_chats.list_profile_sessions profile_id=%s store_id=%s count=%d archived=%s",
        snap.id,
        store_id,
        len(items),
        archived,
    )
    return NativeSessionPage(
        items=items,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


def list_unified_sessions(
    session: Session,
    *,
    source_filter: SourceFilter = "all",
    profile_id: str | None = None,
    local_project_id: str | None = None,
    cwd: str | None = None,
    archived: bool = False,
    session_kind: SessionKind | None = None,
    limit: int = 50,
    cursor: str | None = None,
    data_dir: Path | None = None,
    registry: CatalogAdapterRegistry | None = None,
) -> NativeSessionPage:
    """Aggregate dialogs across IDE, Codex, and OpenCode with multi-source cursor pagination."""
    reg = registry or default_catalog_registry
    page_limit = max(1, min(limit, 200))
    target_per_stream = page_limit + 1
    cursor_states = _decode_unified_cursor(cursor) if cursor is not None else {}

    resolved_data_dir = _resolve_data_dir(session, data_dir)
    ide_store_id = compute_store_id(
        "ide",
        data_dir=str(resolved_data_dir) if resolved_data_dir is not None else None,
    )

    # Resolve target folder & local project.
    effective_cwd = cwd
    resolved_local_project_id = local_project_id
    if local_project_id is not None:
        proj = get_or_404(session, ProjectModel, local_project_id)
        if effective_cwd is None:
            effective_cwd = proj.workspace_normalized_path
    elif cwd is not None:
        inspected = inspect_workspace_path(cwd, session)
        effective_cwd = inspected.canonical_path or cwd
        resolved_local_project_id = inspected.matched_local_project_id

    include_ide = source_filter in {"all", "ide"} and profile_id is None
    include_harnesses = source_filter in {"all", "codex", "opencode", "antigravity"}

    streams: list[_MergeStream] = []

    # Collect IDE sessions slice (read-only) before releasing snapshot.
    if include_ide and (session_kind is None or session_kind == "main"):
        skip_ide = cwd is not None and resolved_local_project_id is None
        if not skip_ide:
            ide_state = cursor_states.get(ide_store_id, _SourceCursorState())
            if ide_state.eof:
                streams.append(
                    _MergeStream(
                        key=ide_store_id,
                        kind="ide",
                        candidates=[],
                        exhausted=True,
                        next_page_cursor=None,
                        initial_state=ide_state,
                    )
                )
            else:
                chat_stmt = select(ChatModel)
                if resolved_local_project_id is not None:
                    chat_stmt = chat_stmt.where(ChatModel.project_id == resolved_local_project_id)
                if archived:
                    chat_stmt = chat_stmt.where(ChatModel.archived_at.is_not(None))
                else:
                    chat_stmt = chat_stmt.where(ChatModel.archived_at.is_(None))
                chat_stmt = (
                    chat_stmt.order_by(
                        ChatModel.updated_at.desc(),
                        ChatModel.created_at.desc(),
                        ChatModel.id.asc(),
                    )
                    .offset(ide_state.skip)
                    .limit(target_per_stream)
                )
                chats = list(session.scalars(chat_stmt).all())
                ide_candidates: list[_StreamCandidate] = []
                if chats:
                    proj_ids = {c.project_id for c in chats}
                    projects_map = {
                        p.id: p
                        for p in session.scalars(
                            select(ProjectModel).where(ProjectModel.id.in_(proj_ids))
                        ).all()
                    }
                    chat_ids = [c.id for c in chats]
                    count_rows = session.execute(
                        select(MessageModel.chat_id, func.count(MessageModel.id))
                        .where(
                            MessageModel.chat_id.in_(chat_ids),
                            MessageModel.archived_at.is_(None),
                        )
                        .group_by(MessageModel.chat_id)
                    ).all()
                    counts_map = {str(cid): int(cnt) for cid, cnt in count_rows}

                    prov_rows = session.scalars(
                        select(HarnessSessionIndexModel).where(
                            HarnessSessionIndexModel.store_id == ide_store_id,
                            HarnessSessionIndexModel.external_session_id.in_(chat_ids),
                        )
                    ).all()
                    prov_map = {
                        r.external_session_id: _parse_json_dict(r.provenance_json)
                        for r in prov_rows
                    }

                    for idx, chat in enumerate(chats):
                        proj_row = projects_map.get(chat.project_id)
                        item = NativeSessionItem(
                            external_session_id=chat.id,
                            external_project_id=chat.project_id,
                            parent_session_id=None,
                            session_kind="main",
                            cwd=proj_row.workspace_normalized_path if proj_row else None,
                            title=chat.title,
                            archived=chat.archived_at is not None,
                            created_at=chat.created_at,
                            updated_at=chat.updated_at,
                            message_count=counts_map.get(chat.id, 0),
                            version=chat.version,
                            source_kind="ide",
                            profile_id=None,
                            profile_name="Agents IDE",
                            store_id=ide_store_id,
                            provenance=prov_map.get(chat.id),
                            metadata={"project_name": proj_row.name if proj_row else None},
                        )
                        ide_candidates.append(
                            _StreamCandidate(
                                item=item,
                                origin_cursor=None,
                                origin_raw_index=ide_state.skip + idx,
                                origin_page_size=None,
                            )
                        )
                streams.append(
                    _MergeStream(
                        key=ide_store_id,
                        kind="ide",
                        candidates=ide_candidates,
                        exhausted=len(chats) < target_per_stream,
                        next_page_cursor=None,
                        initial_state=ide_state,
                    )
                )

    # Load active harness profiles and deduplicate participating stores by store_id.
    profile_snaps: list[_ProfileSnapshot] = []
    if profile_id is not None:
        snap = _load_active_profile(session, profile_id)
        if source_filter == "all" or source_filter == snap.harness_kind:
            profile_snaps.append(snap)
    elif include_harnesses:
        stmt = select(HarnessProfileModel).where(HarnessProfileModel.archived_at.is_(None))
        if source_filter != "all":
            stmt = stmt.where(HarnessProfileModel.harness_kind == source_filter)
        stmt = stmt.order_by(HarnessProfileModel.created_at.asc(), HarnessProfileModel.id.asc())
        for row in session.scalars(stmt).all():
            profile_snaps.append(
                _ProfileSnapshot(
                    id=row.id,
                    name=row.name,
                    harness_kind=_normalize_source_kind(row.harness_kind),
                    model=row,
                )
            )

    warnings: list[dict[str, Any]] = []
    dedup_profiles: list[tuple[_ProfileSnapshot, HarnessCatalogAdapter, str, SourceKind]] = []
    seen_profile_stores: set[str] = set()
    for snap in profile_snaps:
        try:
            adapter = reg.build_for_profile(snap.model)
            store_id = adapter.store_id()
            source_kind = adapter.source_kind()
        except (CatalogError, AppError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(
                _warning_from_error(
                    profile_id=snap.id,
                    profile_name=snap.name,
                    source_kind=snap.harness_kind,
                    exc=exc,
                )
            )
            continue
        if profile_id is None and store_id in seen_profile_stores:
            with contextlib.suppress(Exception):
                adapter.close()
            continue
        seen_profile_stores.add(store_id)
        dedup_profiles.append((snap, adapter, store_id, source_kind))

    # Load pre-first-turn hidden sessions per deduplicated store before releasing snapshot.
    raw_hidden_by_store: dict[str, tuple[_SourceCursorState, list[NativeSessionItem]]] = {}
    for snap, _, store_id, _ in dedup_profiles:
        hidden_key = f"hidden:{store_id}"
        hidden_state = cursor_states.get(hidden_key, _SourceCursorState())
        if hidden_state.eof:
            raw_hidden_by_store[store_id] = (hidden_state, [])
            continue
        hidden_items = _merge_hidden_until_first_turn_sessions(
            session,
            store_id=store_id,
            profile_id=snap.id,
            profile_name=snap.name,
            project_id=None,
            cwd=effective_cwd,
            archived=archived,
            session_kind=session_kind,
            already_present_ids=set(),
        )
        hidden_items.sort(key=_unified_session_sort_key)
        raw_hidden_by_store[store_id] = (hidden_state, hidden_items)

    _release_read_snapshot(session)

    # Fetch from all deduplicated harness stores strictly OUTSIDE any SQLite transaction.
    fetched_store_batches: list[
        tuple[
            _ProfileSnapshot,
            SourceKind,
            str,
            list[CatalogSession],
            list[tuple[CatalogSession, str | None, int, int]],
            bool,
            str | None,
            _SourceCursorState,
        ]
    ] = []
    live_present_ids_by_store: dict[str, set[str]] = {}
    default_fetch_size = (
        _UNIFIED_PAGE_SIZE
        if session_kind is not None
        else min(max(target_per_stream, 50), _UNIFIED_PAGE_SIZE)
    )

    for snap, adapter, store_id, source_kind in dedup_profiles:
        store_state = cursor_states.get(store_id, _SourceCursorState())
        if store_state.eof:
            streams.append(
                _MergeStream(
                    key=store_id,
                    kind="harness",
                    candidates=[],
                    exhausted=True,
                    next_page_cursor=None,
                    initial_state=store_state,
                )
            )
            continue

        try:
            all_fetched_raw: list[CatalogSession] = []
            matched_raw: list[tuple[CatalogSession, str | None, int, int]] = []
            cur_cursor = store_state.cursor
            cur_skip = store_state.skip
            cur_page_size = store_state.page_size
            seen_cursors: set[str] = set()
            exhausted = False
            next_page_cursor: str | None = None

            with adapter:
                for _ in range(_MAX_UNIFIED_PAGES_PER_PROFILE):
                    req_limit = cur_page_size if cur_page_size is not None else default_fetch_size
                    page = adapter.list_sessions(
                        cwd=effective_cwd,
                        archived=archived,
                        cursor=cur_cursor,
                        limit=req_limit,
                    )
                    all_fetched_raw.extend(page.items)
                    for raw_idx in range(cur_skip, len(page.items)):
                        s = page.items[raw_idx]
                        if session_kind is not None and s.session_kind != session_kind:
                            continue
                        matched_raw.append((s, cur_cursor, raw_idx, req_limit))

                    if not page.has_more or not page.next_cursor:
                        exhausted = True
                        next_page_cursor = None
                        break

                    next_page_cursor = page.next_cursor
                    if len(matched_raw) >= target_per_stream:
                        break
                    if page.next_cursor in seen_cursors:
                        exhausted = True
                        next_page_cursor = None
                        break
                    seen_cursors.add(page.next_cursor)
                    cur_cursor = page.next_cursor
                    cur_skip = 0
                    cur_page_size = None

            live_present_ids_by_store[store_id] = {s.external_session_id for s in all_fetched_raw}
            fetched_store_batches.append(
                (
                    snap,
                    source_kind,
                    store_id,
                    all_fetched_raw,
                    matched_raw,
                    exhausted,
                    next_page_cursor,
                    store_state,
                )
            )
        except (CatalogError, AppError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(
                _warning_from_error(
                    profile_id=snap.id,
                    profile_name=snap.name,
                    source_kind=snap.harness_kind,
                    exc=exc,
                )
            )
            streams.append(
                _MergeStream(
                    key=store_id,
                    kind="harness",
                    candidates=[],
                    exhausted=True,
                    next_page_cursor=None,
                    initial_state=store_state,
                    errored=True,
                )
            )

    # Index fetched sessions in ONE short SQLite write transaction.
    if fetched_store_batches:
        has_any_rows = any(batch[3] for batch in fetched_store_batches)
        if has_any_rows:
            begin_write(session)
        for (
            snap,
            source_kind,
            store_id,
            all_fetched_raw,
            matched_raw,
            exhausted,
            next_page_cursor,
            store_state,
        ) in fetched_store_batches:
            indexed_map: dict[str, HarnessSessionIndexModel] = {}
            if all_fetched_raw:
                indexed_map = _upsert_session_index_rows(
                    session,
                    store_id=store_id,
                    source_kind=source_kind,
                    sessions=all_fetched_raw,
                )
            harness_candidates: list[_StreamCandidate] = []
            for s, origin_cursor, raw_idx, origin_page_size in matched_raw:
                idx_row = indexed_map.get(s.external_session_id)
                prov = _parse_json_dict(idx_row.provenance_json) if idx_row is not None else None
                item = _session_item_from_catalog(
                    s,
                    source_kind=source_kind,
                    profile_id=snap.id,
                    profile_name=snap.name,
                    store_id=store_id,
                    provenance=prov,
                )
                harness_candidates.append(
                    _StreamCandidate(
                        item=item,
                        origin_cursor=origin_cursor,
                        origin_raw_index=raw_idx,
                        origin_page_size=origin_page_size,
                    )
                )
            streams.append(
                _MergeStream(
                    key=store_id,
                    kind="harness",
                    candidates=harness_candidates,
                    exhausted=exhausted,
                    next_page_cursor=next_page_cursor,
                    initial_state=store_state,
                )
            )

    # Add hidden-until-first-turn streams (excluding sessions already returned by the live store).
    for _, _, store_id, _ in dedup_profiles:
        hidden_key = f"hidden:{store_id}"
        hidden_state, all_hidden_items = raw_hidden_by_store.get(
            store_id, (_SourceCursorState(eof=True), [])
        )
        if hidden_state.eof:
            streams.append(
                _MergeStream(
                    key=hidden_key,
                    kind="hidden",
                    candidates=[],
                    exhausted=True,
                    next_page_cursor=None,
                    initial_state=hidden_state,
                )
            )
            continue
        live_ids = live_present_ids_by_store.get(store_id, set())
        hidden_candidates: list[_StreamCandidate] = []
        for idx in range(hidden_state.skip, len(all_hidden_items)):
            item = all_hidden_items[idx]
            if item.external_session_id in live_ids:
                continue
            hidden_candidates.append(
                _StreamCandidate(
                    item=item,
                    origin_cursor=None,
                    origin_raw_index=idx,
                    origin_page_size=None,
                )
            )
        streams.append(
            _MergeStream(
                key=hidden_key,
                kind="hidden",
                candidates=hidden_candidates,
                exhausted=True,
                next_page_cursor=None,
                initial_state=hidden_state,
            )
        )

    # K-way merge across all per-store streams in deterministic descending order.
    emitted: list[NativeSessionItem] = []
    emitted_keys: set[tuple[str, str]] = set()
    while len(emitted) < page_limit:
        best_stream: _MergeStream | None = None
        best_rank: tuple[float, float, str, str] | None = None
        for stream in streams:
            if stream.pos >= len(stream.candidates):
                continue
            rank = _unified_session_sort_key(stream.candidates[stream.pos].item)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_stream = stream
        if best_stream is None:
            break
        cand = best_stream.candidates[best_stream.pos]
        best_stream.pos += 1
        dedup_key = (cand.item.store_id, cand.item.external_session_id)
        if dedup_key in emitted_keys:
            continue
        emitted_keys.add(dedup_key)
        emitted.append(cand.item)

    # Advance per-source cursor state based strictly on consumed stream heads.
    next_states: dict[str, _SourceCursorState] = {}
    for stream in streams:
        if stream.errored:
            next_states[stream.key] = _SourceCursorState(cursor=None, skip=0, eof=True)
            continue
        if stream.pos < len(stream.candidates):
            nxt = stream.candidates[stream.pos]
            next_states[stream.key] = _SourceCursorState(
                cursor=nxt.origin_cursor,
                skip=nxt.origin_raw_index,
                eof=False,
                page_size=nxt.origin_page_size,
            )
        elif not stream.exhausted:
            if stream.kind == "harness" and stream.next_page_cursor is not None:
                next_states[stream.key] = _SourceCursorState(
                    cursor=stream.next_page_cursor,
                    skip=0,
                    eof=False,
                    page_size=None,
                )
            elif stream.kind in {"ide", "hidden"}:
                next_states[stream.key] = _SourceCursorState(
                    cursor=None,
                    skip=stream.initial_state.skip + len(stream.candidates),
                    eof=False,
                    page_size=None,
                )
            else:
                next_states[stream.key] = _SourceCursorState(cursor=None, skip=0, eof=True)
        else:
            next_states[stream.key] = _SourceCursorState(cursor=None, skip=0, eof=True)

    has_more = any(not st.eof for st in next_states.values())
    next_cursor = _encode_unified_cursor(next_states) if has_more else None
    return NativeSessionPage(
        items=emitted,
        next_cursor=next_cursor,
        has_more=has_more,
        warnings=warnings,
    )


# ----------------------------------------------------------------------------- 5. Messages


def _assert_session_in_profile_store(
    session: Session,
    adapter: HarnessCatalogAdapter,
    store_id: str,
    session_id: str,
) -> tuple[CatalogSession | None, dict[str, Any] | None]:
    """Validate that session_id belongs to the selected profile's store.

    Reads local index metadata, releases any clean read snapshot, and then calls
    ``adapter.get_session()`` strictly outside SQLite write transactions.
    """
    idx_in_store = session.scalar(
        select(HarnessSessionIndexModel).where(
            HarnessSessionIndexModel.store_id == store_id,
            HarnessSessionIndexModel.external_session_id == session_id,
        )
    )
    has_idx_in_store = idx_in_store is not None
    idx_provenance = _parse_json_dict(idx_in_store.provenance_json) if idx_in_store else None
    other_store_row = session.scalar(
        select(HarnessSessionIndexModel.store_id).where(
            HarnessSessionIndexModel.external_session_id == session_id,
            HarnessSessionIndexModel.store_id != store_id,
        )
    )
    is_local_chat = session.get(ChatModel, session_id) is not None
    _release_read_snapshot(session)

    remote = adapter.get_session(session_id)
    if remote is not None:
        meta_store = remote.metadata.get("store_id") if isinstance(remote.metadata, dict) else None
        if isinstance(meta_store, str) and meta_store and meta_store != store_id:
            raise CatalogError(
                "session_store_mismatch",
                "Session does not belong to the selected harness profile store",
                status=403,
                details={"store_id": store_id, "session_id": session_id},
            )
        return remote, idx_provenance

    if has_idx_in_store and idx_provenance and idx_provenance.get("hidden_until_first_turn"):
        return None, idx_provenance

    if other_store_row is not None or is_local_chat:
        raise CatalogError(
            "session_store_mismatch",
            "Session does not belong to the selected harness profile store",
            status=403,
            details={"store_id": store_id, "session_id": session_id},
        )

    raise CatalogNotFoundError(
        "session_not_found",
        "Session not found in the selected harness profile store",
        details={"store_id": store_id, "session_id": session_id},
    )


def _message_item_from_catalog(msg: CatalogMessage) -> NativeMessageItem:
    parts = [
        NativeMessagePart(
            type=part.type,
            text=part.text,
            language=part.language,
            filename=part.filename,
            mime_type=part.mime_type,
            byte_size=part.byte_size,
            available=part.available,
            source_ref=part.source_ref,
            tool_name=part.tool_name,
        )
        for part in msg.parts
    ]
    return NativeMessageItem(
        ordinal=msg.ordinal,
        external_id=msg.external_id,
        role=msg.role,
        created_at=msg.created_at,
        text=msg.text,
        parts=parts,
    )


def _parse_snapshot_messages(payload: dict[str, Any]) -> list[NativeMessageItem]:
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return []
    result: list[NativeMessageItem] = []
    for idx, entry in enumerate(raw_messages):
        if not isinstance(entry, dict):
            continue
        ordinal = entry.get("ordinal")
        resolved_ordinal = ordinal if type(ordinal) is int else idx
        ext_id = entry.get("external_id")
        role = _normalize_role(entry.get("role"))
        raw_created = entry.get("created_at")
        created_at = float(raw_created) if isinstance(raw_created, (int, float)) else None

        parts: list[NativeMessagePart] = []
        raw_parts = entry.get("parts")
        if isinstance(raw_parts, list) and raw_parts:
            for p in raw_parts:
                if not isinstance(p, dict):
                    continue
                parts.append(
                    NativeMessagePart(
                        type=_normalize_part_type(p.get("type")),
                        text=p.get("text") if isinstance(p.get("text"), str) else None,
                        language=p.get("language") if isinstance(p.get("language"), str) else None,
                        filename=p.get("filename") if isinstance(p.get("filename"), str) else None,
                        mime_type=p.get("mime_type")
                        if isinstance(p.get("mime_type"), str)
                        else None,
                        byte_size=p.get("byte_size") if type(p.get("byte_size")) is int else None,
                        available=bool(p.get("available", True)),
                        source_ref=p.get("source_ref")
                        if isinstance(p.get("source_ref"), str)
                        else None,
                        tool_name=p.get("tool_name")
                        if isinstance(p.get("tool_name"), str)
                        else None,
                    )
                )

        raw_text = entry.get("text")
        if isinstance(raw_text, str):
            text = raw_text
            if not parts:
                parts.append(NativeMessagePart(type="text", text=text))
        else:
            text = "\n".join(
                p.text
                for p in parts
                if p.text is not None and p.type in {"text", "code", "tool_excerpt"}
            )

        result.append(
            NativeMessageItem(
                ordinal=resolved_ordinal,
                external_id=str(ext_id) if isinstance(ext_id, str) else None,
                role=role,
                created_at=created_at,
                text=text,
                parts=parts,
            )
        )
    return result


def _hydrate_saved_history(
    session: Session,
    *,
    store_id: str,
    session_id: str,
    provenance: dict[str, Any] | None,
    data_dir: Path | None,
) -> tuple[str | None, list[NativeMessageItem] | None]:
    snapshot: TranscriptSnapshotModel | None = None
    if provenance is not None:
        raw_snap_id = provenance.get("saved_history_snapshot_id") or provenance.get("snapshot_id")
        if isinstance(raw_snap_id, str) and raw_snap_id:
            candidate = session.get(TranscriptSnapshotModel, raw_snap_id)
            if candidate is not None and candidate.deleted_at is None:
                snapshot = candidate

    if snapshot is None:
        snapshot = session.scalar(
            select(TranscriptSnapshotModel)
            .where(
                TranscriptSnapshotModel.store_id == store_id,
                TranscriptSnapshotModel.external_session_id == session_id,
                TranscriptSnapshotModel.retention_kind == "saved_history",
                TranscriptSnapshotModel.deleted_at.is_(None),
            )
            .order_by(TranscriptSnapshotModel.created_at.desc())
            .limit(1)
        )

    if snapshot is None:
        return None, None

    resolved_data_dir = _resolve_data_dir(session, data_dir)
    if resolved_data_dir is None:
        return snapshot.id, None

    try:
        blob_store = TransferBlobStore.for_data_dir(resolved_data_dir)
        payload = blob_store.get_json(snapshot.blob_ref)
        return snapshot.id, _parse_snapshot_messages(payload)
    except AppError as exc:
        logger.warning(
            "native_chats.saved_history_unavailable snapshot_id=%s code=%s",
            snapshot.id,
            exc.code,
        )
        return snapshot.id, None


def list_session_messages(
    session: Session,
    profile_id: str,
    session_id: str,
    *,
    cursor: str | None = None,
    limit: int = 100,
    data_dir: Path | None = None,
    registry: CatalogAdapterRegistry | None = None,
) -> NativeMessagePage:
    """Fetch paginated messages for a native session with store scoping and saved history."""
    reg = registry or default_catalog_registry
    snap = _load_active_profile(session, profile_id)
    expected_store_id = _profile_store_id(snap.model)
    indexed_cwd = (
        _indexed_session_cwd(session, expected_store_id, session_id)
        if expected_store_id is not None
        else None
    )
    adapter = reg.build_for_profile(snap.model, workspace_path=indexed_cwd)
    store_id = adapter.store_id()
    source_kind = adapter.source_kind()

    msg_warnings: list[dict[str, Any]] = []
    with adapter:
        remote_session, provenance = _assert_session_in_profile_store(
            session, adapter, store_id, session_id
        )
        # External message read strictly outside any SQLite write transaction.
        if remote_session is not None:
            page = adapter.list_messages(session_id, cursor=cursor, limit=limit)
        else:
            try:
                page = adapter.list_messages(session_id, cursor=cursor, limit=limit)
            except CatalogNotFoundError:
                page = CatalogPage(items=[], next_cursor=None, has_more=False)
        if isinstance(adapter, AntigravityAppCatalogAdapter):
            with contextlib.suppress(CatalogNotFoundError):
                _, _, app_warnings = adapter.read_all_messages(session_id)
                msg_warnings.extend(app_warnings)

    saved_snapshot_id: str | None = None
    saved_messages: list[NativeMessageItem] | None = None
    if cursor is None:
        saved_snapshot_id, saved_messages = _hydrate_saved_history(
            session,
            store_id=store_id,
            session_id=session_id,
            provenance=provenance,
            data_dir=data_dir,
        )

    items = [_message_item_from_catalog(msg) for msg in page.items]
    logger.debug(
        "native_chats.list_session_messages profile_id=%s store_id=%s session_id=%s count=%d",
        snap.id,
        store_id,
        session_id,
        len(items),
    )
    return NativeMessagePage(
        session_id=session_id,
        profile_id=snap.id,
        store_id=store_id,
        source_kind=source_kind,
        items=items,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
        provenance=provenance,
        saved_history_snapshot_id=saved_snapshot_id,
        saved_history_messages=saved_messages,
        warnings=msg_warnings,
    )


# ----------------------------------------------------------------------------- 6. Create & Turns


def create_native_session(
    session: Session,
    profile_id: str,
    *,
    cwd: str,
    title: str,
    parent_session_id: str | None = None,
    project_id: str | None = None,
    registry: CatalogAdapterRegistry | None = None,
) -> NativeSessionItem:
    """Validate workspace, create native session via adapter, promote binding, and index session."""
    normalized_path = normalize_path(cwd)
    canonical_cwd = str(normalized_path)
    probe = _probe_filesystem_workspace(canonical_cwd)
    local_projects, reservations = _load_inspection_context(session)
    inspection = _build_workspace_inspection(probe, local_projects, reservations)

    reg = registry or default_catalog_registry
    snap = _load_active_profile(session, profile_id)
    adapter = reg.build_for_profile(snap.model, workspace_path=canonical_cwd)
    store_id = adapter.store_id()
    source_kind = adapter.source_kind()

    _release_read_snapshot(session)

    # External session creation strictly outside SQLite write transaction.
    with adapter:
        created = adapter.create_session(
            cwd=canonical_cwd,
            title=title,
            parent_session_id=parent_session_id,
            project_id=project_id,
        )

    begin_write(session)
    now = utc_now()
    existing_bindings = list(
        session.scalars(
            select(HarnessProjectBindingModel).where(
                HarnessProjectBindingModel.store_id == store_id
            )
        ).all()
    )
    binding = _find_matching_binding(
        existing_bindings,
        canonical_cwd,
        inspection.identity_dev,
        inspection.identity_ino,
    )
    hidden_until_first_turn = bool((created.metadata or {}).get("hidden_until_first_turn"))
    if binding is not None:
        binding.harness_profile_id = snap.id
        if created.external_project_id and binding.external_project_id is None:
            binding.external_project_id = created.external_project_id
        if not hidden_until_first_turn and binding.binding_status == "ide_only_until_first_message":
            binding.binding_status = "active"
            binding.version += 1
        if inspection.matched_local_project_id is not None:
            binding.local_project_id = inspection.matched_local_project_id
        if inspection.identity_dev is not None:
            binding.workspace_identity_dev = inspection.identity_dev
            binding.workspace_identity_ino = inspection.identity_ino
        binding.updated_at = now
    else:
        binding = HarnessProjectBindingModel(
            id=new_id(),
            source_kind=source_kind,
            harness_profile_id=snap.id,
            store_id=store_id,
            external_project_id=created.external_project_id or project_id,
            name=inspection.matched_local_project_name or normalized_path.name or canonical_cwd,
            canonical_path=canonical_cwd,
            roots_json=to_json([canonical_cwd]),
            workspace_identity_dev=inspection.identity_dev,
            workspace_identity_ino=inspection.identity_ino,
            local_project_id=inspection.matched_local_project_id,
            binding_status=(
                "ide_only_until_first_message" if hidden_until_first_turn else "active"
            ),
            hidden_at=None,
            hidden_by_transfer_id=None,
            metadata_json="{}",
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(binding)

    indexed = _upsert_session_index_rows(
        session,
        store_id=store_id,
        source_kind=source_kind,
        sessions=[created],
    )
    idx_row = indexed.get(created.external_session_id)
    provenance = _parse_json_dict(idx_row.provenance_json) if idx_row is not None else None

    logger.debug(
        "native_chats.create_native_session profile_id=%s store_id=%s session_id=%s",
        snap.id,
        store_id,
        created.external_session_id,
    )
    return _session_item_from_catalog(
        created,
        source_kind=source_kind,
        profile_id=snap.id,
        profile_name=snap.name,
        store_id=store_id,
        provenance=provenance,
    )


def _update_session_index_after_turn(
    session: Session,
    *,
    store_id: str,
    source_kind: SourceKind,
    session_id: str,
    remote_session: CatalogSession | None,
    finished_at: float,
) -> None:
    """Update HarnessSessionIndex and promote ide_only bindings in a short BEGIN IMMEDIATE tx."""
    begin_write(session)
    idx_row = session.scalar(
        select(HarnessSessionIndexModel).where(
            HarnessSessionIndexModel.store_id == store_id,
            HarnessSessionIndexModel.external_session_id == session_id,
        )
    )
    session_cwd: str | None = None
    if idx_row is not None:
        idx_row.source_updated_at = finished_at
        idx_row.last_synced_at = finished_at
        idx_row.updated_at = finished_at
        session_cwd = idx_row.cwd
        prov = _parse_json_dict(idx_row.provenance_json)
        if prov is not None and "hidden_until_first_turn" in prov:
            prov.pop("hidden_until_first_turn", None)
            idx_row.provenance_json = to_json(prov)
        meta = _parse_json_dict(idx_row.metadata_json)
        if meta is not None and "hidden_until_first_turn" in meta:
            meta.pop("hidden_until_first_turn", None)
            idx_row.metadata_json = to_json(meta)
    elif remote_session is not None:
        session_cwd = remote_session.cwd
        cleaned_meta = dict(remote_session.metadata or {})
        cleaned_meta.pop("hidden_until_first_turn", None)
        updated_remote = CatalogSession(
            external_session_id=remote_session.external_session_id,
            external_project_id=remote_session.external_project_id,
            parent_session_id=remote_session.parent_session_id,
            session_kind=remote_session.session_kind,
            cwd=remote_session.cwd,
            title=remote_session.title,
            archived=remote_session.archived,
            created_at=remote_session.created_at,
            updated_at=finished_at,
            message_count=remote_session.message_count,
            version=remote_session.version,
            metadata=cleaned_meta,
        )
        _upsert_session_index_rows(
            session,
            store_id=store_id,
            source_kind=source_kind,
            sessions=[updated_remote],
        )

    if session_cwd:
        bindings = list(
            session.scalars(
                select(HarnessProjectBindingModel).where(
                    HarnessProjectBindingModel.store_id == store_id,
                    HarnessProjectBindingModel.binding_status == "ide_only_until_first_message",
                )
            ).all()
        )
        cwd_key = _path_key(session_cwd)
        for binding in bindings:
            if _path_key(binding.canonical_path) == cwd_key:
                binding.binding_status = "active"
                binding.version += 1
                binding.updated_at = finished_at

    session.flush()


def _drive_adapter_turn_in_background(
    *,
    turn_key: str,
    adapter: _BackgroundTurnAdapter,
    session_factory: sessionmaker[Session],
    profile_id: str,
    store_id: str,
    source_kind: SourceKind,
    session_id: str,
    turn_id: str,
    baseline_ids: set[str],
    baseline_idle: Any,
    remote_session: CatalogSession | None,
    started_at: float,
    max_wait_seconds: float,
    initial_assistant_text: str | None,
    initial_events: list[dict[str, Any]],
) -> None:
    """Keep a managed background-turn adapter alive until turn completion/failure."""
    last_assistant_text = initial_assistant_text
    last_events = list(initial_events)

    def _pending_perms() -> list[dict[str, Any]]:
        if isinstance(adapter, AntigravityCliCatalogAdapter):
            return adapter.pending_permissions(session_id)
        return []

    def _bg_record_progress(progress: CatalogTurnResult) -> None:
        nonlocal last_assistant_text, last_events
        last_assistant_text = progress.assistant_text
        last_events = list(progress.events)
        if progress.status in {"running", "waiting_permission"}:
            _turn_registry.put(
                NativeTurnRecord(
                    turn_id=turn_id,
                    profile_id=profile_id,
                    store_id=store_id,
                    source_kind=source_kind,
                    session_id=session_id,
                    status=progress.status,
                    assistant_text=progress.assistant_text,
                    events=list(progress.events),
                    pending_permissions=_pending_perms(),
                    created_at=started_at,
                    updated_at=utc_now(),
                )
            )

    try:
        if isinstance(adapter, (OpenCodeCatalogAdapter, AntigravityCliCatalogAdapter)):
            final_result = adapter.wait_for_turn_completion(
                session_id=session_id,
                turn_id=turn_id,
                baseline_ids=baseline_ids,
                baseline_idle=baseline_idle,
                timeout=max_wait_seconds,
                on_progress=_bg_record_progress,
                stop_event=_background_stop_event,
                fail_on_timeout=True,
            )
        else:
            final_result = adapter.wait_for_turn_completion(
                session_id=session_id,
                turn_id=turn_id,
                baseline_ids=baseline_ids,
                baseline_idle=baseline_idle,
                timeout=max_wait_seconds,
                on_progress=_bg_record_progress,
                stop_event=_background_stop_event,
            )

        if final_result.status not in {"completed", "failed", "permission_denied"}:
            reason = "interrupted" if _background_stop_event.is_set() else "turn_wait_timeout"
            final_result = CatalogTurnResult(
                turn_id=turn_id,
                session_id=session_id,
                status="failed",
                assistant_text=final_result.assistant_text,
                events=[
                    *final_result.events,
                    {
                        "type": "turn.failed",
                        "turn_id": turn_id,
                        "status": "failed",
                        "reason": reason,
                    },
                ],
            )

        finished_at = utc_now()
        if final_result.status == "completed":
            try:
                with session_factory() as bg_db:
                    _update_session_index_after_turn(
                        bg_db,
                        store_id=store_id,
                        source_kind=source_kind,
                        session_id=session_id,
                        remote_session=remote_session,
                        finished_at=finished_at,
                    )
                    bg_db.commit()
            except Exception as db_exc:
                logger.warning(
                    "native_chats.background_turn_index_update_failed "
                    "profile_id=%s session_id=%s turn_id=%s error_type=%s",
                    profile_id,
                    session_id,
                    turn_id,
                    type(db_exc).__name__,
                )

        _turn_registry.put(
            NativeTurnRecord(
                turn_id=turn_id,
                profile_id=profile_id,
                store_id=store_id,
                source_kind=source_kind,
                session_id=session_id,
                status=final_result.status,
                assistant_text=final_result.assistant_text,
                events=list(final_result.events),
                pending_permissions=[],
                created_at=started_at,
                updated_at=finished_at,
            )
        )
        logger.debug(
            "native_chats.background_turn_finished profile_id=%s store_id=%s "
            "session_id=%s turn_id=%s status=%s event_count=%d",
            profile_id,
            store_id,
            session_id,
            turn_id,
            final_result.status,
            len(final_result.events),
        )
    except BaseException as exc:
        err_event: dict[str, Any] = {
            "type": "turn.failed",
            "turn_id": turn_id,
            "status": "failed",
            "error_type": type(exc).__name__,
        }
        if isinstance(exc, AppError):
            err_event["error_code"] = exc.code
        _turn_registry.put(
            NativeTurnRecord(
                turn_id=turn_id,
                profile_id=profile_id,
                store_id=store_id,
                source_kind=source_kind,
                session_id=session_id,
                status="failed",
                assistant_text=last_assistant_text,
                events=[*last_events, err_event],
                pending_permissions=[],
                created_at=started_at,
                updated_at=utc_now(),
            )
        )
        logger.warning(
            "native_chats.background_turn_failed profile_id=%s store_id=%s "
            "session_id=%s turn_id=%s error_type=%s",
            profile_id,
            store_id,
            session_id,
            turn_id,
            type(exc).__name__,
        )
    finally:
        with _active_turn_adapters_lock:
            if _active_turn_adapters.get((profile_id, session_id, turn_id)) is adapter:
                _active_turn_adapters.pop((profile_id, session_id, turn_id), None)
        with contextlib.suppress(Exception):
            adapter.close()
        current = threading.current_thread()
        with _background_turns_lock:
            if _background_turns.get(turn_key) is current:
                _background_turns.pop(turn_key, None)


_drive_opencode_turn_in_background = _drive_adapter_turn_in_background


def send_native_turn(
    session: Session,
    profile_id: str,
    session_id: str,
    *,
    text: str,
    model: str | None = None,
    registry: CatalogAdapterRegistry | None = None,
    initial_wait_seconds: float | None = None,
    max_wait_seconds: float = 600.0,
) -> NativeTurnRecord:
    """Send a turn to a native session outside DB write tx and record it for reconnect recovery."""
    if not isinstance(text, str) or not text.strip():
        raise AppError("validation_error", "Текст сообщения не может быть пустым", 422)

    reg = registry or default_catalog_registry
    snap = _load_active_profile(session, profile_id)
    expected_store_id = _profile_store_id(snap.model)
    indexed_cwd = (
        _indexed_session_cwd(session, expected_store_id, session_id)
        if expected_store_id is not None
        else None
    )
    adapter = reg.build_for_profile(snap.model, workspace_path=indexed_cwd)
    if isinstance(adapter, AntigravityCliCatalogAdapter):
        adapter.set_interactive_permissions(True)
    store_id = adapter.store_id()
    source_kind = adapter.source_kind()

    started_at = utc_now()
    provisional_turn_id = new_id()
    active_turn_id = provisional_turn_id
    registered_adapter_key: tuple[str, str, str] | None = None
    last_assistant_text: str | None = None
    last_events: list[dict[str, Any]] = []

    def _pending_perms() -> list[dict[str, Any]]:
        if isinstance(adapter, AntigravityCliCatalogAdapter):
            return adapter.pending_permissions(session_id)
        return []

    def _record_progress(progress: CatalogTurnResult) -> None:
        nonlocal active_turn_id, last_assistant_text, last_events
        if progress.turn_id != provisional_turn_id:
            _turn_registry.delete(snap.id, session_id, provisional_turn_id)
        active_turn_id = progress.turn_id
        last_assistant_text = progress.assistant_text
        last_events = list(progress.events)
        _turn_registry.put(
            NativeTurnRecord(
                turn_id=progress.turn_id,
                profile_id=snap.id,
                store_id=store_id,
                source_kind=source_kind,
                session_id=session_id,
                status=progress.status,
                assistant_text=progress.assistant_text,
                events=list(progress.events),
                pending_permissions=_pending_perms(),
                created_at=started_at,
                updated_at=utc_now(),
            )
        )

    handoff_to_background = False
    try:
        remote_session, _ = _assert_session_in_profile_store(session, adapter, store_id, session_id)
        _turn_registry.put(
            NativeTurnRecord(
                turn_id=provisional_turn_id,
                profile_id=snap.id,
                store_id=store_id,
                source_kind=source_kind,
                session_id=session_id,
                status="running",
                assistant_text=None,
                events=[{"type": "turn.started", "turn_id": provisional_turn_id}],
                pending_permissions=[],
                created_at=started_at,
                updated_at=started_at,
            )
        )
        # External turn execution strictly outside SQLite write transaction.
        try:
            if isinstance(adapter, _BackgroundTurnAdapter):
                turn_id, baseline_ids, baseline_idle, immediate = adapter.start_turn(
                    session_id, text, model=model
                )
                if turn_id != provisional_turn_id:
                    _turn_registry.delete(snap.id, session_id, provisional_turn_id)
                active_turn_id = turn_id
                if isinstance(adapter, AntigravityCliCatalogAdapter):
                    registered_adapter_key = (snap.id, session_id, turn_id)
                    with _active_turn_adapters_lock:
                        _active_turn_adapters[registered_adapter_key] = adapter
                if immediate is not None:
                    turn_result = immediate
                else:
                    initial_events: list[dict[str, Any]] = [
                        {"type": "turn.started", "turn_id": turn_id}
                    ]
                    last_events = list(initial_events)
                    _turn_registry.put(
                        NativeTurnRecord(
                            turn_id=turn_id,
                            profile_id=snap.id,
                            store_id=store_id,
                            source_kind=source_kind,
                            session_id=session_id,
                            status="running",
                            assistant_text=None,
                            events=list(initial_events),
                            pending_permissions=_pending_perms(),
                            created_at=started_at,
                            updated_at=utc_now(),
                        )
                    )
                    initial_wait = (
                        _DEFAULT_INITIAL_TURN_WAIT_SECONDS
                        if initial_wait_seconds is None
                        else max(0.0, initial_wait_seconds)
                    )
                    if initial_wait > 0.0:
                        turn_result = adapter.wait_for_turn_completion(
                            session_id=session_id,
                            turn_id=turn_id,
                            baseline_ids=baseline_ids,
                            baseline_idle=baseline_idle,
                            timeout=initial_wait,
                            on_progress=_record_progress,
                            stop_event=_background_stop_event,
                        )
                    else:
                        turn_result = CatalogTurnResult(
                            turn_id=turn_id,
                            session_id=session_id,
                            status="running",
                            assistant_text=None,
                            events=list(initial_events),
                        )

                    if turn_result.status in {"running", "waiting_permission"}:
                        running_record = NativeTurnRecord(
                            turn_id=turn_id,
                            profile_id=snap.id,
                            store_id=store_id,
                            source_kind=source_kind,
                            session_id=session_id,
                            status=turn_result.status,
                            assistant_text=turn_result.assistant_text,
                            events=list(turn_result.events),
                            pending_permissions=_pending_perms(),
                            created_at=started_at,
                            updated_at=utc_now(),
                        )
                        _turn_registry.put(running_record)
                        turn_key = f"{snap.id}:{session_id}:{turn_id}"
                        bg_factory = _session_factory_for(session)
                        bg_thread = threading.Thread(
                            target=_drive_adapter_turn_in_background,
                            kwargs={
                                "turn_key": turn_key,
                                "adapter": adapter,
                                "session_factory": bg_factory,
                                "profile_id": snap.id,
                                "store_id": store_id,
                                "source_kind": source_kind,
                                "session_id": session_id,
                                "turn_id": turn_id,
                                "baseline_ids": baseline_ids,
                                "baseline_idle": baseline_idle,
                                "remote_session": remote_session,
                                "started_at": started_at,
                                "max_wait_seconds": max(0.1, max_wait_seconds),
                                "initial_assistant_text": turn_result.assistant_text,
                                "initial_events": list(turn_result.events),
                            },
                            name=f"native-turn-{turn_id[:12]}",
                            daemon=True,
                        )
                        with _background_turns_lock:
                            _background_turns[turn_key] = bg_thread
                        try:
                            bg_thread.start()
                        except BaseException:
                            with _background_turns_lock:
                                if _background_turns.get(turn_key) is bg_thread:
                                    _background_turns.pop(turn_key, None)
                            raise
                        handoff_to_background = True
                        logger.debug(
                            "native_chats.send_native_turn_background_handoff "
                            "profile_id=%s store_id=%s session_id=%s turn_id=%s "
                            "status=%s prompt_bytes=%d",
                            snap.id,
                            store_id,
                            session_id,
                            turn_id,
                            turn_result.status,
                            len(text.encode("utf-8")),
                        )
                        return running_record
            else:
                turn_result = adapter.send_turn(session_id, text, model=model)
                if turn_result.status in {"running", "inProgress"}:
                    turn_result = CatalogTurnResult(
                        turn_id=turn_result.turn_id,
                        session_id=session_id,
                        status="failed",
                        assistant_text=turn_result.assistant_text,
                        events=[
                            *turn_result.events,
                            {
                                "type": "turn.failed",
                                "turn_id": turn_result.turn_id,
                                "status": "failed",
                                "reason": "turn_did_not_complete",
                            },
                        ],
                    )
        except BaseException as exc:
            if active_turn_id != provisional_turn_id:
                _turn_registry.delete(snap.id, session_id, provisional_turn_id)
            _turn_registry.put(
                NativeTurnRecord(
                    turn_id=active_turn_id,
                    profile_id=snap.id,
                    store_id=store_id,
                    source_kind=source_kind,
                    session_id=session_id,
                    status="failed",
                    assistant_text=last_assistant_text,
                    events=[
                        *last_events,
                        {
                            "type": "turn.failed",
                            "turn_id": active_turn_id,
                            "status": "failed",
                            "error_type": type(exc).__name__,
                        },
                    ],
                    pending_permissions=[],
                    created_at=started_at,
                    updated_at=utc_now(),
                )
            )
            raise
    finally:
        if not handoff_to_background:
            if registered_adapter_key is not None:
                with _active_turn_adapters_lock:
                    if _active_turn_adapters.get(registered_adapter_key) is adapter:
                        _active_turn_adapters.pop(registered_adapter_key, None)
            with contextlib.suppress(Exception):
                adapter.close()

    finished_at = utc_now()
    if provisional_turn_id != turn_result.turn_id:
        _turn_registry.delete(snap.id, session_id, provisional_turn_id)
    record = NativeTurnRecord(
        turn_id=turn_result.turn_id,
        profile_id=snap.id,
        store_id=store_id,
        source_kind=source_kind,
        session_id=session_id,
        status=turn_result.status,
        assistant_text=turn_result.assistant_text,
        events=list(turn_result.events),
        pending_permissions=[],
        created_at=started_at,
        updated_at=finished_at,
    )
    _turn_registry.put(record)

    _update_session_index_after_turn(
        session,
        store_id=store_id,
        source_kind=source_kind,
        session_id=session_id,
        remote_session=remote_session,
        finished_at=finished_at,
    )
    logger.debug(
        "native_chats.send_native_turn profile_id=%s store_id=%s session_id=%s turn_id=%s "
        "status=%s prompt_bytes=%d event_count=%d",
        snap.id,
        store_id,
        session_id,
        record.turn_id,
        record.status,
        len(text.encode("utf-8")),
        len(record.events),
    )
    return record


def resolve_native_turn_permission(
    profile_id: str,
    session_id: str,
    turn_id: str,
    request_id: str,
    *,
    decision: str | None = None,
    option_id: str | None = None,
) -> NativeTurnRecord:
    """Resolve a pending tool permission request on an active native turn."""
    key = (profile_id, session_id, turn_id)
    with _active_turn_adapters_lock:
        adapter = _active_turn_adapters.get(key)
    if adapter is None:
        raise CatalogNotFoundError(
            "active_turn_not_found",
            "Активный ход для подтверждения разрешения не найден.",
            details={"profile_id": profile_id, "session_id": session_id, "turn_id": turn_id},
        )
    resolved = adapter.resolve_permission(
        session_id,
        request_id,
        decision=decision,
        option_id=option_id,
    )
    if not resolved:
        raise CatalogNotFoundError(
            "permission_request_not_found",
            "Запрос разрешения не найден или уже обработан.",
            details={
                "profile_id": profile_id,
                "session_id": session_id,
                "turn_id": turn_id,
                "request_id": request_id,
            },
        )
    record = _turn_registry.get(profile_id, session_id, turn_id)
    if record is None:
        raise CatalogNotFoundError(
            "turn_not_found",
            "Native turn not found for this profile and session",
            details={"profile_id": profile_id, "session_id": session_id, "turn_id": turn_id},
        )
    remaining_pending = adapter.pending_permissions(session_id)
    updated = record.model_copy(
        update={
            "pending_permissions": remaining_pending,
            "status": (
                "running"
                if record.status == "waiting_permission" and not remaining_pending
                else record.status
            ),
            "updated_at": utc_now(),
        }
    )
    _turn_registry.put(updated)
    return updated


def _refresh_turn_live_permissions(record: NativeTurnRecord) -> NativeTurnRecord:
    """Refresh live pending tool permissions and status from any active adapter."""
    if record.status not in {"running", "waiting_permission", "accepted"}:
        return record
    with _active_turn_adapters_lock:
        active_adapter = _active_turn_adapters.get(
            (record.profile_id, record.session_id, record.turn_id)
        )
    if active_adapter is None:
        return record
    live_pending = active_adapter.pending_permissions(record.session_id)
    next_status = "waiting_permission" if live_pending else record.status
    if live_pending != record.pending_permissions or next_status != record.status:
        return record.model_copy(
            update={
                "pending_permissions": live_pending,
                "status": next_status,
            }
        )
    return record


def get_native_turn(
    profile_id: str,
    session_id: str,
    turn_id: str,
) -> NativeTurnRecord:
    """Retrieve a recorded native turn for reconnect/polling, scoped to (profile_id, session_id)."""
    record = _turn_registry.get(profile_id, session_id, turn_id)
    if record is None:
        raise CatalogNotFoundError(
            "turn_not_found",
            "Native turn not found for this profile and session",
            details={"profile_id": profile_id, "session_id": session_id, "turn_id": turn_id},
        )
    return _refresh_turn_live_permissions(record)


def list_native_turns(profile_id: str, session_id: str) -> list[NativeTurnRecord]:
    """Return recorded turns in memory for a (profile_id, session_id) pair, most-recent-first."""
    records = [
        _refresh_turn_live_permissions(record)
        for record in _turn_registry.list_for_session(profile_id, session_id)
    ]
    records.sort(key=lambda r: (r.updated_at, r.created_at), reverse=True)
    return records


__all__ = [
    "BindingStatus",
    "NativeMessageItem",
    "NativeMessagePage",
    "NativeMessagePart",
    "NativeSessionItem",
    "NativeSessionPage",
    "NativeTurnRecord",
    "ProfileProjectItem",
    "ProfileProjectPage",
    "SourceFilter",
    "UnifiedProjectItem",
    "UnifiedProjectList",
    "UnifiedProjectSource",
    "WorkspaceComparison",
    "WorkspaceInspection",
    "clear_native_turn_registry",
    "compare_workspaces",
    "create_native_session",
    "get_native_turn",
    "inspect_workspace_path",
    "list_native_turns",
    "list_profile_projects",
    "list_profile_sessions",
    "list_session_messages",
    "list_unified_projects",
    "list_unified_sessions",
    "resolve_native_turn_permission",
    "send_native_turn",
    "stop_background_turns",
    "wait_for_background_turns",
]
