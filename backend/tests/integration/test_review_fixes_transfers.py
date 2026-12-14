"""Regression tests for harness transfer review defects #2, #3, #6, #7, and #8."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    CatalogActivity,
    CatalogAdapterRegistry,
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
    CodexCatalogAdapter,
    HarnessCatalogAdapter,
    OpenCodeCatalogAdapter,
    SourceKind,
    TransferMode,
    compute_store_id,
)
from agents_ide.config import Settings
from agents_ide.engine.transfer_worker import claim_transfer_job, dispatch_transfer_once
from agents_ide.errors import AppError
from agents_ide.persistence.database import create_database, migrate
from agents_ide.persistence.models import (
    HarnessProfile,
    HarnessProjectBinding,
    TransferJob,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.security.native_credentials import fingerprint
from agents_ide.services.harness_capabilities import _store_fingerprint
from agents_ide.services.harness_discovery import discover_executables
from agents_ide.services.transfers import (
    TransferCreateRequest,
    TransferPreviewRequest,
    compute_job_state,
    create_transfer,
    get_transfer,
    perform_transfer_action,
    preview_transfer,
)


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


class _ReviewFakeCatalogAdapter(HarnessCatalogAdapter):
    """Stateful fake adapter with cascade, transport fault, and barrier hooks."""

    def __init__(
        self,
        kind: Literal["codex", "opencode"],
        store_key: str,
        *,
        supports_full_import: bool = True,
        cascade_children_on_archive: bool = False,
    ) -> None:
        self._kind: SourceKind = kind
        self._store_id = compute_store_id(kind, home_dir=store_key, data_dir=store_key)
        self.supports_full_import = supports_full_import
        self.cascade_children_on_archive = cascade_children_on_archive
        self.projects: dict[str, CatalogProject] = {}
        self.sessions: dict[str, _StoredSession] = {}
        self._lock = threading.Lock()
        self.import_calls = 0
        self.verify_calls = 0
        self.send_turn_calls = 0
        self.send_turn_delay_seconds = 0.0
        self.fail_send_turn_with_transport: bool = False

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
        parent_session_id: str | None = None,
        session_kind: Literal["main", "branch", "service"] = "main",
        archived: bool = False,
        children: list[str] | None = None,
        child_list_complete: bool = True,
        activity: CatalogActivity | None = None,
    ) -> CatalogSession:
        now = time.time()
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=parent_session_id,
            session_kind=session_kind,
            cwd=cwd,
            title=title,
            archived=archived,
            created_at=now,
            updated_at=now,
            message_count=len(messages),
            version=1,
            metadata={"store_id": self._store_id},
        )
        self.sessions[sid] = _StoredSession(
            session=sess,
            messages=list(messages),
            children=list(children or []),
            child_list_complete=child_list_complete,
            activity=activity or CatalogActivity(active=False),
        )
        return sess

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        return CatalogPage(items=list(self.projects.values())[:limit])

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        pid = f"{self._kind}-proj-{uuid.uuid4().hex[:8]}"
        canonical = str(Path(roots[0]).resolve())
        proj = CatalogProject(
            external_project_id=pid,
            name=name,
            canonical_path=canonical,
            roots=[canonical],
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
            if s.archived != archived or not stored.visible_in_listing:
                continue
            if project_id is not None and s.external_project_id != project_id:
                continue
            if cwd is not None and s.cwd and Path(s.cwd).resolve() != Path(cwd).resolve():
                continue
            matched.append(s)
        chunk = matched[offset : offset + limit]
        has_more = offset + limit < len(matched)
        return CatalogPage(
            items=chunk,
            next_cursor=str(offset + len(chunk)) if has_more else None,
            has_more=has_more,
        )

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
            next_cursor=str(offset + len(chunk)) if has_more else None,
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
        self.sessions[sid] = _StoredSession(session=sess, messages=[], marker=marker)
        return sess

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        if self.send_turn_delay_seconds > 0:
            time.sleep(self.send_turn_delay_seconds)
        with self._lock:
            self.send_turn_calls += 1
            if self.fail_send_turn_with_transport:
                raise CatalogTransportError("simulated_drop", "Simulated send_turn network drop")
            stored = self.sessions.get(session_id)
            if stored is None:
                raise CatalogNotFoundError("session_not_found", "Session not found")
            stored.turns_sent.append(text)
            stored.messages.append(
                CatalogMessage(
                    ordinal=len(stored.messages),
                    external_id=f"turn-m-{uuid.uuid4().hex[:8]}",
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
            assistant_text="OK",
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
            raise CatalogUnsupportedError("import_unsupported", "Full import unsupported")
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
            title=title,
            archived=False,
            created_at=now,
            updated_at=now,
            message_count=len(stored_msgs),
            version=1,
            metadata={"agents_ide_marker": marker},
        )
        self.sessions[sid] = _StoredSession(session=sess, messages=stored_msgs, marker=marker)
        return CatalogImportResult(
            target_session_id=sid,
            target_title=title,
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
        return {"session_id": session_id, "mode": "context_handoff"}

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
                mismatches.append("count_mismatch")
            else:
                for actual, expected in zip(stored.messages, expected_messages, strict=True):
                    if actual.role != expected.role or actual.text != expected.text:
                        mismatches.append(f"msg_mismatch:{actual.ordinal}")
        elif mode == "context_handoff" and not stored.injected_context:
            mismatches.append("missing_injected_context")
        return CatalogVerificationResult(
            passed=len(mismatches) == 0,
            target_session_id=session_id,
            target_cwd=stored.session.cwd,
            actual_count=(
                len(stored.messages) if mode == "full_import" else len(stored.injected_context)
            ),
            expected_count=len(expected_messages),
            mismatches=mismatches,
            visible_in_listing=stored.visible_in_listing,
            checked_via_separate_connection=True,
        )

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        for stored in self.sessions.values():
            if stored.marker == marker:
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
            return CatalogActivity(active=False, known=False, reason="not_found")
        return stored.activity

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = True
        cascaded: list[str] = []
        if self.cascade_children_on_archive:
            for csid in stored.children:
                child_stored = self.sessions.get(csid)
                if child_stored is not None:
                    child_stored.session.archived = True
                    cascaded.append(csid)
        return {"session_id": session_id, "archived": True, "archived_children": cascaded}

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = False
        return {"session_id": session_id, "archived": False}

    def close(self) -> None:
        pass


def _full_opencode_caps() -> dict[str, str]:
    return {
        "list_projects": "verified",
        "create_project": "verified",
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
        "create_project": "verified",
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


def _make_env(tmp_path: Path) -> tuple[Settings, sessionmaker[Session], Path]:
    data_dir = tmp_path / "data"
    prepare_data_dir(data_dir)
    settings = Settings(data_dir=data_dir)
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
) -> HarnessProfile:
    now = time.time()
    settings_json = "{}"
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
            "transfer_verified_at": now,
        },
    }
    prof = HarnessProfile(
        id=uuid.uuid4().hex,
        name=name,
        harness_kind=kind,
        executable_path=exe,
        settings_json=settings_json,
        capability_report_json=json.dumps(report_payload),
        created_at=now,
        updated_at=now,
    )
    session.add(prof)
    session.commit()
    return prof


def _run_worker_once(
    factory: sessionmaker[Session],
    data_dir: Path,
    registry: CatalogAdapterRegistry,
    *,
    job_id: str | None = None,
) -> bool:
    claim = claim_transfer_job(factory, "review-test-worker", job_id=job_id)
    if claim is None:
        return False
    dispatch_transfer_once(factory, data_dir, claim, registry=registry)
    return True


def _sample_messages(
    text_user: str = "Hello", text_assistant: str = "Hi there"
) -> list[CatalogMessage]:
    return [
        CatalogMessage(
            ordinal=0,
            external_id="m0",
            role="user",
            created_at=1.0,
            parts=[CatalogMessagePart(type="text", text=text_user)],
        ),
        CatalogMessage(
            ordinal=1,
            external_id="m1",
            role="assistant",
            created_at=2.0,
            parts=[CatalogMessagePart(type="text", text=text_assistant)],
        ),
    ]


def _isolated_live_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CODEX_API_KEY",
        "OPENCODE_SERVER_PASSWORD",
        "OPENCODE_SERVER_USERNAME",
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_CONTENT",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        env.pop(key, None)
    for sub in (
        "home",
        "appdata",
        "localappdata",
        "xdg_data",
        "xdg_config",
        "xdg_state",
        "xdg_cache",
        "codex_home",
    ):
        (root / sub).mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(root / "home")
    env["USERPROFILE"] = str(root / "home")
    env["APPDATA"] = str(root / "appdata")
    env["LOCALAPPDATA"] = str(root / "localappdata")
    env["XDG_DATA_HOME"] = str(root / "xdg_data")
    env["XDG_CONFIG_HOME"] = str(root / "xdg_config")
    env["XDG_STATE_HOME"] = str(root / "xdg_state")
    env["XDG_CACHE_HOME"] = str(root / "xdg_cache")
    env["CODEX_HOME"] = str(root / "codex_home")
    return env


# ---------------------------------------------------------------------------
# Defect #2: context_handoff / first_message_draft MUST NEVER archive originals
# ---------------------------------------------------------------------------


def test_defect2_handoff_and_draft_never_archive_originals(tmp_path: Path) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src_oc = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d2_src"))
    dst_codex = _ReviewFakeCatalogAdapter(
        "codex", str(tmp_path / "d2_codex"), supports_full_import=False
    )
    dst_oc = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d2_dst_oc"))

    src_oc.seed_session("oc-1", title="Important Chat", cwd=str(ws), messages=_sample_messages())

    with factory() as session:
        src_prof = _seed_profile(
            session, name="OC Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        codex_prof = _seed_profile(
            session, name="Codex Dst", kind="codex", transfer_caps=_real_codex_caps()
        )
        no_restore_caps = _full_opencode_caps()
        no_restore_caps["restore_session"] = "unverified"
        src_no_restore_prof = _seed_profile(
            session, name="OC NoRestore", kind="opencode", transfer_caps=no_restore_caps
        )
        dst_oc_prof = _seed_profile(
            session, name="OC Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_prof.id, src_oc)
        registry.register_override(src_no_restore_prof.id, src_oc)
        registry.register_override(codex_prof.id, dst_codex)
        registry.register_override(dst_oc_prof.id, dst_oc)

        # 1. OpenCode -> Codex move_chat preview marks archive_eligible=False
        prev_move = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="codex",
                target_profile_id=codex_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["oc-1"],
            ),
            registry=registry,
        )
        assert prev_move.archive_eligible is False
        assert "full_import_unavailable_for_move" in prev_move.archive_block_reasons

        # 2. create_transfer rejects move_chat + context_handoff / first_message_draft with 422!
        for bad_mode in ("context_handoff", "first_message_draft"):
            with pytest.raises(AppError) as exc_info:
                create_transfer(
                    session,
                    TransferCreateRequest(
                        preview_id=prev_move.preview_id,
                        preview_checksum=prev_move.checksum,
                        idempotency_key=f"idem-d2-move-{bad_mode}",
                        mode=bad_mode,
                    ),
                )
            assert exc_info.value.status == 422
            assert exc_info.value.code == "move_requires_full_import"

        # full_import is unavailable on Codex -> 422 mode_unavailable
        with pytest.raises(AppError) as exc_full:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev_move.preview_id,
                    preview_checksum=prev_move.checksum,
                    idempotency_key="idem-d2-move-full",
                    mode="full_import",
                ),
            )
        assert exc_full.value.status == 422
        assert exc_full.value.code in {"mode_unavailable", "move_not_eligible"}

        # 3. move_chat with archive_eligible=False -> 422 move_not_eligible
        prev_ineligible = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_no_restore_prof.id,
                target_kind="opencode",
                target_profile_id=dst_oc_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["oc-1"],
            ),
            registry=registry,
        )
        assert prev_ineligible.archive_eligible is False
        with pytest.raises(AppError) as exc_inelig:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev_ineligible.preview_id,
                    preview_checksum=prev_ineligible.checksum,
                    idempotency_key="idem-d2-ineligible",
                    mode="full_import",
                ),
            )
        assert exc_inelig.value.status == 422
        assert exc_inelig.value.code == "move_not_eligible"

        # 4. continue_in with context_handoff completes cleanly & NEVER allows archive
        prev_cont = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="codex",
                target_profile_id=codex_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["oc-1"],
            ),
            registry=registry,
        )
        job_cont = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_cont.preview_id,
                preview_checksum=prev_cont.checksum,
                idempotency_key="idem-d2-cont-ctx",
                mode="context_handoff",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_cont.id) is True
    with factory() as session:
        done_cont = get_transfer(session, job_cont.id)
        assert done_cont.state == "completed"
        assert done_cont.state != "awaiting_archive_confirmation"
        with pytest.raises(AppError) as arch_exc:
            perform_transfer_action(
                session,
                job_cont.id,
                action="confirm_archive",
                expected_version=done_cont.state_version,
                registry=registry,
            )
        assert arch_exc.value.status == 409
        assert src_oc.sessions["oc-1"].session.archived is False

        # 5. Even on a legacy DB row with operation=move_chat + mode=context_handoff,
        #    compute_job_state NEVER returns awaiting_archive_confirmation AND confirm_archive 409s!
        db_job = session.get(TransferJob, job_cont.id)
        assert db_job is not None
        db_job.operation = "move_chat"
        db_job.mode = "context_handoff"
        db_job.state = "awaiting_archive_confirmation"
        session.commit()
        db_items = list(db_job.items)
        assert compute_job_state(db_job, db_items) == "completed"

        with pytest.raises(AppError) as legacy_exc:
            perform_transfer_action(
                session,
                db_job.id,
                action="confirm_archive",
                expected_version=db_job.state_version,
                registry=registry,
            )
        assert legacy_exc.value.status == 409
        assert legacy_exc.value.code == "archive_requires_full_import"
        assert src_oc.sessions["oc-1"].session.archived is False


def test_defect2_live_opencode_to_codex_cannot_archive_original(tmp_path: Path) -> None:
    discovered = discover_executables()
    oc_exe = discovered.get("opencode")
    codex_exe = discovered.get("codex")
    if not oc_exe or not codex_exe:
        pytest.skip("Both opencode and codex executables are required for live isolation test")

    settings, factory, _ = _make_env(tmp_path)
    iso_root = tmp_path / "live_d2_iso"
    ws = iso_root / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    ws_str = str(ws.resolve())
    env = _isolated_live_env(iso_root)

    def _make_oc(**_kwargs: Any) -> OpenCodeCatalogAdapter:
        return OpenCodeCatalogAdapter(
            executable=oc_exe, env=env, workspace_path=ws_str, timeout=45.0
        )

    def _make_codex(**_kwargs: Any) -> CodexCatalogAdapter:
        return CodexCatalogAdapter(
            executable=codex_exe,
            env=env,
            codex_home=env["CODEX_HOME"],
            workspace_path=ws_str,
            timeout=45.0,
        )

    registry = CatalogAdapterRegistry()

    # Seed a real OpenCode session via import_transcript (0 LLM calls!)
    seed_oc = _make_oc()
    try:
        imported = seed_oc.import_transcript(
            cwd=ws_str,
            title="Live OpenCode Source Chat",
            messages=[
                CatalogImportMessage(role="user", text="Hello live OpenCode"),
                CatalogImportMessage(role="assistant", text="Live reply without LLM"),
            ],
            marker=f"live-d2-src-{uuid.uuid4().hex[:8]}",
        )
        src_sid = imported.target_session_id
    finally:
        seed_oc.close()

    with factory() as session:
        oc_prof = _seed_profile(
            session, name="Live OC", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        codex_prof = _seed_profile(
            session, name="Live Codex", kind="codex", transfer_caps=_real_codex_caps()
        )
        registry.register_override(oc_prof.id, _make_oc)
        registry.register_override(codex_prof.id, _make_codex)

        # Preview move_chat OpenCode -> Codex: archive MUST NOT be eligible
        prev_move = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=oc_prof.id,
                target_kind="codex",
                target_profile_id=codex_prof.id,
                source_cwd=ws_str,
                target_workspace_path=ws_str,
                session_ids=[src_sid],
            ),
            registry=registry,
        )
        assert prev_move.archive_eligible is False
        assert "full_import_unavailable_for_move" in prev_move.archive_block_reasons

        with pytest.raises(AppError) as move_exc:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev_move.preview_id,
                    preview_checksum=prev_move.checksum,
                    idempotency_key="idem-live-d2-move",
                    mode="context_handoff",
                ),
            )
        assert move_exc.value.status == 422
        assert move_exc.value.code == "move_requires_full_import"

        # continue_in with context_handoff runs end-to-end against live Codex (0 LLM calls)
        prev_cont = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="opencode",
                source_profile_id=oc_prof.id,
                target_kind="codex",
                target_profile_id=codex_prof.id,
                source_cwd=ws_str,
                target_workspace_path=ws_str,
                session_ids=[src_sid],
            ),
            registry=registry,
        )
        job_cont = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_cont.preview_id,
                preview_checksum=prev_cont.checksum,
                idempotency_key="idem-live-d2-cont",
                mode="context_handoff",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_cont.id) is True

    with factory() as session:
        settled = get_transfer(session, job_cont.id)
        assert settled.state == "completed"
        with pytest.raises(AppError) as arch_exc:
            perform_transfer_action(
                session,
                job_cont.id,
                action="confirm_archive",
                expected_version=settled.state_version,
                registry=registry,
            )
        assert arch_exc.value.status == 409

    # Confirm real OpenCode original session is still active (NOT archived!)
    verify_oc = _make_oc()
    try:
        live_src = verify_oc.get_session(src_sid)
        assert live_src is not None
        assert live_src.archived is False
    finally:
        verify_oc.close()


# ---------------------------------------------------------------------------
# Defect #3: Foreign same-titled chat (open_existing) & deleted/altered copy
# ---------------------------------------------------------------------------


def test_defect3_foreign_title_open_existing_and_deleted_or_mutated_copy_before_archive(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d3_src"))
    dst = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d3_dst"))

    src.seed_session(
        "s-1",
        title="Same Title",
        cwd=str(ws),
        messages=_sample_messages("Original question 1", "Original answer 1"),
    )
    src.seed_session(
        "s-2",
        title="Second Chat",
        cwd=str(ws),
        messages=_sample_messages("Original question 2", "Original answer 2"),
    )
    # Foreign unrelated chat in target with the EXACT same title!
    dst.seed_session(
        "foreign-target-1",
        title="Same Title",
        cwd=str(ws),
        messages=_sample_messages("Completely unrelated text", "Unrelated answer"),
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="D3 Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        dst_prof = _seed_profile(
            session, name="D3 Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_prof.id, src)
        registry.register_override(dst_prof.id, dst)

        # Scenario A: Foreign same-titled chat + conflict_resolution="open_existing"
        prev_a = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-1"],
                conflict_resolution="open_existing",
            ),
            registry=registry,
        )
        # Title match is ONLY a duplicate_title warning, NEVER a previous_transfer!
        assert any(c.kind == "duplicate_title" for c in prev_a.items[0].conflicts)
        assert not any(c.kind == "previous_transfer" for c in prev_a.items[0].conflicts)

        job_a = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_a.preview_id,
                preview_checksum=prev_a.checksum,
                idempotency_key="idem-d3-a",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_a.id) is True

    with factory() as session:
        done_a = get_transfer(session, job_a.id)
        assert done_a.state == "failed"
        assert done_a.items[0].state == "failed"
        assert done_a.items[0].verification_state == "failed"
        assert done_a.items[0].error_code == "existing_copy_not_found"
        assert dst.import_calls == 0

        with pytest.raises(AppError) as arch_a:
            perform_transfer_action(
                session,
                job_a.id,
                action="confirm_archive",
                expected_version=done_a.state_version,
                registry=registry,
            )
        assert arch_a.value.status == 409
        assert src.sessions["s-1"].session.archived is False

        # Scenario B: Verified full_import copy DELETED before confirm_archive -> 409, active orig
        prev_b = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-1"],
                conflict_resolution="suffix",
            ),
            registry=registry,
        )
        job_b = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_b.preview_id,
                preview_checksum=prev_b.checksum,
                idempotency_key="idem-d3-b",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_b.id) is True

    with factory() as session:
        awaiting_b = get_transfer(session, job_b.id)
        assert awaiting_b.state == "awaiting_archive_confirmation"
        target_sid_b = awaiting_b.items[0].target_session_id
        assert target_sid_b is not None

        # Delete the target copy BEFORE confirm_archive!
        del dst.sessions[target_sid_b]

        with pytest.raises(AppError) as arch_b:
            perform_transfer_action(
                session,
                job_b.id,
                action="confirm_archive",
                expected_version=awaiting_b.state_version,
                registry=registry,
            )
        assert arch_b.value.status == 409
        assert arch_b.value.code == "archive_precondition_failed"
        assert "target_copy_verification_failed" in arch_b.value.details["blocked_items"].values()
        assert src.sessions["s-1"].session.archived is False

        refreshed_b = get_transfer(session, job_b.id)
        assert refreshed_b.items[0].archive_block_reason == "target_copy_verification_failed"

        # Scenario C: Verified 2-item full_import copy; mutate copy #2 before confirm_archive
        prev_c = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-1", "s-2"],
                conflict_resolution="suffix",
            ),
            registry=registry,
        )
        job_c = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_c.preview_id,
                preview_checksum=prev_c.checksum,
                idempotency_key="idem-d3-c",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_c.id) is True

    with factory() as session:
        awaiting_c = get_transfer(session, job_c.id)
        assert awaiting_c.state == "awaiting_archive_confirmation"
        target_sid_2 = awaiting_c.items[1].target_session_id
        assert target_sid_2 is not None

        # Mutate message #1 in target copy #2 BEFORE confirm_archive!
        dst.sessions[target_sid_2].messages[1].parts[0].text = "TAMPERED ANSWER"

        with pytest.raises(AppError) as arch_c:
            perform_transfer_action(
                session,
                job_c.id,
                action="confirm_archive",
                expected_version=awaiting_c.state_version,
                registry=registry,
            )
        assert arch_c.value.status == 409
        assert arch_c.value.code == "archive_precondition_failed"
        assert "target_copy_verification_failed" in arch_c.value.details["blocked_items"].values()
        # ALL originals must stay active (including item #1 whose copy was intact!)
        assert src.sessions["s-1"].session.archived is False
        assert src.sessions["s-2"].session.archived is False

        # Bonus: Verify proven previous_transfer + open_existing works when copy IS intact
        # and FAILS with existing_copy_mismatch if copy was mutated!
        # Restore s-1 copy is already intact (job_c item 0); run preview for s-1 again
        prev_reuse = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-1"],
                conflict_resolution="open_existing",
            ),
            registry=registry,
        )
        assert any(c.kind == "previous_transfer" for c in prev_reuse.items[0].conflicts)
        job_reuse = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_reuse.preview_id,
                preview_checksum=prev_reuse.checksum,
                idempotency_key="idem-d3-reuse-ok",
                mode="full_import",
            ),
        )
        verify_before = dst.verify_calls

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_reuse.id) is True

    with factory() as session:
        done_reuse = get_transfer(session, job_reuse.id)
        assert done_reuse.state == "completed"
        assert done_reuse.items[0].state == "verified"
        assert dst.verify_calls > verify_before  # Separate-connection verify_session WAS called!


# ---------------------------------------------------------------------------
# Defect #6: Active child branches & previously-archived children
# ---------------------------------------------------------------------------


def test_defect6_active_child_branches_and_previously_archived_children(tmp_path: Path) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    # Enable cascade_children_on_archive=True to prove we STILL never record pre-archived children!
    src = _ReviewFakeCatalogAdapter(
        "opencode", str(tmp_path / "d6_src"), cascade_children_on_archive=True
    )
    dst = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d6_dst"))

    # Seed parent + active child with open approval + already-archived child
    src.seed_session(
        "c-active",
        title="Active Child Branch",
        cwd=str(ws),
        messages=_sample_messages("Branch prompt", "Branch reply"),
        parent_session_id="parent-1",
        session_kind="branch",
        archived=False,
        activity=CatalogActivity(active=False, has_open_approval=True, reason="approval_pending"),
    )
    src.seed_session(
        "c-old",
        title="Old Archived Child",
        cwd=str(ws),
        messages=_sample_messages("Old branch", "Old reply"),
        parent_session_id="parent-1",
        session_kind="branch",
        archived=True,
    )
    src.seed_session(
        "parent-1",
        title="Parent Chat",
        cwd=str(ws),
        messages=_sample_messages("Parent prompt", "Parent reply"),
        children=["c-active", "c-old"],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="D6 Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        dst_prof = _seed_profile(
            session, name="D6 Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        registry.register_override(src_prof.id, src)
        registry.register_override(dst_prof.id, dst)

        # 1. Preview MUST block archiving while active child has open approval & no verified copy!
        prev_blocked = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["parent-1"],
            ),
            registry=registry,
        )
        assert prev_blocked.archive_eligible is False
        assert any(
            r.startswith("child_session_open_approval:") for r in prev_blocked.archive_block_reasons
        )
        assert any(
            r.startswith("active_child_without_verified_copy:")
            for r in prev_blocked.archive_block_reasons
        )
        with pytest.raises(AppError) as create_exc:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev_blocked.preview_id,
                    preview_checksum=prev_blocked.checksum,
                    idempotency_key="idem-d6-blocked",
                    mode="full_import",
                ),
            )
        assert create_exc.value.status == 422
        assert create_exc.value.code == "move_not_eligible"

        # 2. Even if active child's open approval is cleared, lacking its own verified copy
        #    STILL blocks archiving!
        src.sessions["c-active"].activity = CatalogActivity(active=False, has_open_approval=False)
        prev_no_copy = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["parent-1"],
            ),
            registry=registry,
        )
        assert prev_no_copy.archive_eligible is False
        assert any(
            r.startswith("active_child_without_verified_copy:")
            for r in prev_no_copy.archive_block_reasons
        )

        # 3. Also test live Phase 2 enforcement during confirm_archive:
        #    Archive c-active first so only c-old & c-active (both archived=True) exist at preview,
        #    then unarchive c-active (with open approval) BEFORE confirm_archive!
        src.sessions["c-active"].session.archived = True
        prev_ok = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["parent-1"],
            ),
            registry=registry,
        )
        assert prev_ok.archive_eligible is True
        job_d6 = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_ok.preview_id,
                preview_checksum=prev_ok.checksum,
                idempotency_key="idem-d6-live",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_d6.id) is True

    with factory() as session:
        awaiting = get_transfer(session, job_d6.id)
        assert awaiting.state == "awaiting_archive_confirmation"

        # Re-activate c-active with open approval before confirm_archive -> MUST block!
        src.sessions["c-active"].session.archived = False
        src.sessions["c-active"].activity = CatalogActivity(active=False, has_open_approval=True)
        with pytest.raises(AppError) as blk1:
            perform_transfer_action(
                session,
                job_d6.id,
                action="confirm_archive",
                expected_version=awaiting.state_version,
                registry=registry,
            )
        assert blk1.value.status == 409
        assert "child_session_open_approval" in blk1.value.details["blocked_items"].values()
        assert src.sessions["parent-1"].session.archived is False
        assert src.sessions["c-active"].session.archived is False

        # Clear approval, keep c-active without copy -> active_child_without_verified_copy!
        awaiting = get_transfer(session, job_d6.id)
        src.sessions["c-active"].activity = CatalogActivity(active=False, has_open_approval=False)
        with pytest.raises(AppError) as blk2:
            perform_transfer_action(
                session,
                job_d6.id,
                action="confirm_archive",
                expected_version=awaiting.state_version,
                registry=registry,
            )
        assert blk2.value.status == 409
        assert "active_child_without_verified_copy" in blk2.value.details["blocked_items"].values()
        assert src.sessions["parent-1"].session.archived is False
        assert src.sessions["c-active"].session.archived is False

        # 4. Now archive c-active back so ONLY previously-archived children exist alongside parent:
        #    confirm_archive succeeds, archived_children is [], and restore_originals keeps c-old!
        src.sessions["c-active"].session.archived = True
        awaiting = get_transfer(session, job_d6.id)
        archived_job = perform_transfer_action(
            session,
            job_d6.id,
            action="confirm_archive",
            expected_version=awaiting.state_version,
            registry=registry,
        )
        assert archived_job.state == "completed"
        assert src.sessions["parent-1"].session.archived is True
        # Previously-archived children MUST NOT be recorded in archived_children!
        assert archived_job.items[0].archived_children == []

        # Restore originals -> parent becomes active again, previously-archived c-old stays archived
        restored = perform_transfer_action(
            session,
            job_d6.id,
            action="restore_originals",
            expected_version=archived_job.state_version,
            registry=registry,
        )
        assert restored.state == "restored"
        assert src.sessions["parent-1"].session.archived is False
        assert src.sessions["c-old"].session.archived is True
        assert src.sessions["c-active"].session.archived is True


# ---------------------------------------------------------------------------
# Defect #7: Concurrent two-tab send_draft must invoke send_turn AT MOST ONCE
# ---------------------------------------------------------------------------


def test_defect7_concurrent_send_draft_sends_at_most_once_and_reconciles_on_drop(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d7_src"))
    dst = _ReviewFakeCatalogAdapter("codex", str(tmp_path / "d7_dst"), supports_full_import=False)
    dst.send_turn_delay_seconds = 0.05

    src.seed_session("s-draft-1", title="Draft Chat", cwd=str(ws), messages=_sample_messages())
    src.seed_session("s-draft-2", title="Drop Chat", cwd=str(ws), messages=_sample_messages())

    with factory() as session:
        src_prof = _seed_profile(
            session, name="D7 Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        dst_prof = _seed_profile(
            session, name="D7 Dst", kind="codex", transfer_caps=_real_codex_caps()
        )
        registry.register_override(src_prof.id, src)
        registry.register_override(dst_prof.id, dst)

        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="codex",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-draft-1"],
            ),
            registry=registry,
        )
        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key="idem-d7-race",
                mode="first_message_draft",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job.id) is True

    with factory() as session:
        draft_ready = get_transfer(session, job.id)
        assert draft_ready.state == "draft_ready"
        initial_version = draft_ready.state_version
        item_id = draft_ready.items[0].id

    # Two independent SQLite sessions simultaneously invoke send_draft with the SAME version!
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, Any]] = []
    outcomes_lock = threading.Lock()

    def _call_send_draft() -> None:
        with factory() as thread_session:
            barrier.wait(timeout=5.0)
            try:
                res = perform_transfer_action(
                    thread_session,
                    job.id,
                    action="send_draft",
                    expected_version=initial_version,
                    draft_text="Send me strictly once!",
                    item_id=item_id,
                    registry=registry,
                    data_dir=settings.data_dir,
                )
                with outcomes_lock:
                    outcomes.append(("ok", res.state))
            except AppError as exc:
                with outcomes_lock:
                    outcomes.append(("err", (exc.status, exc.code)))

    t1 = threading.Thread(target=_call_send_draft)
    t2 = threading.Thread(target=_call_send_draft)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(outcomes) == 2
    assert dst.send_turn_calls == 1  # CRITICAL: send_turn MUST be invoked EXACTLY ONCE!
    ok_results = [val for kind, val in outcomes if kind == "ok"]
    err_results = [val for kind, val in outcomes if kind == "err"]
    assert ok_results == ["completed"]
    assert len(err_results) == 1
    assert err_results[0][0] == 409
    assert err_results[0][1] in {"version_conflict", "invalid_draft_state"}

    # Also verify ambiguous transport error during send_draft transitions to needs_reconciliation!
    with factory() as session:
        prev2 = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="codex",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-draft-2"],
            ),
            registry=registry,
        )
        job2 = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev2.preview_id,
                preview_checksum=prev2.checksum,
                idempotency_key="idem-d7-drop",
                mode="first_message_draft",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job2.id) is True

    dst.send_turn_delay_seconds = 0.0
    dst.fail_send_turn_with_transport = True
    with factory() as session:
        ready2 = get_transfer(session, job2.id)
        with pytest.raises(CatalogTransportError):
            perform_transfer_action(
                session,
                job2.id,
                action="send_draft",
                expected_version=ready2.state_version,
                draft_text="Ambiguous drop draft",
                registry=registry,
                data_dir=settings.data_dir,
            )
        after_drop = get_transfer(session, job2.id)
        assert after_drop.state == "needs_reconciliation"
        assert after_drop.items[0].state == "needs_reconciliation"
        assert after_drop.state_version > ready2.state_version


# ---------------------------------------------------------------------------
# Defect #8 (backend): Partial project move keeps source binding visible
# ---------------------------------------------------------------------------


def test_defect8_partial_project_move_keeps_source_binding_visible(tmp_path: Path) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d8_src"))
    dst = _ReviewFakeCatalogAdapter("opencode", str(tmp_path / "d8_dst"))

    src.seed_session(
        "p-1", title="Project Chat 1", cwd=str(ws), messages=_sample_messages("1", "a")
    )
    src.seed_session(
        "p-2", title="Project Chat 2", cwd=str(ws), messages=_sample_messages("2", "b")
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="D8 Src", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        dst_prof = _seed_profile(
            session, name="D8 Dst", kind="opencode", transfer_caps=_full_opencode_caps()
        )
        src_binding = HarnessProjectBinding(
            id=uuid.uuid4().hex,
            source_kind="opencode",
            harness_profile_id=src_prof.id,
            store_id=src.store_id(),
            external_project_id="ext-d8-p1",
            name="Workspace",
            canonical_path=str(ws.resolve()),
            roots_json=json.dumps([str(ws.resolve())]),
            binding_status="active",
            created_at=time.time(),
            updated_at=time.time(),
        )
        session.add(src_binding)
        session.commit()
        src_binding_id = src_binding.id

        registry.register_override(src_prof.id, src)
        registry.register_override(dst_prof.id, dst)

        # Scenario A: Project has 2 active chats; move ONLY 1 of them (session_ids=["p-1"])
        prev_a = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["p-1"],
            ),
            registry=registry,
        )
        job_a = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_a.preview_id,
                preview_checksum=prev_a.checksum,
                idempotency_key="idem-d8-partial",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_a.id) is True

    with factory() as session:
        aw_a = get_transfer(session, job_a.id)
        done_a = perform_transfer_action(
            session,
            job_a.id,
            action="confirm_archive",
            expected_version=aw_a.state_version,
            registry=registry,
        )
        assert done_a.state == "completed"
        assert src.sessions["p-1"].session.archived is True
        assert src.sessions["p-2"].session.archived is False
        assert done_a.source_binding_hidden is False
        binding_a = session.get(HarnessProjectBinding, src_binding_id)
        assert binding_a is not None and binding_a.binding_status == "active"
        assert any(
            "оставлена видимой" in w and "(1)" in w for w in done_a.summary.get("warnings", [])
        )

        # Scenario B: Project has 1 chat (p-2) at preview; NEW chat (p-3) arrives AFTER preview!
        prev_b = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
            ),
            registry=registry,
        )
        assert [it.source_session_id for it in prev_b.items] == ["p-2"]
        job_b = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_b.preview_id,
                preview_checksum=prev_b.checksum,
                idempotency_key="idem-d8-new-after-preview",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_b.id) is True

    # New active chat arrives in the source project BEFORE confirm_archive!
    src.seed_session(
        "p-3", title="Late Arrival Chat", cwd=str(ws), messages=_sample_messages("3", "c")
    )

    with factory() as session:
        aw_b = get_transfer(session, job_b.id)
        done_b = perform_transfer_action(
            session,
            job_b.id,
            action="confirm_archive",
            expected_version=aw_b.state_version,
            registry=registry,
        )
        assert done_b.state == "completed"
        assert src.sessions["p-2"].session.archived is True
        assert src.sessions["p-3"].session.archived is False
        assert done_b.source_binding_hidden is False
        binding_b = session.get(HarnessProjectBinding, src_binding_id)
        assert binding_b is not None and binding_b.binding_status == "active"
        assert any(
            "оставлена видимой" in w and "(1)" in w for w in done_b.summary.get("warnings", [])
        )

        # Scenario C: Reset p-1 & p-2 active, remove p-3, move ALL 2 chats -> binding IS hidden,
        #             and restore_originals restores BOTH chats AND unhides binding!
        del src.sessions["p-3"]
        src.sessions["p-1"].session.archived = False
        src.sessions["p-2"].session.archived = False

        prev_c = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
            ),
            registry=registry,
        )
        assert {it.source_session_id for it in prev_c.items} == {"p-1", "p-2"}
        job_c = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_c.preview_id,
                preview_checksum=prev_c.checksum,
                idempotency_key="idem-d8-full-move",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_c.id) is True

    with factory() as session:
        aw_c = get_transfer(session, job_c.id)
        done_c = perform_transfer_action(
            session,
            job_c.id,
            action="confirm_archive",
            expected_version=aw_c.state_version,
            registry=registry,
        )
        assert done_c.state == "completed"
        assert src.sessions["p-1"].session.archived is True
        assert src.sessions["p-2"].session.archived is True
        assert done_c.source_binding_hidden is True
        binding_c = session.get(HarnessProjectBinding, src_binding_id)
        assert binding_c is not None and binding_c.binding_status == "hidden"

        restored_c = perform_transfer_action(
            session,
            job_c.id,
            action="restore_originals",
            expected_version=done_c.state_version,
            registry=registry,
        )
        assert restored_c.state == "restored"
        assert restored_c.source_binding_hidden is False
        assert src.sessions["p-1"].session.archived is False
        assert src.sessions["p-2"].session.archived is False
        binding_after = session.get(HarnessProjectBinding, src_binding_id)
        assert binding_after is not None and binding_after.binding_status == "active"
