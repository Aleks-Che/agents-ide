"""Leased background transfer worker with generation fencing and store serialization.

All external harness RPC/HTTP/CLI calls execute strictly outside SQLite write transactions.
Never log raw chat message text or draft contents.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import psutil
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    CatalogAdapterRegistry,
    CatalogConflictError,
    CatalogError,
    CatalogImportMessage,
    CatalogNotFoundError,
    CatalogProject,
    CatalogTransportError,
    CatalogUnsupportedError,
    HarnessCatalogAdapter,
    default_catalog_registry,
)
from agents_ide.domain.common import new_id, to_json, utc_now
from agents_ide.domain.transcript import (
    SourceKind,
    TranscriptRedaction,
    build_context_handoff_package,
    compute_transcript_fingerprint,
)
from agents_ide.engine.ownership import owner_may_be_alive
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    HarnessProfile,
    TranscriptSnapshot,
    TransferItem,
    TransferJob,
)
from agents_ide.security.transfer_blobs import TransferBlobStore
from agents_ide.services.transactions import begin_write
from agents_ide.services.transfers import (
    TransferMode,
    compute_job_state,
    open_catalog_adapter,
    read_transcript_from_adapter,
    transcript_to_import_messages,
    upsert_project_binding,
    upsert_session_index_provenance,
    verify_target_copy_live,
)

logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 30.0
DEFAULT_HEARTBEAT_SECONDS = 5.0


@dataclass(frozen=True)
class TransferClaim:
    job_id: str
    owner: str
    generation: int
    lease_expires_at: float


def _path_key(path: str | Path) -> str:
    try:
        resolved = str(Path(path).expanduser().resolve())
    except OSError:
        resolved = os.path.abspath(os.path.expanduser(str(path)))
    return os.path.normcase(os.path.normpath(resolved))


def _is_actively_leased(job: TransferJob, now: float) -> bool:
    if job.state != "running":
        return False
    if job.lease_expires_at is not None and job.lease_expires_at > now:
        return True
    return job.lease_owner is not None and owner_may_be_alive(job.owner_pid, job.owner_create_time)


def claim_transfer_job(
    factory: sessionmaker[Session],
    worker_id: str,
    *,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    job_id: str | None = None,
    now: float | None = None,
) -> TransferClaim | None:
    """Atomically claim the oldest eligible TransferJob with per-store serialization."""
    current_now = utc_now() if now is None else now
    with factory() as session:
        begin_write(session)

        running_jobs = list(
            session.scalars(select(TransferJob).where(TransferJob.state == "running")).all()
        )
        active_running = [j for j in running_jobs if _is_actively_leased(j, current_now)]

        busy_stores: set[str] = set()
        active_job_ids: list[str] = []
        active_store_by_job: dict[str, str] = {}
        for active in active_running:
            busy_stores.add(active.target_store_id)
            busy_stores.add(active.source_store_id)
            active_job_ids.append(active.id)
            active_store_by_job[active.id] = active.source_store_id

        busy_sessions: set[tuple[str, str]] = set()
        if active_job_ids:
            active_items = list(
                session.scalars(
                    select(TransferItem).where(
                        TransferItem.job_id.in_(active_job_ids),
                        TransferItem.state.in_(("pending", "writing", "sending_draft")),
                    )
                ).all()
            )
            for item in active_items:
                src_store = active_store_by_job.get(item.job_id)
                if src_store:
                    busy_sessions.add((src_store, item.source_session_id))

        stmt = select(TransferJob).where(TransferJob.state.in_(("queued", "running")))
        if job_id is not None:
            stmt = stmt.where(TransferJob.id == job_id)
        stmt = stmt.order_by(TransferJob.created_at.asc(), TransferJob.id.asc())
        candidates = list(session.scalars(stmt).all())

        chosen: TransferJob | None = None
        for candidate in candidates:
            if candidate.state == "running" and _is_actively_leased(candidate, current_now):
                continue
            if candidate.target_store_id in busy_stores or candidate.source_store_id in busy_stores:
                continue

            cand_items = list(
                session.scalars(
                    select(TransferItem).where(TransferItem.job_id == candidate.id)
                ).all()
            )
            if any(
                (candidate.source_store_id, it.source_session_id) in busy_sessions
                for it in cand_items
            ):
                continue

            # If taking over a crashed running job, never blindly retry in-flight writes!
            if candidate.state == "running":
                for it in cand_items:
                    if it.state == "writing":
                        it.state = "needs_reconciliation"
                        it.error_code = "worker_lost_during_write"
                        it.error_message = (
                            "Исполнитель прервался во время внешней записи; "
                            "требуется сверка с получателем."
                        )
                        it.updated_at = current_now
                        it.version += 1
                    elif it.state == "sending_draft":
                        it.state = "needs_reconciliation"
                        it.verification_state = "pending"
                        it.error_code = "owner_lost_during_draft_send"
                        it.error_message = (
                            "Процесс отправки черновика прервался до подтверждения результата; "
                            "сверьте состояние целевого чата перед повтором."
                        )
                        it.updated_at = current_now
                        it.version += 1

            chosen = candidate
            break

        if chosen is None:
            return None

        lease_expires = current_now + lease_seconds
        chosen.lease_owner = worker_id
        chosen.lease_expires_at = lease_expires
        chosen.owner_pid = os.getpid()
        chosen.owner_create_time = psutil.Process().create_time()
        chosen.generation += 1
        chosen.state = "running"
        chosen.state_version += 1
        chosen.updated_at = current_now
        claim = TransferClaim(
            job_id=chosen.id,
            owner=worker_id,
            generation=chosen.generation,
            lease_expires_at=lease_expires,
        )
        session.commit()

        logger.info(
            "transfer.job_claimed job_id=%s owner=%s generation=%d",
            claim.job_id,
            claim.owner,
            claim.generation,
        )
        return claim


def renew_transfer_lease(
    factory: sessionmaker[Session],
    claim: TransferClaim,
    *,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    cancel: threading.Event | None = None,
    now: float | None = None,
) -> bool:
    """Renew an active transfer job lease if and only if owner + generation still match."""
    current_now = utc_now() if now is None else now
    with factory() as session:
        begin_write(session, cancel=cancel)
        job = session.get(TransferJob, claim.job_id)
        if (
            job is None
            or job.state != "running"
            or job.lease_owner != claim.owner
            or job.generation != claim.generation
        ):
            return False
        job.lease_expires_at = current_now + lease_seconds
        session.commit()
        return True


def assert_transfer_fenced(session: Session, claim: TransferClaim) -> TransferJob:
    """Assert that this worker claim still owns the TransferJob (optimistic generation fence)."""
    job = session.get(TransferJob, claim.job_id)
    if job is None or job.lease_owner != claim.owner or job.generation != claim.generation:
        raise AppError(
            "transfer_lease_lost",
            "Владение заданием переноса утрачено или перехвачено новым исполнителем.",
            409,
        )
    return job


def _close_quietly(adapter: HarnessCatalogAdapter | None) -> None:
    if adapter is not None:
        with contextlib.suppress(Exception):
            adapter.close()


def _find_matching_project(
    adapter: HarnessCatalogAdapter, target_cwd: str
) -> CatalogProject | None:
    target_key = _path_key(target_cwd)
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(50):
        page = adapter.list_projects(cursor=cursor, limit=100)
        for proj in page.items:
            if _path_key(proj.canonical_path) == target_key:
                return proj
            if any(_path_key(root) == target_key for root in proj.roots):
                return proj
        if not page.has_more or not page.next_cursor or page.next_cursor in seen:
            break
        seen.add(page.next_cursor)
        cursor = page.next_cursor
    return None


def _ensure_target_project_binding(
    factory: sessionmaker[Session],
    claim: TransferClaim,
    target_adapter: HarnessCatalogAdapter,
    *,
    job_snapshot: dict[str, Any],
    pending_count: int,
) -> tuple[str | None, str | None]:
    """Ensure target project & binding exist without creating dummy chats for empty projects."""
    target_workspace = job_snapshot.get("target_workspace_path")
    existing_binding_id = job_snapshot.get("target_binding_id")
    existing_project_id = job_snapshot.get("target_project_id")
    if not target_workspace or existing_binding_id is not None:
        return existing_project_id, existing_binding_id

    target_project_id = existing_project_id
    target_project_created = False
    binding_status = "active"
    project_name = Path(target_workspace).name or "Project"

    found_proj: CatalogProject | None = None
    with contextlib.suppress(CatalogError, AppError):
        found_proj = _find_matching_project(target_adapter, target_workspace)

    if found_proj is not None:
        target_project_id = found_proj.external_project_id or target_project_id
        project_name = found_proj.name or project_name
    else:
        created_proj: CatalogProject | None = None
        try:
            created_proj = target_adapter.create_project(
                project_name,
                [target_workspace],
                idempotency_key=f"txproj-{claim.job_id}",
            )
        except (CatalogUnsupportedError, CatalogError, AppError):
            created_proj = None

        if created_proj is not None:
            target_project_id = created_proj.external_project_id
            project_name = created_proj.name or project_name
            target_project_created = True
        elif pending_count == 0:
            # Target creates projects only upon first chat; NEVER create a dummy chat!
            binding_status = "ide_only_until_first_message"

    now = utc_now()
    with factory() as session:
        begin_write(session)
        job = assert_transfer_fenced(session, claim)
        binding = upsert_project_binding(
            session,
            source_kind=cast(SourceKind, job.target_kind),
            harness_profile_id=job.target_profile_id,
            store_id=job.target_store_id,
            external_project_id=target_project_id,
            name=project_name,
            canonical_path=target_workspace,
            roots=[target_workspace],
            binding_status=binding_status,
            now=now,
        )
        job.target_binding_id = binding.id
        if target_project_id is not None:
            job.target_project_id = target_project_id
        job.target_project_created = target_project_created
        job.updated_at = now
        session.commit()
        return job.target_project_id, binding.id


def _record_item_failure(
    factory: sessionmaker[Session],
    claim: TransferClaim,
    item_id: str,
    *,
    state: str,
    verification_state: str,
    error_code: str,
    error_message: str,
    target_session_id: str | None = None,
    verification_data: dict[str, Any] | None = None,
) -> None:
    now = utc_now()
    with factory() as session:
        begin_write(session)
        assert_transfer_fenced(session, claim)
        item = session.get(TransferItem, item_id)
        if item is not None:
            item.state = state
            item.verification_state = verification_state
            item.error_code = error_code
            item.error_message = error_message
            if target_session_id is not None:
                item.target_session_id = target_session_id
            if verification_data is not None:
                item.verification_json = to_json(verification_data)
            item.updated_at = now
            item.version += 1
        session.commit()


def dispatch_transfer_once(
    factory: sessionmaker[Session],
    data_dir: Path,
    claim: TransferClaim,
    *,
    stopping: threading.Event | None = None,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
    registry: CatalogAdapterRegistry | None = None,
) -> None:
    """Execute a claimed TransferJob sequentially with lease heartbeat and generation fencing."""
    abort = threading.Event()
    finished = threading.Event()

    def _heartbeat_loop() -> None:
        last_renew = time.monotonic()
        poll_interval = max(0.05, min(heartbeat_seconds / 2.0, 0.5))
        while not finished.wait(poll_interval):
            if stopping is not None and stopping.is_set():
                abort.set()
                return
            if time.monotonic() - last_renew < heartbeat_seconds:
                continue
            try:
                ok = renew_transfer_lease(
                    factory, claim, lease_seconds=lease_seconds, cancel=finished
                )
                if not ok:
                    abort.set()
                    return
                last_renew = time.monotonic()
            except Exception:
                if not finished.is_set():
                    abort.set()
                return

    watcher = threading.Thread(
        target=_heartbeat_loop, name=f"transfer-lease-{claim.job_id[:8]}", daemon=True
    )
    watcher.start()

    source_adapter: HarnessCatalogAdapter | None = None
    target_adapter: HarnessCatalogAdapter | None = None
    blob_store = TransferBlobStore.for_data_dir(data_dir)
    reg = registry or default_catalog_registry

    try:
        # Step 1: Read initial job metadata & pending items (short read-only session)
        with factory() as session:
            job = assert_transfer_fenced(session, claim)
            source_profile = (
                session.get(HarnessProfile, job.source_profile_id)
                if job.source_profile_id
                else None
            )
            target_profile = (
                session.get(HarnessProfile, job.target_profile_id)
                if job.target_profile_id
                else None
            )
            if source_profile is not None:
                session.expunge(source_profile)
            if target_profile is not None and target_profile is not source_profile:
                session.expunge(target_profile)

            items_snapshot: list[dict[str, Any]] = [
                {
                    "id": it.id,
                    "ordinal": it.ordinal,
                    "source_session_id": it.source_session_id,
                    "source_title": it.source_title,
                    "source_cwd": it.source_cwd,
                    "target_cwd": it.target_cwd,
                    "source_fingerprint": it.source_fingerprint,
                    "source_version": it.source_version,
                    "operation_marker": it.operation_marker,
                    "mode": it.mode,
                    "conflict_resolution": it.conflict_resolution,
                    "target_title": it.target_title,
                    "target_session_id": it.target_session_id,
                    "state": it.state,
                }
                for it in session.scalars(
                    select(TransferItem)
                    .where(TransferItem.job_id == job.id)
                    .order_by(TransferItem.ordinal.asc(), TransferItem.id.asc())
                ).all()
            ]
            job_snapshot: dict[str, Any] = {
                "id": job.id,
                "operation": job.operation,
                "mode": job.mode,
                "source_kind": job.source_kind,
                "source_profile_id": job.source_profile_id,
                "source_store_id": job.source_store_id,
                "target_kind": job.target_kind,
                "target_profile_id": job.target_profile_id,
                "target_store_id": job.target_store_id,
                "source_workspace_path": job.source_workspace_path,
                "target_workspace_path": job.target_workspace_path,
                "target_project_id": job.target_project_id,
                "target_binding_id": job.target_binding_id,
                "options": json.loads(job.options_json or "{}"),
            }

        source_kind = cast(SourceKind, job_snapshot["source_kind"])
        target_kind = cast(SourceKind, job_snapshot["target_kind"])
        options: dict[str, Any] = job_snapshot["options"]
        include_tools = bool(options.get("include_tool_excerpts", False))
        include_atts = bool(options.get("include_attachments", False))
        max_context_chars = int(options.get("max_context_chars", 24000))
        filter_options: dict[str, Any] = dict(options.get("filter_options", {}))
        preview_target_bindings: dict[str, Any] = dict(options.get("preview_target_bindings", {}))
        saved_redactions: dict[str, list[dict[str, Any]]] = dict(options.get("redactions", {}))
        saved_finding_ids: dict[str, list[str]] = dict(options.get("redact_finding_ids", {}))
        preview_conflicts: dict[str, list[dict[str, Any]]] = dict(
            options.get("preview_conflicts", {})
        )
        proven_previous_copies: dict[str, dict[str, Any]] = dict(
            options.get("proven_previous_copies", {})
        )

        source_adapter = open_catalog_adapter(
            reg,
            kind=source_kind,
            profile=source_profile,
            session_factory=factory,
            data_dir=data_dir,
            workspace_path=job_snapshot["source_workspace_path"],
        )
        target_adapter = open_catalog_adapter(
            reg,
            kind=target_kind,
            profile=target_profile,
            session_factory=factory,
            data_dir=data_dir,
            workspace_path=job_snapshot["target_workspace_path"],
        )

        pending_items = [it for it in items_snapshot if it["state"] == "pending"]

        # Step 2: Ensure target project binding (handles empty binding-only project copy cleanly)
        if (
            job_snapshot["operation"] in ("copy_project", "move_project")
            or job_snapshot["target_workspace_path"]
        ):
            target_project_id, _ = _ensure_target_project_binding(
                factory,
                claim,
                target_adapter,
                job_snapshot=job_snapshot,
                pending_count=len(pending_items),
            )
            job_snapshot["target_project_id"] = target_project_id

        # Step 3: Execute each pending item sequentially (serializing writes per target store)
        for it in pending_items:
            if abort.is_set() or (stopping is not None and stopping.is_set()):
                break

            # Check cancel_requested before starting next item
            with factory() as session:
                job_row = assert_transfer_fenced(session, claim)
                if job_row.cancel_requested:
                    begin_write(session)
                    job_row = assert_transfer_fenced(session, claim)
                    rem = list(
                        session.scalars(
                            select(TransferItem).where(
                                TransferItem.job_id == job_row.id,
                                TransferItem.state == "pending",
                            )
                        ).all()
                    )
                    now = utc_now()
                    for r in rem:
                        r.state = "cancelled"
                        r.updated_at = now
                        r.version += 1
                    session.commit()
                    break

            item_id: str = it["id"]
            source_sid: str = it["source_session_id"]
            item_mode = cast(TransferMode, it["mode"])
            conflict_res: str = it["conflict_resolution"]
            target_cwd: str = (
                it["target_cwd"] or job_snapshot["target_workspace_path"] or it["source_cwd"] or ""
            )
            target_title: str = it["target_title"] or it["source_title"]

            # Handle skip conflict resolution without creating duplicates
            item_conflicts = preview_conflicts.get(source_sid, [])
            if item_conflicts and conflict_res == "skip":
                preferred = next(
                    (c for c in item_conflicts if c.get("kind") == "previous_transfer"),
                    item_conflicts[0],
                )
                now = utc_now()
                with factory() as session:
                    begin_write(session)
                    assert_transfer_fenced(session, claim)
                    db_item = session.get(TransferItem, item_id)
                    if db_item is not None:
                        db_item.state = "skipped"
                        db_item.verification_state = "skipped"
                        db_item.verification_json = to_json(
                            {
                                "skipped_due_to_conflict": True,
                                "existing_session_id": preferred.get("existing_session_id"),
                            }
                        )
                        db_item.updated_at = now
                        db_item.version += 1
                    session.commit()
                continue

            # For open_existing, NEVER trust a title-only match: require a proven prior copy
            # (or explicit target_session_id) AND live verification before marking verified!
            proven_target_sid: str | None = None
            proven_target_title: str | None = None
            if conflict_res == "open_existing":
                proven_entry = proven_previous_copies.get(source_sid)
                if isinstance(proven_entry, dict) and proven_entry.get("target_session_id"):
                    proven_target_sid = str(proven_entry["target_session_id"])
                    raw_title = proven_entry.get("target_title")
                    proven_target_title = str(raw_title) if raw_title else None
                else:
                    prev_conflict = next(
                        (
                            c
                            for c in item_conflicts
                            if c.get("kind") == "previous_transfer" and c.get("existing_session_id")
                        ),
                        None,
                    )
                    if prev_conflict is not None:
                        proven_target_sid = str(prev_conflict["existing_session_id"])
                        raw_title = prev_conflict.get("existing_title")
                        proven_target_title = str(raw_title) if raw_title else None
                    elif it.get("target_session_id"):
                        proven_target_sid = str(it["target_session_id"])
                        proven_target_title = target_title

                if not proven_target_sid:
                    _record_item_failure(
                        factory,
                        claim,
                        item_id,
                        state="failed",
                        verification_state="failed",
                        error_code="existing_copy_not_found",
                        error_message=(
                            "Доказанная существующая копия не найдена; "
                            "одноимённый чат не может использоваться как подтверждённая копия."
                        ),
                    )
                    continue

            # Pre-write source re-verification (OUTSIDE DB tx!)
            try:
                activity = source_adapter.check_activity(source_sid)
                if activity.active or activity.has_open_approval:
                    _record_item_failure(
                        factory,
                        claim,
                        item_id,
                        state="failed",
                        verification_state="pending",
                        error_code="source_active",
                        error_message=(
                            "Исходный чат активен или ожидает подтверждения; "
                            "повторите после завершения."
                        ),
                    )
                    continue

                item_redactions = [
                    TranscriptRedaction.model_validate(r)
                    for r in saved_redactions.get(source_sid, [])
                ]
                cat_sess, transcript, _ = read_transcript_from_adapter(
                    source_adapter,
                    source_sid,
                    source_profile_id=job_snapshot["source_profile_id"],
                    include_tool_excerpts=include_tools,
                    include_attachments=include_atts,
                    redactions=item_redactions,
                    redact_finding_ids=saved_finding_ids.get(source_sid, ()),
                )
                child_ids, _ = source_adapter.list_dependent_children(source_sid)
                live_fp = compute_transcript_fingerprint(
                    transcript,
                    child_session_ids=child_ids,
                    filter_options=filter_options,
                    target_binding=preview_target_bindings.get(source_sid),
                )
                if live_fp != it["source_fingerprint"]:
                    _record_item_failure(
                        factory,
                        claim,
                        item_id,
                        state="failed",
                        verification_state="pending",
                        error_code="source_changed",
                        error_message=(
                            "Исходный чат изменился после предпросмотра; обновите предпросмотр."
                        ),
                    )
                    continue
            except AppError as exc:
                if exc.code == "transfer_lease_lost":
                    raise
                _record_item_failure(
                    factory,
                    claim,
                    item_id,
                    state="failed",
                    verification_state="pending",
                    error_code=exc.code,
                    error_message=exc.message,
                )
                continue
            except Exception as exc:
                _record_item_failure(
                    factory,
                    claim,
                    item_id,
                    state="failed",
                    verification_state="pending",
                    error_code="source_read_failed",
                    error_message=f"Не удалось перечитать исходный чат ({type(exc).__name__}).",
                )
                continue

            # For open_existing with a proven prior copy: live-verify via separate connection!
            if conflict_res == "open_existing" and proven_target_sid is not None:
                expected_msgs = transcript_to_import_messages(
                    transcript,
                    include_tool_excerpts=include_tools,
                    include_attachments=include_atts,
                )
                ok, ver_res, mismatches = verify_target_copy_live(
                    target_adapter,
                    expected_store_id=job_snapshot["target_store_id"],
                    target_session_id=proven_target_sid,
                    expected_cwd=target_cwd,
                    expected_messages=expected_msgs,
                    target_kind=target_kind,
                )
                if ok and ver_res is not None:
                    now = utc_now()
                    resolved_cwd = ver_res.target_cwd or target_cwd
                    resolved_title = proven_target_title or target_title
                    with factory() as session:
                        begin_write(session)
                        job_row = assert_transfer_fenced(session, claim)
                        db_item = session.get(TransferItem, item_id)
                        if db_item is not None:
                            db_item.state = "verified"
                            db_item.verification_state = "passed"
                            db_item.target_session_id = proven_target_sid
                            db_item.target_title = resolved_title
                            db_item.target_cwd = resolved_cwd
                            db_item.error_code = None
                            db_item.error_message = None
                            db_item.verification_json = to_json(
                                {
                                    "reused_existing": True,
                                    "passed": True,
                                    "existing_session_id": proven_target_sid,
                                    "actual_count": ver_res.actual_count,
                                    "expected_count": ver_res.expected_count,
                                    "mismatches": [],
                                    "visible_in_listing": ver_res.visible_in_listing,
                                    "checked_via_separate_connection": (
                                        ver_res.checked_via_separate_connection
                                    ),
                                }
                            )
                            db_item.updated_at = now
                            db_item.version += 1
                            upsert_session_index_provenance(
                                session,
                                store_id=job_row.target_store_id,
                                harness_kind=target_kind,
                                external_session_id=proven_target_sid,
                                external_project_id=job_row.target_project_id,
                                cwd=resolved_cwd,
                                title=resolved_title,
                                message_count=ver_res.actual_count,
                                provenance={
                                    "transfer_job_id": job_row.id,
                                    "source_kind": job_row.source_kind,
                                    "source_store_id": job_row.source_store_id,
                                    "source_session_id": source_sid,
                                    "source_fingerprint": it["source_fingerprint"],
                                    "source_cwd": it["source_cwd"],
                                    "target_cwd": resolved_cwd,
                                    "mode": item_mode,
                                    "reused_existing": True,
                                },
                                now=now,
                            )
                        session.commit()
                else:
                    _record_item_failure(
                        factory,
                        claim,
                        item_id,
                        state="failed",
                        verification_state="failed",
                        error_code="existing_copy_mismatch",
                        error_message=(
                            "Существующая копия в назначении не совпадает с исходным чатом "
                            "или была удалена."
                        ),
                        target_session_id=proven_target_sid,
                        verification_data={
                            "reused_existing": False,
                            "passed": False,
                            "existing_session_id": proven_target_sid,
                            "mismatches": mismatches,
                        },
                    )
                continue

            # Record durable intent BEFORE external write (short fenced begin_write tx)
            intent_now = utc_now()
            with factory() as session:
                begin_write(session)
                assert_transfer_fenced(session, claim)
                db_item = session.get(TransferItem, item_id)
                if db_item is None or db_item.state != "pending":
                    session.commit()
                    continue
                db_item.state = "writing"
                db_item.intent_recorded_at = intent_now
                db_item.attempt_count += 1
                db_item.updated_at = intent_now
                db_item.version += 1
                session.commit()

            # Execute external write & separate-connection verification OUTSIDE DB tx!
            try:
                if item_mode == "full_import":
                    import_msgs = transcript_to_import_messages(
                        transcript,
                        include_tool_excerpts=include_tools,
                        include_attachments=include_atts,
                    )
                    imp_res = target_adapter.import_transcript(
                        cwd=target_cwd,
                        title=target_title,
                        messages=import_msgs,
                        marker=it["operation_marker"],
                        project_id=job_snapshot["target_project_id"],
                        conflict_resolution=conflict_res,
                    )
                    ver_res = target_adapter.verify_session(
                        session_id=imp_res.target_session_id,
                        expected_cwd=imp_res.target_cwd,
                        expected_messages=import_msgs,
                        mode="full_import",
                    )
                    ver_payload = {
                        "passed": ver_res.passed,
                        "actual_count": ver_res.actual_count,
                        "expected_count": ver_res.expected_count,
                        "mismatches": ver_res.mismatches,
                        "visible_in_listing": ver_res.visible_in_listing,
                        "checked_via_separate_connection": ver_res.checked_via_separate_connection,
                    }
                    now = utc_now()
                    with factory() as session:
                        begin_write(session)
                        job_row = assert_transfer_fenced(session, claim)
                        db_item = session.get(TransferItem, item_id)
                        if db_item is not None:
                            db_item.target_session_id = imp_res.target_session_id
                            db_item.target_title = imp_res.target_title
                            db_item.target_cwd = imp_res.target_cwd
                            db_item.verification_json = to_json(ver_payload)
                            if ver_res.passed and ver_res.checked_via_separate_connection:
                                db_item.state = "verified"
                                db_item.verification_state = "passed"
                                db_item.error_code = None
                                db_item.error_message = None
                                upsert_session_index_provenance(
                                    session,
                                    store_id=job_row.target_store_id,
                                    harness_kind=target_kind,
                                    external_session_id=imp_res.target_session_id,
                                    external_project_id=imp_res.metadata.get("project_id")
                                    or job_row.target_project_id,
                                    cwd=imp_res.target_cwd,
                                    title=imp_res.target_title,
                                    message_count=ver_res.actual_count,
                                    provenance={
                                        "transfer_job_id": job_row.id,
                                        "source_kind": job_row.source_kind,
                                        "source_store_id": job_row.source_store_id,
                                        "source_session_id": source_sid,
                                        "source_fingerprint": it["source_fingerprint"],
                                        "source_cwd": it["source_cwd"],
                                        "target_cwd": imp_res.target_cwd,
                                        "mode": "full_import",
                                    },
                                    now=now,
                                )
                            else:
                                db_item.state = "failed"
                                db_item.verification_state = "failed"
                                db_item.error_code = "verification_failed"
                                db_item.error_message = (
                                    "Копия создана, но не прошла проверку через отдельное "
                                    "соединение."
                                )
                            db_item.updated_at = now
                            db_item.version += 1
                        session.commit()

                elif item_mode == "context_handoff":
                    ctx_text, ctx_losses, ctx_truncated = build_context_handoff_package(
                        transcript,
                        max_chars=max_context_chars,
                        include_tool_excerpts=include_tools,
                        include_attachments_meta=include_atts,
                        provenance_note=(
                            f"Saved in Agents IDE from {source_kind} "
                            f"({job_snapshot['source_store_id']})"
                        ),
                    )
                    saved_blob_ref, saved_sha, saved_size = blob_store.put_json(
                        transcript.model_copy(
                            update={"fingerprint_sha256": it["source_fingerprint"]}
                        ).model_dump(mode="json")
                    )
                    created = target_adapter.create_session(
                        cwd=target_cwd,
                        title=target_title,
                        project_id=job_snapshot["target_project_id"],
                        marker=it["operation_marker"],
                    )
                    inj_res = target_adapter.inject_context(
                        session_id=created.external_session_id,
                        context_text=ctx_text,
                        description=(f"Context handoff from {source_kind}:{source_sid}"),
                    )
                    ver_res = target_adapter.verify_session(
                        session_id=created.external_session_id,
                        expected_cwd=created.cwd or target_cwd,
                        expected_messages=[CatalogImportMessage(role="user", text=ctx_text)],
                        mode="context_handoff",
                    )
                    hidden_until_first_turn = (
                        target_kind in {"codex", "antigravity"}
                        or bool(inj_res.get("hidden_until_first_turn"))
                        or not ver_res.visible_in_listing
                    )
                    ver_payload = {
                        "passed": ver_res.passed,
                        "actual_count": ver_res.actual_count,
                        "expected_count": ver_res.expected_count,
                        "mismatches": ver_res.mismatches,
                        "visible_in_listing": ver_res.visible_in_listing,
                        "hidden_until_first_turn": hidden_until_first_turn,
                        "checked_via_separate_connection": ver_res.checked_via_separate_connection,
                        "model_context_chars": len(ctx_text),
                        "full_history_messages": len(transcript.messages),
                        "truncated": ctx_truncated,
                    }
                    now = utc_now()
                    saved_snap_id = new_id()
                    with factory() as session:
                        begin_write(session)
                        job_row = assert_transfer_fenced(session, claim)
                        session.add(
                            TranscriptSnapshot(
                                id=saved_snap_id,
                                store_id=job_row.source_store_id,
                                source_kind=job_row.source_kind,
                                external_session_id=source_sid,
                                schema_version="TranscriptV1",
                                content_sha256=saved_sha,
                                byte_size=saved_size,
                                blob_ref=saved_blob_ref,
                                retention_kind="saved_history",
                                expires_at=None,
                                deleted_at=None,
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        db_item = session.get(TransferItem, item_id)
                        if db_item is not None:
                            db_item.snapshot_id = saved_snap_id
                            db_item.target_session_id = created.external_session_id
                            db_item.target_title = created.title
                            db_item.target_cwd = created.cwd or target_cwd
                            db_item.losses_json = to_json(
                                [loss.model_dump(mode="json") for loss in ctx_losses]
                            )
                            db_item.verification_json = to_json(ver_payload)
                            if ver_res.passed and ver_res.checked_via_separate_connection:
                                db_item.state = "verified"
                                db_item.verification_state = "passed"
                                db_item.error_code = None
                                db_item.error_message = None
                                upsert_session_index_provenance(
                                    session,
                                    store_id=job_row.target_store_id,
                                    harness_kind=target_kind,
                                    external_session_id=created.external_session_id,
                                    external_project_id=created.external_project_id
                                    or job_row.target_project_id,
                                    cwd=created.cwd or target_cwd,
                                    title=created.title,
                                    message_count=ver_res.actual_count,
                                    provenance={
                                        "transfer_job_id": job_row.id,
                                        "source_kind": job_row.source_kind,
                                        "source_store_id": job_row.source_store_id,
                                        "source_session_id": source_sid,
                                        "source_fingerprint": it["source_fingerprint"],
                                        "saved_snapshot_id": saved_snap_id,
                                        "mode": "context_handoff",
                                        "hidden_until_first_turn": hidden_until_first_turn,
                                        "model_context_chars": len(ctx_text),
                                        "full_history_messages": len(transcript.messages),
                                    },
                                    now=now,
                                )
                            else:
                                db_item.state = "failed"
                                db_item.verification_state = "failed"
                                db_item.error_code = "verification_failed"
                                db_item.error_message = (
                                    "Сессия передачи контекста не прошла проверку."
                                )
                            db_item.updated_at = now
                            db_item.version += 1
                        session.commit()

                else:  # first_message_draft — ZERO LLM calls!
                    draft_text, draft_losses, draft_truncated = build_context_handoff_package(
                        transcript,
                        max_chars=max_context_chars,
                        include_tool_excerpts=include_tools,
                        include_attachments_meta=include_atts,
                        provenance_note=(
                            f"Saved in Agents IDE from {source_kind} "
                            f"({job_snapshot['source_store_id']})"
                        ),
                    )
                    draft_ref, draft_sha, draft_size = blob_store.put_bytes(
                        draft_text.encode("utf-8")
                    )
                    saved_blob_ref, saved_sha, saved_size = blob_store.put_json(
                        transcript.model_copy(
                            update={"fingerprint_sha256": it["source_fingerprint"]}
                        ).model_dump(mode="json")
                    )
                    created = target_adapter.create_session(
                        cwd=target_cwd,
                        title=target_title,
                        project_id=job_snapshot["target_project_id"],
                        marker=it["operation_marker"],
                    )
                    ver_res = target_adapter.verify_session(
                        session_id=created.external_session_id,
                        expected_cwd=created.cwd or target_cwd,
                        expected_messages=[],
                        mode="first_message_draft",
                    )
                    draft_hidden_until_first_turn = target_kind in {"codex", "antigravity"}
                    ver_payload = {
                        "passed": ver_res.passed,
                        "checked_via_separate_connection": ver_res.checked_via_separate_connection,
                        "visible_in_listing": ver_res.visible_in_listing,
                        "hidden_until_first_turn": draft_hidden_until_first_turn,
                        "awaiting_explicit_send": True,
                        "draft_sha256": draft_sha,
                        "draft_bytes": draft_size,
                        "truncated": draft_truncated,
                    }
                    now = utc_now()
                    saved_snap_id = new_id()
                    with factory() as session:
                        begin_write(session)
                        job_row = assert_transfer_fenced(session, claim)
                        session.add(
                            TranscriptSnapshot(
                                id=saved_snap_id,
                                store_id=job_row.source_store_id,
                                source_kind=job_row.source_kind,
                                external_session_id=source_sid,
                                schema_version="TranscriptV1",
                                content_sha256=saved_sha,
                                byte_size=saved_size,
                                blob_ref=saved_blob_ref,
                                retention_kind="saved_history",
                                expires_at=None,
                                deleted_at=None,
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        db_item = session.get(TransferItem, item_id)
                        if db_item is not None:
                            db_item.snapshot_id = saved_snap_id
                            db_item.draft_text_blob_ref = draft_ref
                            db_item.target_session_id = created.external_session_id
                            db_item.target_title = created.title
                            db_item.target_cwd = created.cwd or target_cwd
                            db_item.losses_json = to_json(
                                [loss.model_dump(mode="json") for loss in draft_losses]
                            )
                            db_item.verification_json = to_json(ver_payload)
                            db_item.state = "draft_ready"
                            db_item.verification_state = "passed" if ver_res.passed else "pending"
                            db_item.error_code = None
                            db_item.error_message = None
                            db_item.updated_at = now
                            db_item.version += 1
                            upsert_session_index_provenance(
                                session,
                                store_id=job_row.target_store_id,
                                harness_kind=target_kind,
                                external_session_id=created.external_session_id,
                                external_project_id=created.external_project_id
                                or job_row.target_project_id,
                                cwd=created.cwd or target_cwd,
                                title=created.title,
                                message_count=0,
                                provenance={
                                    "transfer_job_id": job_row.id,
                                    "source_kind": job_row.source_kind,
                                    "source_store_id": job_row.source_store_id,
                                    "source_session_id": source_sid,
                                    "source_fingerprint": it["source_fingerprint"],
                                    "saved_snapshot_id": saved_snap_id,
                                    "mode": "first_message_draft",
                                    "hidden_until_first_turn": draft_hidden_until_first_turn,
                                    "awaiting_explicit_send": True,
                                },
                                now=now,
                            )
                        session.commit()

            except AppError as exc:
                if exc.code == "transfer_lease_lost":
                    raise
                if isinstance(exc, CatalogTransportError):
                    # Ambiguous external outcome AFTER intent recorded -> MUST reconcile!
                    _record_item_failure(
                        factory,
                        claim,
                        item_id,
                        state="needs_reconciliation",
                        verification_state="pending",
                        error_code=exc.code,
                        error_message=(
                            "Потерян ответ получателя во время записи; "
                            "выполните сверку для исключения дубликата."
                        ),
                    )
                elif isinstance(
                    exc, (CatalogConflictError, CatalogUnsupportedError, CatalogNotFoundError)
                ) or (isinstance(exc, CatalogError) and exc.status < 500):
                    # Definite non-ambiguous failure; continue remaining items!
                    _record_item_failure(
                        factory,
                        claim,
                        item_id,
                        state="failed",
                        verification_state="failed",
                        error_code=exc.code,
                        error_message=exc.message,
                    )
                else:
                    # 5xx / unknown error after intent -> reconcile rather than blindly duplicate
                    _record_item_failure(
                        factory,
                        claim,
                        item_id,
                        state="needs_reconciliation",
                        verification_state="pending",
                        error_code=exc.code,
                        error_message=(
                            "Результат внешней записи не подтверждён; требуется сверка."
                        ),
                    )
            except (TimeoutError, ConnectionError, OSError) as exc:
                _record_item_failure(
                    factory,
                    claim,
                    item_id,
                    state="needs_reconciliation",
                    verification_state="pending",
                    error_code="transport_error",
                    error_message=(
                        f"Сбой связи при внешней записи ({type(exc).__name__}); требуется сверка."
                    ),
                )
            except Exception as exc:
                _record_item_failure(
                    factory,
                    claim,
                    item_id,
                    state="needs_reconciliation",
                    verification_state="pending",
                    error_code="unexpected_write_error",
                    error_message=(
                        f"Непредвиденная ошибка во время записи ({type(exc).__name__}); "
                        "требуется сверка."
                    ),
                )

            logger.info(
                "transfer.item_processed job_id=%s item_id=%s mode=%s",
                claim.job_id,
                item_id,
                item_mode,
            )

        # Step 4: Finalize aggregate job state inside short fenced write tx
        now = utc_now()
        with factory() as session:
            begin_write(session)
            final_job = session.get(TransferJob, claim.job_id)
            if (
                final_job is not None
                and final_job.lease_owner == claim.owner
                and final_job.generation == claim.generation
            ):
                all_items = list(
                    session.scalars(
                        select(TransferItem)
                        .where(TransferItem.job_id == final_job.id)
                        .order_by(TransferItem.ordinal.asc())
                    ).all()
                )
                has_pending = any(i.state == "pending" for i in all_items)
                if abort.is_set() and has_pending and not final_job.cancel_requested:
                    final_job.state = "queued"
                else:
                    final_job.state = compute_job_state(final_job, all_items)
                    if final_job.state in {"completed", "failed", "partial_failure", "cancelled"}:
                        final_job.finished_at = now
                summary = json.loads(final_job.summary_json or "{}")
                summary["counts"] = {
                    "total": len(all_items),
                    "verified": sum(1 for i in all_items if i.state == "verified"),
                    "draft_ready": sum(1 for i in all_items if i.state == "draft_ready"),
                    "failed": sum(1 for i in all_items if i.state == "failed"),
                    "skipped": sum(1 for i in all_items if i.state == "skipped"),
                    "needs_reconciliation": sum(
                        1 for i in all_items if i.state == "needs_reconciliation"
                    ),
                    "cancelled": sum(1 for i in all_items if i.state == "cancelled"),
                }
                final_job.summary_json = to_json(summary)
                final_job.state_version += 1
                final_job.updated_at = now
                session.commit()

                logger.info(
                    "transfer.job_settled job_id=%s state=%s generation=%d",
                    final_job.id,
                    final_job.state,
                    claim.generation,
                )
    except AppError as exc:
        if exc.code == "transfer_lease_lost":
            logger.warning(
                "transfer.lease_lost job_id=%s owner=%s generation=%d",
                claim.job_id,
                claim.owner,
                claim.generation,
            )
            return
        raise
    finally:
        finished.set()
        watcher.join(timeout=2.0)
        _close_quietly(source_adapter)
        _close_quietly(target_adapter)
        with contextlib.suppress(Exception), factory() as session:
            begin_write(session)
            cleanup_job = session.get(TransferJob, claim.job_id)
            if (
                cleanup_job is not None
                and cleanup_job.lease_owner == claim.owner
                and cleanup_job.generation == claim.generation
            ):
                cleanup_job.lease_owner = None
                cleanup_job.lease_expires_at = None
                cleanup_job.owner_pid = None
                cleanup_job.owner_create_time = None
                session.commit()


__all__ = [
    "DEFAULT_HEARTBEAT_SECONDS",
    "DEFAULT_LEASE_SECONDS",
    "TransferClaim",
    "assert_transfer_fenced",
    "claim_transfer_job",
    "dispatch_transfer_once",
    "renew_transfer_lease",
]
