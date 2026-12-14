"""Transfer Engine Service (preview, create, journal, actions, snapshots, optional summary).

Design & safety invariants:
- Never log raw chat message text or draft contents; log only IDs, store_ids, checksums,
  byte sizes, counts, states, and error codes.
- Never perform external harness adapter RPC/HTTP/CLI calls or LLM HTTP calls inside
  SQLite write transactions.
- Never silently downgrade the user's chosen transfer mode or operation.
- Never auto-execute an LLM turn or tool command during preview, import, copy, or handoff.
- Never overwrite an existing chat by title.
- Never auto-archive originals on move_*; always require explicit `confirm_archive` with
  live source fingerprint, activity, dependency, and capability re-verification.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

import httpx
import psutil
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.base import ExternalOutcome, LLMAdapterRequest
from agents_ide.adapters.catalog import (
    CatalogActivity,
    CatalogAdapterRegistry,
    CatalogError,
    CatalogImportMessage,
    CatalogMessage,
    CatalogMessagePart,
    CatalogNotFoundError,
    CatalogSession,
    CatalogTransportError,
    CatalogTurnResult,
    CatalogVerificationResult,
    HarnessCatalogAdapter,
    OpenCodeCatalogAdapter,
    default_catalog_registry,
)
from agents_ide.adapters.catalog_antigravity import AntigravityCliCatalogAdapter
from agents_ide.adapters.llm_http import HttpLLMAdapter
from agents_ide.config import Settings
from agents_ide.domain.common import content_hash, new_id, to_json, utc_now
from agents_ide.domain.schemas import ApiModel, ApiOutput
from agents_ide.domain.transcript import (
    SecretFinding,
    SourceKind,
    TranscriptExcluded,
    TranscriptLoss,
    TranscriptMessage,
    TranscriptPart,
    TranscriptRedaction,
    TranscriptV1,
    apply_redactions_detailed,
    build_context_handoff_package,
    compute_transcript_fingerprint,
    normalize_text,
    scan_secrets,
)
from agents_ide.domain.workspace import (
    collect_workspace,
    scopes_overlap,
    workspace_scope,
)
from agents_ide.engine.ownership import owner_may_be_alive
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    HarnessProfile,
    HarnessProjectBinding,
    HarnessSessionIndex,
    Project,
    ProviderConnection,
    TranscriptSnapshot,
    TransferItem,
    TransferJob,
    TransferPreview,
    WorkspaceReservation,
)
from agents_ide.security.secrets import SecretStore
from agents_ide.security.transfer_blobs import TransferBlobStore
from agents_ide.services import harness_capabilities
from agents_ide.services.harness_capabilities import (
    IDE_TRANSFER_CAPABILITIES,
    transfer_matrix_for,
)
from agents_ide.services.native_chats import _BackgroundTurnAdapter
from agents_ide.services.transactions import begin_write

logger = logging.getLogger(__name__)

_DRAFT_INITIAL_WAIT_SECONDS = 5.0
_DRAFT_BACKGROUND_MAX_WAIT_SECONDS: float | None = None
_DRAFT_LEASE_SECONDS = 60.0
_DRAFT_LEASE_HEARTBEAT_SECONDS = 15.0
_PROCESS_BOOT_TOKEN = secrets.token_hex(6)
_background_draft_lock = threading.Lock()
_background_draft_turns: dict[str, tuple[threading.Thread, threading.Event]] = {}


def _api_draft_lease_owner() -> str:
    return f"api-draft:{os.getpid()}:{_PROCESS_BOOT_TOKEN}"[:64]


def _draft_lease_owner(token: str) -> str:
    return f"api-draft:{token}"[:64]


def _is_other_active_lease(job: TransferJob, expected_owner: str, now: float) -> bool:
    if job.lease_owner is None or job.lease_owner == expected_owner:
        return False
    if job.lease_expires_at is not None and job.lease_expires_at > now:
        return True
    return owner_may_be_alive(job.owner_pid, job.owner_create_time)


def _set_draft_lease(job: TransferJob, owner: str, now: float) -> None:
    if job.lease_owner != owner:
        job.generation += 1
    job.lease_owner = owner
    job.lease_expires_at = max(job.lease_expires_at or 0.0, now + _DRAFT_LEASE_SECONDS)
    job.owner_pid = os.getpid()
    job.owner_create_time = psutil.Process().create_time()


def _clear_draft_lease(job: TransferJob, *, expected_owner: str | None = None) -> bool:
    if expected_owner is not None and job.lease_owner != expected_owner:
        return False
    job.lease_owner = None
    job.lease_expires_at = None
    job.owner_pid = None
    job.owner_create_time = None
    return True


def _release_draft_lease_if_idle(
    session: Session,
    job: TransferJob,
    *,
    expected_owner: str | None = None,
    now: float | None = None,
) -> bool:
    """Clear the job's draft lease only when no items remain in sending_draft.

    If another item of the job is still actively sending_draft, keep the job in
    state='running' and refresh lease_expires_at while preserving lease_owner,
    owner_pid, and owner_create_time. Returns True iff the lease was cleared.
    """
    if expected_owner is not None and job.lease_owner != expected_owner:
        return False
    session.flush()
    all_items = list(
        session.scalars(select(TransferItem).where(TransferItem.job_id == job.id)).all()
    )
    if any(it.state == "sending_draft" for it in all_items):
        current_now = utc_now() if now is None else now
        job.state = "running"
        job.lease_expires_at = max(job.lease_expires_at or 0.0, current_now + _DRAFT_LEASE_SECONDS)
        return False
    return _clear_draft_lease(job, expected_owner=expected_owner)


TransferOperation = Literal[
    "copy_chat",
    "copy_chats",
    "copy_project",
    "move_chat",
    "move_chats",
    "move_project",
    "continue_in",
]
TransferMode = Literal["full_import", "context_handoff", "first_message_draft"]
ConflictResolution = Literal["suffix", "open_existing", "skip", "new_copy"]
TransferAction = Literal[
    "cancel",
    "reconcile",
    "retry_failed",
    "send_draft",
    "confirm_archive",
    "restore_originals",
]

PREVIEW_TTL_SECONDS = 900.0
TEMPORARY_SNAPSHOT_TTL_SECONDS = 86400.0
_MAX_TITLE_LEN = 120
_MAX_CATALOG_PAGES = 200


# ---------------------------------------------------------------------------
# Pydantic request & response schemas (importable by API routes)
# ---------------------------------------------------------------------------


class TransferPreviewRequest(ApiModel):
    operation: TransferOperation
    source_kind: SourceKind
    source_profile_id: str | None = None
    target_kind: SourceKind
    target_profile_id: str | None = None
    source_project_id: str | None = None
    source_cwd: str | None = None
    target_workspace_path: str | None = None
    target_project_id: str | None = None
    session_ids: list[str] | None = None
    root_mappings: dict[str, str] = Field(default_factory=dict)
    requested_mode: TransferMode | None = None
    include_tool_excerpts: bool = False
    include_attachments: bool = False
    max_context_chars: int = Field(default=24000, ge=500, le=200000)
    conflict_resolution: ConflictResolution = "suffix"
    redactions: dict[str, list[TranscriptRedaction]] = Field(default_factory=dict)
    redact_finding_ids: dict[str, list[str]] = Field(default_factory=dict)


class TransferCreateRequest(ApiModel):
    preview_id: str = Field(min_length=1, max_length=64)
    preview_checksum: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)
    mode: TransferMode
    conflict_resolutions: dict[str, ConflictResolution] | None = None
    root_mappings: dict[str, str] | None = None
    confirm_empty_binding_only: bool = False


class TransferActionRequest(ApiModel):
    action: TransferAction
    expected_version: int = Field(ge=1)
    draft_text: str | None = None
    item_id: str | None = None


class TransferSummaryRequest(ApiModel):
    preview_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=256)
    provider_profile_id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=256)
    custom_instruction: str | None = Field(default=None, max_length=4000)


class WorkspaceFolderSummary(ApiOutput):
    path: str | None = None
    canonical_path: str | None = None
    exists: bool = False
    git_root_path: str | None = None
    git_branch: str | None = None
    git_head_sha: str | None = None
    git_dirty: bool = False
    occupied_worktrees: list[str] = Field(default_factory=list)


class WorkspaceDiffInfo(ApiOutput):
    source: WorkspaceFolderSummary
    target: WorkspaceFolderSummary
    same_folder: bool = False
    different_root: bool = False
    different_revision: bool = False
    warnings: list[str] = Field(default_factory=list)


class TransferConflictInfo(ApiOutput):
    kind: Literal["duplicate_title", "previous_transfer"]
    existing_session_id: str
    existing_title: str
    suggested_title: str | None = None
    previous_job_id: str | None = None
    message: str


class TransferActivityInfo(ApiOutput):
    active: bool
    has_open_approval: bool = False
    reason: str | None = None
    known: bool = True


class TransferPreviewItem(ApiOutput):
    source_session_id: str
    title: str
    source_cwd: str | None = None
    target_cwd: str | None = None
    target_title: str
    session_kind: str = "main"
    parent_session_id: str | None = None
    source_version: int | None = None
    message_count: int
    total_chars: int
    estimated_context_chars: int | None = None
    truncated: bool = False
    excluded: list[TranscriptExcluded] = Field(default_factory=list)
    losses: list[TranscriptLoss] = Field(default_factory=list)
    secret_findings: list[SecretFinding] = Field(default_factory=list)
    conflicts: list[TransferConflictInfo] = Field(default_factory=list)
    conflict_resolution: ConflictResolution = "suffix"
    child_session_ids: list[str] = Field(default_factory=list)
    child_list_complete: bool = True
    activity: TransferActivityInfo
    source_fingerprint: str
    snapshot_id: str
    context_preview_text: str | None = None


class TransferPreviewResponse(ApiOutput):
    preview_id: str
    checksum: str
    expires_at: float
    operation: TransferOperation
    source_kind: SourceKind
    source_profile_id: str | None = None
    source_store_id: str
    target_kind: SourceKind
    target_profile_id: str | None = None
    target_store_id: str
    available_modes: list[TransferMode]
    unavailable_modes: dict[str, str] = Field(default_factory=dict)
    recommended_mode: TransferMode | None = None
    selected_mode: TransferMode | None = None
    mode_warnings: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    limited_export: bool = False
    blocked: bool
    block_reasons: list[str] = Field(default_factory=list)
    same_store: bool = False
    same_store_copy: bool = False
    requires_root_mapping: bool = False
    ambiguous_session_ids: list[str] = Field(default_factory=list)
    distinct_source_roots: list[str] = Field(default_factory=list)
    workspace_diff: WorkspaceDiffInfo
    archive_eligible: bool = False
    archive_block_reasons: list[str] = Field(default_factory=list)
    empty_binding_only: bool = False
    items: list[TransferPreviewItem] = Field(default_factory=list)


class TransferItemDetail(ApiOutput):
    id: str
    ordinal: int
    source_session_id: str
    source_title: str
    source_cwd: str | None = None
    target_cwd: str | None = None
    source_fingerprint: str
    source_version: int | None = None
    child_session_ids: list[str] = Field(default_factory=list)
    snapshot_id: str | None = None
    operation_marker: str
    mode: TransferMode
    conflict_resolution: ConflictResolution
    target_title: str | None = None
    target_session_id: str | None = None
    target_kind: SourceKind
    target_profile_id: str | None = None
    state: str
    verification_state: str
    verification: dict[str, Any] = Field(default_factory=dict)
    archive_state: str
    archive_block_reason: str | None = None
    archived_children: list[str] = Field(default_factory=list)
    losses: list[dict[str, Any]] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    attempt_count: int
    draft_text: str | None = None
    open_target: dict[str, Any] | None = None
    created_at: float
    updated_at: float


class TransferJobSummary(ApiOutput):
    id: str
    operation: TransferOperation
    mode: TransferMode
    state: str
    state_version: int
    source_kind: SourceKind
    source_profile_id: str | None = None
    source_store_id: str
    target_kind: SourceKind
    target_profile_id: str | None = None
    target_store_id: str
    source_workspace_path: str | None = None
    target_workspace_path: str | None = None
    target_project_id: str | None = None
    target_project_created: bool = False
    target_binding_id: str | None = None
    source_binding_id: str | None = None
    source_binding_hidden: bool = False
    cancel_requested: bool = False
    total_items: int = 0
    verified_items: int = 0
    failed_items: int = 0
    draft_ready_items: int = 0
    reconciliation_items: int = 0
    archived_items: int = 0
    error_code: str | None = None
    error_message: str | None = None
    created_at: float
    updated_at: float
    finished_at: float | None = None


class TransferJobDetail(TransferJobSummary):
    preview_id: str
    preview_checksum: str
    idempotency_key: str
    archive_confirmed_at: float | None = None
    summary: dict[str, Any] = Field(default_factory=dict)
    items: list[TransferItemDetail] = Field(default_factory=list)


class SavedSnapshotResponse(ApiOutput):
    id: str
    store_id: str
    source_kind: SourceKind
    external_session_id: str
    schema_version: str
    content_sha256: str
    byte_size: int
    retention_kind: str
    deleted_at: float | None = None
    transcript: TranscriptV1 | None = None


class TransferSummaryResponse(ApiOutput):
    preview_id: str
    session_id: str
    provider_profile_id: str
    model: str
    summary_text: str
    content_sha256: str
    char_count: int


# ---------------------------------------------------------------------------
# Internal helpers (shared with engine/transfer_worker.py)
# ---------------------------------------------------------------------------


def _canonical_path(path: str | Path) -> str:
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return os.path.abspath(os.path.expanduser(str(path)))


def _path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(_canonical_path(path)))


def data_dir_for_session(session: Session, explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    from_info = session.info.get("data_dir")
    if isinstance(from_info, Path):
        return from_info
    if isinstance(from_info, str) and from_info:
        return Path(from_info)
    storage_settings = session.connection().info.get("storage_settings")
    if isinstance(storage_settings, Settings):
        return storage_settings.data_dir
    raise AppError("data_dir_unavailable", "Каталог данных приложения недоступен.", 500)


def _secret_store_for(session: Session, data_dir: Path) -> SecretStore:
    existing = session.info.get("secret_store")
    if isinstance(existing, SecretStore):
        return existing
    return SecretStore(data_dir / "secrets")


def session_factory_for(session: Session) -> sessionmaker[Session]:
    bind = session.get_bind()
    return sessionmaker(bind=bind, expire_on_commit=False)


def resolve_profile(
    session: Session, kind: SourceKind, profile_id: str | None
) -> HarnessProfile | None:
    if kind == "ide":
        return None
    if not profile_id:
        raise AppError("profile_required", f"Для источника {kind} требуется профиль.", 422)
    profile = session.get(HarnessProfile, profile_id)
    if profile is None:
        raise AppError("harness_not_found", f"Профиль harness '{profile_id}' не найден.", 404)
    if profile.archived_at is not None:
        raise AppError("harness_archived", "Архивный профиль harness недоступен.", 409)
    if profile.harness_kind != kind:
        raise AppError(
            "profile_kind_mismatch",
            f"Профиль '{profile_id}' имеет тип '{profile.harness_kind}', ожидался '{kind}'.",
            422,
        )
    return profile


def capabilities_for(session: Session, kind: SourceKind, profile_id: str | None) -> dict[str, str]:
    if kind == "ide":
        return dict(IDE_TRANSFER_CAPABILITIES)
    if not profile_id:
        return {}
    report = harness_capabilities.read_report(session, profile_id)
    return dict(report.transfer_capabilities)


def open_catalog_adapter(
    registry: CatalogAdapterRegistry,
    *,
    kind: SourceKind,
    profile: HarnessProfile | None,
    session_factory: Callable[[], Session],
    data_dir: Path,
    workspace_path: str | None = None,
) -> HarnessCatalogAdapter:
    if kind == "ide":
        return registry.get("ide", session_factory=session_factory, data_dir=data_dir)
    assert profile is not None
    return registry.get(profile, workspace_path=workspace_path)


def _close_quietly(adapter: HarnessCatalogAdapter | None) -> None:
    if adapter is not None:
        with contextlib.suppress(Exception):
            adapter.close()


def _has_live_background_draft_turn(item_id: str) -> bool:
    with _background_draft_lock:
        entry = _background_draft_turns.get(item_id)
        return entry is not None and entry[0].is_alive()


def _signal_background_draft_turns_for_items(item_ids: Sequence[str]) -> bool:
    """Signal active background draft turns for the given items to cancel.

    Returns True if at least one live background thread was signalled.
    """
    signalled = False
    with _background_draft_lock:
        for iid in item_ids:
            entry = _background_draft_turns.get(iid)
            if entry is not None and entry[0].is_alive():
                entry[1].set()
                signalled = True
    return signalled


def wait_for_background_draft_turns(timeout: float = 10.0) -> bool:
    """Wait up to ``timeout`` seconds for active background draft turn threads to finish."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        with _background_draft_lock:
            threads = [t for (t, _) in _background_draft_turns.values() if t.is_alive()]
        if not threads:
            return True
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            thread.join(timeout=remaining)
        if time.monotonic() >= deadline:
            with _background_draft_lock:
                return not any(t.is_alive() for (t, _) in _background_draft_turns.values())


def stop_background_draft_turns(timeout: float = 5.0) -> bool:
    """Signal all background draft turns to stop and wait for exit."""
    with _background_draft_lock:
        for _, stop_ev in _background_draft_turns.values():
            stop_ev.set()
    return wait_for_background_draft_turns(timeout=timeout)


def _indexed_session_cwd_for_transfer(
    session: Session,
    store_id: str | None,
    session_id: str | None,
) -> str | None:
    if not session_id:
        return None
    stmt = select(HarnessSessionIndex.cwd).where(
        HarnessSessionIndex.external_session_id == session_id
    )
    if store_id:
        stmt = stmt.where(HarnessSessionIndex.store_id == store_id)
    cwd = session.scalar(stmt.limit(1))
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    return None


