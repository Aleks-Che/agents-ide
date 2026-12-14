"""Integration & fault-injection tests for the Transfer Engine & Worker Queue."""

from __future__ import annotations

import json
import logging
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    CatalogActivity,
    CatalogAdapterRegistry,
    CatalogConflictError,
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
    CatalogUnsupportedError,
    CatalogVerificationResult,
    HarnessCatalogAdapter,
    SourceKind,
    TransferMode,
    compute_store_id,
)
from agents_ide.config import Settings
from agents_ide.domain.schemas import ChatCreate, MessageCreate, ProjectCreate
from agents_ide.engine.transfer_worker import (
    TransferClaim,
    assert_transfer_fenced,
    claim_transfer_job,
    dispatch_transfer_once,
    renew_transfer_lease,
)
from agents_ide.errors import AppError
from agents_ide.persistence.database import create_database, migrate
from agents_ide.persistence.models import (
    Chat,
    HarnessProfile,
    HarnessProjectBinding,
    HarnessSessionIndex,
    Project,
    ProviderConnection,
    TransferItem,
    TransferJob,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.security.native_credentials import fingerprint
from agents_ide.services import chats as chat_service
from agents_ide.services import projects as project_service
from agents_ide.services.harness_capabilities import _store_fingerprint
from agents_ide.services.transfers import (
    TransferCreateRequest,
    TransferPreviewRequest,
    create_transfer,
    delete_saved_snapshot,
    generate_optional_summary,
    get_saved_snapshot,
    get_transfer,
    list_transfers,
    perform_transfer_action,
    preview_transfer,
)

# ---------------------------------------------------------------------------
# In-memory fault-injectable catalog adapter for Codex & OpenCode harnesses
# ---------------------------------------------------------------------------


@dataclass
class _StoredSession:
    session: CatalogSession
    messages: list[CatalogMessage] = field(default_factory=list)
    injected_context: list[str] = field(default_factory=list)
    turns_sent: list[str] = field(default_factory=list)
    children: list[str] = field(default_factory=list)
    child_list_complete: bool = True
    activity: CatalogActivity = field(default_factory=lambda: CatalogActivity(active=False))
    marker: str | None = None
    visible_in_listing: bool = True


class FakeHarnessCatalogAdapter(HarnessCatalogAdapter):
    """Stateful fake adapter supporting Codex/OpenCode semantics & fault injection."""

    def __init__(
        self,
        kind: Literal["codex", "opencode"],
        store_key: str,
        *,
        supports_full_import: bool = True,
        supports_create_project: bool = True,
        supports_archive: bool = True,
        supports_restore: bool = True,
        default_child_complete: bool = True,
        hidden_until_first_turn: bool = False,
    ) -> None:
        self._kind: SourceKind = kind
        self._store_id = compute_store_id(kind, home_dir=store_key, data_dir=store_key)
        self.supports_full_import = supports_full_import
        self.supports_create_project = supports_create_project
        self.supports_archive = supports_archive
        self.supports_restore = supports_restore
        self.default_child_complete = default_child_complete
        self.hidden_until_first_turn = hidden_until_first_turn

        self.projects: dict[str, CatalogProject] = {}
        self.sessions: dict[str, _StoredSession] = {}
        self.llm_turns_called: int = 0
        self.create_session_calls: int = 0
        self.import_calls: int = 0
        self.verify_calls: int = 0

        # Fault injection knobs
        self.drop_after_create_for_titles: set[str] = set()
        self.fail_import_for_titles: set[str] = set()
        self.fail_archive_for_sids: set[str] = set()

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return self._kind

    def seed_session(
        self,
        sid: str,
        *,
        title: str,
        cwd: str,
        messages: list[CatalogMessage],
        project_id: str | None = None,
        session_kind: Literal["main", "branch", "service"] = "main",
        archived: bool = False,
        children: list[str] | None = None,
        child_list_complete: bool | None = None,
        activity: CatalogActivity | None = None,
        version: int = 1,
    ) -> None:
        now = time.time()
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=None,
            session_kind=session_kind,
            cwd=cwd,
            title=title,
            archived=archived,
            created_at=now,
            updated_at=now,
            message_count=len(messages),
            version=version,
            metadata={},
        )
        self.sessions[sid] = _StoredSession(
            session=sess,
            messages=list(messages),
            children=list(children or []),
            child_list_complete=(
                self.default_child_complete if child_list_complete is None else child_list_complete
            ),
            activity=activity or CatalogActivity(active=False),
        )

    def append_message(self, sid: str, role: Literal["user", "assistant"], text: str) -> None:
        stored = self.sessions[sid]
        stored.messages.append(
            CatalogMessage(
                ordinal=len(stored.messages),
                external_id=f"m-{uuid.uuid4().hex[:8]}",
                role=role,
                created_at=time.time(),
                parts=[CatalogMessagePart(type="text", text=text)],
            )
        )
        stored.session.message_count = len(stored.messages)
        stored.session.updated_at = time.time()

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        return CatalogPage(items=list(self.projects.values())[:limit])

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        if not self.supports_create_project:
            return None
        pid = f"proj-{uuid.uuid4().hex[:10]}"
        proj = CatalogProject(
            external_project_id=pid,
            name=name,
            canonical_path=roots[0],
            roots=list(roots),
            source_kind=self._kind,
            store_id=self._store_id,
        )
        self.projects[pid] = proj
        return proj

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        offset = int(cursor) if cursor is not None else 0
        matched: list[CatalogSession] = []
        for stored in self.sessions.values():
            s = stored.session
            if s.archived != archived:
                continue
            if not stored.visible_in_listing:
                continue
            if project_id is not None and s.external_project_id != project_id:
                continue
            if cwd is not None and s.cwd and Path(s.cwd).resolve() != Path(cwd).resolve():
                continue
            matched.append(s)
        page_items = matched[offset : offset + limit]
        has_more = offset + limit < len(matched)
        next_cursor = str(offset + limit) if has_more else None
        return CatalogPage(items=page_items, next_cursor=next_cursor, has_more=has_more)

    def get_session(self, session_id: str) -> CatalogSession | None:
        stored = self.sessions.get(session_id)
        return stored.session if stored else None

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        offset = int(cursor) if cursor is not None else 0
        chunk = stored.messages[offset : offset + limit]
        has_more = offset + limit < len(stored.messages)
        return CatalogPage(
            items=chunk,
            next_cursor=str(offset + limit) if has_more else None,
            has_more=has_more,
        )

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        return stored.session, list(stored.messages), []

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        self.create_session_calls += 1
        sid = f"{self._kind}-ses-{uuid.uuid4().hex[:10]}"
        now = time.time()
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=parent_session_id,
            session_kind="main",
            cwd=cwd,
            title=title,
            archived=False,
            created_at=now,
            updated_at=now,
            message_count=0,
            version=1,
            metadata={"agents_ide_marker": marker} if marker else {},
        )
        self.sessions[sid] = _StoredSession(
            session=sess,
            messages=[],
            marker=marker,
            visible_in_listing=not self.hidden_until_first_turn,
        )
        return sess

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        self.llm_turns_called += 1
        stored.turns_sent.append(text)
        stored.visible_in_listing = True
        stored.messages.append(
            CatalogMessage(
                ordinal=len(stored.messages),
                external_id=f"turn-msg-{uuid.uuid4().hex[:8]}",
                role="user",
                created_at=time.time(),
                parts=[CatalogMessagePart(type="text", text=text)],
            )
        )
        stored.session.message_count = len(stored.messages)
        return CatalogTurnResult(
            turn_id=f"turn-{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            status="completed",
            assistant_text="Acknowledged",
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
        self.import_calls += 1
        if not self.supports_full_import:
            raise CatalogUnsupportedError(
                "import_unsupported", "Target harness does not support full_import"
            )
        if title in self.fail_import_for_titles:
            raise CatalogConflictError("injected_import_failure", f"Simulated failure for {title}")

        # Ensure title uniqueness (never overwrite existing!)
        existing_titles = {
            s.session.title for s in self.sessions.values() if not s.session.archived
        }
        final_title = title
        if final_title in existing_titles:
            suffix = 2
            candidate = f"{title} (копия)"
            while candidate in existing_titles:
                candidate = f"{title} (копия {suffix})"
                suffix += 1
            final_title = candidate

        sid = f"{self._kind}-imp-{uuid.uuid4().hex[:10]}"
        now = time.time()
        stored_msgs = [
            CatalogMessage(
                ordinal=idx,
                external_id=f"imp-m-{idx}",
                role=m.role,
                created_at=m.created_at or (now + idx * 1e-4),
                parts=list(m.parts) if m.parts else [CatalogMessagePart(type="text", text=m.text)],
            )
            for idx, m in enumerate(messages)
        ]
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=parent_session_id,
            session_kind="main",
            cwd=cwd,
            title=final_title,
            archived=False,
            created_at=now,
            updated_at=now,
            message_count=len(stored_msgs),
            version=1,
            metadata={"agents_ide_marker": marker},
        )
        self.sessions[sid] = _StoredSession(
            session=sess,
            messages=stored_msgs,
            marker=marker,
            visible_in_listing=True,
        )

        # Fault injection: crash/drop transport AFTER creating target session!
        if title in self.drop_after_create_for_titles:
            self.drop_after_create_for_titles.remove(title)
            raise CatalogTransportError(
                "transport_dropped_after_create",
                "Simulated network drop after target session creation",
            )

        return CatalogImportResult(
            target_session_id=sid,
            target_title=final_title,
            target_cwd=cwd,
            mode="full_import",
            visible_in_target_client=True,
            marker=marker,
            metadata={"project_id": project_id, "message_count": len(stored_msgs)},
        )

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.injected_context.append(context_text)
        return {
            "session_id": session_id,
            "mode": "context_handoff",
            "hidden_until_first_turn": self.hidden_until_first_turn,
        }

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        self.verify_calls += 1
        stored = self.sessions.get(session_id)
        if stored is None:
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
        if (
            expected_cwd
            and stored.session.cwd
            and Path(expected_cwd).resolve() != Path(stored.session.cwd).resolve()
        ):
            mismatches.append("cwd_mismatch")

        if mode == "full_import":
            if len(stored.messages) != len(expected_messages):
                mismatches.append(
                    f"count_mismatch:{len(expected_messages)}!={len(stored.messages)}"
                )
            for idx, (exp, act) in enumerate(zip(expected_messages, stored.messages, strict=False)):
                if exp.role != act.role:
                    mismatches.append(f"role_mismatch@{idx}")
                if exp.text.replace("\r\n", "\n") != act.text.replace("\r\n", "\n"):
                    mismatches.append(f"text_mismatch@{idx}")
            actual_count = len(stored.messages)
        elif mode == "context_handoff":
            actual_count = len(stored.injected_context)
            if actual_count == 0:
                mismatches.append("context_not_injected")
        else:
            actual_count = 0

        return CatalogVerificationResult(
            passed=len(mismatches) == 0,
            target_session_id=session_id,
            target_cwd=stored.session.cwd,
            actual_count=actual_count,
            expected_count=len(expected_messages),
            mismatches=mismatches,
            visible_in_listing=stored.visible_in_listing,
            checked_via_separate_connection=True,
        )

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        for stored in self.sessions.values():
            if (
                stored.marker == marker
                or stored.session.metadata.get("agents_ide_marker") == marker
            ):
                return stored.session
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        stored = self.sessions.get(session_id)
        if stored is None:
            return [], True
        return list(stored.children), stored.child_list_complete

    def check_activity(self, session_id: str) -> CatalogActivity:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        return stored.activity

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        if not self.supports_archive:
            raise CatalogUnsupportedError("archive_unsupported", "Archive unsupported")
        if session_id in self.fail_archive_for_sids:
            raise CatalogTransportError("injected_archive_failure", "Simulated archive failure")
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = True
        return {"session_id": session_id, "archived": True, "archived_children": []}

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        if not self.supports_restore:
            raise CatalogUnsupportedError("restore_unsupported", "Restore unsupported")
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = False
        return {"session_id": session_id, "archived": False}

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Test environment helpers
# ---------------------------------------------------------------------------


