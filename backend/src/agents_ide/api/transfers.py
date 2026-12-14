"""API router for native harness catalogs, native chats, and harness transfers."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy.orm import Session

from agents_ide.api.deps import get_session
from agents_ide.domain.common import utc_now
from agents_ide.domain.schemas import ApiModel, ApiOutput, HarnessCapabilityReport
from agents_ide.persistence.models import TranscriptSnapshot
from agents_ide.services import harness_capabilities, native_chats, transfers
from agents_ide.services.native_chats import (
    NativeMessagePage,
    NativeSessionItem,
    NativeSessionPage,
    NativeTurnRecord,
    ProfileProjectPage,
    UnifiedProjectList,
    WorkspaceComparison,
    WorkspaceInspection,
)
from agents_ide.services.transfers import (
    SavedSnapshotResponse,
    TransferActionRequest,
    TransferCreateRequest,
    TransferJobDetail,
    TransferJobSummary,
    TransferPreviewRequest,
    TransferPreviewResponse,
    TransferSummaryRequest,
    TransferSummaryResponse,
)

router = APIRouter(prefix="/api", tags=["transfers"])

SessionDep = Annotated[Session, Depends(get_session, scope="function")]


def _data_dir(session: Session) -> Path | None:
    raw = session.info.get("data_dir")
    if isinstance(raw, Path):
        return raw
    if isinstance(raw, str) and raw:
        return Path(raw)
    return None


# ------------------------------------------------------------------ Request/Response DTOs


class CreateNativeSessionRequest(ApiModel):
    cwd: str = Field(min_length=1, max_length=1024)
    title: str = Field(min_length=1, max_length=256)
    parent_session_id: str | None = Field(default=None, max_length=256)
    project_id: str | None = Field(default=None, max_length=256)


class SendNativeTurnRequest(ApiModel):
    text: str = Field(min_length=1, max_length=200000)
    model: str | None = Field(default=None, max_length=256)


class ResolveNativePermissionRequest(ApiModel):
    decision: (
        Literal[
            "allow",
            "approve",
            "allow_once",
            "allow_always",
            "deny",
            "reject",
            "reject_once",
            "reject_always",
            "cancel",
        ]
        | None
    ) = None
    option_id: str | None = Field(default=None, max_length=256)


class InspectWorkspaceRequest(ApiModel):
    path: str = Field(min_length=1, max_length=1024)
    source_path: str | None = Field(default=None, max_length=1024)


class WorkspaceInspectionResponse(ApiOutput):
    inspection: WorkspaceInspection
    comparison: WorkspaceComparison | None = None


class SnapshotDeleteResponse(ApiOutput):
    snapshot_id: str
    deleted: bool
    deleted_at: float
    blob_deleted: bool = False


# ------------------------------------------------------------------ Capability transfer probe


@router.post(
    "/harness_profiles/{profile_id}/capabilities/transfer_probe",
    response_model=HarnessCapabilityReport,
)
def probe_transfer_capabilities_endpoint(
    session: SessionDep,
    profile_id: str,
) -> HarnessCapabilityReport:
    return harness_capabilities.probe_transfer_capabilities(session, profile_id)


# ------------------------------------------------------------ Profile Native Catalog & Sessions


@router.get(
    "/harness_profiles/{profile_id}/projects",
    response_model=ProfileProjectPage,
)
def list_profile_projects_endpoint(
    session: SessionDep,
    profile_id: str,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    include_hidden: bool = Query(default=False),
) -> ProfileProjectPage:
    return native_chats.list_profile_projects(
        session,
        profile_id,
        cursor=cursor,
        limit=limit,
        include_hidden=include_hidden,
    )


@router.get(
    "/harness_profiles/{profile_id}/sessions",
    response_model=NativeSessionPage,
)
def list_profile_sessions_endpoint(
    session: SessionDep,
    profile_id: str,
    project_id: str | None = Query(default=None),
    cwd: str | None = Query(default=None),
    archived: bool = Query(default=False),
    session_kind: Literal["main", "branch", "service"] | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> NativeSessionPage:
    return native_chats.list_profile_sessions(
        session,
        profile_id,
        project_id=project_id,
        cwd=cwd,
        archived=archived,
        session_kind=session_kind,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/harness_profiles/{profile_id}/sessions/{session_id}/messages",
    response_model=NativeMessagePage,
)
def list_native_session_messages_endpoint(
    session: SessionDep,
    profile_id: str,
    session_id: str,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> NativeMessagePage:
    return native_chats.list_session_messages(
        session,
        profile_id,
        session_id,
        cursor=cursor,
        limit=limit,
        data_dir=_data_dir(session),
    )


@router.post(
    "/harness_profiles/{profile_id}/sessions",
    response_model=NativeSessionItem,
    status_code=201,
)
def create_native_session_endpoint(
    session: SessionDep,
    profile_id: str,
    payload: CreateNativeSessionRequest,
) -> NativeSessionItem:
    return native_chats.create_native_session(
        session,
        profile_id,
        cwd=payload.cwd,
        title=payload.title,
        parent_session_id=payload.parent_session_id,
        project_id=payload.project_id,
    )


@router.post(
    "/harness_profiles/{profile_id}/sessions/{session_id}/turns",
    response_model=NativeTurnRecord,
    status_code=201,
)
def send_native_turn_endpoint(
    session: SessionDep,
    profile_id: str,
    session_id: str,
    payload: SendNativeTurnRequest,
) -> NativeTurnRecord:
    return native_chats.send_native_turn(
        session,
        profile_id,
        session_id,
        text=payload.text,
        model=payload.model,
    )


@router.get(
    "/harness_profiles/{profile_id}/sessions/{session_id}/turns",
    response_model=list[NativeTurnRecord],
)
def list_native_turns_endpoint(
    profile_id: str,
    session_id: str,
) -> list[NativeTurnRecord]:
    return native_chats.list_native_turns(profile_id, session_id)


@router.get(
    "/harness_profiles/{profile_id}/sessions/{session_id}/turns/{turn_id}",
    response_model=NativeTurnRecord,
)
def get_native_turn_endpoint(
    profile_id: str,
    session_id: str,
    turn_id: str,
) -> NativeTurnRecord:
    return native_chats.get_native_turn(profile_id, session_id, turn_id)


@router.post(
    "/harness_profiles/{profile_id}/sessions/{session_id}/turns/{turn_id}/permissions/{request_id}",
    response_model=NativeTurnRecord,
)
def resolve_native_turn_permission_endpoint(
    profile_id: str,
    session_id: str,
    turn_id: str,
    request_id: str,
    payload: ResolveNativePermissionRequest,
) -> NativeTurnRecord:
    return native_chats.resolve_native_turn_permission(
        profile_id,
        session_id,
        turn_id,
        request_id,
        decision=payload.decision,
        option_id=payload.option_id,
    )


# ------------------------------------------------------------------ Unified Catalog & Inspection


@router.get("/catalog/projects", response_model=UnifiedProjectList)
def list_unified_projects_endpoint(
    session: SessionDep,
    source_filter: Literal["all", "ide", "codex", "opencode", "antigravity"] = Query(default="all"),
    profile_id: str | None = Query(default=None),
    include_hidden: bool = Query(default=False),
) -> UnifiedProjectList:
    return native_chats.list_unified_projects(
        session,
        source_filter=source_filter,
        profile_id=profile_id,
        include_hidden=include_hidden,
        data_dir=_data_dir(session),
    )


@router.get("/catalog/sessions", response_model=NativeSessionPage)
def list_unified_sessions_endpoint(
    session: SessionDep,
    source_filter: Literal["all", "ide", "codex", "opencode", "antigravity"] = Query(default="all"),
    profile_id: str | None = Query(default=None),
    local_project_id: str | None = Query(default=None),
    cwd: str | None = Query(default=None),
    archived: bool = Query(default=False),
    session_kind: Literal["main", "branch", "service"] | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> NativeSessionPage:
    return native_chats.list_unified_sessions(
        session,
        source_filter=source_filter,
        profile_id=profile_id,
        local_project_id=local_project_id,
        cwd=cwd,
        archived=archived,
        session_kind=session_kind,
        cursor=cursor,
        limit=limit,
        data_dir=_data_dir(session),
    )


@router.post("/catalog/inspect_workspace", response_model=WorkspaceInspectionResponse)
def inspect_workspace_endpoint(
    session: SessionDep,
    payload: InspectWorkspaceRequest,
) -> WorkspaceInspectionResponse:
    if payload.source_path is not None:
        comparison = native_chats.compare_workspaces(payload.source_path, payload.path, session)
        return WorkspaceInspectionResponse(
            inspection=comparison.target_inspection,
            comparison=comparison,
        )
    inspection = native_chats.inspect_workspace_path(payload.path, session)
    return WorkspaceInspectionResponse(inspection=inspection, comparison=None)


# ------------------------------------------------------------------ Transfers (static paths first)


@router.post("/transfers/preview", response_model=TransferPreviewResponse)
def preview_transfer_endpoint(
    session: SessionDep,
    payload: TransferPreviewRequest,
) -> TransferPreviewResponse:
    return transfers.preview_transfer(session, payload, data_dir=_data_dir(session))


@router.post("/transfers/summarize", response_model=TransferSummaryResponse)
def summarize_transfer_endpoint(
    session: SessionDep,
    payload: TransferSummaryRequest,
) -> TransferSummaryResponse:
    return transfers.generate_optional_summary(
        session,
        preview_id=payload.preview_id,
        session_id=payload.session_id,
        provider_profile_id=payload.provider_profile_id,
        model=payload.model,
        custom_instruction=payload.custom_instruction,
        data_dir=_data_dir(session),
    )


@router.get("/transfers/snapshots/{snapshot_id}", response_model=SavedSnapshotResponse)
def get_transfer_snapshot_endpoint(
    session: SessionDep,
    snapshot_id: str,
) -> SavedSnapshotResponse:
    return transfers.get_saved_snapshot(session, snapshot_id, data_dir=_data_dir(session))


@router.delete("/transfers/snapshots/{snapshot_id}", response_model=SnapshotDeleteResponse)
def delete_transfer_snapshot_endpoint(
    session: SessionDep,
    snapshot_id: str,
) -> SnapshotDeleteResponse:
    now = utc_now()
    result = transfers.delete_saved_snapshot(
        session,
        snapshot_id,
        now=now,
        data_dir=_data_dir(session),
    )
    snap = session.get(TranscriptSnapshot, snapshot_id)
    deleted_at = snap.deleted_at if snap is not None and snap.deleted_at is not None else now
    return SnapshotDeleteResponse(
        snapshot_id=str(result.get("id") or snapshot_id),
        deleted=bool(result.get("deleted", True)),
        deleted_at=deleted_at,
        blob_deleted=bool(result.get("blob_deleted", False)),
    )


@router.post("/transfers", response_model=TransferJobDetail, status_code=201)
def create_transfer_endpoint(
    session: SessionDep,
    payload: TransferCreateRequest,
) -> TransferJobDetail:
    return transfers.create_transfer(session, payload, data_dir=_data_dir(session))


@router.get("/transfers", response_model=list[TransferJobSummary])
def list_transfers_endpoint(
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=200),
    state: str | None = Query(default=None),
) -> list[TransferJobSummary]:
    return transfers.list_transfers(session, limit=limit, state=state)


@router.get("/transfers/{transfer_id}", response_model=TransferJobDetail)
def get_transfer_endpoint(
    session: SessionDep,
    transfer_id: str,
    include_draft_text: bool = Query(default=True),
) -> TransferJobDetail:
    return transfers.get_transfer(
        session,
        transfer_id,
        include_draft_text=include_draft_text,
        data_dir=_data_dir(session),
    )


@router.post("/transfers/{transfer_id}/actions", response_model=TransferJobDetail)
def transfer_action_endpoint(
    session: SessionDep,
    transfer_id: str,
    payload: TransferActionRequest,
) -> TransferJobDetail:
    return transfers.perform_transfer_action(
        session,
        transfer_id,
        action=payload.action,
        expected_version=payload.expected_version,
        draft_text=payload.draft_text,
        item_id=payload.item_id,
        data_dir=_data_dir(session),
    )