def _catalog_message_to_transcript(msg: CatalogMessage) -> TranscriptMessage:
    return TranscriptMessage(
        ordinal=msg.ordinal,
        external_id=msg.external_id,
        role=msg.role,
        created_at=msg.created_at,
        parts=[
            TranscriptPart(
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
        ],
    )


def transcript_to_import_messages(
    transcript: TranscriptV1,
    *,
    include_tool_excerpts: bool,
    include_attachments: bool,
) -> list[CatalogImportMessage]:
    result: list[CatalogImportMessage] = []
    for msg in transcript.messages:
        kept_parts: list[CatalogMessagePart] = []
        text_chunks: list[str] = []
        for part in msg.parts:
            if part.type == "tool_excerpt" and not include_tool_excerpts:
                continue
            if part.type == "attachment" and not include_attachments:
                continue
            kept_parts.append(
                CatalogMessagePart(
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
            )
            if part.text is not None and part.type in {"text", "code", "tool_excerpt"}:
                text_chunks.append(part.text)
        result.append(
            CatalogImportMessage(
                role=msg.role,
                text="\n".join(text_chunks),
                created_at=msg.created_at,
                parts=kept_parts,
            )
        )
    return result


def read_transcript_from_adapter(
    adapter: HarnessCatalogAdapter,
    session_id: str,
    *,
    source_profile_id: str | None,
    include_tool_excerpts: bool,
    include_attachments: bool,
    redactions: Sequence[TranscriptRedaction] = (),
    redact_finding_ids: Sequence[str] = (),
) -> tuple[CatalogSession, TranscriptV1, int]:
    """Read all message pages from adapter into a canonical TranscriptV1 (outside DB tx)."""
    cat_sess, cat_msgs, raw_excluded = adapter.read_all_messages(session_id)

    messages: list[TranscriptMessage] = []
    excluded: list[TranscriptExcluded] = []
    losses: list[TranscriptLoss] = []

    omitted_tools = 0
    omitted_attachments = 0

    for msg in cat_msgs:
        t_msg = _catalog_message_to_transcript(msg)
        for part in t_msg.parts:
            if part.type == "tool_excerpt" and not include_tool_excerpts:
                omitted_tools += 1
            elif part.type == "attachment":
                if not include_attachments:
                    omitted_attachments += 1
                elif not part.available:
                    losses.append(
                        TranscriptLoss(
                            code="unavailable_attachment",
                            severity="warning",
                            message=(
                                f"Вложение '{part.filename or 'unnamed'}' недоступно локально."
                            ),
                            message_ordinal=t_msg.ordinal,
                            count=1,
                        )
                    )
        messages.append(t_msg)

    if omitted_tools > 0:
        excluded.append(
            TranscriptExcluded(
                kind="tool_excerpt",
                count=omitted_tools,
                description=f"Исключено выдержек инструментов: {omitted_tools}.",
            )
        )
    if omitted_attachments > 0:
        excluded.append(
            TranscriptExcluded(
                kind="attachment",
                count=omitted_attachments,
                description=f"Исключено вложений: {omitted_attachments}.",
            )
        )

    for entry in raw_excluded:
        code = str(entry.get("code") or "")
        kind = str(entry.get("kind") or entry.get("type") or code or "excluded_data")
        count = int(entry.get("count") or 1)
        desc = str(entry.get("description") or entry.get("message") or kind)
        severity = entry.get("severity")
        if severity == "blocking" or code in {"limited_export", "schema_version_mismatch"}:
            losses.append(
                TranscriptLoss(
                    code=code or f"blocking_{kind}",
                    severity="blocking",
                    message=desc,
                    count=count,
                )
            )
        else:
            excluded.append(TranscriptExcluded(kind=kind, count=count, description=desc))

    transcript = TranscriptV1(
        source_kind=adapter.source_kind(),
        store_id=adapter.store_id(),
        source_profile_id=source_profile_id,
        external_project_id=cat_sess.external_project_id,
        external_session_id=cat_sess.external_session_id,
        parent_session_id=cat_sess.parent_session_id,
        session_kind=cat_sess.session_kind,
        cwd=cat_sess.cwd,
        title=cat_sess.title,
        created_at=cat_sess.created_at,
        updated_at=cat_sess.updated_at,
        messages=messages,
        excluded=excluded,
        losses=losses,
    )

    if redactions or redact_finding_ids:
        transcript, _, unapplied_ids = apply_redactions_detailed(
            transcript,
            redactions,
            redact_finding_ids=redact_finding_ids,
        )
        if unapplied_ids:
            raise AppError(
                "redaction_not_applied",
                "Не удалось применить выбранное маскирование секретов к исходному чату.",
                422,
                {"unapplied_finding_ids": unapplied_ids},
            )

    total_chars = _transcript_total_chars(transcript)
    return cat_sess, transcript, total_chars


def _transcript_total_chars(transcript: TranscriptV1) -> int:
    return sum(
        len(normalize_text(part.text))
        for msg in transcript.messages
        for part in msg.parts
        if part.text is not None
    )


def _finding_content_sig(
    transcript: TranscriptV1, finding: SecretFinding
) -> tuple[int, int, str, str]:
    """Return a non-reversible content signature for a finding without exposing raw text."""
    for msg in transcript.messages:
        if msg.ordinal == finding.message_ordinal:
            if 0 <= finding.part_index < len(msg.parts):
                text = msg.parts[finding.part_index].text or ""
                raw_slice = text[finding.start : finding.end]
                raw_hash = hashlib.sha256(raw_slice.encode("utf-8")).hexdigest()[:24]
                return (finding.message_ordinal, finding.part_index, finding.kind, raw_hash)
            break
    return (finding.message_ordinal, finding.part_index, finding.kind, finding.finding_id)


def resolve_unique_title(
    base_title: str, existing_titles: set[str], allocated_titles: set[str]
) -> str:
    clean = (base_title.strip() or "Без названия")[:_MAX_TITLE_LEN]
    if clean not in existing_titles and clean not in allocated_titles:
        return clean
    suffix = " (копия)"
    candidate = f"{clean[: _MAX_TITLE_LEN - len(suffix)]}{suffix}"
    if candidate not in existing_titles and candidate not in allocated_titles:
        return candidate
    counter = 2
    while True:
        numbered = f" (копия {counter})"
        candidate = f"{clean[: _MAX_TITLE_LEN - len(numbered)]}{numbered}"
        if candidate not in existing_titles and candidate not in allocated_titles:
            return candidate
        counter += 1


def _list_all_sessions(
    adapter: HarnessCatalogAdapter,
    *,
    project_id: str | None = None,
    cwd: str | None = None,
    archived: bool = False,
) -> list[CatalogSession]:
    collected: list[CatalogSession] = []
    seen_ids: set[str] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(_MAX_CATALOG_PAGES):
        page = adapter.list_sessions(
            project_id=project_id,
            cwd=cwd,
            archived=archived,
            cursor=cursor,
            limit=100,
        )
        for item in page.items:
            if item.external_session_id not in seen_ids:
                seen_ids.add(item.external_session_id)
                collected.append(item)
        if not page.has_more or not page.next_cursor:
            break
        if page.next_cursor in seen_cursors:
            break
        seen_cursors.add(page.next_cursor)
        cursor = page.next_cursor
    return collected


def _inspect_folder(
    path_str: str | None, active_reservation_scopes: list[dict[str, Any]]
) -> WorkspaceFolderSummary:
    if not path_str:
        return WorkspaceFolderSummary()
    try:
        _, normalized, _, _, git = collect_workspace(path_str)
        scope = workspace_scope(Path(normalized), git)
        occupied: list[str] = []
        for res_scope in active_reservation_scopes:
            if scopes_overlap(scope, res_scope):
                wt = res_scope.get("worktree_path") or res_scope.get("normalized_path")
                if isinstance(wt, str) and wt not in occupied:
                    occupied.append(wt)
        return WorkspaceFolderSummary(
            path=path_str,
            canonical_path=normalized,
            exists=True,
            git_root_path=git.root_path if git else None,
            git_branch=git.default_branch if git else None,
            git_head_sha=git.head_sha if git else None,
            git_dirty=git.dirty if git else False,
            occupied_worktrees=occupied,
        )
    except AppError:
        exists = False
        canonical = _canonical_path(path_str)
        with contextlib.suppress(OSError):
            exists = Path(path_str).is_dir()
        return WorkspaceFolderSummary(
            path=path_str,
            canonical_path=canonical,
            exists=exists,
        )


def _build_workspace_diff(
    source_cwd: str | None,
    target_cwd: str | None,
    active_reservation_scopes: list[dict[str, Any]],
) -> WorkspaceDiffInfo:
    src_info = _inspect_folder(source_cwd, active_reservation_scopes)
    dst_info = _inspect_folder(target_cwd or source_cwd, active_reservation_scopes)

    same_folder = bool(
        src_info.canonical_path
        and dst_info.canonical_path
        and _path_key(src_info.canonical_path) == _path_key(dst_info.canonical_path)
    )
    different_root = bool(src_info.canonical_path and dst_info.canonical_path and not same_folder)
    different_revision = bool(
        src_info.git_head_sha
        and dst_info.git_head_sha
        and src_info.git_head_sha != dst_info.git_head_sha
    )
    warnings: list[str] = []
    if different_root:
        warnings.append(
            "Целевая папка отличается от исходной; "
            "пути в старых сообщениях считаются историческими."
        )
    if different_revision:
        warnings.append("Целевая папка находится на другой ревизии Git (HEAD отличается).")
    if dst_info.git_dirty:
        warnings.append("В целевой папке есть незакоммиченные изменения Git.")
    if dst_info.path and not dst_info.exists:
        warnings.append("Целевая папка не найдена на диске.")
    if dst_info.occupied_worktrees:
        warnings.append("В целевом репозитории есть занятые рабочие области активных запусков.")

    return WorkspaceDiffInfo(
        source=src_info,
        target=dst_info,
        same_folder=same_folder,
        different_root=different_root,
        different_revision=different_revision,
        warnings=warnings,
    )


def _lookup_root_mapping(
    root_mappings: Mapping[str, str],
    session_id: str,
    source_cwd: str | None,
) -> str | None:
    direct = root_mappings.get(session_id)
    if direct and direct.strip():
        return direct.strip()
    if source_cwd:
        if source_cwd in root_mappings and root_mappings[source_cwd].strip():
            return root_mappings[source_cwd].strip()
        src_key = _path_key(source_cwd)
        for key, value in root_mappings.items():
            if value.strip() and _path_key(key) == src_key:
                return value.strip()
    return None


def _find_source_binding_id(
    session: Session,
    *,
    source_kind: SourceKind,
    source_profile_id: str | None,
    source_cwd: str | None,
    source_project_id: str | None,
) -> str | None:
    stmt = select(HarnessProjectBinding).where(
        HarnessProjectBinding.source_kind == source_kind,
        HarnessProjectBinding.binding_status != "hidden",
    )
    if source_profile_id is not None:
        stmt = stmt.where(HarnessProjectBinding.harness_profile_id == source_profile_id)
    bindings = list(session.scalars(stmt).all())
    if source_project_id:
        for b in bindings:
            if (
                b.external_project_id == source_project_id
                or b.local_project_id == source_project_id
            ):
                return b.id
    if source_cwd:
        target_key = _path_key(source_cwd)
        for b in bindings:
            if _path_key(b.canonical_path) == target_key:
                return b.id
    return None


def _item_has_blocking_loss(item: TransferItem) -> bool:
    with contextlib.suppress(ValueError, TypeError):
        losses = json.loads(item.losses_json or "[]")
        if isinstance(losses, list):
            return any(
                isinstance(loss, dict) and loss.get("severity") == "blocking" for loss in losses
            )
    return False


def _ordered_message_fingerprint(role: str, text: str, *, target_kind: SourceKind) -> str:
    """Compute a canonical SHA-256 fingerprint for an ordered transferred message."""
    mapped_role = "note" if (target_kind == "opencode" and role in {"system", "note"}) else role
    payload = {"role": mapped_role, "text": normalize_text(text)}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_target_copy_live(
    target_adapter: HarnessCatalogAdapter,
    *,
    expected_store_id: str,
    target_session_id: str,
    expected_cwd: str | None,
    expected_messages: list[CatalogImportMessage],
    target_kind: SourceKind,
) -> tuple[bool, CatalogVerificationResult | None, list[str]]:
    """Live-verify a target full_import copy across store, cwd, ID, count, and ordered hashes."""
    if target_adapter.store_id() != expected_store_id:
        return False, None, ["target_store_mismatch"]

    try:
        ver_res = target_adapter.verify_session(
            session_id=target_session_id,
            expected_cwd=expected_cwd,
            expected_messages=expected_messages,
            mode="full_import",
        )
    except (CatalogError, AppError, OSError) as exc:
        code = exc.code if isinstance(exc, AppError) else type(exc).__name__
        return False, None, [f"verify_session_error:{code}"]

    mismatches = list(ver_res.mismatches)
    if not ver_res.passed and "verify_session_failed" not in mismatches:
        mismatches.append("verify_session_failed")
    if not ver_res.checked_via_separate_connection:
        mismatches.append("not_checked_via_separate_connection")
    if ver_res.target_session_id != target_session_id:
        mismatches.append("target_session_id_mismatch")
    if expected_cwd and (
        not ver_res.target_cwd or _path_key(ver_res.target_cwd) != _path_key(expected_cwd)
    ):
        mismatches.append("target_cwd_mismatch")
    if ver_res.actual_count != len(expected_messages):
        mismatches.append("message_count_mismatch")

    try:
        live_sess, live_msgs, _ = target_adapter.read_all_messages(target_session_id)
    except CatalogNotFoundError:
        mismatches.append("session_not_found")
        return False, ver_res, mismatches
    except (CatalogError, AppError, OSError) as exc:
        code = exc.code if isinstance(exc, AppError) else type(exc).__name__
        mismatches.append(f"target_read_error:{code}")
        return False, ver_res, mismatches

    if live_sess.external_session_id != target_session_id:
        mismatches.append("live_session_id_mismatch")
    if live_sess.archived:
        mismatches.append("target_session_archived")
    if expected_cwd and (not live_sess.cwd or _path_key(live_sess.cwd) != _path_key(expected_cwd)):
        mismatches.append("live_cwd_mismatch")
    if len(live_msgs) != len(expected_messages):
        mismatches.append("live_message_count_mismatch")
    else:
        for idx, (exp_msg, act_msg) in enumerate(zip(expected_messages, live_msgs, strict=True)):
            exp_hash = _ordered_message_fingerprint(
                exp_msg.role, exp_msg.text, target_kind=target_kind
            )
            act_hash = _ordered_message_fingerprint(
                act_msg.role, act_msg.text, target_kind=target_kind
            )
            if exp_hash != act_hash:
                mismatches.append(f"message_fingerprint_mismatch:{idx}")

    return len(mismatches) == 0, ver_res, mismatches


def compute_job_state(job: TransferJob, items: Sequence[TransferItem]) -> str:
    """Derive deterministic aggregate TransferJob state from its items."""
    if any(i.state == "sending_draft" for i in items):
        return "running"
    if any(i.state == "needs_reconciliation" for i in items):
        return "needs_reconciliation"
    if job.cancel_requested:
        return "cancelled"
    failed_count = sum(1 for i in items if i.state == "failed")
    succeeded_count = sum(1 for i in items if i.state in {"verified", "draft_ready", "skipped"})
    if failed_count > 0:
        return "partial_failure" if succeeded_count > 0 else "failed"
    if any(i.state in {"pending", "writing"} for i in items):
        return "queued"
    if items and any(i.state == "draft_ready" for i in items):
        return "draft_ready"
    if job.operation.startswith("move_") and job.mode == "full_import":
        if items and any(i.archive_state in {"archive_failed", "blocked"} for i in items):
            return "partial_failure"
        if items and all(i.archive_state == "archived" for i in items):
            return "completed"
        if not items and job.source_binding_hidden:
            return "completed"
        if not items:
            return "awaiting_archive_confirmation"
        if all(
            i.mode == "full_import"
            and i.state == "verified"
            and i.verification_state == "passed"
            and bool(i.target_session_id)
            and not _item_has_blocking_loss(i)
            for i in items
        ):
            return "awaiting_archive_confirmation"
    return "completed"


def upsert_session_index_provenance(
    session: Session,
    *,
    store_id: str,
    harness_kind: SourceKind,
    external_session_id: str,
    external_project_id: str | None,
    cwd: str | None,
    title: str,
    message_count: int | None,
    provenance: dict[str, Any],
    now: float,
) -> None:
    """Upsert HarnessSessionIndex row with durable provenance metadata (inside active write tx)."""
    existing = session.scalar(
        select(HarnessSessionIndex).where(
            HarnessSessionIndex.store_id == store_id,
            HarnessSessionIndex.external_session_id == external_session_id,
        )
    )
    if existing is None:
        session.add(
            HarnessSessionIndex(
                id=new_id(),
                store_id=store_id,
                harness_kind=harness_kind,
                external_session_id=external_session_id,
                external_project_id=external_project_id,
                parent_external_session_id=None,
                session_kind="main",
                cwd=cwd,
                title=title[:512],
                archived=False,
                message_count=message_count,
                source_updated_at=now,
                provenance_json=to_json(provenance),
                metadata_json="{}",
                last_synced_at=now,
                created_at=now,
                updated_at=now,
            )
        )
    else:
        existing.title = title[:512]
        if cwd is not None:
            existing.cwd = cwd
        if external_project_id is not None:
            existing.external_project_id = external_project_id
        if message_count is not None:
            existing.message_count = message_count
        merged_prov = json.loads(existing.provenance_json or "{}")
        merged_prov.update(provenance)
        existing.provenance_json = to_json(merged_prov)
        existing.last_synced_at = now
        existing.updated_at = now


def upsert_project_binding(
    session: Session,
    *,
    source_kind: SourceKind,
    harness_profile_id: str | None,
    store_id: str,
    external_project_id: str | None,
    name: str,
    canonical_path: str,
    roots: list[str],
    binding_status: str,
    now: float,
) -> HarnessProjectBinding:
    """Upsert HarnessProjectBinding and link to local Project by directory identity when present."""
    norm_path = _canonical_path(canonical_path)
    dev: int | None = None
    ino: int | None = None
    local_project_id: str | None = None
    with contextlib.suppress(AppError):
        _, norm_path, dev, ino, _ = collect_workspace(canonical_path)
        local_proj = session.scalar(
            select(Project).where(
                Project.workspace_identity_dev == dev,
                Project.workspace_identity_ino == ino,
                Project.archived_at.is_(None),
            )
        )
        if local_proj is not None:
            local_project_id = local_proj.id

    existing = session.scalar(
        select(HarnessProjectBinding).where(
            HarnessProjectBinding.store_id == store_id,
            HarnessProjectBinding.canonical_path == norm_path,
        )
    )
    if existing is None:
        binding = HarnessProjectBinding(
            id=new_id(),
            source_kind=source_kind,
            harness_profile_id=harness_profile_id,
            store_id=store_id,
            external_project_id=external_project_id,
            name=name[:256],
            canonical_path=norm_path,
            roots_json=to_json(roots or [norm_path]),
            workspace_identity_dev=dev,
            workspace_identity_ino=ino,
            local_project_id=local_project_id,
            binding_status=binding_status,
            hidden_at=None,
            hidden_by_transfer_id=None,
            metadata_json="{}",
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(binding)
        session.flush()
        return binding

    existing.name = name[:256]
    if external_project_id is not None:
        existing.external_project_id = external_project_id
    if local_project_id is not None and existing.local_project_id is None:
        existing.local_project_id = local_project_id
    if existing.binding_status == "hidden" or binding_status == "active":
        existing.binding_status = binding_status
        existing.hidden_at = None
        existing.hidden_by_transfer_id = None
    existing.roots_json = to_json(roots or [norm_path])
    existing.version += 1
    existing.updated_at = now
    session.flush()
    return existing


def _item_to_detail(
    job: TransferJob,
    item: TransferItem,
    *,
    blob_store: TransferBlobStore | None,
    include_draft_text: bool,
) -> TransferItemDetail:
    draft_text: str | None = None
    if (
        include_draft_text
        and item.state == "draft_ready"
        and item.draft_text_blob_ref
        and blob_store is not None
    ):
        with contextlib.suppress(AppError, UnicodeDecodeError):
            draft_text = blob_store.get_bytes(item.draft_text_blob_ref).decode("utf-8")

    open_target: dict[str, Any] | None = None
    if item.target_session_id:
        open_target = {
            "target_kind": job.target_kind,
            "target_profile_id": job.target_profile_id,
            "target_session_id": item.target_session_id,
            "target_cwd": item.target_cwd,
        }

    return TransferItemDetail(
        id=item.id,
        ordinal=item.ordinal,
        source_session_id=item.source_session_id,
        source_title=item.source_title,
        source_cwd=item.source_cwd,
        target_cwd=item.target_cwd,
        source_fingerprint=item.source_fingerprint,
        source_version=item.source_version,
        child_session_ids=json.loads(item.child_session_ids_json or "[]"),
        snapshot_id=item.snapshot_id,
        operation_marker=item.operation_marker,
        mode=cast(TransferMode, item.mode),
        conflict_resolution=cast(ConflictResolution, item.conflict_resolution),
        target_title=item.target_title,
        target_session_id=item.target_session_id,
        target_kind=cast(SourceKind, job.target_kind),
        target_profile_id=job.target_profile_id,
        state=item.state,
        verification_state=item.verification_state,
        verification=json.loads(item.verification_json or "{}"),
        archive_state=item.archive_state,
        archive_block_reason=item.archive_block_reason,
        archived_children=json.loads(item.archived_children_json or "[]"),
        losses=json.loads(item.losses_json or "[]"),
        error_code=item.error_code,
        error_message=item.error_message,
        attempt_count=item.attempt_count,
        draft_text=draft_text,
        open_target=open_target,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _job_counts(items: Sequence[TransferItem]) -> dict[str, int]:
    return {
        "total_items": len(items),
        "verified_items": sum(1 for i in items if i.state == "verified"),
        "failed_items": sum(1 for i in items if i.state == "failed"),
        "draft_ready_items": sum(1 for i in items if i.state == "draft_ready"),
        "reconciliation_items": sum(1 for i in items if i.state == "needs_reconciliation"),
        "archived_items": sum(1 for i in items if i.archive_state == "archived"),
    }


def _job_to_summary(job: TransferJob, items: Sequence[TransferItem]) -> TransferJobSummary:
    counts = _job_counts(items)
    return TransferJobSummary(
        id=job.id,
        operation=cast(TransferOperation, job.operation),
        mode=cast(TransferMode, job.mode),
        state=job.state,
        state_version=job.state_version,
        source_kind=cast(SourceKind, job.source_kind),
        source_profile_id=job.source_profile_id,
        source_store_id=job.source_store_id,
        target_kind=cast(SourceKind, job.target_kind),
        target_profile_id=job.target_profile_id,
        target_store_id=job.target_store_id,
        source_workspace_path=job.source_workspace_path,
        target_workspace_path=job.target_workspace_path,
        target_project_id=job.target_project_id,
        target_project_created=job.target_project_created,
        target_binding_id=job.target_binding_id,
        source_binding_id=job.source_binding_id,
        source_binding_hidden=job.source_binding_hidden,
        cancel_requested=job.cancel_requested,
        total_items=counts["total_items"],
        verified_items=counts["verified_items"],
        failed_items=counts["failed_items"],
        draft_ready_items=counts["draft_ready_items"],
        reconciliation_items=counts["reconciliation_items"],
        archived_items=counts["archived_items"],
        error_code=job.error_code,
        error_message=job.error_message,
        created_at=job.created_at,
        updated_at=job.updated_at,
        finished_at=job.finished_at,
    )


def _job_to_detail(
    session: Session,
    job: TransferJob,
    *,
    include_draft_text: bool = True,
    data_dir: Path | None = None,
) -> TransferJobDetail:
    items = list(
        session.scalars(
            select(TransferItem)
            .where(TransferItem.job_id == job.id)
            .order_by(TransferItem.ordinal.asc(), TransferItem.id.asc())
        ).all()
    )
    blob_store: TransferBlobStore | None = None
    if include_draft_text and any(
        i.state == "draft_ready" and i.draft_text_blob_ref for i in items
    ):
        resolved_dir = data_dir_for_session(session, data_dir)
        blob_store = TransferBlobStore.for_data_dir(resolved_dir)

    counts = _job_counts(items)
    return TransferJobDetail(
        id=job.id,
        operation=cast(TransferOperation, job.operation),
        mode=cast(TransferMode, job.mode),
        state=job.state,
        state_version=job.state_version,
        source_kind=cast(SourceKind, job.source_kind),
        source_profile_id=job.source_profile_id,
        source_store_id=job.source_store_id,
        target_kind=cast(SourceKind, job.target_kind),
        target_profile_id=job.target_profile_id,
        target_store_id=job.target_store_id,
        source_workspace_path=job.source_workspace_path,
        target_workspace_path=job.target_workspace_path,
        target_project_id=job.target_project_id,
        target_project_created=job.target_project_created,
        target_binding_id=job.target_binding_id,
        source_binding_id=job.source_binding_id,
        source_binding_hidden=job.source_binding_hidden,
        cancel_requested=job.cancel_requested,
        total_items=counts["total_items"],
        verified_items=counts["verified_items"],
        failed_items=counts["failed_items"],
        draft_ready_items=counts["draft_ready_items"],
        reconciliation_items=counts["reconciliation_items"],
        archived_items=counts["archived_items"],
        error_code=job.error_code,
        error_message=job.error_message,
        created_at=job.created_at,
        updated_at=job.updated_at,
        finished_at=job.finished_at,
        preview_id=job.preview_id,
        preview_checksum=job.preview_checksum,
        idempotency_key=job.idempotency_key,
        archive_confirmed_at=job.archive_confirmed_at,
        summary=json.loads(job.summary_json or "{}"),
        items=[
            _item_to_detail(job, item, blob_store=blob_store, include_draft_text=include_draft_text)
            for item in items
        ],
    )


# ---------------------------------------------------------------------------
# Public Service API
# ---------------------------------------------------------------------------


def preview_transfer(
    session: Session,
    request: TransferPreviewRequest,
    *,
    registry: CatalogAdapterRegistry | None = None,
    now: float | None = None,
    data_dir: Path | None = None,
) -> TransferPreviewResponse:
    """Build a deterministic, encrypted transfer preview without mutating external targets."""
    current_now = utc_now() if now is None else now
    resolved_data_dir = data_dir_for_session(session, data_dir)
    factory = session_factory_for(session)

    # Phase 1: short DB reads (profiles, capabilities, reservations, previous transfers, binding)
    source_profile = resolve_profile(session, request.source_kind, request.source_profile_id)
    target_profile = resolve_profile(session, request.target_kind, request.target_profile_id)

    source_caps = capabilities_for(session, request.source_kind, request.source_profile_id)
    target_caps = capabilities_for(session, request.target_kind, request.target_profile_id)
    matrix = transfer_matrix_for(request.source_kind, source_caps, request.target_kind, target_caps)

    active_reservations_raw = list(
        session.scalars(
            select(WorkspaceReservation).where(WorkspaceReservation.released_at.is_(None))
        ).all()
    )
    active_reservation_scopes: list[dict[str, Any]] = []
    for res in active_reservations_raw:
        if res.workspace_json:
            with contextlib.suppress(ValueError):
                parsed = json.loads(res.workspace_json)
                if isinstance(parsed, dict):
                    active_reservation_scopes.append(parsed)

    source_binding_id = _find_source_binding_id(
        session,
        source_kind=request.source_kind,
        source_profile_id=request.source_profile_id,
        source_cwd=request.source_cwd,
        source_project_id=request.source_project_id,
    )
    resolved_source_cwd = request.source_cwd
    if not resolved_source_cwd and request.session_ids:
        for req_sid in request.session_ids:
            found_cwd = _indexed_session_cwd_for_transfer(session, None, req_sid)
            if found_cwd:
                resolved_source_cwd = found_cwd
                break

    # Detach/snapshot profiles & release SQLite transaction before external adapter I/O.
    if source_profile is not None:
        session.expunge(source_profile)
    if target_profile is not None and target_profile is not source_profile:
        session.expunge(target_profile)
    session.rollback()

    reg = registry or default_catalog_registry
    source_adapter: HarnessCatalogAdapter | None = None
    target_adapter: HarnessCatalogAdapter | None = None

    try:
        source_adapter = open_catalog_adapter(
            reg,
            kind=request.source_kind,
            profile=source_profile,
            session_factory=factory,
            data_dir=resolved_data_dir,
            workspace_path=resolved_source_cwd,
        )
        target_adapter = open_catalog_adapter(
            reg,
            kind=request.target_kind,
            profile=target_profile,
            session_factory=factory,
            data_dir=resolved_data_dir,
            workspace_path=request.target_workspace_path or resolved_source_cwd,
        )

        source_store_id = source_adapter.store_id()
        target_store_id = target_adapter.store_id()

        effective_source_project_id = request.source_project_id

        # Load prior verified full_import transfers between these stores in a short read.
        with factory() as read_db:
            prev_rows = read_db.execute(
                select(TransferItem, TransferJob.id)
                .join(TransferJob, TransferItem.job_id == TransferJob.id)
                .where(
                    TransferJob.source_store_id == source_store_id,
                    TransferJob.target_store_id == target_store_id,
                    TransferItem.mode == "full_import",
                    TransferItem.state == "verified",
                    TransferItem.verification_state == "passed",
                    TransferItem.target_session_id.is_not(None),
                )
                .order_by(TransferItem.created_at.desc())
            ).all()
            previous_by_source_fp: dict[tuple[str, str], tuple[str, str, str]] = {}
            for prev_item, prev_job_id in prev_rows:
                prev_key = (prev_item.source_session_id, prev_item.source_fingerprint)
                if (
                    prev_key not in previous_by_source_fp
                    and prev_item.target_session_id is not None
                ):
                    previous_by_source_fp[prev_key] = (
                        prev_item.target_session_id,
                        prev_item.target_title or prev_item.source_title,
                        str(prev_job_id),
                    )
            if request.source_kind != "ide" and effective_source_project_id:
                store_bindings = list(
                    read_db.scalars(
                        select(HarnessProjectBinding).where(
                            HarnessProjectBinding.store_id == source_store_id,
                        )
                    ).all()
                )
                matched_binding: HarnessProjectBinding | None = None
                if request.source_cwd:
                    cwd_key = _path_key(request.source_cwd)
                    matched_binding = next(
                        (b for b in store_bindings if _path_key(b.canonical_path) == cwd_key),
                        None,
                    )
                if matched_binding is None:
                    matched_binding = next(
                        (
                            b
                            for b in store_bindings
                            if b.local_project_id == effective_source_project_id
                        ),
                        None,
                    )
                if matched_binding is not None:
                    if (
                        matched_binding.local_project_id == effective_source_project_id
                        and effective_source_project_id != matched_binding.external_project_id
                    ) or (
                        matched_binding.external_project_id is not None
                        and effective_source_project_id != matched_binding.external_project_id
                        and read_db.get(Project, effective_source_project_id) is not None
                    ):
                        effective_source_project_id = matched_binding.external_project_id
                        if source_binding_id is None and matched_binding.binding_status != "hidden":
                            source_binding_id = matched_binding.id
                elif read_db.get(Project, effective_source_project_id) is not None:
                    effective_source_project_id = None
            if source_binding_id is None and request.source_cwd:
                source_binding_id = _find_source_binding_id(
                    read_db,
                    source_kind=request.source_kind,
                    source_profile_id=request.source_profile_id,
                    source_cwd=request.source_cwd,
                    source_project_id=effective_source_project_id,
                )

        # Store collision check
        same_store = source_store_id == target_store_id
        same_store_copy = False
        blocked = False
        block_reasons: list[str] = []
        mode_warnings: list[str] = []

        if same_store:
            if request.operation.startswith("move_"):
                blocked = True
                block_reasons.append("same_store_move_blocked: Нельзя перенести в то же хранилище")
            else:
                same_store_copy = True
                mode_warnings.append(
                    "Копирование в то же хранилище создаст новую независимую копию/ветку."
                )

        # Evaluate capability matrix & modes (NEVER silently downgrade!)
        available_modes: list[TransferMode] = []
        unavailable_modes: dict[str, str] = {}
        for candidate_mode in cast(
            tuple[TransferMode, ...], ("full_import", "context_handoff", "first_message_draft")
        ):
            entry = matrix[candidate_mode]
            if entry["allowed"]:
                available_modes.append(candidate_mode)
            else:
                unavailable_modes[candidate_mode] = str(entry["reason"] or "unavailable")

        recommended_mode: TransferMode | None = None
        if request.operation == "continue_in":
            for pref in cast(
                tuple[TransferMode, ...],
                ("context_handoff", "first_message_draft", "full_import"),
            ):
                if pref in available_modes:
                    recommended_mode = pref
                    break
        else:
            for pref in cast(
                tuple[TransferMode, ...],
                ("full_import", "context_handoff", "first_message_draft"),
            ):
                if pref in available_modes:
                    recommended_mode = pref
                    break

        selected_mode: TransferMode | None = None
        if not available_modes:
            blocked = True
            for mode_name, reason in unavailable_modes.items():
                block_reasons.append(f"{mode_name}:{reason}")
        elif request.requested_mode is not None:
            if request.operation.startswith("move_") and request.requested_mode != "full_import":
                # Move with archiving requires full_import; handoff/draft are for continue_in only.
                mode_warnings.append(
                    "Перенос с архивированием доступен только в режиме 'full_import'. "
                    "Режимы 'context_handoff' и 'first_message_draft' доступны только для "
                    "«Продолжить в…» (continue_in) с сохранением оригинала активным."
                )
            elif request.requested_mode in available_modes:
                selected_mode = request.requested_mode
            else:
                # Never silently downgrade user's requested mode!
                reason = unavailable_modes.get(request.requested_mode, "mode_not_verified")
                proposed = (
                    f"Доступно продолжение (continue_in) в режиме '{recommended_mode}'."
                    if recommended_mode
                    else "Нет доступных альтернативных режимов."
                )
                mode_warnings.append(
                    f"Режим '{request.requested_mode}' недоступен ({reason}). {proposed}"
                )
        elif request.operation in (
            "copy_chat",
            "copy_chats",
            "copy_project",
            "move_chat",
            "move_chats",
            "move_project",
        ):
            if "full_import" in available_modes:
                selected_mode = "full_import"
            else:
                # Never silently downgrade copy/move to context_handoff without explicit choice.
                reason = unavailable_modes.get("full_import", "import_with_roles_unverified")
                proposed = (
                    f"Предлагается 'Продолжить в…' (continue_in) в режиме '{recommended_mode}'."
                    if recommended_mode
                    else "Нет доступных режимов передачи."
                )
                mode_warnings.append(
                    f"Полноценный импорт истории (full_import) недоступен ({reason}). {proposed}"
                )
        else:
            selected_mode = recommended_mode

        # Resolve exact session IDs (never dynamically expanded later!)
        empty_binding_only = False
        selected_session_ids: list[str] = []
        if request.session_ids is not None:
            selected_session_ids = list(dict.fromkeys(request.session_ids))
            if not selected_session_ids:
                if request.operation in ("copy_project", "move_project"):
                    empty_binding_only = True
                else:
                    blocked = True
                    block_reasons.append("no_sessions_selected: Не выбрано ни одного чата")
        elif request.operation in ("copy_project", "move_project"):
            if matrix["full_import"]["allowed"] or available_modes:
                all_sessions = _list_all_sessions(
                    source_adapter,
                    project_id=effective_source_project_id,
                    cwd=request.source_cwd,
                    archived=False,
                )
                selected_session_ids = [
                    s.external_session_id
                    for s in all_sessions
                    if s.session_kind == "main" and not s.archived
                ]
            if not selected_session_ids:
                empty_binding_only = True
        else:
            blocked = True
            block_reasons.append("no_sessions_selected: Не указаны идентификаторы чатов")

        # Read each selected session across all pages into TranscriptV1
        loaded_items: list[
            tuple[
                CatalogSession,
                TranscriptV1,
                int,
                list[SecretFinding],
                list[str],
                bool,
                TransferActivityInfo,
            ]
        ] = []
        distinct_roots_map: dict[str, str] = {}

        for sid in selected_session_ids:
            cat_sess, original_transcript, _ = read_transcript_from_adapter(
                source_adapter,
                sid,
                source_profile_id=request.source_profile_id,
                include_tool_excerpts=request.include_tool_excerpts,
                include_attachments=request.include_attachments,
            )
            original_findings = scan_secrets(original_transcript)
            item_redactions = request.redactions.get(sid, ())
            item_redact_ids = request.redact_finding_ids.get(sid, ())
            if item_redactions or item_redact_ids:
                transcript, applied_ids, unapplied_ids = apply_redactions_detailed(
                    original_transcript,
                    item_redactions,
                    redact_finding_ids=item_redact_ids,
                )
            else:
                transcript = original_transcript
                applied_ids = []
                unapplied_ids = []

            if unapplied_ids:
                blocked = True
                for uid in unapplied_ids:
                    reason = f"redaction_not_applied:{uid}"
                    if reason not in block_reasons:
                        block_reasons.append(reason)
                transcript = transcript.model_copy(
                    update={
                        "losses": [
                            *transcript.losses,
                            TranscriptLoss(
                                code="redaction_not_applied",
                                severity="blocking",
                                message=(
                                    "Не удалось применить выбранное маскирование секретов: "
                                    + ", ".join(unapplied_ids)
                                ),
                                count=len(unapplied_ids),
                            ),
                        ]
                    }
                )

            applied_id_set = set(applied_ids)
            full_replaced_parts = {
                (r.message_ordinal, r.part_index)
                for r in item_redactions
                if r.finding_id is None and r.start is None and r.end is None
            }
            custom_spans_by_part: dict[tuple[int, int], list[tuple[int, int]]] = {}
            for r in item_redactions:
                if r.start is not None and r.end is not None:
                    custom_spans_by_part.setdefault((r.message_ordinal, r.part_index), []).append(
                        (r.start, r.end)
                    )

            findings: list[SecretFinding] = []
            for orig_f in original_findings:
                if orig_f.finding_id in applied_id_set:
                    continue
                part_key = (orig_f.message_ordinal, orig_f.part_index)
                if part_key in full_replaced_parts:
                    continue
                if any(
                    rs <= orig_f.start and orig_f.end <= re
                    for rs, re in custom_spans_by_part.get(part_key, ())
                ):
                    continue
                findings.append(orig_f)

            # Also surface any NEW secret accidentally introduced by custom replacement text.
            if item_redactions:
                remaining_sig_counts: dict[tuple[int, int, str, str], int] = {}
                for rem_f in findings:
                    sig = _finding_content_sig(original_transcript, rem_f)
                    remaining_sig_counts[sig] = remaining_sig_counts.get(sig, 0) + 1
                seen_in_redacted: dict[tuple[int, int, str, str], int] = {}
                seen_finding_ids = {f.finding_id for f in findings}
                for red_f in scan_secrets(transcript):
                    sig = _finding_content_sig(transcript, red_f)
                    seen_count = seen_in_redacted.get(sig, 0) + 1
                    seen_in_redacted[sig] = seen_count
                    if (
                        seen_count > remaining_sig_counts.get(sig, 0)
                        and red_f.finding_id not in seen_finding_ids
                    ):
                        findings.append(red_f)
                        seen_finding_ids.add(red_f.finding_id)

            total_chars = _transcript_total_chars(transcript)
            child_ids, child_complete = source_adapter.list_dependent_children(sid)
            raw_activity = source_adapter.check_activity(sid)
            activity = TransferActivityInfo(
                active=raw_activity.active,
                has_open_approval=raw_activity.has_open_approval,
                reason=raw_activity.reason,
                known=raw_activity.known,
            )
            item_src_cwd = cat_sess.cwd or request.source_cwd
            if item_src_cwd:
                distinct_roots_map.setdefault(
                    _path_key(item_src_cwd), _canonical_path(item_src_cwd)
                )
            loaded_items.append(
                (cat_sess, transcript, total_chars, findings, child_ids, child_complete, activity)
            )

        distinct_source_roots = list(distinct_roots_map.values())
        requires_root_mapping = False
        ambiguous_session_ids: list[str] = []
        if len(distinct_source_roots) > 1:
            for cat_sess, _, _, _, _, _, _ in loaded_items:
                item_src_cwd = cat_sess.cwd or request.source_cwd
                mapped = _lookup_root_mapping(
                    request.root_mappings, cat_sess.external_session_id, item_src_cwd
                )
                if not mapped:
                    ambiguous_session_ids.append(cat_sess.external_session_id)
            if ambiguous_session_ids:
                requires_root_mapping = True

        # Workspace inspection
        primary_source_cwd = request.source_cwd or (
            distinct_source_roots[0] if distinct_source_roots else None
        )
        primary_target_cwd = request.target_workspace_path or primary_source_cwd
        workspace_diff = _build_workspace_diff(
            primary_source_cwd, primary_target_cwd, active_reservation_scopes
        )

        # Query existing target sessions for title conflict checks per target cwd
        target_sessions_by_cwd: dict[str, dict[str, CatalogSession]] = {}
        allocated_titles_by_cwd: dict[str, set[str]] = {}

        def _existing_titles_for(target_cwd: str | None) -> dict[str, CatalogSession]:
            cache_key = _path_key(target_cwd) if target_cwd else "__default__"
            if cache_key not in target_sessions_by_cwd:
                existing_map: dict[str, CatalogSession] = {}
                with contextlib.suppress(CatalogError, AppError):
                    sessions_list = _list_all_sessions(
                        target_adapter,
                        project_id=request.target_project_id,
                        cwd=target_cwd,
                        archived=False,
                    )
                    for ts in sessions_list:
                        existing_map.setdefault(ts.title, ts)
                target_sessions_by_cwd[cache_key] = existing_map
                allocated_titles_by_cwd[cache_key] = set()
            return target_sessions_by_cwd[cache_key]

        # Build preview items, context handoff previews, fingerprints, and encrypted snapshots
        blob_store = TransferBlobStore.for_data_dir(resolved_data_dir)
        filter_options = {
            "include_tool_excerpts": request.include_tool_excerpts,
            "include_attachments": request.include_attachments,
            "max_context_chars": request.max_context_chars,
        }

        preview_items: list[TransferPreviewItem] = []
        snapshot_records: list[tuple[str, str, str, str, str, int, str]] = []
        preview_target_bindings: dict[str, dict[str, Any]] = {}
        proven_previous_copies: dict[str, dict[str, str]] = {}
        archive_block_reasons: list[str] = []
        preview_warnings: list[str] = []
        limited_export = False
        selected_session_id_set = set(selected_session_ids)

        if not matrix["archive_and_restore"]["allowed"]:
            archive_block_reasons.extend(matrix["archive_and_restore"]["reasons"])
        if (
            request.source_kind != "ide"
            and source_caps.get("concurrent_write_guard") != "verified"
            and "source_lacks_concurrent_write_guard" not in archive_block_reasons
        ):
            archive_block_reasons.append("source_lacks_concurrent_write_guard")
        if same_store:
            archive_block_reasons.append("same_store_move_blocked")
        if "full_import" not in available_modes and not empty_binding_only:
            archive_block_reasons.append("full_import_unavailable_for_move")
        if (
            request.operation.startswith("move_")
            and request.requested_mode is not None
            and request.requested_mode != "full_import"
            and not empty_binding_only
        ):
            archive_block_reasons.append("move_requires_full_import")

        build_context_preview = (
            "context_handoff" in available_modes
            or "first_message_draft" in available_modes
            or request.requested_mode in ("context_handoff", "first_message_draft")
            or request.operation == "continue_in"
        )
        effective_is_context = (selected_mode or recommended_mode) in (
            "context_handoff",
            "first_message_draft",
        )

        for (
            cat_sess,
            transcript,
            total_chars,
            findings,
            child_ids,
            child_complete,
            activity,
        ) in loaded_items:
            sid = cat_sess.external_session_id
            item_src_cwd = cat_sess.cwd or request.source_cwd
            mapped_cwd = _lookup_root_mapping(request.root_mappings, sid, item_src_cwd)
            item_target_cwd = mapped_cwd or request.target_workspace_path or item_src_cwd
            cwd_cache_key = _path_key(item_target_cwd) if item_target_cwd else "__default__"

            existing_map = _existing_titles_for(item_target_cwd)
            existing_titles_set = set(existing_map.keys())
            allocated_set = allocated_titles_by_cwd[cwd_cache_key]

            target_binding_payload = {
                "target_kind": request.target_kind,
                "target_store_id": target_store_id,
                "target_cwd": _canonical_path(item_target_cwd) if item_target_cwd else None,
                "target_project_id": request.target_project_id,
            }
            preview_target_bindings[sid] = target_binding_payload

            item_fp = compute_transcript_fingerprint(
                transcript,
                child_session_ids=child_ids,
                filter_options=filter_options,
                target_binding=target_binding_payload,
            )
            transcript_with_fp = transcript.model_copy(update={"fingerprint_sha256": item_fp})

            conflicts: list[TransferConflictInfo] = []
            suggested = resolve_unique_title(cat_sess.title, existing_titles_set, allocated_set)

            if cat_sess.title in existing_map:
                existing_target = existing_map[cat_sess.title]
                conflicts.append(
                    TransferConflictInfo(
                        kind="duplicate_title",
                        existing_session_id=existing_target.external_session_id,
                        existing_title=existing_target.title,
                        suggested_title=suggested,
                        message=(
                            f"В назначении уже существует чат «{existing_target.title}». "
                            "Существующий чат не будет перезаписан."
                        ),
                    )
                )
            prev_match = previous_by_source_fp.get((sid, item_fp))
            if prev_match is not None:
                prev_tid, prev_title, prev_jid = prev_match
                live_prev_target: CatalogSession | None = None
                with contextlib.suppress(CatalogError, AppError, OSError):
                    live_prev_target = target_adapter.get_session(prev_tid)
                if live_prev_target is not None and not live_prev_target.archived:
                    resolved_prev_title = live_prev_target.title or prev_title
                    proven_previous_copies[sid] = {
                        "target_session_id": prev_tid,
                        "target_title": resolved_prev_title,
                        "previous_job_id": prev_jid,
                    }
                    conflicts.append(
                        TransferConflictInfo(
                            kind="previous_transfer",
                            existing_session_id=prev_tid,
                            existing_title=resolved_prev_title,
                            suggested_title=suggested,
                            previous_job_id=prev_jid,
                            message=(
                                f"Этот чат уже переносился ранее (копия «{resolved_prev_title}»). "
                                "Можно открыть существующую копию, пропустить или создать новую."
                            ),
                        )
                    )

            if request.conflict_resolution in ("suffix", "new_copy"):
                resolved_target_title = suggested
                allocated_set.add(resolved_target_title)
            else:
                resolved_target_title = cat_sess.title

            context_preview_text: str | None = None
            estimated_context_chars: int | None = None
            truncated = False
            item_losses = list(transcript_with_fp.losses)

            if build_context_preview:
                ctx_text, ctx_losses, ctx_truncated = build_context_handoff_package(
                    transcript_with_fp,
                    max_chars=request.max_context_chars,
                    include_tool_excerpts=request.include_tool_excerpts,
                    include_attachments_meta=request.include_attachments,
                    provenance_note=(
                        f"Saved in Agents IDE from {request.source_kind} ({source_store_id})"
                    ),
                )
                context_preview_text = ctx_text
                estimated_context_chars = len(ctx_text)
                truncated = ctx_truncated
                if effective_is_context:
                    item_losses = ctx_losses

            # Propagate limited_export / schema_version_mismatch warnings into preview.warnings
            for loss in item_losses:
                if loss.code == "limited_export":
                    limited_export = True
                    warn_text = f"limited_export: {loss.message}"
                    if warn_text not in preview_warnings:
                        preview_warnings.append(warn_text)
                    if warn_text not in mode_warnings:
                        mode_warnings.append(warn_text)
                    lim_reason = f"limited_export:{sid}"
                    if lim_reason not in archive_block_reasons:
                        archive_block_reasons.append(lim_reason)
                elif loss.code == "schema_version_mismatch":
                    warn_text = f"schema_version_mismatch: {loss.message}"
                    if warn_text not in preview_warnings:
                        preview_warnings.append(warn_text)
                    if warn_text not in mode_warnings:
                        mode_warnings.append(warn_text)

            # Check archive blockers for this item and every dependent child branch
            if any(loss.severity == "blocking" for loss in item_losses):
                archive_block_reasons.append(f"blocking_loss:{sid}")
            if not child_complete:
                archive_block_reasons.append(f"incomplete_dependency_list:{sid}")
            if activity.active:
                archive_block_reasons.append(f"source_active:{sid}")
            if activity.has_open_approval:
                archive_block_reasons.append(f"source_open_approval:{sid}")
            if not activity.known:
                archive_block_reasons.append(f"source_activity_unknown:{sid}")

            for child_sid in child_ids:
                child_sess: CatalogSession | None = None
                with contextlib.suppress(CatalogError, AppError, OSError):
                    child_sess = source_adapter.get_session(child_sid)
                if child_sess is None:
                    archive_block_reasons.append(f"child_session_unknown_state:{sid}:{child_sid}")
                    continue
                if child_sess.archived:
                    # Already archived prior to this operation; never re-archive or restore it.
                    continue
                try:
                    child_act = source_adapter.check_activity(child_sid)
                except (CatalogError, AppError, OSError):
                    child_act = CatalogActivity(active=False, has_open_approval=False, known=False)
                if child_act.active:
                    archive_block_reasons.append(f"child_session_active:{sid}:{child_sid}")
                if child_act.has_open_approval:
                    archive_block_reasons.append(f"child_session_open_approval:{sid}:{child_sid}")
                if not child_act.known:
                    archive_block_reasons.append(
                        f"child_session_unknown_activity:{sid}:{child_sid}"
                    )
                if child_sid not in selected_session_id_set:
                    archive_block_reasons.append(
                        f"active_child_without_verified_copy:{sid}:{child_sid}"
                    )

            # Store encrypted temporary transcript snapshot OUTSIDE DB write tx
            blob_ref, content_sha256, byte_size = blob_store.put_json(
                transcript_with_fp.model_dump(mode="json")
            )
            snap_id = new_id()
            snapshot_records.append(
                (
                    snap_id,
                    source_store_id,
                    request.source_kind,
                    sid,
                    content_sha256,
                    byte_size,
                    blob_ref,
                )
            )

            preview_items.append(
                TransferPreviewItem(
                    source_session_id=sid,
                    title=cat_sess.title,
                    source_cwd=item_src_cwd,
                    target_cwd=item_target_cwd,
                    target_title=resolved_target_title,
                    session_kind=cat_sess.session_kind,
                    parent_session_id=cat_sess.parent_session_id,
                    source_version=cat_sess.version,
                    message_count=len(transcript_with_fp.messages),
                    total_chars=total_chars,
                    estimated_context_chars=estimated_context_chars,
                    truncated=truncated,
                    excluded=list(transcript_with_fp.excluded),
                    losses=item_losses,
                    secret_findings=findings,
                    conflicts=conflicts,
                    conflict_resolution=request.conflict_resolution,
                    child_session_ids=child_ids,
                    child_list_complete=child_complete,
                    activity=activity,
                    source_fingerprint=item_fp,
                    snapshot_id=snap_id,
                    context_preview_text=context_preview_text,
                )
            )

        archive_eligible = len(archive_block_reasons) == 0

        preview_id = new_id()
        expires_at = current_now + PREVIEW_TTL_SECONDS

        # Deterministic checksum covering exact preview composition (never logs raw text)
        checksum_basis = {
            "operation": request.operation,
            "source_kind": request.source_kind,
            "source_profile_id": request.source_profile_id,
            "source_store_id": source_store_id,
            "target_kind": request.target_kind,
            "target_profile_id": request.target_profile_id,
            "target_store_id": target_store_id,
            "available_modes": available_modes,
            "blocked": blocked,
            "block_reasons": block_reasons,
            "same_store": same_store,
            "requires_root_mapping": requires_root_mapping,
            "ambiguous_session_ids": ambiguous_session_ids,
            "empty_binding_only": empty_binding_only,
            "archive_eligible": archive_eligible,
            "limited_export": limited_export,
            "items": [
                {
                    "source_session_id": it.source_session_id,
                    "source_fingerprint": it.source_fingerprint,
                    "target_cwd": it.target_cwd,
                    "target_title": it.target_title,
                    "conflict_resolution": it.conflict_resolution,
                    "snapshot_id": it.snapshot_id,
                    "context_sha256": (
                        hashlib.sha256(it.context_preview_text.encode("utf-8")).hexdigest()
                        if it.context_preview_text is not None
                        else None
                    ),
                }
                for it in preview_items
            ],
        }
        checksum = content_hash(checksum_basis)

        response = TransferPreviewResponse(
            preview_id=preview_id,
            checksum=checksum,
            expires_at=expires_at,
            operation=request.operation,
            source_kind=request.source_kind,
            source_profile_id=request.source_profile_id,
            source_store_id=source_store_id,
            target_kind=request.target_kind,
            target_profile_id=request.target_profile_id,
            target_store_id=target_store_id,
            available_modes=available_modes,
            unavailable_modes=unavailable_modes,
            recommended_mode=recommended_mode,
            selected_mode=selected_mode,
            mode_warnings=mode_warnings,
            warnings=preview_warnings,
            limited_export=limited_export,
            blocked=blocked,
            block_reasons=block_reasons,
            same_store=same_store,
            same_store_copy=same_store_copy,
            requires_root_mapping=requires_root_mapping,
            ambiguous_session_ids=ambiguous_session_ids,
            distinct_source_roots=distinct_source_roots,
            workspace_diff=workspace_diff,
            archive_eligible=archive_eligible,
            archive_block_reasons=archive_block_reasons,
            empty_binding_only=empty_binding_only,
            items=preview_items,
        )

        # Store preview metadata + context hashes, keeping redactions separately so
        # worker & archive can faithfully re-verify source fingerprints.
        stored_preview = response.model_dump(mode="json")
        stored_preview["_internal"] = {
            "source_binding_id": source_binding_id,
            "source_project_id": effective_source_project_id,
            "filter_options": filter_options,
            "preview_target_bindings": preview_target_bindings,
            "proven_previous_copies": proven_previous_copies,
            "source_workspace_path": primary_source_cwd,
            "target_workspace_path": primary_target_cwd,
            "target_project_id": request.target_project_id,
        }
        for item_dict in stored_preview["items"]:
            item_dict["context_preview_text"] = None

        stored_redactions = {
            "redactions": {
                sid: [r.model_dump(mode="json") for r in rlist]
                for sid, rlist in request.redactions.items()
            },
            "redact_finding_ids": {
                sid: list(fids) for sid, fids in request.redact_finding_ids.items()
            },
        }

        # Phase 3: short DB write transaction
        begin_write(session)
        for snap_id, st_id, skind, ext_sid, sha, bsize, bref in snapshot_records:
            session.add(
                TranscriptSnapshot(
                    id=snap_id,
                    store_id=st_id,
                    source_kind=skind,
                    external_session_id=ext_sid,
                    schema_version="TranscriptV1",
                    content_sha256=sha,
                    byte_size=bsize,
                    blob_ref=bref,
                    retention_kind="temporary",
                    expires_at=current_now + TEMPORARY_SNAPSHOT_TTL_SECONDS,
                    deleted_at=None,
                    created_at=current_now,
                    updated_at=current_now,
                )
            )
        session.add(
            TransferPreview(
                id=preview_id,
                checksum=checksum,
                request_json=to_json(request.model_dump(mode="json")),
                preview_json=to_json(stored_preview),
                redactions_json=to_json(stored_redactions),
                expires_at=expires_at,
                consumed_by_job_id=None,
                created_at=current_now,
                updated_at=current_now,
            )
        )
        session.commit()

        logger.info(
            "transfer.preview_created preview_id=%s operation=%s source_store=%s target_store=%s "
            "items=%d blocked=%s checksum=%s",
            preview_id,
            request.operation,
            source_store_id,
            target_store_id,
            len(preview_items),
            blocked,
            checksum[:12],
        )
        return response
    finally:
        _close_quietly(source_adapter)
        _close_quietly(target_adapter)


def create_transfer(
    session: Session,
    request: TransferCreateRequest,
    *,
    now: float | None = None,
    data_dir: Path | None = None,
) -> TransferJobDetail:
    """Validate preview & idempotency key and enqueue a durable TransferJob + TransferItems."""
    current_now = utc_now() if now is None else now
    req_hash = content_hash(request.model_dump(mode="json", exclude={"idempotency_key"}))

    begin_write(session)

    existing_job = session.scalar(
        select(TransferJob).where(TransferJob.idempotency_key == request.idempotency_key)
    )
    if existing_job is not None:
        if existing_job.request_hash == req_hash:
            return _job_to_detail(session, existing_job, data_dir=data_dir)
        raise AppError(
            "idempotency_conflict",
            "Ключ повтора уже использован с другими параметрами.",
            409,
        )

    preview = session.get(TransferPreview, request.preview_id)
    if preview is None:
        raise AppError("preview_not_found", "Предпросмотр переноса не найден.", 404)
    if preview.expires_at < current_now:
        raise AppError(
            "preview_expired",
            "Срок действия предпросмотра истёк. Повторите предпросмотр.",
            410,
        )
    if preview.checksum != request.preview_checksum:
        raise AppError(
            "preview_checksum_mismatch",
            "Контрольная сумма предпросмотра не совпадает. Обновите предпросмотр.",
            409,
        )
    if preview.consumed_by_job_id is not None:
        raise AppError(
            "preview_already_consumed",
            "Этот предпросмотр уже использован для создания задания переноса.",
            409,
        )

    preview_data = json.loads(preview.preview_json)
    preview_req = json.loads(preview.request_json)
    redactions_data = json.loads(preview.redactions_json or "{}")
    internal = preview_data.get("_internal", {})

    operation = str(preview_data["operation"])
    available_modes: list[str] = list(preview_data.get("available_modes", []))
    unavailable_modes: dict[str, str] = dict(preview_data.get("unavailable_modes", {}))

    if operation.startswith("move_") and request.mode != "full_import":
        raise AppError(
            "move_requires_full_import",
            "Перенос с архивированием доступен только при полном импорте истории. "
            "Выберите «Продолжить в…», чтобы оставить оригинал активным.",
            422,
            {"operation": operation, "requested_mode": request.mode},
        )

    # NEVER silently downgrade user's chosen mode!
    if request.mode not in available_modes:
        reason = unavailable_modes.get(request.mode, "mode_not_verified")
        raise AppError(
            "mode_unavailable",
            f"Режим '{request.mode}' недоступен для выбранного назначения ({reason}).",
            422,
            {
                "requested_mode": request.mode,
                "available_modes": available_modes,
                "reason": reason,
            },
        )

    if preview_data.get("blocked"):
        reasons = list(preview_data.get("block_reasons", []))
        raise AppError(
            "transfer_blocked",
            "Перенос заблокирован: " + "; ".join(reasons),
            422,
            {"block_reasons": reasons},
        )

    if operation.startswith("move_") and not preview_data.get("archive_eligible"):
        archive_reasons = list(preview_data.get("archive_block_reasons", []))
        raise AppError(
            "move_not_eligible",
            "Перенос с архивированием недоступен для выбранного набора; "
            "используйте копирование или «Продолжить в…».",
            422,
            {"archive_block_reasons": archive_reasons},
        )

    if operation.startswith("move_"):
        src_kind = cast(SourceKind, preview_data["source_kind"])
        src_profile_id = preview_data.get("source_profile_id")
        dst_kind = cast(SourceKind, preview_data["target_kind"])
        dst_profile_id = preview_data.get("target_profile_id")
        if preview_data.get("limited_export"):
            archive_reasons = list(preview_data.get("archive_block_reasons", []))
            if "limited_export" not in archive_reasons:
                archive_reasons.append("limited_export")
            raise AppError(
                "move_not_eligible",
                "Перенос с архивированием недоступен при ограниченном экспорте истории "
                "(limited_export).",
                422,
                {"archive_block_reasons": archive_reasons},
            )
        if src_kind != "ide":
            live_src_caps = capabilities_for(session, src_kind, src_profile_id)
            if live_src_caps.get("concurrent_write_guard") != "verified":
                archive_reasons = list(preview_data.get("archive_block_reasons", []))
                if "source_lacks_concurrent_write_guard" not in archive_reasons:
                    archive_reasons.append("source_lacks_concurrent_write_guard")
                raise AppError(
                    "move_not_eligible",
                    "Перенос с архивированием недоступен: источник не поддерживает "
                    "защиту от конкурирующей записи; используйте копирование.",
                    422,
                    {"archive_block_reasons": archive_reasons},
                )
        if dst_kind != "ide":
            live_dst_caps = capabilities_for(session, dst_kind, dst_profile_id)
            if live_dst_caps.get("import_with_roles") != "verified":
                archive_reasons = list(preview_data.get("archive_block_reasons", []))
                if "target_import_with_roles_not_verified" not in archive_reasons:
                    archive_reasons.append("target_import_with_roles_not_verified")
                raise AppError(
                    "move_not_eligible",
                    "Перенос с архивированием недоступен: назначение не поддерживает "
                    "подтверждённый полный импорт (full_import).",
                    422,
                    {"archive_block_reasons": archive_reasons},
                )

    preview_items: list[dict[str, Any]] = list(preview_data.get("items", []))
    if (
        preview_data.get("empty_binding_only")
        and not preview_items
        and not request.confirm_empty_binding_only
    ):
        raise AppError(
            "empty_binding_confirmation_required",
            "Подтвердите перенос пустой привязки проекта без чатов.",
            422,
        )

    merged_root_mappings: dict[str, str] = dict(preview_req.get("root_mappings", {}))
    if request.root_mappings:
        merged_root_mappings.update(request.root_mappings)

    if preview_data.get("requires_root_mapping"):
        missing_roots: list[str] = []
        items_by_sid = {it["source_session_id"]: it for it in preview_items}
        for amb_sid in preview_data.get("ambiguous_session_ids", []):
            it = items_by_sid.get(amb_sid)
            src_cwd = it.get("source_cwd") if it else None
            if not _lookup_root_mapping(merged_root_mappings, amb_sid, src_cwd):
                missing_roots.append(amb_sid)
        if missing_roots:
            raise AppError(
                "root_mapping_required",
                "Для проекта с несколькими корнями нужно явно указать целевую папку "
                "для каждого чата.",
                422,
                {"ambiguous_session_ids": missing_roots},
            )

    job_id = new_id()
    job_options = {
        "include_tool_excerpts": bool(preview_req.get("include_tool_excerpts", False)),
        "include_attachments": bool(preview_req.get("include_attachments", False)),
        "max_context_chars": int(preview_req.get("max_context_chars", 24000)),
        "source_project_id": internal.get("source_project_id"),
        "filter_options": internal.get("filter_options", {}),
        "preview_target_bindings": internal.get("preview_target_bindings", {}),
        "proven_previous_copies": internal.get("proven_previous_copies", {}),
        "redactions": redactions_data.get("redactions", {}),
        "redact_finding_ids": redactions_data.get("redact_finding_ids", {}),
        "root_mappings": merged_root_mappings,
        "confirm_empty_binding_only": request.confirm_empty_binding_only,
        "preview_conflicts": {
            it["source_session_id"]: it.get("conflicts", []) for it in preview_items
        },
    }

    job = TransferJob(
        id=job_id,
        operation=preview_data["operation"],
        mode=request.mode,
        format_version="TranscriptV1",
        idempotency_key=request.idempotency_key,
        request_hash=req_hash,
        preview_id=preview.id,
        preview_checksum=preview.checksum,
        source_kind=preview_data["source_kind"],
        source_profile_id=preview_data.get("source_profile_id"),
        source_store_id=preview_data["source_store_id"],
        target_kind=preview_data["target_kind"],
        target_profile_id=preview_data.get("target_profile_id"),
        target_store_id=preview_data["target_store_id"],
        source_workspace_path=internal.get("source_workspace_path"),
        target_workspace_path=internal.get("target_workspace_path"),
        target_project_id=internal.get("target_project_id"),
        target_project_created=False,
        target_binding_id=None,
        source_binding_id=internal.get("source_binding_id"),
        source_binding_hidden=False,
        options_json=to_json(job_options),
        state="queued",
        state_version=1,
        lease_owner=None,
        lease_expires_at=None,
        owner_pid=None,
        owner_create_time=None,
        generation=0,
        cancel_requested=False,
        archive_confirmed_at=None,
        summary_json="{}",
        error_code=None,
        error_message=None,
        created_at=current_now,
        updated_at=current_now,
        finished_at=None,
    )
    session.add(job)
    session.flush()

    conflict_overrides = request.conflict_resolutions or {}
    for ordinal, it in enumerate(preview_items):
        sid = it["source_session_id"]
        item_src_cwd = it.get("source_cwd")
        mapped_cwd = _lookup_root_mapping(merged_root_mappings, sid, item_src_cwd)
        item_target_cwd = mapped_cwd or it.get("target_cwd") or item_src_cwd
        resolution = conflict_overrides.get(sid, it.get("conflict_resolution", "suffix"))
        session.add(
            TransferItem(
                id=new_id(),
                job_id=job_id,
                ordinal=ordinal,
                source_session_id=sid,
                source_title=it["title"],
                source_cwd=item_src_cwd,
                target_cwd=item_target_cwd,
                source_fingerprint=it["source_fingerprint"],
                source_version=it.get("source_version"),
                child_session_ids_json=to_json(it.get("child_session_ids", [])),
                snapshot_id=it.get("snapshot_id"),
                operation_marker=f"agide-tx-{new_id()[:16]}",
                mode=request.mode,
                conflict_resolution=resolution,
                target_title=it.get("target_title") or it["title"],
                target_session_id=None,
                draft_text_blob_ref=None,
                intent_recorded_at=None,
                state="pending",
                verification_state="pending",
                verification_json="{}",
                archive_state="none",
                archive_block_reason=None,
                archived_children_json="[]",
                losses_json=to_json(it.get("losses", [])),
                error_code=None,
                error_message=None,
                attempt_count=0,
                version=1,
                created_at=current_now,
                updated_at=current_now,
            )
        )

    preview.consumed_by_job_id = job_id
    preview.updated_at = current_now
    session.commit()

    logger.info(
        "transfer.job_created job_id=%s operation=%s mode=%s source_store=%s "
        "target_store=%s items=%d",
        job_id,
        job.operation,
        job.mode,
        job.source_store_id,
        job.target_store_id,
        len(preview_items),
    )
    return _job_to_detail(session, job, data_dir=data_dir)


def list_transfers(
    session: Session,
    *,
    limit: int = 50,
    state: str | None = None,
) -> list[TransferJobSummary]:
    page_limit = max(1, min(limit, 200))
    stmt = select(TransferJob)
    if state is not None:
        stmt = stmt.where(TransferJob.state == state)
    stmt = stmt.order_by(TransferJob.created_at.desc(), TransferJob.id.desc()).limit(page_limit)
    jobs = list(session.scalars(stmt).all())
    if not jobs:
        return []
    job_ids = [j.id for j in jobs]
    all_items = list(
        session.scalars(select(TransferItem).where(TransferItem.job_id.in_(job_ids))).all()
    )
    items_by_job: dict[str, list[TransferItem]] = {jid: [] for jid in job_ids}
    for item in all_items:
        items_by_job[item.job_id].append(item)
    return [_job_to_summary(job, items_by_job[job.id]) for job in jobs]


def get_transfer(
    session: Session,
    job_id: str,
    *,
    include_draft_text: bool = True,
    data_dir: Path | None = None,
) -> TransferJobDetail:
    job = session.get(TransferJob, job_id)
    if job is None:
        raise AppError("transfer_not_found", "Задание переноса не найдено.", 404)
    return _job_to_detail(session, job, include_draft_text=include_draft_text, data_dir=data_dir)


def _require_job_version(job: TransferJob | None, expected_version: int) -> TransferJob:
    if job is None:
        raise AppError("transfer_not_found", "Задание переноса не найдено.", 404)
    if job.state_version != expected_version:
        raise AppError(
            "version_conflict",
            "Задание переноса было изменено. Обновите состояние перед действием.",
            409,
            {"expected_version": expected_version, "actual_version": job.state_version},
        )
    return job


def _load_expected_messages_for_item(
    session: Session,
    job: TransferJob,
    item: TransferItem,
    blob_store: TransferBlobStore,
) -> list[CatalogImportMessage]:
    options = json.loads(job.options_json or "{}")
    include_tools = bool(options.get("include_tool_excerpts", False))
    include_atts = bool(options.get("include_attachments", False))
    max_chars = int(options.get("max_context_chars", 24000))

    if item.mode == "first_message_draft":
        return []

    if item.snapshot_id:
        snap = session.get(TranscriptSnapshot, item.snapshot_id)
        if snap is not None and snap.deleted_at is None:
            raw = blob_store.get_json(snap.blob_ref)
            transcript = TranscriptV1.model_validate(raw)
            if item.mode == "full_import":
                return transcript_to_import_messages(
                    transcript,
                    include_tool_excerpts=include_tools,
                    include_attachments=include_atts,
                )
            ctx_text, _, _ = build_context_handoff_package(
                transcript,
                max_chars=max_chars,
                include_tool_excerpts=include_tools,
                include_attachments_meta=include_atts,
                provenance_note=(
                    f"Saved in Agents IDE from {job.source_kind} ({job.source_store_id})"
                ),
            )
            return [CatalogImportMessage(role="user", text=ctx_text)]
    return []


def perform_transfer_action(
    session: Session,
    job_id: str,
    *,
    action: TransferAction,
    expected_version: int,
    draft_text: str | None = None,
    item_id: str | None = None,
    registry: CatalogAdapterRegistry | None = None,
    now: float | None = None,
    data_dir: Path | None = None,
) -> TransferJobDetail:
    """Execute an explicit version-checked user action on a TransferJob."""
    current_now = utc_now() if now is None else now
    resolved_data_dir = data_dir_for_session(session, data_dir)
    factory = session_factory_for(session)
    reg = registry or default_catalog_registry

    if action == "cancel":
        return _action_cancel(
            session,
            job_id,
            expected_version=expected_version,
            now=current_now,
            data_dir=resolved_data_dir,
        )
    if action == "retry_failed":
        return _action_retry_failed(
            session,
            job_id,
            expected_version=expected_version,
            now=current_now,
            data_dir=resolved_data_dir,
        )
    if action == "reconcile":
        return _action_reconcile(
            session,
            job_id,
            expected_version=expected_version,
            item_id=item_id,
            registry=reg,
            factory=factory,
            data_dir=resolved_data_dir,
            now=current_now,
        )
    if action == "send_draft":
        return _action_send_draft(
            session,
            job_id,
            expected_version=expected_version,
            draft_text=draft_text,
            item_id=item_id,
            registry=reg,
            factory=factory,
            data_dir=resolved_data_dir,
            now=current_now,
        )
    if action == "confirm_archive":
        return _action_confirm_archive(
            session,
            job_id,
            expected_version=expected_version,
            registry=reg,
            factory=factory,
            data_dir=resolved_data_dir,
            now=current_now,
        )
    if action == "restore_originals":
        return _action_restore_originals(
            session,
            job_id,
            expected_version=expected_version,
            registry=reg,
            factory=factory,
            data_dir=resolved_data_dir,
            now=current_now,
        )
    raise AppError("unsupported_action", f"Неизвестное действие переноса: {action}", 422)


def _action_cancel(
    session: Session,
    job_id: str,
    *,
    expected_version: int,
    now: float,
    data_dir: Path,
) -> TransferJobDetail:
    begin_write(session)
    job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    if job.state in {"completed", "cancelled", "restored"}:
        raise AppError("invalid_state", f"Нельзя отменить задание в состоянии '{job.state}'.", 409)
    items = list(session.scalars(select(TransferItem).where(TransferItem.job_id == job.id)).all())
    job.cancel_requested = True
    sending_draft_ids: list[str] = []
    for item in items:
        if item.state == "pending":
            item.state = "cancelled"
            item.updated_at = now
            item.version += 1
        elif item.state == "sending_draft":
            sending_draft_ids.append(item.id)
    has_live_bg_draft = _signal_background_draft_turns_for_items(sending_draft_ids)
    has_active_write = any(item.state == "writing" for item in items) or has_live_bg_draft
    if not has_active_write and (job.lease_owner is None or job.state != "running"):
        for item in items:
            if item.state == "sending_draft":
                item.state = "cancelled"
                item.updated_at = now
                item.version += 1
        job.state = "cancelled"
        job.finished_at = now
    job.state_version += 1
    job.updated_at = now
    session.commit()
    logger.info("transfer.cancelled job_id=%s state=%s", job.id, job.state)
    return _job_to_detail(session, job, data_dir=data_dir)


def _action_retry_failed(
    session: Session,
    job_id: str,
    *,
    expected_version: int,
    now: float,
    data_dir: Path,
) -> TransferJobDetail:
    begin_write(session)
    job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    if job.state == "running":
        raise AppError(
            "job_running", "Задание выполняется; дождитесь завершения перед повтором.", 409
        )
    items = list(session.scalars(select(TransferItem).where(TransferItem.job_id == job.id)).all())
    failed_items = [item for item in items if item.state == "failed"]
    if not failed_items:
        raise AppError("nothing_to_retry", "Нет строк с ошибкой для повторного запуска.", 409)

    for item in failed_items:
        item.state = "pending"
        item.verification_state = "pending"
        item.intent_recorded_at = None
        item.error_code = None
        item.error_message = None
        item.updated_at = now
        item.version += 1

    job.state = "queued"
    job.cancel_requested = False
    job.error_code = None
    job.error_message = None
    job.finished_at = None
    job.state_version += 1
    job.updated_at = now
    session.commit()
    logger.info("transfer.retry_failed job_id=%s retried=%d", job.id, len(failed_items))
    return _job_to_detail(session, job, data_dir=data_dir)


def _action_reconcile(
    session: Session,
    job_id: str,
    *,
    expected_version: int,
    item_id: str | None,
    registry: CatalogAdapterRegistry,
    factory: sessionmaker[Session],
    data_dir: Path,
    now: float,
) -> TransferJobDetail:
    # Phase 1: read job, target profile, and items needing reconciliation
    job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    items = list(
        session.scalars(
            select(TransferItem)
            .where(TransferItem.job_id == job.id)
            .order_by(TransferItem.ordinal.asc())
        ).all()
    )
    target_items: list[TransferItem] = []
    for item in items:
        if item_id is not None and item.id != item_id:
            continue
        if item.state == "needs_reconciliation":
            target_items.append(item)
        elif item.state == "sending_draft":
            if _has_live_background_draft_turn(item.id):
                raise AppError(
                    "draft_turn_in_progress",
                    "Отправка черновика ещё выполняется в фоне; дождитесь завершения или "
                    "отмените задание.",
                    409,
                    {"item_id": item.id},
                )
            target_items.append(item)
    if not target_items:
        raise AppError("nothing_to_reconcile", "Нет строк, требующих сверки с получателем.", 409)

    target_profile = resolve_profile(
        session, cast(SourceKind, job.target_kind), job.target_profile_id
    )
    blob_store = TransferBlobStore.for_data_dir(data_dir)

    item_plans: list[
        tuple[
            str,
            str,
            str | None,
            str | None,
            TransferMode,
            str | None,
            list[CatalogImportMessage],
            str | None,
            dict[str, Any],
            str | None,
            str | None,
        ]
    ] = []
    for item in target_items:
        expected_msgs = _load_expected_messages_for_item(session, job, item, blob_store)
        existing_ver: dict[str, Any] = {}
        with contextlib.suppress(ValueError, TypeError):
            parsed_ver = json.loads(item.verification_json or "{}")
            if isinstance(parsed_ver, dict):
                existing_ver = parsed_ver
        expected_draft_sha: str | None = (
            str(existing_ver["draft_text_sha256"])
            if isinstance(existing_ver.get("draft_text_sha256"), str)
            and existing_ver["draft_text_sha256"]
            else None
        )
        if expected_draft_sha is None and item.draft_text_blob_ref:
            with contextlib.suppress(AppError, UnicodeDecodeError):
                raw_draft = blob_store.get_bytes(item.draft_text_blob_ref).decode("utf-8")
                expected_draft_sha = hashlib.sha256(
                    normalize_text(raw_draft).encode("utf-8")
                ).hexdigest()
        item_plans.append(
            (
                item.id,
                item.operation_marker,
                item.target_cwd,
                item.target_title,
                cast(TransferMode, item.mode),
                item.draft_text_blob_ref,
                expected_msgs,
                item.target_session_id,
                existing_ver,
                expected_draft_sha,
                item.snapshot_id,
            )
        )

    target_kind = cast(SourceKind, job.target_kind)
    target_store_id = job.target_store_id
    target_workspace_path = job.target_workspace_path
    source_kind = job.source_kind
    source_store_id = job.source_store_id

    reconcile_workspace_path = (
        next((plan[2] for plan in item_plans if plan[2]), None) or target_workspace_path
    )
    if target_profile is not None:
        session.expunge(target_profile)
    # Release SQLite tx before external calls!
    session.rollback()

    target_adapter: HarnessCatalogAdapter | None = None
    reconcile_outcomes: list[tuple[str, str, dict[str, Any]]] = []
    try:
        target_adapter = open_catalog_adapter(
            registry,
            kind=target_kind,
            profile=target_profile,
            session_factory=factory,
            data_dir=data_dir,
            workspace_path=reconcile_workspace_path,
        )
        for (
            tid,
            marker,
            t_cwd,
            t_title,
            t_mode,
            draft_ref,
            expected_msgs,
            known_target_sid,
            existing_ver,
            expected_draft_sha,
            snap_id,
        ) in item_plans:
            # Phase 1 — Draft send reconciliation (known target_session_id):
            # NEVER call find_by_marker and NEVER reset to pending (would create a 2nd chat!).
            is_draft_send_reconcile = bool(known_target_sid) and (
                t_mode == "first_message_draft"
                or existing_ver.get("reconcile_phase") == "draft_send"
            )
            if is_draft_send_reconcile and known_target_sid is not None:
                try:
                    live_sess, live_msgs, _ = target_adapter.read_all_messages(known_target_sid)
                    activity = target_adapter.check_activity(known_target_sid)
                except CatalogNotFoundError:
                    reconcile_outcomes.append(
                        (
                            tid,
                            "still_uncertain",
                            {
                                "error_code": "target_session_not_found",
                                "target_session_id": known_target_sid,
                                "draft_delivery_status": "session_not_found",
                            },
                        )
                    )
                    continue
                except (CatalogError, AppError, OSError, TimeoutError, httpx.HTTPError) as exc:
                    err_code = exc.code if isinstance(exc, AppError) else "reconcile_lookup_failed"
                    reconcile_outcomes.append(
                        (
                            tid,
                            "still_uncertain",
                            {
                                "error_code": err_code,
                                "target_session_id": known_target_sid,
                                "draft_delivery_status": "unreachable",
                            },
                        )
                    )
                    continue

                matched_user_idx: int | None = None
                if expected_draft_sha:
                    for idx, msg in enumerate(live_msgs):
                        if msg.role != "user":
                            continue
                        msg_sha = hashlib.sha256(
                            normalize_text(msg.text).encode("utf-8")
                        ).hexdigest()
                        if msg_sha == expected_draft_sha:
                            matched_user_idx = idx
                            break

                if matched_user_idx is not None:
                    has_assistant_reply = any(
                        m.role == "assistant" for m in live_msgs[matched_user_idx + 1 :]
                    )
                    is_idle_clean = (
                        activity.known and not activity.active and not activity.has_open_approval
                    )
                    if has_assistant_reply or is_idle_clean:
                        reconcile_outcomes.append(
                            (
                                tid,
                                "draft_send_verified",
                                {
                                    "target_session_id": known_target_sid,
                                    "target_title": live_sess.title or t_title or "",
                                    "target_project_id": live_sess.external_project_id,
                                    "target_cwd": live_sess.cwd or t_cwd,
                                    "actual_count": len(live_msgs),
                                    "has_assistant_reply": has_assistant_reply,
                                    "draft_reconciled": True,
                                    "saved_snapshot_id": snap_id,
                                },
                            )
                        )
                    else:
                        reconcile_outcomes.append(
                            (
                                tid,
                                "draft_delivered_awaiting_reply",
                                {
                                    "target_session_id": known_target_sid,
                                    "actual_count": len(live_msgs),
                                    "draft_delivery_status": "delivered_awaiting_reply",
                                },
                            )
                        )
                else:
                    if (
                        activity.known
                        and not activity.active
                        and not activity.has_open_approval
                        and not live_sess.archived
                    ):
                        reconcile_outcomes.append(
                            (
                                tid,
                                "draft_not_delivered_retry_ready",
                                {
                                    "target_session_id": known_target_sid,
                                    "actual_count": len(live_msgs),
                                    "draft_delivery_status": "not_delivered",
                                },
                            )
                        )
                    else:
                        reconcile_outcomes.append(
                            (
                                tid,
                                "still_uncertain",
                                {
                                    "target_session_id": known_target_sid,
                                    "actual_count": len(live_msgs),
                                    "draft_delivery_status": (
                                        "active_or_unknown"
                                        if not live_sess.archived
                                        else "session_archived"
                                    ),
                                },
                            )
                        )
                continue

            # Phase 2 — Session creation reconciliation (target_session_id is not yet known)
            try:
                found = target_adapter.find_by_marker(marker=marker, cwd=t_cwd, title=t_title)
            except (CatalogError, AppError, OSError) as exc:
                err_code = exc.code if isinstance(exc, AppError) else "reconcile_lookup_failed"
                reconcile_outcomes.append((tid, "still_uncertain", {"error_code": err_code}))
                continue

            if found is None:
                if target_kind == "antigravity":
                    reconcile_outcomes.append(
                        (
                            tid,
                            "still_uncertain",
                            {
                                "error_code": "antigravity_marker_unsupported",
                                "reconcile_reason": "creation_marker_absent",
                            },
                        )
                    )
                else:
                    reconcile_outcomes.append((tid, "not_found_safe_retry", {}))
                continue

            try:
                ver = target_adapter.verify_session(
                    session_id=found.external_session_id,
                    expected_cwd=t_cwd,
                    expected_messages=expected_msgs,
                    mode=t_mode,
                )
            except (CatalogError, AppError, OSError) as exc:
                err_code = exc.code if isinstance(exc, AppError) else "reconcile_verify_failed"
                reconcile_outcomes.append(
                    (
                        tid,
                        "still_uncertain",
                        {"error_code": err_code, "target_session_id": found.external_session_id},
                    )
                )
                continue

            if ver.passed and ver.checked_via_separate_connection:
                reconcile_outcomes.append(
                    (
                        tid,
                        "verified_draft"
                        if (t_mode == "first_message_draft" and draft_ref)
                        else "verified",
                        {
                            "target_session_id": found.external_session_id,
                            "target_title": found.title,
                            "target_project_id": found.external_project_id,
                            "target_cwd": found.cwd or t_cwd,
                            "actual_count": ver.actual_count,
                            "expected_count": ver.expected_count,
                            "visible_in_listing": ver.visible_in_listing,
                            "checked_via_separate_connection": ver.checked_via_separate_connection,
                        },
                    )
                )
            else:
                reconcile_outcomes.append(
                    (
                        tid,
                        "verification_failed",
                        {
                            "target_session_id": found.external_session_id,
                            "mismatches": ver.mismatches,
                            "actual_count": ver.actual_count,
                            "expected_count": ver.expected_count,
                        },
                    )
                )
    finally:
        _close_quietly(target_adapter)

    # Phase 3: short write tx applying reconciliation results
    begin_write(session)
    job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    all_items = list(
        session.scalars(select(TransferItem).where(TransferItem.job_id == job.id)).all()
    )
    items_by_id = {it.id: it for it in all_items}
    requeued = False

    for tid, outcome, info in reconcile_outcomes:
        db_item = items_by_id.get(tid)
        if db_item is None:
            continue
        merged_ver: dict[str, Any] = {}
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(db_item.verification_json or "{}")
            if isinstance(parsed, dict):
                merged_ver = parsed

        if outcome == "draft_send_verified":
            merged_ver.update(
                {
                    "reconciled": True,
                    "draft_reconciled": True,
                    "draft_sent": True,
                    "draft_delivery_status": "completed",
                    "actual_count": info["actual_count"],
                    "has_assistant_reply": info["has_assistant_reply"],
                    "reconciled_at": now,
                }
            )
            db_item.state = "verified"
            db_item.verification_state = "passed"
            db_item.verification_json = to_json(merged_ver)
            db_item.error_code = None
            db_item.error_message = None
            db_item.updated_at = now
            db_item.version += 1
            upsert_session_index_provenance(
                session,
                store_id=target_store_id,
                harness_kind=target_kind,
                external_session_id=info["target_session_id"],
                external_project_id=info.get("target_project_id") or job.target_project_id,
                cwd=info.get("target_cwd") or db_item.target_cwd,
                title=info.get("target_title") or db_item.target_title or db_item.source_title,
                message_count=info["actual_count"],
                provenance={
                    "transfer_job_id": job.id,
                    "source_kind": source_kind,
                    "source_store_id": source_store_id,
                    "source_session_id": db_item.source_session_id,
                    "source_fingerprint": db_item.source_fingerprint,
                    "saved_snapshot_id": info.get("saved_snapshot_id") or db_item.snapshot_id,
                    "mode": db_item.mode,
                    "hidden_until_first_turn": False,
                    "draft_reconciled": True,
                    "reconciled": True,
                },
                now=now,
            )
        elif outcome == "draft_delivered_awaiting_reply":
            merged_ver.update(
                {
                    "draft_delivery_status": "delivered_awaiting_reply",
                    "actual_count": info["actual_count"],
                    "reconciled_at": now,
                }
            )
            db_item.state = "needs_reconciliation"
            db_item.verification_json = to_json(merged_ver)
            db_item.error_code = "draft_delivered_awaiting_reply"
            db_item.error_message = (
                "Черновик доставлен в целевой чат, но ответ модели ещё не завершён; "
                "дождитесь завершения и повторите сверку."
            )
            db_item.updated_at = now
            db_item.version += 1
        elif outcome == "draft_not_delivered_retry_ready":
            merged_ver.update(
                {
                    "draft_delivery_status": "not_delivered",
                    "actual_count": info["actual_count"],
                    "reconciled_at": now,
                }
            )
            # Keep the EXACT SAME target_session_id so user can resend without creating a 2nd chat!
            db_item.state = "draft_ready"
            db_item.verification_state = "passed"
            db_item.verification_json = to_json(merged_ver)
            db_item.error_code = None
            db_item.error_message = None
            db_item.updated_at = now
            db_item.version += 1
        elif outcome in ("verified", "verified_draft"):
            db_item.state = "draft_ready" if outcome == "verified_draft" else "verified"
            db_item.verification_state = "passed"
            db_item.target_session_id = info["target_session_id"]
            db_item.target_title = info["target_title"]
            merged_ver.update(
                {
                    "reconciled": True,
                    "actual_count": info["actual_count"],
                    "expected_count": info["expected_count"],
                    "visible_in_listing": info["visible_in_listing"],
                    "checked_via_separate_connection": info["checked_via_separate_connection"],
                }
            )
            db_item.verification_json = to_json(merged_ver)
            db_item.error_code = None
            db_item.error_message = None
            db_item.updated_at = now
            db_item.version += 1
            upsert_session_index_provenance(
                session,
                store_id=target_store_id,
                harness_kind=target_kind,
                external_session_id=info["target_session_id"],
                external_project_id=info.get("target_project_id"),
                cwd=info.get("target_cwd"),
                title=info["target_title"],
                message_count=info["actual_count"],
                provenance={
                    "transfer_job_id": job.id,
                    "source_kind": source_kind,
                    "source_store_id": source_store_id,
                    "source_session_id": db_item.source_session_id,
                    "source_fingerprint": db_item.source_fingerprint,
                    "mode": db_item.mode,
                    "reconciled": True,
                },
                now=now,
            )
        elif outcome == "not_found_safe_retry":
            db_item.state = "pending"
            db_item.verification_state = "pending"
            db_item.intent_recorded_at = None
            db_item.error_code = None
            db_item.error_message = None
            db_item.updated_at = now
            db_item.version += 1
            requeued = True
        elif outcome == "verification_failed":
            db_item.verification_state = "failed"
            db_item.target_session_id = info.get("target_session_id")
            merged_ver.update(info)
            db_item.verification_json = to_json(merged_ver)
            db_item.error_code = "reconciliation_verification_failed"
            db_item.error_message = "Найденная копия не прошла проверку содержимого."
            db_item.updated_at = now
            db_item.version += 1
        else:
            merged_ver.update(info)
            db_item.verification_json = to_json(merged_ver)
            db_item.updated_at = now

    if requeued:
        job.state = "queued"
        job.finished_at = None
        job.error_code = None
        job.error_message = None
    else:
        job.state = compute_job_state(job, all_items)
        if job.state in {"completed", "failed", "partial_failure", "cancelled"}:
            job.finished_at = now
        if job.state in {"completed", "draft_ready", "awaiting_archive_confirmation"}:
            job.error_code = None
            job.error_message = None
    job.state_version += 1
    job.updated_at = now
    session.commit()

    logger.info(
        "transfer.reconciled job_id=%s count=%d state=%s",
        job.id,
        len(reconcile_outcomes),
        job.state,
    )
    return _job_to_detail(session, job, data_dir=data_dir)


def _apply_draft_turn_outcome(
    session: Session,
    *,
    final_job: TransferJob,
    db_item: TransferItem,
    turn_res: CatalogTurnResult,
    target_kind: SourceKind,
    target_store_id: str,
    target_session_id: str,
    target_cwd: str | None,
    target_title: str,
    source_kind: str,
    source_store_id: str,
    source_session_id: str,
    source_fingerprint: str,
    snapshot_id: str | None,
    draft_send_attempt_id: str,
    draft_text_sha256: str,
    text_sha: str,
    text_len: int,
    sent_at: float,
    done_now: float,
) -> None:
    """Apply the outcome of a draft turn to TransferItem and TransferJob inside begin_write."""
    normalized_status = (turn_res.status or "").strip().lower()
    is_completed = normalized_status == "completed" or (
        target_kind == "ide" and normalized_status == "recorded"
    )
    is_in_progress = normalized_status in {"running", "accepted", "queued", "in_progress"}
    is_permission_denied = normalized_status == "permission_denied"
    is_interrupted = any(
        isinstance(ev, dict)
        and ev.get("type") == "turn.failed"
        and ev.get("reason") == "interrupted"
        for ev in (turn_res.events or ())
    )
    is_ambiguous_transport = (
        not is_completed
        and not is_in_progress
        and not is_permission_denied
        and not is_interrupted
        and any(
            isinstance(ev, dict)
            and ev.get("type") == "turn.failed"
            and (
                ev.get("reason") == "turn_wait_timeout"
                or (
                    ev.get("error_code") is None
                    and ev.get("error_type")
                    in {
                        "AcpError",
                        "AcpTransportError",
                        "AcpClosedError",
                        "AcpTimeoutError",
                        "TimeoutError",
                        "ConnectionError",
                        "BrokenPipeError",
                        "EOFError",
                        "OSError",
                    }
                )
            )
            for ev in (turn_res.events or ())
        )
    )

    post_ver: dict[str, Any] = {}
    with contextlib.suppress(ValueError, TypeError):
        parsed_post = json.loads(db_item.verification_json or "{}")
        if isinstance(parsed_post, dict):
            post_ver = parsed_post

    if is_completed:
        post_ver.update(
            {
                "reconcile_phase": "draft_send",
                "draft_send_attempt_id": draft_send_attempt_id,
                "draft_text_sha256": draft_text_sha256,
                "draft_sent_at": sent_at,
                "draft_sent": True,
                "turn_id": turn_res.turn_id,
                "draft_turn_id": turn_res.turn_id,
                "status": turn_res.status,
                "sent_at": done_now,
                "draft_sha256": text_sha,
                "draft_chars": text_len,
            }
        )
        db_item.state = "verified"
        db_item.verification_state = "passed"
        db_item.verification_json = to_json(post_ver)
        db_item.error_code = None
        db_item.error_message = None
        db_item.updated_at = done_now
        db_item.version += 1

        upsert_session_index_provenance(
            session,
            store_id=target_store_id,
            harness_kind=target_kind,
            external_session_id=target_session_id,
            external_project_id=final_job.target_project_id,
            cwd=target_cwd,
            title=target_title,
            message_count=1,
            provenance={
                "transfer_job_id": final_job.id,
                "source_kind": source_kind,
                "source_store_id": source_store_id,
                "source_session_id": source_session_id,
                "source_fingerprint": source_fingerprint,
                "saved_snapshot_id": snapshot_id,
                "mode": "first_message_draft",
                "hidden_until_first_turn": False,
                "draft_sent_turn_id": turn_res.turn_id,
            },
            now=done_now,
        )

        all_items = list(
            session.scalars(select(TransferItem).where(TransferItem.job_id == final_job.id)).all()
        )
        final_job.state = compute_job_state(final_job, all_items)
        if final_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
            final_job.finished_at = done_now
        if not any(it.state in {"failed", "needs_reconciliation"} for it in all_items):
            final_job.error_code = None
            final_job.error_message = None
    elif is_interrupted and final_job.cancel_requested:
        post_ver.update(
            {
                "reconcile_phase": "draft_send",
                "draft_send_attempt_id": draft_send_attempt_id,
                "draft_text_sha256": draft_text_sha256,
                "draft_sent_at": sent_at,
                "draft_turn_id": turn_res.turn_id,
                "turn_id": turn_res.turn_id,
                "status": "cancelled",
            }
        )
        db_item.state = "cancelled"
        db_item.verification_state = "failed"
        db_item.verification_json = to_json(post_ver)
        db_item.error_code = "draft_turn_cancelled"
        db_item.error_message = "Отправка черновика отменена пользователем."
        db_item.updated_at = done_now
        db_item.version += 1

        all_items = list(
            session.scalars(select(TransferItem).where(TransferItem.job_id == final_job.id)).all()
        )
        final_job.state = compute_job_state(final_job, all_items)
        if final_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
            final_job.finished_at = done_now
        final_job.error_code = db_item.error_code
        final_job.error_message = db_item.error_message
    elif is_in_progress or is_ambiguous_transport:
        post_ver.update(
            {
                "reconcile_phase": "draft_send",
                "draft_send_attempt_id": draft_send_attempt_id,
                "draft_text_sha256": draft_text_sha256,
                "draft_sent_at": sent_at,
                "draft_turn_id": turn_res.turn_id,
                "turn_id": turn_res.turn_id,
                "status": turn_res.status,
                "draft_delivery_status": (
                    "in_progress" if is_in_progress else "transport_uncertain"
                ),
            }
        )
        db_item.state = "needs_reconciliation"
        db_item.verification_state = "pending"
        db_item.verification_json = to_json(post_ver)
        db_item.error_code = (
            "draft_turn_in_progress" if is_in_progress else "draft_send_transport_error"
        )
        db_item.error_message = (
            f"Ход черновика ещё выполняется ({turn_res.status}); "
            "сверьте состояние целевого чата после завершения."
            if is_in_progress
            else (
                "Результат отправки черновика не подтверждён из-за обрыва связи; "
                "сверьте состояние целевого чата перед повтором."
            )
        )
        db_item.updated_at = done_now
        db_item.version += 1

        all_items = list(
            session.scalars(select(TransferItem).where(TransferItem.job_id == final_job.id)).all()
        )
        final_job.state = compute_job_state(final_job, all_items)
        if final_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
            final_job.finished_at = done_now
        final_job.error_code = db_item.error_code
        final_job.error_message = db_item.error_message
    elif is_permission_denied:
        post_ver.update(
            {
                "reconcile_phase": "draft_send",
                "draft_send_attempt_id": draft_send_attempt_id,
                "draft_text_sha256": draft_text_sha256,
                "draft_sent_at": sent_at,
                "draft_turn_id": turn_res.turn_id,
                "turn_id": turn_res.turn_id,
                "status": turn_res.status,
            }
        )
        db_item.state = "failed"
        db_item.verification_state = "failed"
        db_item.verification_json = to_json(post_ver)
        db_item.error_code = "draft_turn_permission_denied"
        db_item.error_message = (
            "Отправка черновика прервана: клиент отклонил запрос разрешения на инструмент."
        )
        db_item.updated_at = done_now
        db_item.version += 1

        all_items = list(
            session.scalars(select(TransferItem).where(TransferItem.job_id == final_job.id)).all()
        )
        final_job.state = compute_job_state(final_job, all_items)
        final_job.error_code = db_item.error_code
        final_job.error_message = db_item.error_message
        if final_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
            final_job.finished_at = done_now
    else:
        post_ver.update(
            {
                "reconcile_phase": "draft_send",
                "draft_send_attempt_id": draft_send_attempt_id,
                "draft_text_sha256": draft_text_sha256,
                "draft_sent_at": sent_at,
                "draft_turn_id": turn_res.turn_id,
                "turn_id": turn_res.turn_id,
                "status": turn_res.status,
            }
        )
        db_item.state = "failed"
        db_item.verification_state = "failed"
        db_item.verification_json = to_json(post_ver)
        db_item.error_code = "draft_turn_failed"
        db_item.error_message = (
            f"Отправка черновика завершилась ошибкой (статус: {turn_res.status})."
        )
        db_item.updated_at = done_now
        db_item.version += 1

        all_items = list(
            session.scalars(select(TransferItem).where(TransferItem.job_id == final_job.id)).all()
        )
        final_job.state = compute_job_state(final_job, all_items)
        final_job.error_code = "draft_turn_failed"
        final_job.error_message = db_item.error_message
        if final_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
            final_job.finished_at = done_now

    final_job.state_version += 1
    final_job.updated_at = done_now


def _drive_transfer_draft_turn_in_background(
    *,
    job_id: str,
    target_item_id: str,
    target_adapter: _BackgroundTurnAdapter,
    factory: sessionmaker[Session],
    target_kind: SourceKind,
    target_store_id: str,
    target_session_id: str,
    target_cwd: str | None,
    target_title: str,
    source_kind: str,
    source_store_id: str,
    source_session_id: str,
    source_fingerprint: str,
    snapshot_id: str | None,
    turn_id: str,
    baseline_ids: set[str],
    baseline_idle: Any,
    draft_send_attempt_id: str,
    draft_text_sha256: str,
    text_sha: str,
    text_len: int,
    sent_at: float,
    stop_event: threading.Event,
    lease_owner: str,
) -> None:
    """Keep a background-turn target adapter alive until draft completion or explicit cancel."""
    heartbeat_stop = threading.Event()
    lease_cleared = False

    def _renew_draft_lease_loop() -> None:
        interval = max(0.05, _DRAFT_LEASE_HEARTBEAT_SECONDS)
        while not heartbeat_stop.wait(timeout=interval):
            try:
                renew_now = utc_now()
                with factory() as hb_db:
                    begin_write(hb_db, cancel=heartbeat_stop)
                    hb_job = hb_db.get(TransferJob, job_id)
                    if (
                        hb_job is None
                        or hb_job.state != "running"
                        or hb_job.lease_owner != lease_owner
                    ):
                        hb_db.rollback()
                        return
                    hb_job.lease_expires_at = max(
                        hb_job.lease_expires_at or 0.0, renew_now + _DRAFT_LEASE_SECONDS
                    )
                    hb_db.commit()
            except BaseException:
                if heartbeat_stop.is_set():
                    return

    heartbeat_thread = threading.Thread(
        target=_renew_draft_lease_loop,
        name=f"transfer-draft-hb-{turn_id[:12]}",
        daemon=True,
    )
    heartbeat_thread.start()

    try:
        if isinstance(target_adapter, AntigravityCliCatalogAdapter):
            final_turn = target_adapter.wait_for_turn_completion(
                session_id=target_session_id,
                turn_id=turn_id,
                baseline_ids=baseline_ids,
                baseline_idle=baseline_idle,
                timeout=_DRAFT_BACKGROUND_MAX_WAIT_SECONDS,
                stop_event=stop_event,
                fail_on_timeout=_DRAFT_BACKGROUND_MAX_WAIT_SECONDS is not None,
            )
        elif isinstance(target_adapter, OpenCodeCatalogAdapter):
            final_turn = target_adapter.wait_for_turn_completion(
                session_id=target_session_id,
                turn_id=turn_id,
                baseline_ids=baseline_ids,
                baseline_idle=baseline_idle,
                timeout=(
                    _DRAFT_BACKGROUND_MAX_WAIT_SECONDS
                    if _DRAFT_BACKGROUND_MAX_WAIT_SECONDS is not None
                    else 3600.0
                ),
                stop_event=stop_event,
                fail_on_timeout=False,
            )
        else:
            final_turn = target_adapter.wait_for_turn_completion(
                session_id=target_session_id,
                turn_id=turn_id,
                baseline_ids=baseline_ids,
                baseline_idle=baseline_idle,
                timeout=(
                    _DRAFT_BACKGROUND_MAX_WAIT_SECONDS
                    if _DRAFT_BACKGROUND_MAX_WAIT_SECONDS is not None
                    else 3600.0
                ),
                stop_event=stop_event,
            )

        heartbeat_stop.set()
        done_now = utc_now()
        with factory() as bg_db:
            begin_write(bg_db)
            db_job = bg_db.get(TransferJob, job_id)
            db_item = bg_db.get(TransferItem, target_item_id)
            if db_job is not None and db_item is not None and db_item.state == "sending_draft":
                _apply_draft_turn_outcome(
                    bg_db,
                    final_job=db_job,
                    db_item=db_item,
                    turn_res=final_turn,
                    target_kind=target_kind,
                    target_store_id=target_store_id,
                    target_session_id=target_session_id,
                    target_cwd=target_cwd,
                    target_title=target_title,
                    source_kind=source_kind,
                    source_store_id=source_store_id,
                    source_session_id=source_session_id,
                    source_fingerprint=source_fingerprint,
                    snapshot_id=snapshot_id,
                    draft_send_attempt_id=draft_send_attempt_id,
                    draft_text_sha256=draft_text_sha256,
                    text_sha=text_sha,
                    text_len=text_len,
                    sent_at=sent_at,
                    done_now=done_now,
                )
                _release_draft_lease_if_idle(
                    bg_db, db_job, expected_owner=lease_owner, now=done_now
                )
                bg_db.commit()
                lease_cleared = True
                logger.info(
                    "transfer.draft_background_finished job_id=%s item_id=%s "
                    "target_session_id=%s status=%s state=%s sha256=%s",
                    job_id,
                    target_item_id,
                    target_session_id,
                    final_turn.status,
                    db_item.state,
                    text_sha[:12],
                )
            elif db_job is not None and _release_draft_lease_if_idle(
                bg_db, db_job, expected_owner=lease_owner, now=done_now
            ):
                bg_db.commit()
                lease_cleared = True
            else:
                bg_db.rollback()
                lease_cleared = True
    except BaseException as exc:
        heartbeat_stop.set()
        fail_now = utc_now()
        err_msg = (
            f"Сбой связи при фоновой отправке черновика ({type(exc).__name__}); "
            "сверьте состояние целевого чата перед повтором."
        )
        with contextlib.suppress(Exception), factory() as bg_db:
            begin_write(bg_db)
            db_job = bg_db.get(TransferJob, job_id)
            db_item = bg_db.get(TransferItem, target_item_id)
            if db_job is not None and db_item is not None and db_item.state == "sending_draft":
                db_item.state = "needs_reconciliation"
                db_item.verification_state = "pending"
                db_item.error_code = (
                    exc.code if isinstance(exc, AppError) else "draft_send_transport_error"
                )
                db_item.error_message = err_msg
                db_item.updated_at = fail_now
                db_item.version += 1
                all_items = list(
                    bg_db.scalars(
                        select(TransferItem).where(TransferItem.job_id == db_job.id)
                    ).all()
                )
                db_job.state = compute_job_state(db_job, all_items)
                if db_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
                    db_job.finished_at = fail_now
                db_job.error_code = db_item.error_code
                db_job.error_message = err_msg
                db_job.state_version += 1
                db_job.updated_at = fail_now
                _release_draft_lease_if_idle(
                    bg_db, db_job, expected_owner=lease_owner, now=fail_now
                )
                bg_db.commit()
                lease_cleared = True
            elif db_job is not None and _release_draft_lease_if_idle(
                bg_db, db_job, expected_owner=lease_owner, now=fail_now
            ):
                bg_db.commit()
                lease_cleared = True
            else:
                bg_db.rollback()
                lease_cleared = True
        logger.warning(
            "transfer.draft_background_failed job_id=%s item_id=%s error_type=%s",
            job_id,
            target_item_id,
            type(exc).__name__,
        )
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=2.0)
        if not lease_cleared:
            with contextlib.suppress(Exception), factory() as cleanup_db:
                begin_write(cleanup_db)
                cleanup_job = cleanup_db.get(TransferJob, job_id)
                if cleanup_job is not None and _release_draft_lease_if_idle(
                    cleanup_db, cleanup_job, expected_owner=lease_owner
                ):
                    cleanup_db.commit()
                else:
                    cleanup_db.rollback()
        with contextlib.suppress(Exception):
            target_adapter.close()
        current = threading.current_thread()
        with _background_draft_lock:
            entry = _background_draft_turns.get(target_item_id)
            if entry is not None and entry[0] is current:
                _background_draft_turns.pop(target_item_id, None)


def _action_send_draft(
    session: Session,
    job_id: str,
    *,
    expected_version: int,
    draft_text: str | None,
    item_id: str | None,
    registry: CatalogAdapterRegistry,
    factory: sessionmaker[Session],
    data_dir: Path,
    now: float,
) -> TransferJobDetail:
    # Phase 1: Atomically claim draft INSIDE begin_write BEFORE any external send_turn call!
    begin_write(session)
    session.expire_all()
    job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    items = list(
        session.scalars(
            select(TransferItem)
            .where(TransferItem.job_id == job.id)
            .order_by(TransferItem.ordinal.asc())
        ).all()
    )
    if item_id is not None:
        target_item = next((it for it in items if it.id == item_id), None)
        if target_item is None:
            raise AppError("draft_item_not_found", "Указанная строка черновика не найдена.", 404)
        if target_item.state != "draft_ready":
            raise AppError(
                "invalid_draft_state",
                f"Нельзя отправить черновик в состоянии '{target_item.state}'.",
                409,
                {"item_id": target_item.id, "state": target_item.state},
            )
    else:
        draft_items = [it for it in items if it.state == "draft_ready"]
        if len(draft_items) == 0:
            if any(
                it.state in {"sending_draft", "verified", "needs_reconciliation"} for it in items
            ):
                raise AppError(
                    "invalid_draft_state",
                    "Черновик уже отправляется или был отправлен.",
                    409,
                )
            raise AppError("draft_item_not_found", "Строка черновика не найдена.", 404)
        if len(draft_items) != 1:
            raise AppError(
                "draft_item_ambiguous",
                "Укажите item_id для отправки конкретного черновика.",
                422,
            )
        target_item = draft_items[0]

    if not target_item.target_session_id:
        raise AppError("target_session_missing", "У черновика отсутствует целевая сессия.", 409)

    blob_store = TransferBlobStore.for_data_dir(data_dir)
    if draft_text is not None:
        text_to_send = draft_text
    elif target_item.draft_text_blob_ref:
        text_to_send = blob_store.get_bytes(target_item.draft_text_blob_ref).decode("utf-8")
    else:
        raise AppError("draft_missing", "Текст черновика не найден.", 404)

    if not text_to_send.strip():
        raise AppError("empty_draft", "Текст черновика не может быть пустым.", 422)

    target_profile = resolve_profile(
        session, cast(SourceKind, job.target_kind), job.target_profile_id
    )
    target_kind = cast(SourceKind, job.target_kind)
    target_store_id = job.target_store_id
    target_session_id = target_item.target_session_id
    target_cwd = target_item.target_cwd
    target_title = target_item.target_title or target_item.source_title
    target_item_id = target_item.id
    source_kind = job.source_kind
    source_store_id = job.source_store_id
    source_session_id = target_item.source_session_id
    source_fingerprint = target_item.source_fingerprint
    snapshot_id = target_item.snapshot_id
    target_workspace_path = job.target_workspace_path
    effective_target_workspace = (
        target_cwd
        or target_workspace_path
        or _indexed_session_cwd_for_transfer(session, target_store_id, target_session_id)
    )

    draft_send_attempt_id = new_id()
    draft_text_sha256 = hashlib.sha256(normalize_text(text_to_send).encode("utf-8")).hexdigest()
    text_sha = hashlib.sha256(text_to_send.encode("utf-8")).hexdigest()
    pre_ver: dict[str, Any] = {}
    with contextlib.suppress(ValueError, TypeError):
        parsed_pre = json.loads(target_item.verification_json or "{}")
        if isinstance(parsed_pre, dict):
            pre_ver = parsed_pre
    pre_ver.update(
        {
            "reconcile_phase": "draft_send",
            "draft_send_attempt_id": draft_send_attempt_id,
            "draft_text_sha256": draft_text_sha256,
            "draft_sent_at": now,
        }
    )

    # Transition atomically to sending_draft & persist worker-compatible lease ownership so
    # concurrent requests or transfer workers cannot race or reclaim the live draft send!
    lease_owner = _api_draft_lease_owner()
    if _is_other_active_lease(job, lease_owner, now):
        session.rollback()
        raise AppError(
            "transfer_lease_busy",
            "Задание переноса сейчас выполняется другим процессом; "
            "дождитесь завершения текущего хода.",
            409,
        )
    if job.lease_owner != lease_owner:
        # Previous owner is gone (dead/expired or absent): never adopt orphaned in-flight
        # items under the new process lease — mark them for reconciliation atomically!
        for stale_item in items:
            if stale_item.id == target_item.id:
                continue
            if stale_item.state == "sending_draft":
                stale_item.state = "needs_reconciliation"
                stale_item.verification_state = "pending"
                stale_item.error_code = "owner_lost_during_draft_send"
                stale_item.error_message = (
                    "Процесс отправки черновика прервался до подтверждения результата; "
                    "сверьте состояние целевого чата перед повтором."
                )
                stale_item.updated_at = now
                stale_item.version += 1
            elif stale_item.state == "writing":
                stale_item.state = "needs_reconciliation"
                stale_item.verification_state = "pending"
                stale_item.error_code = "worker_lost_during_write"
                stale_item.error_message = (
                    "Исполнитель прервался во время внешней записи; требуется сверка с получателем."
                )
                stale_item.updated_at = now
                stale_item.version += 1
    target_item.state = "sending_draft"
    target_item.intent_recorded_at = now
    target_item.attempt_count += 1
    target_item.verification_json = to_json(pre_ver)
    target_item.error_code = None
    target_item.error_message = None
    target_item.updated_at = now
    target_item.version += 1
    job.state = "running"
    _set_draft_lease(job, lease_owner, now)
    job.state_version += 1
    job.updated_at = now

    if target_profile is not None:
        session.expunge(target_profile)
    session.commit()

    # Phase 2: Execute external harness turn strictly OUTSIDE SQLite write transaction!
    target_adapter: HarnessCatalogAdapter | None = None
    handed_off_to_background = False
    active_lease_owner: str | None = lease_owner
    try:
        target_adapter = open_catalog_adapter(
            registry,
            kind=target_kind,
            profile=target_profile,
            session_factory=factory,
            data_dir=data_dir,
            workspace_path=effective_target_workspace,
        )
        if isinstance(target_adapter, _BackgroundTurnAdapter):
            turn_id, baseline_ids, baseline_idle, immediate = target_adapter.start_turn(
                target_session_id, text_to_send
            )
            if immediate is not None:
                turn_res = immediate
            else:
                initial_wait = max(0.0, _DRAFT_INITIAL_WAIT_SECONDS)
                if initial_wait > 0.0:
                    if isinstance(
                        target_adapter, (AntigravityCliCatalogAdapter, OpenCodeCatalogAdapter)
                    ):
                        turn_res = target_adapter.wait_for_turn_completion(
                            session_id=target_session_id,
                            turn_id=turn_id,
                            baseline_ids=baseline_ids,
                            baseline_idle=baseline_idle,
                            timeout=initial_wait,
                            fail_on_timeout=False,
                        )
                    else:
                        turn_res = target_adapter.wait_for_turn_completion(
                            session_id=target_session_id,
                            turn_id=turn_id,
                            baseline_ids=baseline_ids,
                            baseline_idle=baseline_idle,
                            timeout=initial_wait,
                        )
                else:
                    turn_res = CatalogTurnResult(
                        turn_id=turn_id,
                        session_id=target_session_id,
                        status="running",
                        assistant_text=None,
                        events=[{"type": "turn.started", "turn_id": turn_id}],
                    )

                if (turn_res.status or "").strip().lower() in {
                    "running",
                    "waiting_permission",
                    "accepted",
                    "queued",
                    "in_progress",
                }:
                    handoff_now = utc_now()
                    handoff_lease_owner = lease_owner
                    begin_write(session)
                    session.expire_all()
                    bg_job = session.get(TransferJob, job_id)
                    bg_item = session.get(TransferItem, target_item_id)
                    if bg_job is None:
                        raise AppError("transfer_not_found", "Задание переноса не найдено.", 404)
                    if bg_item is None:
                        raise AppError("draft_item_not_found", "Строка черновика не найдена.", 404)
                    handoff_ver: dict[str, Any] = {}
                    with contextlib.suppress(ValueError, TypeError):
                        parsed_ho = json.loads(bg_item.verification_json or "{}")
                        if isinstance(parsed_ho, dict):
                            handoff_ver = parsed_ho
                    handoff_ver.update(
                        {
                            "reconcile_phase": "draft_send",
                            "draft_send_attempt_id": draft_send_attempt_id,
                            "draft_text_sha256": draft_text_sha256,
                            "draft_sent_at": now,
                            "turn_id": turn_id,
                            "draft_turn_id": turn_id,
                            "status": turn_res.status,
                            "draft_delivery_status": "in_progress",
                            "draft_background_handoff": True,
                        }
                    )
                    bg_item.state = "sending_draft"
                    bg_item.verification_json = to_json(handoff_ver)
                    bg_item.updated_at = handoff_now
                    bg_item.version += 1
                    bg_job.state = "running"
                    _set_draft_lease(bg_job, handoff_lease_owner, handoff_now)
                    bg_job.state_version += 1
                    bg_job.updated_at = handoff_now
                    session.commit()
                    active_lease_owner = handoff_lease_owner

                    stop_ev = threading.Event()
                    bg_thread = threading.Thread(
                        target=_drive_transfer_draft_turn_in_background,
                        kwargs={
                            "job_id": job_id,
                            "target_item_id": target_item_id,
                            "target_adapter": target_adapter,
                            "factory": factory,
                            "target_kind": target_kind,
                            "target_store_id": target_store_id,
                            "target_session_id": target_session_id,
                            "target_cwd": target_cwd,
                            "target_title": target_title,
                            "source_kind": source_kind,
                            "source_store_id": source_store_id,
                            "source_session_id": source_session_id,
                            "source_fingerprint": source_fingerprint,
                            "snapshot_id": snapshot_id,
                            "turn_id": turn_id,
                            "baseline_ids": baseline_ids,
                            "baseline_idle": baseline_idle,
                            "draft_send_attempt_id": draft_send_attempt_id,
                            "draft_text_sha256": draft_text_sha256,
                            "text_sha": text_sha,
                            "text_len": len(text_to_send),
                            "sent_at": now,
                            "stop_event": stop_ev,
                            "lease_owner": handoff_lease_owner,
                        },
                        name=f"transfer-draft-{turn_id[:12]}",
                        daemon=True,
                    )
                    with _background_draft_lock:
                        _background_draft_turns[target_item_id] = (bg_thread, stop_ev)
                    try:
                        bg_thread.start()
                    except BaseException:
                        with _background_draft_lock:
                            entry = _background_draft_turns.get(target_item_id)
                            if entry is not None and entry[0] is bg_thread:
                                _background_draft_turns.pop(target_item_id, None)
                        raise
                    handed_off_to_background = True
                    logger.info(
                        "transfer.draft_background_handoff job_id=%s item_id=%s "
                        "target_session_id=%s turn_id=%s status=%s sha256=%s",
                        bg_job.id,
                        target_item_id,
                        target_session_id,
                        turn_id,
                        turn_res.status,
                        text_sha[:12],
                    )
                    return _job_to_detail(session, bg_job, data_dir=data_dir)
        else:
            turn_res = target_adapter.send_turn(target_session_id, text_to_send)
    except AppError as exc:
        is_ambiguous = isinstance(exc, CatalogTransportError) or (
            isinstance(exc, CatalogError) and exc.status >= 500
        )
        fail_now = utc_now()
        begin_write(session)
        session.expire_all()
        db_job = session.get(TransferJob, job_id)
        db_item = session.get(TransferItem, target_item_id)
        if db_item is not None:
            if is_ambiguous:
                db_item.state = "needs_reconciliation"
                db_item.verification_state = "pending"
                db_item.error_code = exc.code
                db_item.error_message = (
                    "Результат отправки черновика не подтверждён из-за сбоя связи; "
                    "сверьте состояние целевого чата перед повтором."
                )
            else:
                db_item.state = "failed"
                db_item.verification_state = "failed"
                db_item.error_code = exc.code
                db_item.error_message = exc.message
            db_item.updated_at = fail_now
            db_item.version += 1
        if db_job is not None:
            all_items = list(
                session.scalars(select(TransferItem).where(TransferItem.job_id == db_job.id)).all()
            )
            db_job.state = compute_job_state(db_job, all_items)
            if db_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
                db_job.finished_at = fail_now
            db_job.error_code = exc.code
            db_job.error_message = db_item.error_message if db_item is not None else exc.message
            db_job.state_version += 1
            db_job.updated_at = fail_now
            _release_draft_lease_if_idle(
                session, db_job, expected_owner=active_lease_owner, now=fail_now
            )
        session.commit()
        active_lease_owner = None
        raise
    except (
        TimeoutError,
        httpx.TimeoutException,
        httpx.HTTPError,
        ConnectionError,
        OSError,
    ) as exc:
        fail_now = utc_now()
        err_msg = (
            f"Сбой связи при отправке черновика ({type(exc).__name__}); "
            "сверьте состояние целевого чата перед повтором."
        )
        begin_write(session)
        session.expire_all()
        db_job = session.get(TransferJob, job_id)
        db_item = session.get(TransferItem, target_item_id)
        if db_item is not None:
            db_item.state = "needs_reconciliation"
            db_item.verification_state = "pending"
            db_item.error_code = "draft_send_transport_error"
            db_item.error_message = err_msg
            db_item.updated_at = fail_now
            db_item.version += 1
        if db_job is not None:
            all_items = list(
                session.scalars(select(TransferItem).where(TransferItem.job_id == db_job.id)).all()
            )
            db_job.state = compute_job_state(db_job, all_items)
            if db_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
                db_job.finished_at = fail_now
            db_job.error_code = "draft_send_transport_error"
            db_job.error_message = err_msg
            db_job.state_version += 1
            db_job.updated_at = fail_now
            _release_draft_lease_if_idle(
                session, db_job, expected_owner=active_lease_owner, now=fail_now
            )
        session.commit()
        active_lease_owner = None
        raise CatalogTransportError("draft_send_transport_error", err_msg) from exc
    except BaseException as exc:
        if not handed_off_to_background and active_lease_owner is not None:
            fail_now = utc_now()
            err_msg = (
                f"Неожиданный сбой при отправке черновика ({type(exc).__name__}); "
                "сверьте состояние целевого чата перед повтором."
            )
            with contextlib.suppress(Exception), factory() as cleanup_db:
                begin_write(cleanup_db)
                cleanup_job = cleanup_db.get(TransferJob, job_id)
                cleanup_item = cleanup_db.get(TransferItem, target_item_id)
                if (
                    cleanup_job is not None
                    and cleanup_item is not None
                    and cleanup_item.state == "sending_draft"
                ):
                    cleanup_item.state = "needs_reconciliation"
                    cleanup_item.verification_state = "pending"
                    cleanup_item.error_code = "draft_send_transport_error"
                    cleanup_item.error_message = err_msg
                    cleanup_item.updated_at = fail_now
                    cleanup_item.version += 1
                    all_items = list(
                        cleanup_db.scalars(
                            select(TransferItem).where(TransferItem.job_id == cleanup_job.id)
                        ).all()
                    )
                    cleanup_job.state = compute_job_state(cleanup_job, all_items)
                    if cleanup_job.state in {
                        "completed",
                        "failed",
                        "partial_failure",
                        "cancelled",
                    }:
                        cleanup_job.finished_at = fail_now
                    cleanup_job.error_code = "draft_send_transport_error"
                    cleanup_job.error_message = err_msg
                    cleanup_job.state_version += 1
                    cleanup_job.updated_at = fail_now
                    _release_draft_lease_if_idle(
                        cleanup_db,
                        cleanup_job,
                        expected_owner=active_lease_owner,
                        now=fail_now,
                    )
                    cleanup_db.commit()
                elif cleanup_job is not None and _release_draft_lease_if_idle(
                    cleanup_db,
                    cleanup_job,
                    expected_owner=active_lease_owner,
                    now=fail_now,
                ):
                    cleanup_db.commit()
                else:
                    cleanup_db.rollback()
            active_lease_owner = None
        raise
    finally:
        if not handed_off_to_background:
            _close_quietly(target_adapter)

    # Phase 3: Strictly evaluate turn_res.status and commit in a short write transaction
    done_now = utc_now()
    begin_write(session)
    session.expire_all()
    final_job = session.get(TransferJob, job_id)
    if final_job is None:
        raise AppError("transfer_not_found", "Задание переноса не найдено.", 404)
    db_item = session.get(TransferItem, target_item_id)
    if db_item is None:
        raise AppError("draft_item_not_found", "Строка черновика не найдена.", 404)

    _apply_draft_turn_outcome(
        session,
        final_job=final_job,
        db_item=db_item,
        turn_res=turn_res,
        target_kind=target_kind,
        target_store_id=target_store_id,
        target_session_id=target_session_id,
        target_cwd=target_cwd,
        target_title=target_title,
        source_kind=source_kind,
        source_store_id=source_store_id,
        source_session_id=source_session_id,
        source_fingerprint=source_fingerprint,
        snapshot_id=snapshot_id,
        draft_send_attempt_id=draft_send_attempt_id,
        draft_text_sha256=draft_text_sha256,
        text_sha=text_sha,
        text_len=len(text_to_send),
        sent_at=now,
        done_now=done_now,
    )
    _release_draft_lease_if_idle(
        session, final_job, expected_owner=active_lease_owner, now=done_now
    )
    session.commit()

    logger.info(
        "transfer.draft_sent job_id=%s item_id=%s target_session_id=%s status=%s state=%s "
        "chars=%d sha256=%s",
        final_job.id,
        target_item_id,
        target_session_id,
        turn_res.status,
        db_item.state,
        len(text_to_send),
        text_sha[:12],
    )
    return _job_to_detail(session, final_job, data_dir=data_dir)


def _action_confirm_archive(
    session: Session,
    job_id: str,
    *,
    expected_version: int,
    registry: CatalogAdapterRegistry,
    factory: sessionmaker[Session],
    data_dir: Path,
    now: float,
) -> TransferJobDetail:
    # Phase 1: check job state, mode, capabilities, and item verification invariants
    job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    if not job.operation.startswith("move_"):
        raise AppError(
            "archive_not_allowed",
            "Архивирование оригиналов доступно только для операций переноса (move_*).",
            409,
        )
    if job.mode != "full_import":
        raise AppError(
            "archive_requires_full_import",
            "Архивирование оригиналов доступно только при полном импорте истории (full_import).",
            409,
            {"mode": job.mode},
        )
    if job.state not in {"awaiting_archive_confirmation", "partial_failure"}:
        raise AppError(
            "archive_not_ready",
            f"Нельзя подтвердить архивирование в состоянии '{job.state}'.",
            409,
        )

    source_kind = cast(SourceKind, job.source_kind)
    target_kind = cast(SourceKind, job.target_kind)
    source_profile = resolve_profile(session, source_kind, job.source_profile_id)
    target_profile = resolve_profile(session, target_kind, job.target_profile_id)
    source_caps = capabilities_for(session, source_kind, job.source_profile_id)
    target_caps = capabilities_for(session, target_kind, job.target_profile_id)
    matrix = transfer_matrix_for(source_kind, source_caps, target_kind, target_caps)

    archive_cap_reasons = list(matrix["archive_and_restore"]["reasons"])
    if (
        source_kind != "ide"
        and source_caps.get("concurrent_write_guard") != "verified"
        and "source_lacks_concurrent_write_guard" not in archive_cap_reasons
    ):
        archive_cap_reasons.append("source_lacks_concurrent_write_guard")
    if archive_cap_reasons:
        raise AppError(
            "archive_capability_unverified",
            "Обратимое архивирование, восстановление или защита от конкурирующей записи "
            "источника не подтверждены.",
            422,
            {"reasons": archive_cap_reasons},
        )

    items = list(
        session.scalars(
            select(TransferItem)
            .where(TransferItem.job_id == job.id)
            .order_by(TransferItem.ordinal.asc())
        ).all()
    )

    snapshot_blob_refs: dict[str, str | None] = {}
    for item in items:
        if item.mode != "full_import":
            raise AppError(
                "archive_requires_full_import",
                "Архивирование оригиналов доступно только для элементов с полным импортом "
                "(full_import).",
                409,
                {"item_id": item.id, "mode": item.mode},
            )
        if (
            item.state != "verified"
            or item.verification_state != "passed"
            or not item.target_session_id
        ):
            raise AppError(
                "archive_unverified_items",
                "Нельзя архивировать оригиналы: не все копии прошли полную проверку.",
                409,
                {
                    "item_id": item.id,
                    "state": item.state,
                    "verification_state": item.verification_state,
                },
            )
        losses = json.loads(item.losses_json or "[]")
        if any(isinstance(loss, dict) and loss.get("severity") == "blocking" for loss in losses):
            raise AppError(
                "archive_blocking_loss",
                "Архивирование заблокировано из-за значимой потери данных при переносе.",
                409,
                {"item_id": item.id},
            )
        snap_blob_ref: str | None = None
        if item.snapshot_id:
            snap = session.get(TranscriptSnapshot, item.snapshot_id)
            if snap is not None and snap.deleted_at is None:
                snap_blob_ref = snap.blob_ref
        snapshot_blob_refs[item.id] = snap_blob_ref

    options = json.loads(job.options_json or "{}")
    include_tools = bool(options.get("include_tool_excerpts", False))
    include_atts = bool(options.get("include_attachments", False))
    source_project_id: str | None = options.get("source_project_id")
    filter_options = dict(options.get("filter_options", {}))
    preview_target_bindings = dict(options.get("preview_target_bindings", {}))
    saved_redactions: dict[str, list[dict[str, Any]]] = dict(options.get("redactions", {}))
    saved_finding_ids: dict[str, list[str]] = dict(options.get("redact_finding_ids", {}))

    all_items_target_meta = [
        (
            item.id,
            item.source_session_id,
            item.source_fingerprint,
            item.target_session_id,
            item.target_cwd,
            snapshot_blob_refs.get(item.id),
        )
        for item in items
    ]
    to_archive_meta = [
        (
            item.id,
            item.source_session_id,
            item.source_title,
            item.source_fingerprint,
            item.source_version,
            list(json.loads(item.child_session_ids_json or "[]")),
        )
        for item in items
        if item.archive_state != "archived"
    ]

    source_profile_id = job.source_profile_id
    source_store_id = job.source_store_id
    source_workspace_path = job.source_workspace_path
    target_workspace_path = job.target_workspace_path
    target_store_id = job.target_store_id
    operation = job.operation
    source_binding_id = job.source_binding_id
    binding_canonical_path: str | None = None
    binding_external_project_id: str | None = None
    binding_local_project_id: str | None = None
    binding_hide_forbidden_reason: str | None = None
    if operation == "move_project" and source_binding_id:
        src_binding = session.get(HarnessProjectBinding, source_binding_id)
        if src_binding is None:
            binding_hide_forbidden_reason = "binding_not_found"
        else:
            binding_canonical_path = src_binding.canonical_path
            binding_external_project_id = src_binding.external_project_id
            binding_local_project_id = src_binding.local_project_id
            if src_binding.store_id != source_store_id:
                binding_hide_forbidden_reason = "binding_project_id_mismatch"
            elif source_kind != "ide" and source_project_id is not None:
                if (
                    src_binding.external_project_id is not None
                    and source_project_id != src_binding.external_project_id
                ) or (
                    src_binding.local_project_id is not None
                    and source_project_id == src_binding.local_project_id
                    and source_project_id != src_binding.external_project_id
                ):
                    binding_hide_forbidden_reason = "binding_project_id_mismatch"
            elif (
                source_kind == "ide"
                and source_project_id is not None
                and src_binding.local_project_id is not None
                and source_project_id != src_binding.local_project_id
            ):
                binding_hide_forbidden_reason = "binding_project_id_mismatch"

    if source_profile is not None:
        session.expunge(source_profile)
    if target_profile is not None and target_profile is not source_profile:
        session.expunge(target_profile)
    # Release SQLite tx before external calls!
    session.rollback()

    blob_store = TransferBlobStore.for_data_dir(data_dir)
    source_adapter: HarnessCatalogAdapter | None = None
    target_adapter: HarnessCatalogAdapter | None = None
    remaining_active_count = 0
    remaining_active_check_failed = False

    try:
        source_adapter = open_catalog_adapter(
            registry,
            kind=source_kind,
            profile=source_profile,
            session_factory=factory,
            data_dir=data_dir,
            workspace_path=source_workspace_path,
        )
        target_adapter = open_catalog_adapter(
            registry,
            kind=target_kind,
            profile=target_profile,
            session_factory=factory,
            data_dir=data_dir,
            workspace_path=target_workspace_path,
        )

        # Phase 2: Re-verify ALL target copies AND source preconditions BEFORE archiving ANY!
        blocked_details: dict[str, str] = {}
        live_verified_source_sids: set[str] = set()
        verified_active_children_map: dict[str, list[str]] = {}
        expected_target_check_by_tid: dict[
            str, tuple[str, str | None, list[CatalogImportMessage]]
        ] = {}

        # Step 2a: Live re-verify EVERY SINGLE item's target copy (store, cwd, ID, count, hashes)
        for (
            tid,
            sid,
            expected_fp,
            target_sid,
            item_target_cwd,
            snap_blob_ref,
        ) in all_items_target_meta:
            if not target_sid or not snap_blob_ref:
                blocked_details[tid] = "target_copy_verification_failed"
                continue
            try:
                expected_transcript = TranscriptV1.model_validate(
                    blob_store.get_json(snap_blob_ref)
                )
            except (AppError, ValueError, OSError):
                blocked_details[tid] = "target_copy_verification_failed"
                continue

            if (
                expected_transcript.fingerprint_sha256
                and expected_transcript.fingerprint_sha256 != expected_fp
            ):
                blocked_details[tid] = "target_copy_verification_failed"
                continue

            expected_import_msgs = transcript_to_import_messages(
                expected_transcript,
                include_tool_excerpts=include_tools,
                include_attachments=include_atts,
            )
            ok, _ver_res, _mismatches = verify_target_copy_live(
                target_adapter,
                expected_store_id=target_store_id,
                target_session_id=target_sid,
                expected_cwd=item_target_cwd,
                expected_messages=expected_import_msgs,
                target_kind=target_kind,
            )
            if not ok:
                blocked_details[tid] = "target_copy_verification_failed"
                continue
            expected_target_check_by_tid[tid] = (target_sid, item_target_cwd, expected_import_msgs)
            live_verified_source_sids.add(sid)

        # Step 2b: Re-verify source activity, dependencies (including children!), and fingerprints
        for tid, sid, _title, expected_fp, expected_src_ver, expected_children in to_archive_meta:
            if tid in blocked_details:
                continue
            try:
                activity = source_adapter.check_activity(sid)
            except (CatalogError, AppError, OSError) as exc:
                err_tag = exc.code if isinstance(exc, AppError) else "error"
                blocked_details[tid] = f"source_activity_check_failed:{err_tag}"
                continue

            if activity.active:
                blocked_details[tid] = "source_active"
                continue
            if activity.has_open_approval:
                blocked_details[tid] = "source_open_approval"
                continue
            if not activity.known:
                blocked_details[tid] = "source_activity_unknown"
                continue

            try:
                current_children, child_complete = source_adapter.list_dependent_children(sid)
            except (CatalogError, AppError, OSError):
                blocked_details[tid] = "dependency_check_failed"
                continue

            if not child_complete:
                blocked_details[tid] = "incomplete_dependency_list"
                continue
            unexpected_children = set(current_children) - set(expected_children)
            if unexpected_children:
                blocked_details[tid] = "unexpected_child_sessions"
                continue

            # Check every dependent child's pre-state, activity, and verified-copy coverage
            active_children_for_item: list[str] = []
            child_block_reason: str | None = None
            for child_sid in current_children:
                child_sess: CatalogSession | None = None
                with contextlib.suppress(CatalogError, AppError, OSError):
                    child_sess = source_adapter.get_session(child_sid)
                if child_sess is None:
                    child_block_reason = "child_session_unknown_state"
                    break
                if child_sess.archived:
                    # Already archived prior to this operation: NEVER archive again or restore!
                    continue
                try:
                    child_act = source_adapter.check_activity(child_sid)
                except (CatalogError, AppError, OSError):
                    child_act = CatalogActivity(active=False, has_open_approval=False, known=False)
                if child_act.active:
                    child_block_reason = "child_session_active"
                    break
                if child_act.has_open_approval:
                    child_block_reason = "child_session_open_approval"
                    break
                if not child_act.known:
                    child_block_reason = "child_session_unknown_activity"
                    break
                if child_sid not in live_verified_source_sids:
                    child_block_reason = "active_child_without_verified_copy"
                    break
                active_children_for_item.append(child_sid)

            if child_block_reason is not None:
                blocked_details[tid] = child_block_reason
                continue

            try:
                item_redactions = [
                    TranscriptRedaction.model_validate(r) for r in saved_redactions.get(sid, [])
                ]
                cat_sess, transcript, _ = read_transcript_from_adapter(
                    source_adapter,
                    sid,
                    source_profile_id=source_profile_id,
                    include_tool_excerpts=include_tools,
                    include_attachments=include_atts,
                    redactions=item_redactions,
                    redact_finding_ids=saved_finding_ids.get(sid, ()),
                )
            except (CatalogError, AppError, OSError) as exc:
                blocked_details[tid] = (
                    f"source_read_failed:{exc.code if isinstance(exc, AppError) else 'error'}"
                )
                continue

            if (
                expected_src_ver is not None
                and cat_sess.version is not None
                and cat_sess.version != expected_src_ver
            ):
                blocked_details[tid] = "source_version_changed"
                continue

            current_fp = compute_transcript_fingerprint(
                transcript,
                child_session_ids=current_children,
                filter_options=filter_options,
                target_binding=preview_target_bindings.get(sid),
            )
            if current_fp != expected_fp:
                blocked_details[tid] = "source_changed_before_archive"
                continue

            verified_active_children_map[tid] = active_children_for_item

        if blocked_details:
            begin_write(session)
            job = _require_job_version(session.get(TransferJob, job_id), expected_version)
            for tid, reason in blocked_details.items():
                db_item = session.get(TransferItem, tid)
                if db_item is not None:
                    db_item.archive_state = "blocked"
                    db_item.archive_block_reason = reason
                    db_item.updated_at = utc_now()
                    db_item.version += 1
            summary = json.loads(job.summary_json or "{}")
            summary["archive_blocked_items"] = blocked_details
            job.summary_json = to_json(summary)
            job.state_version += 1
            job.updated_at = utc_now()
            session.commit()
            raise AppError(
                "archive_precondition_failed",
                "Архивирование остановлено: целевая копия не подтверждена, источник изменился, "
                "активен или имеет незащищённые зависимые ветки.",
                409,
                {"blocked_items": blocked_details},
            )

        # Record explicit confirmation timestamp before mutating externals
        begin_write(session)
        job = _require_job_version(session.get(TransferJob, job_id), expected_version)
        job.archive_confirmed_at = now
        job.updated_at = now
        session.commit()

        # Phase 3: Archive each source item one by one, re-verifying LIVE immediately BEFORE
        # mutating each source and committing IMMEDIATELY after EACH item!
        for tid, sid, _title, expected_fp, expected_src_ver, expected_children in to_archive_meta:
            precheck_block_reason: str | None = None
            live_active_children: list[str] = list(verified_active_children_map.get(tid, []))
            live_cat_sess: CatalogSession | None = None
            live_transcript: TranscriptV1 | None = None

            # 3.1 Live source activity check immediately before archiving item i
            try:
                live_activity = source_adapter.check_activity(sid)
            except (CatalogError, AppError, OSError):
                live_activity = CatalogActivity(active=False, has_open_approval=False, known=False)
            if live_activity.active or live_activity.has_open_approval or not live_activity.known:
                precheck_block_reason = "source_active_before_archive"

            # 3.2 Live dependent children check immediately before archiving item i
            live_children: list[str] = []
            if precheck_block_reason is None:
                try:
                    live_children, live_child_complete = source_adapter.list_dependent_children(sid)
                except (CatalogError, AppError, OSError):
                    precheck_block_reason = "dependency_check_failed"
                else:
                    if not live_child_complete:
                        precheck_block_reason = "incomplete_dependency_list"
                    elif set(live_children) - set(expected_children):
                        precheck_block_reason = "unexpected_child_sessions"
                    else:
                        checked_active_children: list[str] = []
                        for child_sid in live_children:
                            live_child_sess: CatalogSession | None = None
                            with contextlib.suppress(CatalogError, AppError, OSError):
                                live_child_sess = source_adapter.get_session(child_sid)
                            if live_child_sess is None:
                                precheck_block_reason = "child_session_unknown_state"
                                break
                            if live_child_sess.archived:
                                continue
                            try:
                                child_act = source_adapter.check_activity(child_sid)
                            except (CatalogError, AppError, OSError):
                                child_act = CatalogActivity(
                                    active=False, has_open_approval=False, known=False
                                )
                            if child_act.active:
                                precheck_block_reason = "child_session_active"
                                break
                            if child_act.has_open_approval:
                                precheck_block_reason = "child_session_open_approval"
                                break
                            if not child_act.known:
                                precheck_block_reason = "child_session_unknown_activity"
                                break
                            if child_sid not in live_verified_source_sids:
                                precheck_block_reason = "active_child_without_verified_copy"
                                break
                            checked_active_children.append(child_sid)
                        if precheck_block_reason is None:
                            live_active_children = checked_active_children

            # 3.3 Live source read & TranscriptV1 fingerprint check immediately before archiving
            if precheck_block_reason is None:
                try:
                    item_redactions = [
                        TranscriptRedaction.model_validate(r) for r in saved_redactions.get(sid, [])
                    ]
                    live_cat_sess, live_transcript, _ = read_transcript_from_adapter(
                        source_adapter,
                        sid,
                        source_profile_id=source_profile_id,
                        include_tool_excerpts=include_tools,
                        include_attachments=include_atts,
                        redactions=item_redactions,
                        redact_finding_ids=saved_finding_ids.get(sid, ()),
                    )
                except (CatalogError, AppError, OSError):
                    precheck_block_reason = "source_changed_before_archive"
                else:
                    fresh_fp = compute_transcript_fingerprint(
                        live_transcript,
                        child_session_ids=live_children,
                        filter_options=filter_options,
                        target_binding=preview_target_bindings.get(sid),
                    )
                    if fresh_fp != expected_fp or (
                        expected_src_ver is not None
                        and live_cat_sess.version is not None
                        and live_cat_sess.version != expected_src_ver
                    ):
                        precheck_block_reason = "source_changed_before_archive"

            # 3.4 Live target copy verification immediately before archiving item i
            if precheck_block_reason is None:
                target_check = expected_target_check_by_tid.get(tid)
                if target_check is None:
                    precheck_block_reason = "target_copy_verification_failed"
                else:
                    chk_target_sid, chk_target_cwd, chk_expected_msgs = target_check
                    target_ok, _ver_res, _mismatches = verify_target_copy_live(
                        target_adapter,
                        expected_store_id=target_store_id,
                        target_session_id=chk_target_sid,
                        expected_cwd=chk_target_cwd,
                        expected_messages=chk_expected_msgs,
                        target_kind=target_kind,
                    )
                    if not target_ok:
                        precheck_block_reason = "target_copy_verification_failed"

            if precheck_block_reason is not None:
                begin_write(session)
                db_item = session.get(TransferItem, tid)
                if db_item is not None:
                    db_item.archive_state = "blocked"
                    db_item.archive_block_reason = precheck_block_reason
                    db_item.error_code = precheck_block_reason
                    db_item.error_message = (
                        "Архивирование остановлено при повторной проверке перед изменением "
                        f"({precheck_block_reason})."
                    )
                    db_item.updated_at = utc_now()
                    db_item.version += 1
                session.commit()
                continue

            pre_active_set = set(live_active_children)
            archived_children: list[str] = []
            err_code: str | None = None
            err_msg: str | None = None
            try:
                archive_checked = getattr(source_adapter, "archive_session_checked", None)
                if callable(archive_checked):
                    checked_ver = (
                        expected_src_ver
                        if expected_src_ver is not None
                        else (live_cat_sess.version if live_cat_sess is not None else None)
                    )
                    msg_count = len(live_transcript.messages) if live_transcript is not None else 0
                    last_msg_id = (
                        live_transcript.messages[-1].external_id
                        if live_transcript is not None and live_transcript.messages
                        else None
                    )
                    raw_res = archive_checked(
                        sid,
                        expected_version=checked_ver,
                        expected_message_count=msg_count,
                        expected_last_message_id=last_msg_id,
                    )
                    res = raw_res if isinstance(raw_res, dict) else {}
                else:
                    res = source_adapter.archive_session(sid, expected_version=expected_src_ver)
                cascaded = res.get("archived_children")
                if isinstance(cascaded, list):
                    # Record ONLY children that were actually archived=False prior to this job!
                    archived_children = [str(c) for c in cascaded if str(c) in pre_active_set]
                # Archive any remaining cleared active children not already cascaded
                for child_sid in live_active_children:
                    if child_sid not in archived_children:
                        c_live = source_adapter.get_session(child_sid)
                        if c_live is not None and not c_live.archived:
                            source_adapter.archive_session(child_sid)
                            archived_children.append(child_sid)
            except (CatalogError, AppError, OSError) as exc:
                err_code = exc.code if isinstance(exc, AppError) else "archive_failed"
                err_msg = exc.message if isinstance(exc, AppError) else type(exc).__name__

            begin_write(session)
            db_item = session.get(TransferItem, tid)
            if db_item is not None:
                if err_code is None:
                    db_item.archive_state = "archived"
                    db_item.archive_block_reason = None
                    db_item.archived_children_json = to_json(archived_children)
                else:
                    db_item.archive_state = "archive_failed"
                    db_item.archive_block_reason = f"archive_failed:{err_code}"
                    db_item.error_code = err_code
                    db_item.error_message = err_msg
                db_item.updated_at = utc_now()
                db_item.version += 1
            session.commit()

        # Check remaining active non-archived sessions before hiding a source project binding!
        # Always query using the binding's authoritative canonical_path & project_id.
        if (
            operation == "move_project"
            and source_binding_id
            and binding_hide_forbidden_reason is None
        ):
            check_cwd = binding_canonical_path or source_workspace_path
            check_project_id = (
                binding_external_project_id if source_kind != "ide" else binding_local_project_id
            )
            try:
                active_by_id: dict[str, CatalogSession] = {}
                for s in _list_all_sessions(
                    source_adapter,
                    project_id=check_project_id,
                    cwd=check_cwd,
                    archived=False,
                ):
                    active_by_id[s.external_session_id] = s
                if check_project_id is not None and check_cwd is not None:
                    for s in _list_all_sessions(
                        source_adapter,
                        project_id=None,
                        cwd=check_cwd,
                        archived=False,
                    ):
                        active_by_id[s.external_session_id] = s
                remaining_active_count = sum(
                    1 for s in active_by_id.values() if not s.archived and s.session_kind == "main"
                )
            except (CatalogError, AppError, OSError):
                remaining_active_check_failed = True
    finally:
        _close_quietly(source_adapter)
        _close_quietly(target_adapter)

    # Phase 4: Update project binding (for move_project) & finalize job state
    begin_write(session)
    db_job = session.get(TransferJob, job_id)
    assert db_job is not None
    all_items = list(
        session.scalars(
            select(TransferItem)
            .where(TransferItem.job_id == db_job.id)
            .order_by(TransferItem.ordinal.asc())
        ).all()
    )
    archived_list = [
        {"item_id": i.id, "source_session_id": i.source_session_id, "title": i.source_title}
        for i in all_items
        if i.archive_state == "archived"
    ]
    failed_list = [
        {
            "item_id": i.id,
            "source_session_id": i.source_session_id,
            "title": i.source_title,
            "archive_state": i.archive_state,
            "reason": i.archive_block_reason or i.error_code,
            "error_code": i.error_code,
        }
        for i in all_items
        if i.archive_state != "archived"
    ]

    summary = json.loads(db_job.summary_json or "{}")
    summary["archived_items"] = archived_list
    summary["archive_failed_items"] = failed_list
    warnings = list(summary.get("warnings", []))

    if not failed_list:
        if operation == "move_project" and source_binding_id:
            if binding_hide_forbidden_reason is not None:
                db_job.source_binding_hidden = False
                if binding_hide_forbidden_reason not in warnings:
                    warnings.append(binding_hide_forbidden_reason)
            elif remaining_active_check_failed:
                db_job.source_binding_hidden = False
                msg = (
                    "Привязка исходного проекта оставлена видимой: "
                    "не удалось проверить оставшиеся активные чаты в источнике."
                )
                if msg not in warnings:
                    warnings.append(msg)
            elif remaining_active_count > 0:
                db_job.source_binding_hidden = False
                msg = (
                    "Привязка исходного проекта оставлена видимой: "
                    f"в источнике остались активные чаты ({remaining_active_count})."
                )
                if msg not in warnings:
                    warnings.append(msg)
            else:
                binding = session.get(HarnessProjectBinding, source_binding_id)
                if binding is not None:
                    binding.binding_status = "hidden"
                    binding.hidden_at = utc_now()
                    binding.hidden_by_transfer_id = db_job.id
                    binding.version += 1
                    binding.updated_at = utc_now()
                    db_job.source_binding_hidden = True
                    if source_kind != "ide":
                        msg = (
                            "Исходный клиент может продолжать показывать пустой проект; "
                            "привязка скрыта только в Agents IDE."
                        )
                        if msg not in warnings:
                            warnings.append(msg)
        db_job.state = "completed"
        db_job.error_code = None
        db_job.error_message = None
        db_job.finished_at = utc_now()
    else:
        db_job.state = "partial_failure"
        db_job.error_code = "partial_archive_failure"
        db_job.error_message = (
            f"Архивировано {len(archived_list)} из {len(all_items)}; "
            f"ошибок архивирования: {len(failed_list)}."
        )

    summary["warnings"] = warnings
    db_job.summary_json = to_json(summary)
    db_job.state_version += 1
    db_job.updated_at = utc_now()
    session.commit()

    logger.info(
        "transfer.archive_confirmed job_id=%s archived=%d failed=%d binding_hidden=%s state=%s",
        db_job.id,
        len(archived_list),
        len(failed_list),
        db_job.source_binding_hidden,
        db_job.state,
    )
    return _job_to_detail(session, db_job, data_dir=data_dir)


def _action_restore_originals(
    session: Session,
    job_id: str,
    *,
    expected_version: int,
    registry: CatalogAdapterRegistry,
    factory: sessionmaker[Session],
    data_dir: Path,
    now: float,
) -> TransferJobDetail:
    job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    items = list(
        session.scalars(
            select(TransferItem)
            .where(TransferItem.job_id == job.id)
            .order_by(TransferItem.ordinal.asc())
        ).all()
    )
    archived_items = [it for it in items if it.archive_state in {"archived", "archive_failed"}]
    if not archived_items and not job.source_binding_hidden:
        raise AppError(
            "nothing_to_restore", "Нет архивированных оригиналов для восстановления.", 409
        )

    source_kind = cast(SourceKind, job.source_kind)
    source_profile = resolve_profile(session, source_kind, job.source_profile_id)
    source_workspace_path = job.source_workspace_path
    to_restore = [
        (
            it.id,
            it.source_session_id,
            it.archive_state,
            list(json.loads(it.archived_children_json or "[]")),
        )
        for it in archived_items
    ]

    if source_profile is not None:
        session.expunge(source_profile)
    # Release SQLite tx before external unarchive calls!
    session.rollback()

    source_adapter: HarnessCatalogAdapter | None = None
    try:
        if to_restore:
            source_adapter = open_catalog_adapter(
                registry,
                kind=source_kind,
                profile=source_profile,
                session_factory=factory,
                data_dir=data_dir,
                workspace_path=source_workspace_path,
            )
            for tid, sid, prev_archive_state, archived_children in to_restore:
                err_code: str | None = None
                err_msg: str | None = None
                needs_unarchive = prev_archive_state == "archived"
                try:
                    if prev_archive_state == "archive_failed":
                        # Lost-response recovery: probe whether external archive actually landed.
                        probed = source_adapter.get_session(sid)
                        needs_unarchive = bool(probed is not None and probed.archived)
                    if needs_unarchive:
                        source_adapter.unarchive_session(sid)
                    for child_sid in archived_children:
                        with contextlib.suppress(CatalogNotFoundError):
                            source_adapter.unarchive_session(child_sid)
                except (CatalogError, AppError, OSError) as exc:
                    err_code = exc.code if isinstance(exc, AppError) else "restore_failed"
                    err_msg = exc.message if isinstance(exc, AppError) else type(exc).__name__

                begin_write(session)
                db_item = session.get(TransferItem, tid)
                if db_item is not None:
                    if err_code is None:
                        db_item.archive_state = "restored"
                        db_item.archive_block_reason = None
                    else:
                        db_item.archive_state = "restore_failed"
                        db_item.error_code = err_code
                        db_item.error_message = err_msg
                    db_item.updated_at = utc_now()
                    db_item.version += 1
                session.commit()
    finally:
        _close_quietly(source_adapter)

    begin_write(session)
    db_job = _require_job_version(session.get(TransferJob, job_id), expected_version)
    if db_job.source_binding_hidden and db_job.source_binding_id:
        binding = session.get(HarnessProjectBinding, db_job.source_binding_id)
        if binding is not None:
            binding.binding_status = "active"
            binding.hidden_at = None
            binding.hidden_by_transfer_id = None
            binding.version += 1
            binding.updated_at = utc_now()
        db_job.source_binding_hidden = False

    all_items = list(
        session.scalars(select(TransferItem).where(TransferItem.job_id == db_job.id)).all()
    )
    restore_failures = [i for i in all_items if i.archive_state == "restore_failed"]
    if restore_failures:
        db_job.state = "partial_failure"
        db_job.error_code = "partial_restore_failure"
        db_job.error_message = f"Не удалось восстановить {len(restore_failures)} оригинал(ов)."
    else:
        db_job.state = "restored"
        db_job.error_code = None
        db_job.error_message = None
        db_job.finished_at = now
    db_job.state_version += 1
    db_job.updated_at = utc_now()
    session.commit()

    logger.info(
        "transfer.restored job_id=%s restored=%d failed=%d state=%s",
        db_job.id,
        len(to_restore) - len(restore_failures),
        len(restore_failures),
        db_job.state,
    )
    return _job_to_detail(session, db_job, data_dir=data_dir)


def get_saved_snapshot(
    session: Session,
    snapshot_id: str,
    *,
    data_dir: Path | None = None,
) -> SavedSnapshotResponse:
    """Decrypt and return a saved TranscriptSnapshot on explicit user request (never logged)."""
    snap = session.get(TranscriptSnapshot, snapshot_id)
    if snap is None or snap.deleted_at is not None:
        raise AppError("snapshot_not_found", "Сохранённая история не найдена или удалена.", 404)
    resolved_dir = data_dir_for_session(session, data_dir)
    blob_store = TransferBlobStore.for_data_dir(resolved_dir)
    raw = blob_store.get_json(snap.blob_ref)
    transcript = TranscriptV1.model_validate(raw)
    return SavedSnapshotResponse(
        id=snap.id,
        store_id=snap.store_id,
        source_kind=cast(SourceKind, snap.source_kind),
        external_session_id=snap.external_session_id,
        schema_version=snap.schema_version,
        content_sha256=snap.content_sha256,
        byte_size=snap.byte_size,
        retention_kind=snap.retention_kind,
        deleted_at=snap.deleted_at,
        transcript=transcript,
    )


def delete_saved_snapshot(
    session: Session,
    snapshot_id: str,
    *,
    now: float | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Explicitly delete a saved TranscriptSnapshot and remove its DPAPI blob if unreferenced."""
    current_now = utc_now() if now is None else now
    resolved_dir = data_dir_for_session(session, data_dir)

    begin_write(session)
    snap = session.get(TranscriptSnapshot, snapshot_id)
    if snap is None:
        raise AppError("snapshot_not_found", "Сохранённая история не найдена.", 404)
    blob_ref = snap.blob_ref
    if snap.deleted_at is None:
        snap.deleted_at = current_now
        snap.updated_at = current_now
    session.flush()

    still_used = (
        session.scalar(
            select(TranscriptSnapshot.id).where(
                TranscriptSnapshot.blob_ref == blob_ref,
                TranscriptSnapshot.deleted_at.is_(None),
            )
        )
        is not None
        or session.scalar(
            select(TransferItem.id).where(TransferItem.draft_text_blob_ref == blob_ref)
        )
        is not None
    )
    session.commit()

    blob_deleted = False
    if not still_used:
        blob_store = TransferBlobStore.for_data_dir(resolved_dir)
        blob_deleted = blob_store.delete(blob_ref)

    logger.info(
        "transfer.snapshot_deleted snapshot_id=%s blob_deleted=%s",
        snapshot_id,
        blob_deleted,
    )
    return {"id": snapshot_id, "deleted": True, "blob_deleted": blob_deleted}


SummarizerFn = Callable[[TranscriptV1, dict[str, Any], str, str | None], str]


def generate_optional_summary(
    session: Session,
    *,
    preview_id: str,
    session_id: str,
    provider_profile_id: str,
    model: str,
    custom_instruction: str | None = None,
    summarizer: SummarizerFn | None = None,
    now: float | None = None,
    data_dir: Path | None = None,
) -> TransferSummaryResponse:
    """Opt-in LLM summary for a previewed session; NEVER called automatically during transfer."""
    current_now = utc_now() if now is None else now
    resolved_dir = data_dir_for_session(session, data_dir)
    secret_store = _secret_store_for(session, resolved_dir)

    preview = session.get(TransferPreview, preview_id)
    if preview is None:
        raise AppError("preview_not_found", "Предпросмотр переноса не найден.", 404)
    if preview.expires_at < current_now:
        raise AppError("preview_expired", "Срок действия предпросмотра истёк.", 410)

    preview_data = json.loads(preview.preview_json)
    preview_item = next(
        (it for it in preview_data.get("items", []) if it.get("source_session_id") == session_id),
        None,
    )
    if preview_item is None or not preview_item.get("snapshot_id"):
        raise AppError("preview_session_not_found", "Сессия не найдена в предпросмотре.", 404)

    snap = session.get(TranscriptSnapshot, preview_item["snapshot_id"])
    if snap is None or snap.deleted_at is not None:
        raise AppError("snapshot_not_found", "Снимок истории недоступен.", 404)

    provider = session.get(ProviderConnection, provider_profile_id)
    if provider is None:
        raise AppError("provider_not_found", "Подключение LLM-провайдера не найдено.", 404)
    if provider.archived_at is not None:
        raise AppError("provider_archived", "Архивное подключение провайдера недоступно.", 409)

    conn_dict: dict[str, Any] = {
        "id": provider.id,
        "name": provider.name,
        "provider_kind": provider.provider_kind,
        "base_url": provider.base_url,
        "protocol": provider.protocol,
        "secret_reference": provider.secret_reference,
    }
    blob_ref = snap.blob_ref
    # Release DB tx BEFORE decrypting / calling LLM HTTP!
    session.rollback()

    blob_store = TransferBlobStore.for_data_dir(resolved_dir)
    transcript = TranscriptV1.model_validate(blob_store.get_json(blob_ref))

    if summarizer is not None:
        summary_text = summarizer(transcript, conn_dict, model, custom_instruction)
    else:
        if conn_dict.get("secret_reference"):
            conn_dict["secret_value"] = secret_store.get(conn_dict["secret_reference"])
        base_package, _, _ = build_context_handoff_package(transcript, max_chars=24000)
        instruction = (
            custom_instruction.strip()
            if custom_instruction and custom_instruction.strip()
            else (
                "Summarize this conversation into a concise, accurate handoff note covering "
                "the goal, key decisions, current state, and open questions. Do not invent facts."
            )
        )
        llm_request = LLMAdapterRequest(
            role="transfer_summary",
            model_id=model,
            prompt=f"{instruction}\n\n---\n\n{base_package}",
            context_package={"preview_id": preview_id, "session_id": session_id},
            params={"temperature": 0.2},
            connection=conn_dict,
        )
        llm_result = HttpLLMAdapter().run(llm_request)
        if llm_result.outcome != ExternalOutcome.SUCCEEDED or not llm_result.raw_text.strip():
            err_code = llm_result.error.code if llm_result.error else "summary_failed"
            raise AppError(
                "summary_generation_failed",
                f"Не удалось сгенерировать резюме через провайдера ({err_code}).",
                502,
            )
        summary_text = llm_result.raw_text.strip()

    digest = hashlib.sha256(summary_text.encode("utf-8")).hexdigest()
    logger.info(
        "transfer.summary_generated preview_id=%s session_id=%s model=%s chars=%d sha256=%s",
        preview_id,
        session_id,
        model,
        len(summary_text),
        digest[:12],
    )
    return TransferSummaryResponse(
        preview_id=preview_id,
        session_id=session_id,
        provider_profile_id=provider_profile_id,
        model=model,
        summary_text=summary_text,
        content_sha256=digest,
        char_count=len(summary_text),
    )


__all__ = [
    "ConflictResolution",
    "PREVIEW_TTL_SECONDS",
    "SavedSnapshotResponse",
    "SummarizerFn",
    "TEMPORARY_SNAPSHOT_TTL_SECONDS",
    "TransferAction",
    "TransferActionRequest",
    "TransferActivityInfo",
    "TransferConflictInfo",
    "TransferCreateRequest",
    "TransferItemDetail",
    "TransferJobDetail",
    "TransferJobSummary",
    "TransferMode",
    "TransferOperation",
    "TransferPreviewItem",
    "TransferPreviewRequest",
    "TransferPreviewResponse",
    "TransferSummaryRequest",
    "TransferSummaryResponse",
    "WorkspaceDiffInfo",
    "WorkspaceFolderSummary",
    "compute_job_state",
    "create_transfer",
    "delete_saved_snapshot",
    "generate_optional_summary",
    "get_saved_snapshot",
    "get_transfer",
    "list_transfers",
    "perform_transfer_action",
    "preview_transfer",
    "stop_background_draft_turns",
    "wait_for_background_draft_turns",
]