def _make_env(tmp_path: Path) -> tuple[Settings, sessionmaker[Session], Path]:
    settings = Settings(
        data_dir=tmp_path / "data",
        port=18777,
        frontend_dir=tmp_path / "frontend",
        dev_origin="http://127.0.0.1:5173",
    )
    prepare_data_dir(settings.data_dir)
    migrate(settings)
    engine = create_database(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return settings, factory, ws


def _seed_profile(
    session: Session,
    *,
    name: str,
    kind: Literal["codex", "opencode"],
    transfer_caps: dict[str, str],
    settings_dict: dict[str, Any] | None = None,
) -> HarnessProfile:
    settings_json = json.dumps(settings_dict or {})
    exe = None
    report_payload = {
        "fingerprint": fingerprint(kind, exe),
        "store_fingerprint": _store_fingerprint(kind, settings_json),
        "report": {
            "status": "ok",
            "transport": "codex_app_server" if kind == "codex" else "acp",
            "capabilities": {"initialize": "verified"},
            "transfer_capabilities": transfer_caps,
            "transfer_notes": [],
            "transfer_verified_at": time.time(),
        },
    }
    profile = HarnessProfile(
        id=uuid.uuid4().hex,
        name=name,
        harness_kind=kind,
        executable_path=exe,
        settings_json=settings_json,
        capability_report_json=json.dumps(report_payload),
        created_at=time.time(),
        updated_at=time.time(),
    )
    session.add(profile)
    session.commit()
    return profile


def _full_opencode_caps() -> dict[str, str]:
    return {
        "list_projects": "verified",
        "list_sessions": "verified",
        "read_history": "verified",
        "create_session": "verified",
        "import_with_roles": "verified",
        "context_handoff": "verified",
        "first_message_draft": "verified",
        "archive_session": "verified",
        "restore_session": "verified",
        "concurrent_write_guard": "verified",
    }


def _real_codex_caps() -> dict[str, str]:
    return {
        "list_projects": "verified",
        "list_sessions": "verified",
        "read_history": "verified",
        "create_session": "verified",
        "import_with_roles": "unsupported",
        "context_handoff": "verified",
        "first_message_draft": "verified",
        "archive_session": "verified",
        "restore_session": "verified",
        "concurrent_write_guard": "verified",
    }


def _run_worker_once(
    factory: sessionmaker[Session],
    data_dir: Path,
    registry: CatalogAdapterRegistry,
    *,
    worker_id: str = "worker-test-1",
    job_id: str | None = None,
) -> TransferClaim | None:
    claim = claim_transfer_job(factory, worker_id, job_id=job_id)
    if claim is None:
        return None
    dispatch_transfer_once(factory, data_dir, claim, registry=registry)
    return claim


# ---------------------------------------------------------------------------
# 1. Single-chat full import (>200 messages, Unicode, code blocks, provenance)
# ---------------------------------------------------------------------------


def test_single_chat_full_import_codex_to_opencode_and_to_ide(tmp_path: Path) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    codex_adapter = FakeHarnessCatalogAdapter(
        "codex", str(tmp_path / "codex_store"), supports_full_import=False
    )
    opencode_adapter = FakeHarnessCatalogAdapter(
        "opencode", str(tmp_path / "opencode_store"), supports_full_import=True
    )

    # 210 messages with Unicode + fenced code blocks
    long_msgs: list[CatalogMessage] = []
    for idx in range(210):
        role: Literal["user", "assistant"] = "user" if idx % 2 == 0 else "assistant"
        parts = [CatalogMessagePart(type="text", text=f"Привет мир #{idx} — проверка UTF-8 🚀")]
        if idx % 25 == 0:
            parts.append(
                CatalogMessagePart(
                    type="code",
                    language="python",
                    text=f"def step_{idx}() -> int:\n    return {idx}\n",
                )
            )
        long_msgs.append(
            CatalogMessage(
                ordinal=idx,
                external_id=f"c-msg-{idx}",
                role=role,
                created_at=1700000000.0 + idx,
                parts=parts,
            )
        )

    codex_adapter.seed_session("codex-t1", title="Большой диалог", cwd=str(ws), messages=long_msgs)

    with factory() as session:
        codex_prof = _seed_profile(
            session, name="Codex Main", kind="codex", transfer_caps=_real_codex_caps()
        )
        oc_prof = _seed_profile(
            session, name="OpenCode Main", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(codex_prof.id, codex_adapter)
        registry.register_override(oc_prof.id, opencode_adapter)

        # A. Codex -> OpenCode full_import
        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="codex",
                source_profile_id=codex_prof.id,
                target_kind="opencode",
                target_profile_id=oc_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["codex-t1"],
                requested_mode="full_import",
            ),
            registry=registry,
        )
        assert not prev.blocked
        assert prev.selected_mode == "full_import"
        assert "full_import" in prev.available_modes
        assert len(prev.items) == 1
        assert prev.items[0].message_count == 210

        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key="idem-codex-to-oc-1",
                mode="full_import",
            ),
        )
        assert job.state == "queued"

    claim = _run_worker_once(factory, settings.data_dir, registry)
    assert claim is not None

    with factory() as session:
        done = get_transfer(session, job.id)
        assert done.state == "completed"
        assert done.verified_items == 1
        item = done.items[0]
        assert item.state == "verified"
        assert item.verification_state == "passed"
        assert item.verification["checked_via_separate_connection"] is True
        assert item.verification["actual_count"] == 210
        assert item.target_session_id is not None
        assert item.open_target is not None
        assert item.open_target["target_session_id"] == item.target_session_id

        # Provenance persisted in HarnessSessionIndex
        idx_row = session.scalar(
            select(HarnessSessionIndex).where(
                HarnessSessionIndex.store_id == opencode_adapter.store_id(),
                HarnessSessionIndex.external_session_id == item.target_session_id,
            )
        )
        assert idx_row is not None
        prov = json.loads(idx_row.provenance_json or "{}")
        assert prov["source_session_id"] == "codex-t1"
        assert prov["transfer_job_id"] == job.id

        # B. OpenCode -> Agents IDE full_import (real AgentsIdeCatalogAdapter!)
        oc_sid = item.target_session_id
        prev_ide = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=oc_prof.id,
                target_kind="ide",
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=[oc_sid],
                requested_mode="full_import",
            ),
            registry=registry,
        )
        assert prev_ide.selected_mode == "full_import"
        job_ide = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_ide.preview_id,
                preview_checksum=prev_ide.checksum,
                idempotency_key="idem-oc-to-ide-1",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_ide.id) is not None

    with factory() as session:
        done_ide = get_transfer(session, job_ide.id)
        assert done_ide.state == "completed"
        ide_chat_id = done_ide.items[0].target_session_id
        assert ide_chat_id is not None
        ide_chat = session.get(Chat, ide_chat_id)
        assert ide_chat is not None
        assert done_ide.items[0].verification["actual_count"] == 210
        assert done_ide.items[0].verification["checked_via_separate_connection"] is True

        # C. Codex -> Agents IDE full_import directly
        prev_c_ide = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="codex",
                source_profile_id=codex_prof.id,
                target_kind="ide",
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["codex-t1"],
                requested_mode="full_import",
            ),
            registry=registry,
        )
        job_c_ide = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_c_ide.preview_id,
                preview_checksum=prev_c_ide.checksum,
                idempotency_key="idem-codex-to-ide-1",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_c_ide.id) is not None
    with factory() as session:
        done_c_ide = get_transfer(session, job_c_ide.id)
        assert done_c_ide.state == "completed"
        assert done_c_ide.items[0].target_title == "Большой диалог (копия)"  # never overwrote!


# ---------------------------------------------------------------------------
# 2. IDE/OpenCode -> Codex: full_import blocked (never silently downgraded),
#    context_handoff & first_message_draft (0 LLM calls), send_draft,
#    saved snapshot view/delete, optional summary
# ---------------------------------------------------------------------------


def test_to_codex_never_downgrades_and_supports_handoff_draft_and_snapshot_lifecycle(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()
    codex_adapter = FakeHarnessCatalogAdapter(
        "codex",
        str(tmp_path / "codex_target"),
        supports_full_import=False,
        hidden_until_first_turn=True,
    )

    with factory() as session:
        proj = project_service.create_project(
            session, ProjectCreate(name="DemoRepo", workspace_path=str(ws))
        )
        chat = chat_service.create_chat(session, proj.id, ChatCreate(title="Architecture Plan"))
        chat_service.add_message(
            session, chat.id, MessageCreate(role="user", content="How should we design queue?")
        )
        chat_service.add_message(
            session,
            chat.id,
            MessageCreate(role="assistant", content="Use SQLite leases and generation fencing."),
        )
        session.commit()

        codex_prof = _seed_profile(
            session, name="Codex Target", kind="codex", transfer_caps=_real_codex_caps()
        )
        registry.register_override(codex_prof.id, codex_adapter)

        # Request copy_chat (full_import) to Codex -> MUST NOT be available or downgraded!
        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="ide",
                target_kind="codex",
                target_profile_id=codex_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=[chat.id],
                requested_mode="full_import",
            ),
            registry=registry,
        )
        assert "full_import" not in prev.available_modes
        assert "full_import" in prev.unavailable_modes
        assert prev.selected_mode is None  # NEVER silently downgraded!
        assert prev.recommended_mode == "context_handoff"
        assert prev.mode_warnings
        assert prev.items[0].context_preview_text is not None
        assert "How should we design queue?" in prev.items[0].context_preview_text

        # Attempting create_transfer with full_import MUST fail with 422 mode_unavailable!
        with pytest.raises(AppError) as exc_info:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev.preview_id,
                    preview_checksum=prev.checksum,
                    idempotency_key="idem-bad-full-codex",
                    mode="full_import",
                ),
            )
        assert exc_info.value.status == 422
        assert exc_info.value.code == "mode_unavailable"

        # Opt-in LLM summary works only when explicitly requested
        conn = ProviderConnection(
            id=uuid.uuid4().hex,
            name="TestLLM",
            provider_kind="openai_compatible",
            base_url="http://127.0.0.1:9999/v1",
            protocol="http",
            created_at=time.time(),
            updated_at=time.time(),
        )
        session.add(conn)
        session.commit()
        summary_calls = 0

        def fake_summarizer(
            transcript: Any, conn_dict: dict[str, Any], model: str, instr: str | None
        ) -> str:
            nonlocal summary_calls
            summary_calls += 1
            return f"Summary ({model}): {len(transcript.messages)} turns."

        summary_res = generate_optional_summary(
            session,
            preview_id=prev.preview_id,
            session_id=chat.id,
            provider_profile_id=conn.id,
            model="gpt-test",
            summarizer=fake_summarizer,
        )
        assert summary_calls == 1
        assert "2 turns" in summary_res.summary_text

        # Explicit context_handoff -> 0 LLM calls, hidden_until_first_turn=True in provenance
        job_ctx = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key="idem-ctx-codex",
                mode="context_handoff",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_ctx.id) is not None
    assert codex_adapter.llm_turns_called == 0

    with factory() as session:
        done_ctx = get_transfer(session, job_ctx.id)
        assert done_ctx.state == "completed"
        ctx_item = done_ctx.items[0]
        assert ctx_item.state == "verified"
        assert ctx_item.verification["hidden_until_first_turn"] is True
        assert ctx_item.snapshot_id is not None

        # Saved snapshot is viewable and explicitly deletable
        saved = get_saved_snapshot(session, ctx_item.snapshot_id)
        assert saved.retention_kind == "saved_history"
        assert saved.transcript is not None
        assert len(saved.transcript.messages) == 2

        del_res = delete_saved_snapshot(session, ctx_item.snapshot_id)
        assert del_res["deleted"] is True
        assert del_res["blob_deleted"] is True
        with pytest.raises(AppError) as not_found_exc:
            get_saved_snapshot(session, ctx_item.snapshot_id)
        assert not_found_exc.value.status == 404

        # Explicit first_message_draft -> 0 LLM calls until explicit send_draft!
        prev_draft = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="ide",
                target_kind="codex",
                target_profile_id=codex_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=[chat.id],
                requested_mode="first_message_draft",
            ),
            registry=registry,
        )
        job_draft = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_draft.preview_id,
                preview_checksum=prev_draft.checksum,
                idempotency_key="idem-draft-codex",
                mode="first_message_draft",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_draft.id) is not None
    assert codex_adapter.llm_turns_called == 0  # ZERO LLM calls!

    with factory() as session:
        draft_detail = get_transfer(session, job_draft.id)
        assert draft_detail.state == "draft_ready"
        assert draft_detail.draft_ready_items == 1
        d_item = draft_detail.items[0]
        assert d_item.state == "draft_ready"
        assert d_item.draft_text is not None
        assert "How should we design queue?" in d_item.draft_text

        # Send edited draft explicitly -> NOW send_turn is invoked once!
        sent_detail = perform_transfer_action(
            session,
            job_draft.id,
            action="send_draft",
            expected_version=draft_detail.state_version,
            draft_text="Edited handoff prompt: let's continue implementing the queue.",
            item_id=d_item.id,
            registry=registry,
        )
        assert sent_detail.state == "completed"
        assert sent_detail.items[0].state == "verified"
        assert codex_adapter.llm_turns_called == 1


# ---------------------------------------------------------------------------
# 3. Secret scanning, redaction recalculates checksum & fingerprint, zero log leaks
# ---------------------------------------------------------------------------


def test_secret_scanning_redaction_and_zero_chat_text_in_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    secret_val = "sk-live-SUPERSECRET9876543210ABCDEF"
    unique_phrase = "UNIQUE_PRIVATE_CHAT_SENTENCE_DO_NOT_LOG_42"

    oc_src = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "oc_src"))
    oc_src.seed_session(
        "s-sec",
        title="Secret Chat",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1700000001.0,
                parts=[
                    CatalogMessagePart(
                        type="text",
                        text=f"{unique_phrase} api key is {secret_val}",
                    )
                ],
            )
        ],
    )

    with caplog.at_level(logging.DEBUG, logger="agents_ide"):
        with factory() as session:
            oc_prof = _seed_profile(
                session, name="OC Src", kind="opencode", transfer_caps=_full_opencode_caps()
            )
            registry.register_override(oc_prof.id, oc_src)

            prev1 = preview_transfer(
                session,
                TransferPreviewRequest(
                    operation="copy_chat",
                    source_kind="opencode",
                    source_profile_id=oc_prof.id,
                    target_kind="ide",
                    source_cwd=str(ws),
                    target_workspace_path=str(ws),
                    session_ids=["s-sec"],
                ),
                registry=registry,
            )
            assert len(prev1.items[0].secret_findings) == 1
            finding = prev1.items[0].secret_findings[0]
            assert secret_val not in finding.masked_preview

            # Redact by finding_id -> recalculates preview checksum and fingerprint!
            prev2 = preview_transfer(
                session,
                TransferPreviewRequest(
                    operation="copy_chat",
                    source_kind="opencode",
                    source_profile_id=oc_prof.id,
                    target_kind="ide",
                    source_cwd=str(ws),
                    target_workspace_path=str(ws),
                    session_ids=["s-sec"],
                    redact_finding_ids={"s-sec": [finding.finding_id]},
                ),
                registry=registry,
            )
            assert prev2.checksum != prev1.checksum
            assert prev2.items[0].source_fingerprint != prev1.items[0].source_fingerprint
            assert prev2.items[0].secret_findings == []
            assert any(loss.code == "content_redacted" for loss in prev2.items[0].losses)

            job = create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev2.preview_id,
                    preview_checksum=prev2.checksum,
                    idempotency_key="idem-redacted-1",
                    mode="full_import",
                ),
            )

        assert _run_worker_once(factory, settings.data_dir, registry, job_id=job.id) is not None

        with factory() as session:
            done = get_transfer(session, job.id)
            assert done.state == "completed"
            ide_chat_id = done.items[0].target_session_id
            assert ide_chat_id is not None
            msgs = chat_service.list_messages(session, ide_chat_id)
            assert secret_val not in msgs[0].content
            assert "[REDACTED]" in msgs[0].content

    # Assert neither the secret nor the raw chat phrase appeared in ANY log message!
    full_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert secret_val not in full_logs
    assert unique_phrase not in full_logs


# ---------------------------------------------------------------------------
# 4. Idempotency: same key+body -> same job; same key+diff body -> 409 conflict
# ---------------------------------------------------------------------------


def test_create_transfer_idempotency_and_conflict(tmp_path: Path) -> None:
    _, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()
    oc_src = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "oc_idem"))
    oc_src.seed_session(
        "s1",
        title="Idempotent Chat",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="Hello")],
            )
        ],
    )

    with factory() as session:
        oc_prof = _seed_profile(
            session, name="OC Idem", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(oc_prof.id, oc_src)

        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=oc_prof.id,
                target_kind="ide",
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s1"],
            ),
            registry=registry,
        )

        req = TransferCreateRequest(
            preview_id=prev.preview_id,
            preview_checksum=prev.checksum,
            idempotency_key="idem-key-123",
            mode="full_import",
        )
        job1 = create_transfer(session, req)
        job2 = create_transfer(session, req)
        assert job1.id == job2.id

        with pytest.raises(AppError) as conflict_exc:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev.preview_id,
                    preview_checksum=prev.checksum,
                    idempotency_key="idem-key-123",
                    mode="context_handoff",  # different body!
                ),
            )
        assert conflict_exc.value.status == 409
        assert conflict_exc.value.code == "idempotency_conflict"


# ---------------------------------------------------------------------------
# 5. Fault injection: lost response -> reconcile (zero duplicates!),
#    30-chat batch with 1 failure -> retry_failed touches ONLY 1 row,
#    lease expiry + generation fencing, same-store concurrency guard
# ---------------------------------------------------------------------------


def test_fault_injection_reconciliation_batch_retry_fencing_and_concurrency(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "src_fault"))
    dst_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "dst_fault"))

    # A. Transport drop after target creation -> needs_reconciliation -> reconcile -> 0 duplicates!
    src_adapter.seed_session(
        "s-drop",
        title="Lost Response Chat",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="Did this survive the crash?")],
            )
        ],
    )
    dst_adapter.drop_after_create_for_titles.add("Lost Response Chat")

    with factory() as session:
        src_prof = _seed_profile(
            session, name="Src Fault", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        dst_prof = _seed_profile(
            session, name="Dst Fault", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        prev_drop = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-drop"],
            ),
            registry=registry,
        )
        job_drop = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_drop.preview_id,
                preview_checksum=prev_drop.checksum,
                idempotency_key="idem-drop-1",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_drop.id) is not None

    with factory() as session:
        mid = get_transfer(session, job_drop.id)
        assert mid.state == "needs_reconciliation"
        assert mid.reconciliation_items == 1
        assert len(dst_adapter.sessions) == 1  # created before transport drop
        imports_before = dst_adapter.import_calls

        # Reconcile finds existing session via operation_marker & verifies via separate connection!
        reconciled = perform_transfer_action(
            session,
            job_drop.id,
            action="reconcile",
            expected_version=mid.state_version,
            registry=registry,
        )
        assert reconciled.state == "completed"
        assert reconciled.items[0].state == "verified"
        assert reconciled.items[0].verification_state == "passed"
        assert len(dst_adapter.sessions) == 1  # ZERO duplicates!
        assert dst_adapter.import_calls == imports_before

    # B. Batch of 30 chats where 1 fails -> 29 verified -> retry_failed touches ONLY 1 row!
    batch_ids: list[str] = []
    for i in range(30):
        sid = f"batch-{i:02d}"
        batch_ids.append(sid)
        src_adapter.seed_session(
            sid,
            title=f"Batch Chat {i:02d}",
            cwd=str(ws),
            messages=[
                CatalogMessage(
                    ordinal=0,
                    external_id=f"bm-{i}",
                    role="user",
                    created_at=10.0 + i,
                    parts=[CatalogMessagePart(type="text", text=f"Batch body {i}")],
                )
            ],
        )
    dst_adapter.fail_import_for_titles.add("Batch Chat 17")

    with factory() as session:
        prev_batch = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=batch_ids,
            ),
            registry=registry,
        )
        job_batch = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_batch.preview_id,
                preview_checksum=prev_batch.checksum,
                idempotency_key="idem-batch-30",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_batch.id) is not None

    with factory() as session:
        partial = get_transfer(session, job_batch.id)
        assert partial.state == "partial_failure"
        assert partial.verified_items == 29
        assert partial.failed_items == 1
        failed_item = next(it for it in partial.items if it.state == "failed")
        assert failed_item.source_session_id == "batch-17"

        # Clear injected failure and retry ONLY the 1 failed row
        dst_adapter.fail_import_for_titles.clear()
        imports_before_retry = dst_adapter.import_calls
        retried = perform_transfer_action(
            session,
            job_batch.id,
            action="retry_failed",
            expected_version=partial.state_version,
        )
        assert retried.state == "queued"

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_batch.id) is not None
    assert dst_adapter.import_calls == imports_before_retry + 1  # ONLY the 1 failed row retried!

    with factory() as session:
        completed_batch = get_transfer(session, job_batch.id)
        assert completed_batch.state == "completed"
        assert completed_batch.verified_items == 30
        assert len(list_transfers(session, limit=10)) >= 2

    # C. Lease expiry + generation fencing + concurrency serialization on same store
    with factory() as session:
        prev_c1 = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["batch-00"],
            ),
            registry=registry,
        )
        job_c1 = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_c1.preview_id,
                preview_checksum=prev_c1.checksum,
                idempotency_key="idem-conc-1",
                mode="full_import",
            ),
        )
        prev_c2 = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["batch-01"],
            ),
            registry=registry,
        )
        create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_c2.preview_id,
                preview_checksum=prev_c2.checksum,
                idempotency_key="idem-conc-2",
                mode="full_import",
            ),
        )

    claim1 = claim_transfer_job(factory, "worker-A", lease_seconds=30.0)
    assert claim1 is not None and claim1.job_id == job_c1.id and claim1.generation == 1

    # Second worker MUST NOT claim job_c2 while job_c1 holds the same target_store_id!
    assert claim_transfer_job(factory, "worker-B", lease_seconds=30.0) is None

    # Simulate worker-A dying with expired lease & an item stuck in 'writing'
    with factory() as session:
        j1_row = session.get(TransferJob, job_c1.id)
        assert j1_row is not None
        j1_row.lease_expires_at = time.time() - 10.0
        j1_row.owner_pid = 999999  # non-existent PID
        j1_row.owner_create_time = 1.0
        it1_row = session.scalar(select(TransferItem).where(TransferItem.job_id == job_c1.id))
        assert it1_row is not None
        it1_row.state = "writing"
        session.commit()

    # Worker-B takes over expired dead worker's job with generation=2
    claim2 = claim_transfer_job(factory, "worker-B", lease_seconds=30.0, job_id=job_c1.id)
    assert claim2 is not None
    assert claim2.job_id == job_c1.id
    assert claim2.generation == 2

    # Stale worker-A (generation=1) CANNOT renew lease or pass generation fence!
    assert renew_transfer_lease(factory, claim1) is False
    with factory() as session, pytest.raises(AppError) as fence_exc:
        assert_transfer_fenced(session, claim1)
    assert fence_exc.value.code == "transfer_lease_lost"

    # Crashed 'writing' item transitioned to needs_reconciliation (never blindly retried!)
    with factory() as session:
        taken = get_transfer(session, job_c1.id)
        assert taken.items[0].state == "needs_reconciliation"


# ---------------------------------------------------------------------------
# 6. Project copy: exact ID snapshot, empty project binding-only, multi-root mapping,
#    same-store move blocked / copy allowed, conflict resolutions
# ---------------------------------------------------------------------------


def test_project_copy_snapshot_empty_binding_multiroot_same_store_and_conflicts(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    target_a = tmp_path / "target_a"
    target_b = tmp_path / "target_b"
    for d in (root_a, root_b, target_a, target_b):
        d.mkdir(parents=True, exist_ok=True)

    registry = CatalogAdapterRegistry()
    src_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "oc_proj_src"))
    dst_adapter = FakeHarnessCatalogAdapter(
        "opencode",
        str(tmp_path / "oc_proj_dst"),
        supports_create_project=False,  # creates projects only on first chat!
    )

    src_adapter.seed_session(
        "p-1",
        title="Existing Title",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="Original 1")],
            )
        ],
    )
    src_adapter.seed_session(
        "p-2",
        title="Second Chat",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m1",
                role="user",
                created_at=2.0,
                parts=[CatalogMessagePart(type="text", text="Original 2")],
            )
        ],
    )
    # Pre-seed duplicate title in target to verify conflict resolutions never overwrite
    dst_adapter.seed_session(
        "dst-existing",
        title="Existing Title",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="dm0",
                role="user",
                created_at=0.5,
                parts=[CatalogMessagePart(type="text", text="Do not overwrite me!")],
            )
        ],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="Proj Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        dst_prof = _seed_profile(
            session, name="Proj Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        # A. Exact ID snapshot: preview captures p-1 & p-2; p-3 added AFTER preview is NOT included!
        prev_proj = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=None,  # reads all pages of main non-archived sessions
            ),
            registry=registry,
        )
        assert {it.source_session_id for it in prev_proj.items} == {"p-1", "p-2"}
        p1_prev = next(it for it in prev_proj.items if it.source_session_id == "p-1")
        assert any(c.kind == "duplicate_title" for c in p1_prev.conflicts)
        assert p1_prev.target_title == "Existing Title (копия)"

        # New chat arrives AFTER preview
        src_adapter.seed_session(
            "p-3-late",
            title="Late Chat",
            cwd=str(ws),
            messages=[
                CatalogMessage(
                    ordinal=0,
                    external_id="m3",
                    role="user",
                    created_at=3.0,
                    parts=[CatalogMessagePart(type="text", text="Arrived later")],
                )
            ],
        )

        # Test 'skip' conflict resolution on p-1 and normal copy on p-2
        job_proj = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_proj.preview_id,
                preview_checksum=prev_proj.checksum,
                idempotency_key="idem-proj-exact",
                mode="full_import",
                conflict_resolutions={"p-1": "skip"},
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_proj.id) is not None

    with factory() as session:
        done_proj = get_transfer(session, job_proj.id)
        assert done_proj.state == "completed"
        assert {it.source_session_id for it in done_proj.items} == {"p-1", "p-2"}
        assert "p-3-late" not in {it.source_session_id for it in done_proj.items}
        by_sid = {it.source_session_id: it for it in done_proj.items}
        assert by_sid["p-1"].state == "skipped"
        assert by_sid["p-2"].state == "verified"
        # Existing target chat completely untouched!
        assert dst_adapter.sessions["dst-existing"].messages[0].text == "Do not overwrite me!"

        # B. Empty binding-only project copy -> ide_only_until_first_message, 0 dummy chats!
        empty_ws = tmp_path / "empty_ws"
        empty_ws.mkdir()
        prev_empty = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(empty_ws),
                target_workspace_path=str(empty_ws),
                session_ids=[],
            ),
            registry=registry,
        )
        assert prev_empty.empty_binding_only is True
        assert not prev_empty.blocked

        # Requires explicit confirmation for empty binding-only copy
        with pytest.raises(AppError) as empty_exc:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev_empty.preview_id,
                    preview_checksum=prev_empty.checksum,
                    idempotency_key="idem-empty-unconfirmed",
                    mode="full_import",
                    confirm_empty_binding_only=False,
                ),
            )
        assert empty_exc.value.code == "empty_binding_confirmation_required"

        sessions_before_empty = len(dst_adapter.sessions)
        job_empty = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_empty.preview_id,
                preview_checksum=prev_empty.checksum,
                idempotency_key="idem-empty-confirmed",
                mode="full_import",
                confirm_empty_binding_only=True,
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_empty.id) is not None
    assert len(dst_adapter.sessions) == sessions_before_empty  # ZERO dummy chat created!

    with factory() as session:
        done_empty = get_transfer(session, job_empty.id)
        assert done_empty.state == "completed"
        assert done_empty.target_binding_id is not None
        binding = session.get(HarnessProjectBinding, done_empty.target_binding_id)
        assert binding is not None
        assert binding.binding_status == "ide_only_until_first_message"

        # C. Multi-root project requires explicit root_mappings!
        src_adapter.seed_session(
            "mr-a",
            title="Root A Chat",
            cwd=str(root_a),
            messages=[
                CatalogMessage(
                    ordinal=0,
                    external_id="mra",
                    role="user",
                    created_at=1.0,
                    parts=[CatalogMessagePart(type="text", text="From root A")],
                )
            ],
        )
        src_adapter.seed_session(
            "mr-b",
            title="Root B Chat",
            cwd=str(root_b),
            messages=[
                CatalogMessage(
                    ordinal=0,
                    external_id="mrb",
                    role="user",
                    created_at=2.0,
                    parts=[CatalogMessagePart(type="text", text="From root B")],
                )
            ],
        )
        prev_mr = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                session_ids=["mr-a", "mr-b"],
            ),
            registry=registry,
        )
        assert prev_mr.requires_root_mapping is True
        assert set(prev_mr.ambiguous_session_ids) == {"mr-a", "mr-b"}

        # Rejected without root_mappings
        with pytest.raises(AppError) as mr_exc:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev_mr.preview_id,
                    preview_checksum=prev_mr.checksum,
                    idempotency_key="idem-mr-missing",
                    mode="full_import",
                ),
            )
        assert mr_exc.value.status == 422
        assert mr_exc.value.code == "root_mapping_required"

        # Succeeds when explicit root_mappings provided!
        job_mr = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_mr.preview_id,
                preview_checksum=prev_mr.checksum,
                idempotency_key="idem-mr-ok",
                mode="full_import",
                root_mappings={"mr-a": str(target_a), "mr-b": str(target_b)},
            ),
        )
        assert {it.source_session_id: it.target_cwd for it in job_mr.items} == {
            "mr-a": str(target_a),
            "mr-b": str(target_b),
        }

        # D. Same-store move blocked; same-store copy allowed as new copy!
        prev_same_move = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=src_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["p-1"],
            ),
            registry=registry,
        )
        assert prev_same_move.same_store is True
        assert prev_same_move.blocked is True
        assert any("same_store_move_blocked" in r for r in prev_same_move.block_reasons)

        prev_same_copy = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=src_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["p-1"],
            ),
            registry=registry,
        )
        assert prev_same_copy.same_store is True
        assert prev_same_copy.same_store_copy is True
        assert prev_same_copy.blocked is False
        assert prev_same_copy.items[0].target_title == "Existing Title (копия)"


# ---------------------------------------------------------------------------
# 7. Reversible move: archive precondition blockers, explicit confirm_archive,
#    move_project binding hide (preserving Project & other profiles),
#    restore_originals across fresh DB session (simulated IDE restart),
#    partial archive failure, and Git workspace untouched!
# ---------------------------------------------------------------------------


def _init_git_repo(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    tracked = repo_dir / "app.py"
    tracked.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True
    )
    # Leave an unstaged edit to ensure transfer does not touch workspace or git index!
    tracked.write_text("print('v1-dirty')\n", encoding="utf-8")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout
    return head, status


def test_reversible_move_preconditions_confirm_archive_restore_and_git_untouched(
    tmp_path: Path,
) -> None:
    settings, factory, _ = _make_env(tmp_path)
    repo = tmp_path / "git_repo"
    head_before, status_before = _init_git_repo(repo)
    file_before = (repo / "app.py").read_text(encoding="utf-8")

    registry = CatalogAdapterRegistry()
    src_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "mv_src"))
    dst_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "mv_dst"))

    src_adapter.seed_session(
        "mv-1",
        title="Move Chat 1",
        cwd=str(repo),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m1",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="Please move me safely")],
            )
        ],
    )
    src_adapter.seed_session(
        "mv-2",
        title="Move Chat 2",
        cwd=str(repo),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m2",
                role="user",
                created_at=2.0,
                parts=[CatalogMessagePart(type="text", text="Second chat to move")],
            )
        ],
    )

    with factory() as session:
        # Local IDE Project + two profile bindings for the same folder!
        local_proj = project_service.create_project(
            session, ProjectCreate(name="GitRepo", workspace_path=str(repo))
        )
        src_prof = _seed_profile(
            session, name="MV Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        other_prof = _seed_profile(
            session, name="Other Prof", kind="codex", transfer_caps=_real_codex_caps()
        )
        dst_prof = _seed_profile(
            session, name="MV Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )

        src_binding = HarnessProjectBinding(
            id=uuid.uuid4().hex,
            source_kind="opencode",
            harness_profile_id=src_prof.id,
            store_id=src_adapter.store_id(),
            external_project_id="ext-src-p1",
            name="GitRepo",
            canonical_path=str(repo.resolve()),
            roots_json=json.dumps([str(repo.resolve())]),
            local_project_id=local_proj.id,
            binding_status="active",
            created_at=time.time(),
            updated_at=time.time(),
        )
        other_binding = HarnessProjectBinding(
            id=uuid.uuid4().hex,
            source_kind="codex",
            harness_profile_id=other_prof.id,
            store_id=compute_store_id("codex", home_dir=str(tmp_path / "other_codex")),
            external_project_id="ext-other-p1",
            name="GitRepo",
            canonical_path=str(repo.resolve()),
            roots_json=json.dumps([str(repo.resolve())]),
            local_project_id=local_proj.id,
            binding_status="active",
            created_at=time.time(),
            updated_at=time.time(),
        )
        session.add_all([src_binding, other_binding])
        session.commit()
        src_binding_id = src_binding.id
        other_binding_id = other_binding.id

        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        # Start move_project
        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(repo),
                target_workspace_path=str(repo),
                session_ids=["mv-1", "mv-2"],
            ),
            registry=registry,
        )
        assert prev.archive_eligible is True
        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key="idem-move-proj-1",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job.id) is not None

    with factory() as session:
        awaiting = get_transfer(session, job.id)
        # NEVER auto-archived! Must pause at awaiting_archive_confirmation!
        assert awaiting.state == "awaiting_archive_confirmation"
        assert src_adapter.sessions["mv-1"].session.archived is False
        assert src_adapter.sessions["mv-2"].session.archived is False

        # Blocker 1: incomplete dependency list (like Codex subagent cascade) blocks archive!
        src_adapter.sessions["mv-1"].child_list_complete = False
        with pytest.raises(AppError) as dep_exc:
            perform_transfer_action(
                session,
                job.id,
                action="confirm_archive",
                expected_version=awaiting.state_version,
                registry=registry,
            )
        assert dep_exc.value.code == "archive_precondition_failed"
        assert "incomplete_dependency_list" in dep_exc.value.details["blocked_items"].values()
        src_adapter.sessions["mv-1"].child_list_complete = True

        # Blocker 2: active run / open approval blocks archive!
        awaiting = get_transfer(session, job.id)
        src_adapter.sessions["mv-2"].activity = CatalogActivity(
            active=True, has_open_approval=True, reason="running"
        )
        with pytest.raises(AppError) as act_exc:
            perform_transfer_action(
                session,
                job.id,
                action="confirm_archive",
                expected_version=awaiting.state_version,
                registry=registry,
            )
        assert act_exc.value.code == "archive_precondition_failed"
        assert "source_active" in act_exc.value.details["blocked_items"].values()
        src_adapter.sessions["mv-2"].activity = CatalogActivity(active=False)

        # Blocker 3: new message arrives in source before archive -> blocks archive!
        awaiting = get_transfer(session, job.id)
        orig_msgs = list(src_adapter.sessions["mv-1"].messages)
        src_adapter.append_message("mv-1", "user", "Wait, one more thing!")
        with pytest.raises(AppError) as chg_exc:
            perform_transfer_action(
                session,
                job.id,
                action="confirm_archive",
                expected_version=awaiting.state_version,
                registry=registry,
            )
        assert chg_exc.value.code == "archive_precondition_failed"
        assert "source_changed_before_archive" in chg_exc.value.details["blocked_items"].values()
        # Restore unchanged messages to test partial archive failure & clean archive next
        src_adapter.sessions["mv-1"].messages = orig_msgs
        src_adapter.sessions["mv-1"].session.message_count = len(orig_msgs)

        # Blocker 4: partial archive failure records archived vs failed list & restores cleanly!
        awaiting = get_transfer(session, job.id)
        src_adapter.fail_archive_for_sids.add("mv-2")
        partial_arch = perform_transfer_action(
            session,
            job.id,
            action="confirm_archive",
            expected_version=awaiting.state_version,
            registry=registry,
        )
        assert partial_arch.state == "partial_failure"
        assert src_adapter.sessions["mv-1"].session.archived is True
        assert src_adapter.sessions["mv-2"].session.archived is False
        assert len(partial_arch.summary["archived_items"]) == 1
        assert partial_arch.summary["archived_items"][0]["source_session_id"] == "mv-1"
        assert len(partial_arch.summary["archive_failed_items"]) == 1
        assert partial_arch.summary["archive_failed_items"][0]["source_session_id"] == "mv-2"

        # Clear archive failure and finish confirming archive -> hides ONLY src_binding!
        src_adapter.fail_archive_for_sids.clear()
        archived_done = perform_transfer_action(
            session,
            job.id,
            action="confirm_archive",
            expected_version=partial_arch.state_version,
            registry=registry,
        )
        assert archived_done.state == "completed"
        assert archived_done.source_binding_hidden is True
        assert src_adapter.sessions["mv-1"].session.archived is True
        assert src_adapter.sessions["mv-2"].session.archived is True
        assert archived_done.summary.get(
            "warnings"
        )  # warns native client may still show empty project

        # Verify ONLY chosen source binding is hidden; Project & other_binding remain active!
        assert session.get(Project, local_proj.id) is not None
        assert session.get(Project, local_proj.id).archived_at is None  # type: ignore[union-attr]
        b_src = session.get(HarnessProjectBinding, src_binding_id)
        b_other = session.get(HarnessProjectBinding, other_binding_id)
        assert b_src is not None and b_src.binding_status == "hidden"
        assert b_src.hidden_by_transfer_id == job.id
        assert b_other is not None and b_other.binding_status == "active"

    # Simulated IDE restart: brand-new SQLAlchemy engine/sessionmaker against the same SQLite DB!
    fresh_engine = create_database(settings)
    fresh_factory = sessionmaker(bind=fresh_engine, expire_on_commit=False)
    try:
        with fresh_factory() as fresh_session:
            reloaded = get_transfer(fresh_session, job.id)
            restored = perform_transfer_action(
                fresh_session,
                job.id,
                action="restore_originals",
                expected_version=reloaded.state_version,
                registry=registry,
            )
            assert restored.state == "restored"
            assert restored.source_binding_hidden is False
            assert all(it.archive_state == "restored" for it in restored.items)
            assert src_adapter.sessions["mv-1"].session.archived is False
            assert src_adapter.sessions["mv-2"].session.archived is False
            b_src_after = fresh_session.get(HarnessProjectBinding, src_binding_id)
            assert b_src_after is not None and b_src_after.binding_status == "active"
    finally:
        fresh_engine.dispose()

    # Verify Git workspace files, HEAD, and index are 100% untouched!
    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    status_after = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout
    file_after = (repo / "app.py").read_text(encoding="utf-8")
    assert head_after == head_before
    assert status_after == status_before
    assert file_after == file_before


def test_archive_blocked_when_restore_capability_not_verified(tmp_path: Path) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "norestore_src"))
    dst_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "norestore_dst"))
    src_adapter.seed_session(
        "nr-1",
        title="No Restore Chat",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="Test restore gate")],
            )
        ],
    )

    caps_no_restore = _full_opencode_caps()
    caps_no_restore["restore_session"] = "unverified"

    with factory() as session:
        src_prof = _seed_profile(
            session, name="NoRestore Src", kind="opencode", transfer_caps=caps_no_restore
        )
        dst_prof = _seed_profile(
            session, name="NoRestore Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["nr-1"],
            ),
            registry=registry,
        )
        assert prev.archive_eligible is False
        assert any("restore_session" in r for r in prev.archive_block_reasons)

        # Creation itself is blocked when move_chat lacks verified restore_session
        with pytest.raises(AppError) as create_exc:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev.preview_id,
                    preview_checksum=prev.checksum,
                    idempotency_key="idem-no-restore-blocked",
                    mode="full_import",
                ),
            )
        assert create_exc.value.status == 422
        assert create_exc.value.code == "move_not_eligible"

        # Now start with verified restore capability, then revoke it before confirm_archive
        src_ok = _seed_profile(
            session, name="RevokedRestore Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_ok.id, src_adapter)
        prev_ok = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_ok.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["nr-1"],
            ),
            registry=registry,
        )
        assert prev_ok.archive_eligible is True
        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_ok.preview_id,
                preview_checksum=prev_ok.checksum,
                idempotency_key="idem-no-restore-revoked",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job.id) is not None

    # Revoke restore_session before confirm_archive -> archive must still be blocked
    with factory() as session:
        src_row = session.get(HarnessProfile, src_ok.id)
        assert src_row is not None and src_row.capability_report_json
        saved_cap = json.loads(src_row.capability_report_json)
        saved_cap["report"]["transfer_capabilities"]["restore_session"] = "unverified"
        src_row.capability_report_json = json.dumps(saved_cap)
        session.commit()

    with factory() as session:
        awaiting = get_transfer(session, job.id)
        with pytest.raises(AppError) as cap_exc:
            perform_transfer_action(
                session,
                job.id,
                action="confirm_archive",
                expected_version=awaiting.state_version,
                registry=registry,
            )
        assert cap_exc.value.status == 422
        assert cap_exc.value.code == "archive_capability_unverified"
        assert src_adapter.sessions["nr-1"].session.archived is False


def test_cancel_reconcile_not_found_open_existing_and_worker_main_dispatch(
    tmp_path: Path,
) -> None:
    from agents_ide.adapters.catalog import default_catalog_registry
    from agents_ide.worker.main import dispatch_transfer_once as worker_dispatch_transfer_once

    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "extra_src"))
    dst_adapter = FakeHarnessCatalogAdapter("opencode", str(tmp_path / "extra_dst"))
    src_adapter.seed_session(
        "ex-1",
        title="Shared Title",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="Message 1")],
            )
        ],
    )
    src_adapter.seed_session(
        "ex-2",
        title="Second Shared",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m1",
                role="user",
                created_at=2.0,
                parts=[CatalogMessagePart(type="text", text="Message 2")],
            )
        ],
    )
    dst_adapter.seed_session(
        "dst-pre",
        title="Shared Title",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="dm0",
                role="user",
                created_at=0.5,
                parts=[CatalogMessagePart(type="text", text="Pre-existing")],
            )
        ],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="Extra Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        dst_prof = _seed_profile(
            session, name="Extra Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        # 1. Cancel queued job -> marks pending items cancelled cleanly
        prev_cancel = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["ex-1", "ex-2"],
            ),
            registry=registry,
        )
        job_cancel = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_cancel.preview_id,
                preview_checksum=prev_cancel.checksum,
                idempotency_key="idem-cancel-test",
                mode="full_import",
            ),
        )
        cancelled = perform_transfer_action(
            session,
            job_cancel.id,
            action="cancel",
            expected_version=job_cancel.state_version,
        )
        assert cancelled.state == "cancelled"
        assert all(it.state == "cancelled" for it in cancelled.items)

        # 2a. open_existing MUST reject a foreign same-titled chat with no proven prior copy
        prev_open_foreign = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["ex-1"],
                conflict_resolution="open_existing",
            ),
            registry=registry,
        )
        job_open_foreign = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_open_foreign.preview_id,
                preview_checksum=prev_open_foreign.checksum,
                idempotency_key="idem-open-existing-foreign",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_open_foreign.id)
    with factory() as session:
        failed_open = get_transfer(session, job_open_foreign.id)
        assert failed_open.state == "failed"
        assert failed_open.items[0].error_code == "existing_copy_not_found"
        assert len(dst_adapter.sessions) == 1  # no duplicate created!

        # 2b. After a real verified copy, open_existing verifies & reuses the proven copy
        prev_seed_copy = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["ex-1"],
                conflict_resolution="suffix",
            ),
            registry=registry,
        )
        job_seed_copy = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_seed_copy.preview_id,
                preview_checksum=prev_seed_copy.checksum,
                idempotency_key="idem-seed-proven-copy",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_seed_copy.id)
    with factory() as session:
        seeded_copy = get_transfer(session, job_seed_copy.id)
        assert seeded_copy.state == "completed"
        proven_tid = seeded_copy.items[0].target_session_id
        assert proven_tid is not None
        sessions_after_seed = len(dst_adapter.sessions)

        prev_open = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["ex-1"],
                conflict_resolution="open_existing",
            ),
            registry=registry,
        )
        job_open = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_open.preview_id,
                preview_checksum=prev_open.checksum,
                idempotency_key="idem-open-existing-proven",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_open.id) is not None
    with factory() as session:
        done_open = get_transfer(session, job_open.id)
        assert done_open.state == "completed"
        assert done_open.items[0].target_session_id == proven_tid
        assert len(dst_adapter.sessions) == sessions_after_seed  # no duplicate created!

        # 3. Reconcile when target does NOT exist -> cleanly requeues and worker completes via main
        prev_rec = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["ex-2"],
            ),
            registry=registry,
        )
        job_rec = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_rec.preview_id,
                preview_checksum=prev_rec.checksum,
                idempotency_key="idem-reconcile-not-found",
                mode="full_import",
            ),
        )
        # Simulate crash before external write completed (marker not present in target)
        db_job = session.get(TransferJob, job_rec.id)
        assert db_job is not None
        db_job.state = "needs_reconciliation"
        db_item = session.scalar(select(TransferItem).where(TransferItem.job_id == job_rec.id))
        assert db_item is not None
        db_item.state = "needs_reconciliation"
        session.commit()

        requeued = perform_transfer_action(
            session,
            job_rec.id,
            action="reconcile",
            expected_version=db_job.state_version,
            registry=registry,
        )
        assert requeued.state == "queued"
        assert requeued.items[0].state == "pending"

    # Dispatch through worker/main.py's dispatch_transfer_once using default_catalog_registry
    default_catalog_registry.register_override(src_prof.id, src_adapter)
    default_catalog_registry.register_override(dst_prof.id, dst_adapter)
    try:
        ran = worker_dispatch_transfer_once(settings, "worker-main-test", factory)
        assert ran is True
    finally:
        default_catalog_registry.unregister_override(src_prof.id)
        default_catalog_registry.unregister_override(dst_prof.id)

    with factory() as session:
        final_rec = get_transfer(session, job_rec.id)
        assert final_rec.state == "completed"
        assert final_rec.verified_items == 1
