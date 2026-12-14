"""Stage 5 Mandatory Backend Verification & Live Real-Binary Adapter Checks.

Covers every mandatory backend check in docs/architecture/HARNESS_TRANSFER.md (lines 125-128):
1. Migration of existing 0029 DB with local chats & active runs -> 0030, old APIs, constraints.
2. Edge cases: >200 messages (250 across pages), identical titles, Unicode & fenced code blocks,
   empty chat, 25 MiB attachment metadata & host-path safety, branches, archived chats, and two
   differently configured profiles pointing to the same store_id.
3. Fault-injection & concurrency matrix: crash after target project creation, crash after target
   session creation, mid-import crash, mid-archive crash + restore, concurrent two-tab HTTP
   idempotency & action version conflict, worker restart + generation fencing, and concurrent
   native client message append before copy & before archive.
4. Git safety (files, HEAD, branch, staged index, porcelain status) & zero unintended LLM/tool
   execution across preview, full_import, context_handoff, and first_message_draft.
5. Isolated live real-binary smoke tests for OpenCodeCatalogAdapter and CodexCatalogAdapter
   (0 external LLM calls, hermetically isolated temp directories, never touching user stores).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    AgentsIdeCatalogAdapter,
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
    CodexCatalogAdapter,
    HarnessCatalogAdapter,
    OpenCodeCatalogAdapter,
    SourceKind,
    TransferMode,
    compute_store_id,
    default_catalog_registry,
)
from agents_ide.adapters.llm_http import HttpLLMAdapter
from agents_ide.api.app import create_app
from agents_ide.config import Settings
from agents_ide.domain.common import utc_now
from agents_ide.domain.schemas import ProjectCreate
from agents_ide.domain.transcript import (
    TranscriptMessage,
    TranscriptPart,
    compute_message_fingerprint,
)
from agents_ide.domain.workspace import collect_workspace
from agents_ide.engine.transfer_worker import (
    TransferClaim,
    assert_transfer_fenced,
    claim_transfer_job,
    dispatch_transfer_once,
    renew_transfer_lease,
)
from agents_ide.errors import AppError
from agents_ide.persistence.database import MIGRATIONS_DIRECTORY, create_database, migrate
from agents_ide.persistence.models import (
    AgentSession,
    Chat,
    HarnessProfile,
    HarnessProjectBinding,
    HarnessSessionIndex,
    Message,
    PipelineBinding,
    PipelineTemplate,
    PipelineVersion,
    Project,
    Run,
    StepAttempt,
    StepExecution,
    TransferItem,
    TransferJob,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.security.native_credentials import fingerprint
from agents_ide.services import harness_capabilities, native_chats
from agents_ide.services import projects as project_service
from agents_ide.services.harness_capabilities import _store_fingerprint
from agents_ide.services.harness_discovery import discover_executables
from agents_ide.services.native_chats import clear_native_turn_registry
from agents_ide.services.transfers import (
    TransferCreateRequest,
    TransferPreviewRequest,
    create_transfer,
    get_saved_snapshot,
    get_transfer,
    perform_transfer_action,
    preview_transfer,
)


@pytest.fixture(autouse=True)
def _clean_global_registries() -> Any:
    default_catalog_registry.clear_overrides()
    clear_native_turn_registry()
    try:
        yield
    finally:
        default_catalog_registry.clear_overrides()
        clear_native_turn_registry()


# ---------------------------------------------------------------------------
# Stateful fault-injectable catalog adapter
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


class _FaultCatalogAdapter(HarnessCatalogAdapter):
    """Stateful fake harness catalog adapter with fine-grained fault-injection knobs."""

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
        message_page_size: int = 100,
    ) -> None:
        self._kind: SourceKind = kind
        self._store_id = compute_store_id(kind, home_dir=store_key, data_dir=store_key)
        self.supports_full_import = supports_full_import
        self.supports_create_project = supports_create_project
        self.supports_archive = supports_archive
        self.supports_restore = supports_restore
        self.default_child_complete = default_child_complete
        self.hidden_until_first_turn = hidden_until_first_turn
        self.message_page_size = message_page_size

        self.projects: dict[str, CatalogProject] = {}
        self.sessions: dict[str, _StoredSession] = {}

        # Call counters
        self.create_project_calls: int = 0
        self.create_session_calls: int = 0
        self.import_calls: int = 0
        self.import_calls_by_title: dict[str, int] = {}
        self.verify_calls: int = 0
        self.llm_turns_called: int = 0
        self.tool_executions_called: int = 0

        # Fault injection knobs
        self.crash_after_create_project_once: bool = False
        self.drop_after_create_for_titles: set[str] = set()
        self.fail_import_for_titles: set[str] = set()
        self.fail_archive_for_sids: set[str] = set()
        self.drop_after_archive_for_sids: set[str] = set()

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return self._kind

    def seed_project(self, pid: str, name: str, path: str | Path) -> CatalogProject:
        canonical = str(Path(path).resolve())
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
        child_list_complete: bool | None = None,
        activity: CatalogActivity | None = None,
        version: int = 1,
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
            version=version,
            metadata={"store_id": self._store_id},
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
        return sess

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
        offset = int(cursor) if cursor is not None else 0
        all_items = list(self.projects.values())
        chunk = all_items[offset : offset + limit]
        has_more = offset + limit < len(all_items)
        return CatalogPage(
            items=chunk,
            next_cursor=str(offset + len(chunk)) if has_more else None,
            has_more=has_more,
        )

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        if not self.supports_create_project:
            return None
        self.create_project_calls += 1
        pid = f"{self._kind}-proj-{uuid.uuid4().hex[:10]}"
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
        if self.crash_after_create_project_once:
            self.crash_after_create_project_once = False
            raise RuntimeError("Injected worker crash immediately after create_project")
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
        eff_limit = min(limit, self.message_page_size)
        offset = int(cursor) if cursor is not None else 0
        chunk = stored.messages[offset : offset + eff_limit]
        has_more = offset + eff_limit < len(stored.messages)
        return CatalogPage(
            items=chunk,
            next_cursor=str(offset + len(chunk)) if has_more else None,
            has_more=has_more,
        )

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        sess = self.get_session(session_id)
        if sess is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        all_msgs: list[CatalogMessage] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.list_messages(session_id, cursor=cursor, limit=self.message_page_size)
            all_msgs.extend(page.items)
            if not page.has_more or not page.next_cursor:
                break
            cursor = page.next_cursor
        return sess, all_msgs, []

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
            session_kind="branch" if parent_session_id else "main",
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
        self.import_calls_by_title[title] = self.import_calls_by_title.get(title, 0) + 1
        if not self.supports_full_import:
            raise CatalogUnsupportedError(
                "import_unsupported", "Target harness does not support full_import"
            )
        if title in self.fail_import_for_titles:
            raise CatalogConflictError("injected_import_failure", f"Simulated failure for {title}")

        existing_titles = {
            s.session.title for s in self.sessions.values() if not s.session.archived
        }
        final_title = title
        if final_title in existing_titles:
            counter = 2
            candidate = f"{title} (копия)"
            while candidate in existing_titles:
                candidate = f"{title} (копия {counter})"
                counter += 1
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
            session_kind="branch" if parent_session_id else "main",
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

        if title in self.drop_after_create_for_titles:
            self.drop_after_create_for_titles.remove(title)
            raise CatalogTransportError(
                "transport_dropped_after_create",
                "Simulated crash after target session creation before response saved",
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
        if session_id in self.drop_after_archive_for_sids:
            self.drop_after_archive_for_sids.remove(session_id)
            raise CatalogTransportError(
                "dropped_after_archive", "Simulated response drop after archiving original"
            )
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
        return None


# ---------------------------------------------------------------------------
# Shared test environment helpers
# ---------------------------------------------------------------------------


def _make_env(tmp_path: Path) -> tuple[Settings, sessionmaker[Session], Path]:
    settings = Settings(
        data_dir=tmp_path / "data",
        port=18789,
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


def _full_caps() -> dict[str, str]:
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


def _codex_caps() -> dict[str, str]:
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


def _seed_profile(
    session: Session,
    *,
    name: str,
    kind: Literal["codex", "opencode"],
    transfer_caps: dict[str, str],
    settings_dict: dict[str, Any] | None = None,
    executable_path: str | None = None,
) -> HarnessProfile:
    settings_json = json.dumps(settings_dict or {})
    report_payload = {
        "fingerprint": fingerprint(kind, executable_path),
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
        executable_path=executable_path,
        settings_json=settings_json,
        capability_report_json=json.dumps(report_payload),
        created_at=time.time(),
        updated_at=time.time(),
    )
    session.add(profile)
    session.commit()
    return profile


def _run_worker_once(
    factory: sessionmaker[Session],
    data_dir: Path,
    registry: CatalogAdapterRegistry,
    *,
    worker_id: str = "mandatory-worker-1",
    job_id: str | None = None,
) -> TransferClaim | None:
    claim = claim_transfer_job(factory, worker_id, job_id=job_id)
    if claim is None:
        return None
    dispatch_transfer_once(factory, data_dir, claim, registry=registry)
    return claim


def _isolated_live_env(root: Path) -> dict[str, str]:
    """Hermetically isolated environment with 0 external provider keys; never touches user dirs."""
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
    env.update(
        HOME=str(root / "home"),
        USERPROFILE=str(root / "home"),
        APPDATA=str(root / "appdata"),
        LOCALAPPDATA=str(root / "localappdata"),
        XDG_DATA_HOME=str(root / "xdg_data"),
        XDG_CONFIG_HOME=str(root / "xdg_config"),
        XDG_STATE_HOME=str(root / "xdg_state"),
        XDG_CACHE_HOME=str(root / "xdg_cache"),
        CODEX_HOME=str(root / "codex_home"),
        OPENCODE_DISABLE_AUTOUPDATE="true",
        OPENCODE_DISABLE_SHARE="true",
        OPENCODE_DISABLE_MODELS_FETCH="true",
    )
    return env


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if ".git" in p.parts:
            continue
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


def _git_snapshot(repo: Path) -> dict[str, Any]:
    def _run(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    return {
        "files": _snapshot_tree_hashes(repo),
        "head": _run("rev-parse", "HEAD").strip(),
        "branch": _run("rev-parse", "--abbrev-ref", "HEAD").strip(),
        "status": _run("status", "--porcelain"),
        "diff_cached": _run("diff", "--cached"),
        "diff_worktree": _run("diff"),
    }


# ---------------------------------------------------------------------------
# 1. Migration of existing 0029 DB with local chats & active runs -> 0030
# ---------------------------------------------------------------------------


def test_migration_0029_to_0030_preserves_chats_active_runs_apis_and_constraints(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        port=18791,
        frontend_dir=tmp_path / "frontend",
        dev_origin="http://127.0.0.1:5173",
    )
    prepare_data_dir(settings.data_dir)

    ws = tmp_path / "legacy_workspace"
    ws.mkdir()
    entered, normalized, dev, ino, _ = collect_workspace(str(ws))

    # Step 1: Migrate fresh SQLite DB strictly to revision 0029_run_review_drafts
    engine_pre = create_database(settings)
    try:
        with engine_pre.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.commit()
            cfg = AlembicConfig()
            cfg.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
            cfg.attributes["connection"] = conn
            alembic_command.upgrade(cfg, "0029_run_review_drafts")

            rev = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            assert rev == "0029_run_review_drafts"
            pre_tables = set(sa_inspect(conn).get_table_names())
            assert "transfer_jobs" not in pre_tables
            assert "harness_project_bindings" not in pre_tables
            assert "harness_session_index" not in pre_tables

        # Step 2: Populate Project, Chat, Message, HarnessProfile, and active Run + AgentSession
        now = utc_now()
        project_id = uuid.uuid4().hex
        chat_id = uuid.uuid4().hex
        msg1_id = uuid.uuid4().hex
        msg2_id = uuid.uuid4().hex
        profile_id = uuid.uuid4().hex
        tmpl_id = uuid.uuid4().hex
        ver_id = uuid.uuid4().hex
        binding_id = uuid.uuid4().hex
        run_id = uuid.uuid4().hex
        exec_id = uuid.uuid4().hex
        attempt_id = uuid.uuid4().hex
        agent_session_id = uuid.uuid4().hex

        pre_factory = sessionmaker(bind=engine_pre, expire_on_commit=False)
        with pre_factory() as db:
            db.add(
                Project(
                    id=project_id,
                    name="Legacy Project",
                    workspace_entered_path=entered,
                    workspace_normalized_path=normalized,
                    workspace_identity_dev=dev,
                    workspace_identity_ino=ino,
                    git_dirty=False,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                Chat(
                    id=chat_id,
                    project_id=project_id,
                    title="Pre-Migration Local Chat",
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add_all(
                [
                    Message(
                        id=msg1_id,
                        chat_id=chat_id,
                        role="user",
                        content="Legacy user prompt",
                        version=1,
                        created_at=now,
                    ),
                    Message(
                        id=msg2_id,
                        chat_id=chat_id,
                        role="assistant",
                        content="Legacy assistant response",
                        version=1,
                        created_at=now + 1.0,
                    ),
                ]
            )
            db.add(
                HarnessProfile(
                    id=profile_id,
                    name="Legacy Codex Profile",
                    harness_kind="codex",
                    executable_path=str(Path(sys.executable)),
                    settings_json=json.dumps({"codex_home": str(tmp_path / "legacy_codex")}),
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                PipelineTemplate(
                    id=tmpl_id,
                    name="Legacy Template",
                    description="Pre-0030 template",
                    kind="user",
                    schema_version="1",
                    draft_json="{}",
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                PipelineVersion(
                    id=ver_id,
                    template_id=tmpl_id,
                    version_number=1,
                    schema_version="1",
                    required_features_json="[]",
                    graph_json=json.dumps({"nodes": [], "edges": []}),
                    execution_hash="a" * 64,
                    policy_hash="b" * 64,
                    inputs_json="{}",
                    settings_json="{}",
                    origin="local",
                    created_at=now,
                )
            )
            db.add(
                PipelineBinding(
                    id=binding_id,
                    version_id=ver_id,
                    project_id=project_id,
                    name="Legacy Binding",
                    branch_policy="current",
                    dirty_policy="strict",
                    revision=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.flush()
            db.add(
                Run(
                    id=run_id,
                    idempotency_key=f"legacy-run-{run_id[:8]}",
                    project_id=project_id,
                    chat_id=chat_id,
                    pipeline_version_id=ver_id,
                    binding_id=binding_id,
                    state="running",
                    state_version=2,
                    schema_version="1",
                    execution_hash="a" * 64,
                    policy_hash="b" * 64,
                    snapshot_json=json.dumps({"nodes": [], "edges": []}),
                    resolved_settings_json="{}",
                    current_node_id="implement",
                    current_execution_id=exec_id,
                    current_attempt_id=attempt_id,
                    current_cycle_id=1,
                    created_at=now,
                    updated_at=now,
                    started_at=now,
                )
            )
            db.flush()
            db.add(
                StepExecution(
                    id=exec_id,
                    run_id=run_id,
                    node_id="implement",
                    visit_index=1,
                    cycle_id=1,
                    status="running",
                    started_at=now,
                    attempt_count=1,
                )
            )
            db.flush()
            db.add(
                StepAttempt(
                    id=attempt_id,
                    execution_id=exec_id,
                    attempt_index=1,
                    status="running",
                    operation_id="op-legacy-1",
                    retry_safety="unknown",
                    started_at=now,
                    heartbeat_at=now,
                )
            )
            db.flush()
            db.add(
                AgentSession(
                    id=agent_session_id,
                    attempt_id=attempt_id,
                    harness_kind="codex",
                    capabilities_json="{}",
                    role="implementer",
                    external_session_id="legacy-codex-thread-1",
                    external_turn_id="legacy-turn-1",
                    cwd_identity_dev=dev,
                    cwd_identity_ino=ino,
                    started_at=now,
                )
            )
            db.commit()
    finally:
        engine_pre.dispose()

    # Step 3: Upgrade to head (0030_harness_transfers + 0031_antigravity_harness) & boot app
    migrate(settings)
    engine_post = create_database(settings)
    try:
        with engine_post.connect() as conn:
            post_rev = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            assert post_rev == "0031_antigravity_harness"
            post_tables = set(sa_inspect(conn).get_table_names())
            assert {
                "harness_project_bindings",
                "harness_session_index",
                "transcript_snapshots",
                "transfer_previews",
                "transfer_jobs",
                "transfer_items",
            }.issubset(post_tables)
    finally:
        engine_post.dispose()

    with TestClient(create_app(settings), base_url=settings.origin) as client:
        pair_code = (settings.data_dir / "runtime/pair-code").read_text()
        pair_resp = client.post(
            "/api/auth/pair", json={"code": pair_code}, headers={"Origin": settings.origin}
        )
        assert pair_resp.status_code == 200

        # Step 4: Verify all legacy HTTP APIs work identically after migration
        projects_resp = client.get("/api/projects")
        assert projects_resp.status_code == 200
        assert [p["id"] for p in projects_resp.json()] == [project_id]
        assert projects_resp.json()[0]["name"] == "Legacy Project"

        chats_resp = client.get(f"/api/projects/{project_id}/chats")
        assert chats_resp.status_code == 200
        assert [c["id"] for c in chats_resp.json()] == [chat_id]
        assert chats_resp.json()[0]["title"] == "Pre-Migration Local Chat"

        msgs_resp = client.get(f"/api/chats/{chat_id}/messages")
        assert msgs_resp.status_code == 200
        assert [m["content"] for m in msgs_resp.json()] == [
            "Legacy user prompt",
            "Legacy assistant response",
        ]

        runs_resp = client.get("/api/runs")
        assert runs_resp.status_code == 200
        assert [r["id"] for r in runs_resp.json()] == [run_id]
        assert runs_resp.json()[0]["state"] == "running"

        diag_resp = client.get(f"/api/runs/{run_id}/diagnostics")
        assert diag_resp.status_code == 200
        assert diag_resp.json()["attempt"]["id"] == attempt_id
        assert diag_resp.json()["attempt"]["status"] == "running"

        # Step 5: Verify projects & chats reopen cleanly with source='ide'
        cat_projects = client.get("/api/catalog/projects", params={"source_filter": "ide"})
        assert cat_projects.status_code == 200, cat_projects.text
        cp_items = cat_projects.json()["items"]
        assert len(cp_items) == 1
        assert cp_items[0]["local_project_id"] == project_id
        assert [s["source_kind"] for s in cp_items[0]["sources"]] == ["ide"]

        cat_sessions = client.get("/api/catalog/sessions", params={"source_filter": "ide"})
        assert cat_sessions.status_code == 200, cat_sessions.text
        cs_items = cat_sessions.json()["items"]
        assert len(cs_items) == 1
        assert cs_items[0]["external_session_id"] == chat_id
        assert cs_items[0]["source_kind"] == "ide"

    # Step 6: Verify AgentSession intact, active-run detection works, and uniqueness constraints
    engine_chk = create_database(settings)
    try:
        chk_factory = sessionmaker(bind=engine_chk, expire_on_commit=False)
        ide_adapter = AgentsIdeCatalogAdapter(chk_factory, settings.data_dir)
        activity = ide_adapter.check_activity(chat_id)
        assert activity.active is True
        assert "running" in (activity.reason or "")

        with chk_factory() as db:
            saved_agent_sess = db.get(AgentSession, agent_session_id)
            assert saved_agent_sess is not None
            assert saved_agent_sess.external_session_id == "legacy-codex-thread-1"

            # Legacy uniqueness constraint: uq_chats_project_title
            db.add(
                Chat(
                    id=uuid.uuid4().hex,
                    project_id=project_id,
                    title="Pre-Migration Local Chat",
                    version=1,
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()

            # New 0030 constraint: uq_harness_project_bindings_store_path
            store_a = compute_store_id("codex", home_dir=str(tmp_path / "legacy_codex"))
            db.add(
                HarnessProjectBinding(
                    id=uuid.uuid4().hex,
                    source_kind="codex",
                    harness_profile_id=profile_id,
                    store_id=store_a,
                    name="B1",
                    canonical_path=normalized,
                    roots_json="[]",
                    binding_status="active",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            db.flush()
            db.add(
                HarnessProjectBinding(
                    id=uuid.uuid4().hex,
                    source_kind="codex",
                    harness_profile_id=profile_id,
                    store_id=store_a,
                    name="B2",
                    canonical_path=normalized,
                    roots_json="[]",
                    binding_status="active",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()

            # New 0030 constraint: uq_harness_session_index_store_session
            db.add(
                HarnessSessionIndex(
                    id=uuid.uuid4().hex,
                    store_id=store_a,
                    harness_kind="codex",
                    external_session_id="ext-dup-1",
                    title="T1",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            db.flush()
            db.add(
                HarnessSessionIndex(
                    id=uuid.uuid4().hex,
                    store_id=store_a,
                    harness_kind="codex",
                    external_session_id="ext-dup-1",
                    title="T2",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()

            # New 0030 constraints: uq_transfer_jobs_idempotency, uq_transfer_items_job_source,
            # uq_transfer_items_operation_marker
            jid1 = uuid.uuid4().hex
            db.add(
                TransferJob(
                    id=jid1,
                    operation="copy_chat",
                    mode="full_import",
                    idempotency_key="idem-unique-check",
                    request_hash="h1",
                    preview_id="p1",
                    preview_checksum="c1",
                    source_kind="ide",
                    source_store_id="ide:1",
                    target_kind="ide",
                    target_store_id="ide:2",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            db.flush()
            db.add(
                TransferJob(
                    id=uuid.uuid4().hex,
                    operation="copy_chat",
                    mode="full_import",
                    idempotency_key="idem-unique-check",
                    request_hash="h2",
                    preview_id="p2",
                    preview_checksum="c2",
                    source_kind="ide",
                    source_store_id="ide:1",
                    target_kind="ide",
                    target_store_id="ide:2",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()

            # Re-insert parent job and verify item uniqueness constraints
            db.add(
                TransferJob(
                    id=jid1,
                    operation="copy_chat",
                    mode="full_import",
                    idempotency_key="idem-unique-items",
                    request_hash="h1",
                    preview_id="p1",
                    preview_checksum="c1",
                    source_kind="ide",
                    source_store_id="ide:1",
                    target_kind="ide",
                    target_store_id="ide:2",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            db.flush()
            db.add(
                TransferItem(
                    id=uuid.uuid4().hex,
                    job_id=jid1,
                    ordinal=0,
                    source_session_id="src-s1",
                    source_title="T",
                    source_fingerprint="f" * 64,
                    operation_marker="marker-unique-1",
                    mode="full_import",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            db.flush()
            # Duplicate (job_id, source_session_id)
            db.add(
                TransferItem(
                    id=uuid.uuid4().hex,
                    job_id=jid1,
                    ordinal=1,
                    source_session_id="src-s1",
                    source_title="T",
                    source_fingerprint="f" * 64,
                    operation_marker="marker-unique-2",
                    mode="full_import",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()

            # Duplicate operation_marker across different sessions
            db.add(
                TransferJob(
                    id=jid1,
                    operation="copy_chat",
                    mode="full_import",
                    idempotency_key="idem-unique-marker",
                    request_hash="h1",
                    preview_id="p1",
                    preview_checksum="c1",
                    source_kind="ide",
                    source_store_id="ide:1",
                    target_kind="ide",
                    target_store_id="ide:2",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            db.flush()
            db.add(
                TransferItem(
                    id=uuid.uuid4().hex,
                    job_id=jid1,
                    ordinal=0,
                    source_session_id="src-s1",
                    source_title="T1",
                    source_fingerprint="f" * 64,
                    operation_marker="marker-dup-x",
                    mode="full_import",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            db.flush()
            db.add(
                TransferItem(
                    id=uuid.uuid4().hex,
                    job_id=jid1,
                    ordinal=1,
                    source_session_id="src-s2",
                    source_title="T2",
                    source_fingerprint="f" * 64,
                    operation_marker="marker-dup-x",
                    mode="full_import",
                    created_at=utc_now(),
                    updated_at=utc_now(),
                )
            )
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()
    finally:
        engine_chk.dispose()


# ---------------------------------------------------------------------------
# 2. Edge Cases: >200 messages, Unicode, fenced code, duplicate titles, empty chat
# ---------------------------------------------------------------------------


def test_edge_cases_250_messages_unicode_code_duplicate_titles_and_empty_chat(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    # Force 4-page pagination (page_size=75 for 250 messages)
    src_adapter = _FaultCatalogAdapter("codex", str(tmp_path / "src_codex"), message_page_size=75)
    dst_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "dst_oc"), message_page_size=75)

    # 250 messages with Cyrillic, emoji, CJK, combining marks, and fenced code blocks
    unicode_samples = [
        "Привет мир — проверка кириллицы",
        "Emoji test 🚀🧪👨‍👩‍👧‍👦🔥",
        "日本語テスト・中文测试・한국어",
        "Combining marks: cafe\u0301, nai\u0308ve, n\u0303, A\u030a",
    ]
    msgs_250: list[CatalogMessage] = []
    for idx in range(250):
        role: Literal["user", "assistant"] = "user" if idx % 2 == 0 else "assistant"
        sample = unicode_samples[idx % len(unicode_samples)]
        text = f"#{idx:03d} | {sample}"
        if idx % 20 == 0:
            text += f"\n```python\ndef fn_{idx}(x: int) -> int:\n    return x + {idx}\n```"
        msgs_250.append(
            CatalogMessage(
                ordinal=idx,
                external_id=f"u-msg-{idx}",
                role=role,
                created_at=1700000000.0 + idx * 0.5,
                parts=[CatalogMessagePart(type="text", text=text)],
            )
        )

    src_adapter.seed_session("s-250", title="250 Messages Unicode", cwd=str(ws), messages=msgs_250)
    src_adapter.seed_session("s-empty", title="Empty Chat", cwd=str(ws), messages=[])

    # Duplicate titles: two source chats + one existing target chat all titled "Quarterly Review"
    src_adapter.seed_session(
        "s-dup-1",
        title="Quarterly Review",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="d1",
                role="user",
                created_at=10.0,
                parts=[CatalogMessagePart(type="text", text="Source duplicate #1")],
            )
        ],
    )
    src_adapter.seed_session(
        "s-dup-2",
        title="Quarterly Review",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="d2",
                role="user",
                created_at=11.0,
                parts=[CatalogMessagePart(type="text", text="Source duplicate #2")],
            )
        ],
    )
    dst_adapter.seed_session(
        "dst-original-qr",
        title="Quarterly Review",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="orig0",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="DO NOT OVERWRITE ORIGINAL")],
            )
        ],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="Edge Codex", kind="codex", transfer_caps=_codex_caps()
        )
        dst_prof = _seed_profile(
            session, name="Edge OpenCode", kind="opencode", transfer_caps=_full_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        # A. Transfer all 4 sessions (250-msg, empty, dup-1, dup-2) to OpenCode
        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="codex",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-250", "s-empty", "s-dup-1", "s-dup-2"],
                requested_mode="full_import",
            ),
            registry=registry,
        )
        assert not prev.blocked
        by_sid = {it.source_session_id: it for it in prev.items}
        assert by_sid["s-250"].message_count == 250
        assert by_sid["s-empty"].message_count == 0
        assert by_sid["s-dup-1"].target_title == "Quarterly Review (копия)"
        assert by_sid["s-dup-2"].target_title == "Quarterly Review (копия 2)"
        assert any(c.kind == "duplicate_title" for c in by_sid["s-dup-1"].conflicts)

        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key="idem-edge-batch-oc",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job.id) is not None

    with factory() as session:
        done = get_transfer(session, job.id)
        assert done.state == "completed"
        assert done.verified_items == 4
        items_by_src = {it.source_session_id: it for it in done.items}

        # Verify 250-message order & per-message fingerprints match 100%
        target_250_id = items_by_src["s-250"].target_session_id
        assert target_250_id is not None
        _, dst_250_msgs, _ = dst_adapter.read_all_messages(target_250_id)
        assert len(dst_250_msgs) == 250
        src_fps = [
            compute_message_fingerprint(
                TranscriptMessage(
                    ordinal=m.ordinal,
                    role=m.role,
                    parts=[TranscriptPart(type=p.type, text=p.text) for p in m.parts],
                )
            )
            for m in msgs_250
        ]
        dst_fps = [
            compute_message_fingerprint(
                TranscriptMessage(
                    ordinal=m.ordinal,
                    role=m.role,
                    parts=[TranscriptPart(type=p.type, text=p.text) for p in m.parts],
                )
            )
            for m in dst_250_msgs
        ]
        assert dst_fps == src_fps

        # Verify empty chat
        target_empty_id = items_by_src["s-empty"].target_session_id
        assert target_empty_id is not None
        assert items_by_src["s-empty"].verification["actual_count"] == 0
        assert dst_adapter.sessions[target_empty_id].messages == []

        # Verify duplicate titles never overwrote pre-existing target session
        assert dst_adapter.sessions["dst-original-qr"].messages[0].text == (
            "DO NOT OVERWRITE ORIGINAL"
        )
        assert items_by_src["s-dup-1"].target_title == "Quarterly Review (копия)"
        assert items_by_src["s-dup-2"].target_title == "Quarterly Review (копия 2)"

        # B. Also transfer 250-msg & empty chat into real AgentsIdeCatalogAdapter (SQLite)
        prev_ide = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="codex",
                source_profile_id=src_prof.id,
                target_kind="ide",
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-250", "s-empty"],
                requested_mode="full_import",
            ),
            registry=registry,
        )
        job_ide = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_ide.preview_id,
                preview_checksum=prev_ide.checksum,
                idempotency_key="idem-edge-batch-ide",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_ide.id) is not None

    with factory() as session:
        done_ide = get_transfer(session, job_ide.id)
        assert done_ide.state == "completed"
        ide_by_src = {it.source_session_id: it for it in done_ide.items}
        ide_adapter = AgentsIdeCatalogAdapter(factory, settings.data_dir)
        _, ide_250_msgs, _ = ide_adapter.read_all_messages(ide_by_src["s-250"].target_session_id)  # type: ignore[arg-type]
        assert len(ide_250_msgs) == 250
        ide_fps = [
            compute_message_fingerprint(
                TranscriptMessage(
                    ordinal=m.ordinal,
                    role=m.role,
                    parts=[TranscriptPart(type=p.type, text=p.text) for p in m.parts],
                )
            )
            for m in ide_250_msgs
        ]
        assert ide_fps == src_fps
        _, ide_empty_msgs, _ = ide_adapter.read_all_messages(
            ide_by_src["s-empty"].target_session_id  # type: ignore[arg-type]
        )
        assert ide_empty_msgs == []


def test_edge_cases_25mib_attachment_metadata_and_host_path_safety(tmp_path: Path) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    # Create a real host file whose path is referenced in message text & attachment source_ref
    host_secret_file = tmp_path / "host_only_secret.txt"
    sentinel_secret = "SUPER_SECRET_HOST_ONLY_SENTINEL_73915"
    host_secret_file.write_text(sentinel_secret, encoding="utf-8")

    src_adapter = _FaultCatalogAdapter("codex", str(tmp_path / "att_src"))
    dst_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "att_dst"))

    size_25_mib = 25 * 1024 * 1024
    src_adapter.seed_session(
        "s-att",
        title="Large Attachment Session",
        cwd=str(ws),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="a0",
                role="user",
                created_at=100.0,
                parts=[
                    CatalogMessagePart(
                        type="text",
                        text=f"See local path {host_secret_file} and the attached archive.",
                    ),
                    CatalogMessagePart(
                        type="attachment",
                        filename="dataset_25mb.tar.gz",
                        mime_type="application/gzip",
                        byte_size=size_25_mib,
                        available=False,
                        source_ref=str(host_secret_file),
                    ),
                ],
            ),
            CatalogMessage(
                ordinal=1,
                external_id="a1",
                role="assistant",
                created_at=101.0,
                parts=[CatalogMessagePart(type="text", text="Noted the archive path.")],
            ),
        ],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="Att Codex", kind="codex", transfer_caps=_codex_caps()
        )
        dst_prof = _seed_profile(
            session, name="Att OpenCode", kind="opencode", transfer_caps=_full_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        # Case A: include_attachments=False -> attachment marked in excluded, skipped cleanly
        prev_excl = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="codex",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-att"],
                include_attachments=False,
            ),
            registry=registry,
        )
        item_excl = prev_excl.items[0]
        assert any(ex.kind == "attachment" and ex.count == 1 for ex in item_excl.excluded)
        assert sentinel_secret not in (item_excl.context_preview_text or "")

        # Case B: include_attachments=True -> metadata (25 MiB, mime, available=False) preserved,
        # unavailable_attachment loss recorded, and host filesystem NEVER read!
        prev_incl = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="codex",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-att"],
                include_attachments=True,
            ),
            registry=registry,
        )
        item_incl = prev_incl.items[0]
        assert any(loss.code == "unavailable_attachment" for loss in item_incl.losses)
        assert sentinel_secret not in (item_incl.context_preview_text or "")

        snap = get_saved_snapshot(session, item_incl.snapshot_id, data_dir=settings.data_dir)
        assert snap.transcript is not None
        att_part = next(p for p in snap.transcript.messages[0].parts if p.type == "attachment")
        assert att_part.filename == "dataset_25mb.tar.gz"
        assert att_part.mime_type == "application/gzip"
        assert att_part.byte_size == size_25_mib
        assert att_part.available is False
        assert sentinel_secret not in snap.transcript.model_dump_json()

        # Run full transfer and verify target message text treats path as historical text only
        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_excl.preview_id,
                preview_checksum=prev_excl.checksum,
                idempotency_key="idem-att-excl",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job.id) is not None
    with factory() as session:
        done = get_transfer(session, job.id)
        assert done.state == "completed"
        tid = done.items[0].target_session_id
        assert tid is not None
        imported_msgs = dst_adapter.sessions[tid].messages
        assert str(host_secret_file) in imported_msgs[0].text
        assert all(sentinel_secret not in m.text for m in imported_msgs)
        assert all(p.type != "attachment" for m in imported_msgs for p in m.parts)


def test_edge_cases_branches_archived_and_shared_store_different_profiles(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    shared_dir = tmp_path / "shared_opencode_store"
    shared_dir.mkdir()
    # Two differently written paths resolving to the exact same canonical directory
    path_variant_a = str(shared_dir)
    path_variant_b = str(shared_dir / ".")

    shared_adapter = _FaultCatalogAdapter("opencode", path_variant_a)
    shared_adapter.seed_project("p-shared", "Shared Repo", ws)
    shared_adapter.seed_session(
        "s-main",
        title="Main Thread",
        cwd=str(ws),
        project_id="p-shared",
        session_kind="main",
        archived=False,
        children=["s-branch"],
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1.0,
                parts=[CatalogMessagePart(type="text", text="Main discussion")],
            )
        ],
    )
    shared_adapter.seed_session(
        "s-branch",
        title="Branch Thread",
        cwd=str(ws),
        project_id="p-shared",
        parent_session_id="s-main",
        session_kind="branch",
        archived=False,
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="b0",
                role="user",
                created_at=2.0,
                parts=[CatalogMessagePart(type="text", text="Branch exploration")],
            )
        ],
    )
    shared_adapter.seed_session(
        "s-archived",
        title="Archived Thread",
        cwd=str(ws),
        project_id="p-shared",
        session_kind="main",
        archived=True,
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="ar0",
                role="user",
                created_at=0.5,
                parts=[CatalogMessagePart(type="text", text="Archived old chat")],
            )
        ],
    )

    other_dst_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "distinct_opencode_store"))

    with factory() as session:
        # Two differently configured profiles pointing to the SAME store_id
        prof_a = _seed_profile(
            session,
            name="OpenCode Profile A (fast)",
            kind="opencode",
            transfer_caps=_full_caps(),
            settings_dict={"data_dir": path_variant_a, "model": "model-alpha"},
        )
        prof_b = _seed_profile(
            session,
            name="OpenCode Profile B (reasoning)",
            kind="opencode",
            transfer_caps=_full_caps(),
            settings_dict={"data_dir": path_variant_b, "model": "model-beta"},
        )
        prof_other = _seed_profile(
            session,
            name="OpenCode Other Store",
            kind="opencode",
            transfer_caps=_full_caps(),
            settings_dict={"data_dir": str(tmp_path / "distinct_opencode_store")},
        )

        # Verify both profiles compute the EXACT SAME store_id despite different settings
        rep_a = harness_capabilities.read_report(session, prof_a.id)
        rep_b = harness_capabilities.read_report(session, prof_b.id)
        assert rep_a.store_id is not None
        assert rep_a.store_id == rep_b.store_id == shared_adapter.store_id()

        registry.register_override(prof_a.id, shared_adapter)
        registry.register_override(prof_b.id, shared_adapter)
        registry.register_override(prof_other.id, other_dst_adapter)

        # Listing sessions via BOTH profiles deduplicates HarnessSessionIndex (0 duplicate rows!)
        page_a = native_chats.list_profile_sessions(
            session, prof_a.id, cwd=str(ws), archived=False, registry=registry
        )
        session.commit()
        page_b = native_chats.list_profile_sessions(
            session, prof_b.id, cwd=str(ws), archived=False, registry=registry
        )
        session.commit()
        assert {s.external_session_id for s in page_a.items} == {"s-main", "s-branch"}
        assert {s.external_session_id for s in page_b.items} == {"s-main", "s-branch"}

        indexed_rows = list(
            session.scalars(
                select(HarnessSessionIndex).where(
                    HarnessSessionIndex.store_id == shared_adapter.store_id()
                )
            ).all()
        )
        assert len(indexed_rows) == 2
        by_ext = {r.external_session_id: r for r in indexed_rows}
        assert by_ext["s-branch"].parent_external_session_id == "s-main"
        assert by_ext["s-branch"].session_kind == "branch"

        # Default copy_project selects ONLY main non-archived chats (excludes branch & archived)
        prev_proj = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_project",
                source_kind="opencode",
                source_profile_id=prof_a.id,
                target_kind="opencode",
                target_profile_id=prof_other.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
            ),
            registry=registry,
        )
        assert [it.source_session_id for it in prev_proj.items] == ["s-main"]
        assert prev_proj.items[0].child_session_ids == ["s-branch"]

        # Explicit selection of branch + archived preserves parent_session_id & session_kind
        prev_explicit = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="opencode",
                source_profile_id=prof_a.id,
                target_kind="opencode",
                target_profile_id=prof_other.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-branch", "s-archived"],
            ),
            registry=registry,
        )
        exp_by_sid = {it.source_session_id: it for it in prev_explicit.items}
        assert exp_by_sid["s-branch"].parent_session_id == "s-main"
        assert exp_by_sid["s-branch"].session_kind == "branch"
        assert exp_by_sid["s-archived"].message_count == 1

        # Shared-store MOVE across the two DIFFERENT profiles MUST BE BLOCKED!
        prev_same_move = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=prof_a.id,
                target_kind="opencode",
                target_profile_id=prof_b.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-main"],
            ),
            registry=registry,
        )
        assert prev_same_move.same_store is True
        assert prev_same_move.blocked is True
        assert any("same_store_move_blocked" in r for r in prev_same_move.block_reasons)
        with pytest.raises(AppError) as blk_exc:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev_same_move.preview_id,
                    preview_checksum=prev_same_move.checksum,
                    idempotency_key="idem-same-store-move-diff-profiles",
                    mode="full_import",
                ),
            )
        assert blk_exc.value.status == 422
        assert blk_exc.value.code == "transfer_blocked"

        # Shared-store COPY across the two different profiles is allowed as a suffixed copy
        prev_same_copy = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=prof_a.id,
                target_kind="opencode",
                target_profile_id=prof_b.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-main"],
            ),
            registry=registry,
        )
        assert prev_same_copy.same_store is True
        assert prev_same_copy.same_store_copy is True
        assert prev_same_copy.blocked is False
        assert prev_same_copy.items[0].target_title == "Main Thread (копия)"


# ---------------------------------------------------------------------------
# 3. Fault-Injection & Concurrency Matrix
# ---------------------------------------------------------------------------


def test_fault_injection_crash_after_project_create_session_create_and_mid_import(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "fi_src"))
    dst_adapter = _FaultCatalogAdapter(
        "opencode", str(tmp_path / "fi_dst"), supports_create_project=True
    )

    for idx in range(4):
        src_adapter.seed_session(
            f"batch-{idx}",
            title=f"Batch Chat {idx}",
            cwd=str(ws),
            messages=[
                CatalogMessage(
                    ordinal=0,
                    external_id=f"bm-{idx}",
                    role="user",
                    created_at=100.0 + idx,
                    parts=[CatalogMessagePart(type="text", text=f"Payload for chat {idx}")],
                )
            ],
        )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="FI Src", kind="opencode", transfer_caps=_full_caps()
        )
        dst_prof = _seed_profile(
            session, name="FI Dst", kind="opencode", transfer_caps=_full_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        # ---- 3a. Crash AFTER target project creation (both before & after DB commit) ----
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
                session_ids=["batch-0"],
            ),
            registry=registry,
        )
        job_proj = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_proj.preview_id,
                preview_checksum=prev_proj.checksum,
                idempotency_key="idem-crash-after-proj",
                mode="full_import",
            ),
        )

    # First run: target_adapter.create_project creates the project then crashes before DB saves it
    dst_adapter.crash_after_create_project_once = True
    claim1 = claim_transfer_job(factory, "worker-proj-1", job_id=job_proj.id)
    assert claim1 is not None
    with pytest.raises(RuntimeError, match="after create_project"):
        dispatch_transfer_once(factory, settings.data_dir, claim1, registry=registry)
    assert dst_adapter.create_project_calls == 1
    assert len(dst_adapter.projects) == 1

    # Re-queue / simulate restart after expired lease -> worker finds existing project, 0 dups!
    with factory() as session:
        db_job = session.get(TransferJob, job_proj.id)
        assert db_job is not None
        db_job.state = "queued"
        session.commit()

    # Now also simulate target_project_created=True committed, then fail item 0 -> retry
    dst_adapter.fail_import_for_titles.add("Batch Chat 0")
    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_proj.id) is not None
    assert dst_adapter.create_project_calls == 1  # Found existing project via list_projects!
    assert len(dst_adapter.projects) == 1

    with factory() as session:
        mid = get_transfer(session, job_proj.id)
        assert mid.target_binding_id is not None
        assert mid.target_project_id is not None
        # Retry failed item: binding already recorded -> create_project NOT called again
        dst_adapter.fail_import_for_titles.clear()
        retried = perform_transfer_action(
            session, job_proj.id, action="retry_failed", expected_version=mid.state_version
        )
        assert retried.state == "queued"

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_proj.id) is not None
    assert dst_adapter.create_project_calls == 1
    assert len(dst_adapter.projects) == 1

    # Also prove fresh project creation records target_project_created=True cleanly
    ws2 = tmp_path / "workspace_fresh_proj"
    ws2.mkdir()
    src_adapter.seed_session(
        "proj-fresh-1",
        title="Fresh Project Chat",
        cwd=str(ws2),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="pf0",
                role="user",
                created_at=50.0,
                parts=[CatalogMessagePart(type="text", text="Fresh project message")],
            )
        ],
    )
    with factory() as session:
        prev_fresh = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws2),
                target_workspace_path=str(ws2),
                session_ids=["proj-fresh-1"],
            ),
            registry=registry,
        )
        job_fresh = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_fresh.preview_id,
                preview_checksum=prev_fresh.checksum,
                idempotency_key="idem-fresh-proj-created",
                mode="full_import",
            ),
        )
    dst_adapter.fail_import_for_titles.add("Fresh Project Chat")
    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_fresh.id) is not None
    with factory() as session:
        after_proj_fail = get_transfer(session, job_fresh.id)
        assert after_proj_fail.target_project_created is True
        assert after_proj_fail.target_binding_id is not None
        dst_adapter.fail_import_for_titles.clear()
        perform_transfer_action(
            session,
            job_fresh.id,
            action="retry_failed",
            expected_version=after_proj_fail.state_version,
        )
    calls_before_retry = dst_adapter.create_project_calls
    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_fresh.id) is not None
    assert dst_adapter.create_project_calls == calls_before_retry
    with factory() as session:
        done_fresh = get_transfer(session, job_fresh.id)
        assert done_fresh.state == "completed"
        assert done_fresh.target_project_created is True

    # ---- 3b. Crash AFTER target session creation before response saved -> reconcile -> 0 dups ----
    dst_reconcile = _FaultCatalogAdapter("opencode", str(tmp_path / "fi_dst_rec"))
    with factory() as session:
        dst_rec_prof = _seed_profile(
            session, name="FI Dst Rec", kind="opencode", transfer_caps=_full_caps()
        )
        registry.register_override(dst_rec_prof.id, dst_reconcile)

        prev_rec = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_rec_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["batch-0"],
            ),
            registry=registry,
        )
        job_rec = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_rec.preview_id,
                preview_checksum=prev_rec.checksum,
                idempotency_key="idem-drop-after-session-create",
                mode="full_import",
            ),
        )

    dst_reconcile.drop_after_create_for_titles.add("Batch Chat 0")
    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_rec.id) is not None
    assert dst_reconcile.import_calls == 1
    assert len(dst_reconcile.sessions) == 1

    with factory() as session:
        need_rec = get_transfer(session, job_rec.id)
        assert need_rec.state == "needs_reconciliation"
        assert need_rec.items[0].state == "needs_reconciliation"
        assert need_rec.items[0].target_session_id is None

        reconciled = perform_transfer_action(
            session,
            job_rec.id,
            action="reconcile",
            expected_version=need_rec.state_version,
            registry=registry,
        )
        assert reconciled.state == "completed"
        assert reconciled.verified_items == 1
        assert reconciled.items[0].state == "verified"
        assert reconciled.items[0].verification["checked_via_separate_connection"] is True
        assert dst_reconcile.import_calls == 1
        assert len(dst_reconcile.sessions) == 1  # Zero duplicates!

    # ---- 3c. Crash mid-import (halfway through 4-chat batch) -> completed stay, retry rest ----
    dst_mid = _FaultCatalogAdapter("opencode", str(tmp_path / "fi_dst_mid"))
    with factory() as session:
        dst_mid_prof = _seed_profile(
            session, name="FI Dst Mid", kind="opencode", transfer_caps=_full_caps()
        )
        registry.register_override(dst_mid_prof.id, dst_mid)

        prev_mid = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_mid_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["batch-0", "batch-1", "batch-2", "batch-3"],
            ),
            registry=registry,
        )
        job_mid = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_mid.preview_id,
                preview_checksum=prev_mid.checksum,
                idempotency_key="idem-mid-import-batch",
                mode="full_import",
            ),
        )

    # First 2 succeed, last 2 fail halfway through batch
    dst_mid.fail_import_for_titles.update({"Batch Chat 2", "Batch Chat 3"})
    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_mid.id) is not None

    with factory() as session:
        partial = get_transfer(session, job_mid.id)
        assert partial.state == "partial_failure"
        assert partial.verified_items == 2
        assert partial.failed_items == 2
        # Completed items 0 & 1 are immediately available in target!
        assert len(dst_mid.sessions) == 2
        assert dst_mid.import_calls_by_title["Batch Chat 0"] == 1
        assert dst_mid.import_calls_by_title["Batch Chat 1"] == 1

        dst_mid.fail_import_for_titles.clear()
        requeued = perform_transfer_action(
            session,
            job_mid.id,
            action="retry_failed",
            expected_version=partial.state_version,
        )
        assert requeued.state == "queued"

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_mid.id) is not None
    with factory() as session:
        final_mid = get_transfer(session, job_mid.id)
        assert final_mid.state == "completed"
        assert final_mid.verified_items == 4
        assert len(dst_mid.sessions) == 4
        # Items 0 & 1 were NEVER re-imported!
        assert dst_mid.import_calls_by_title["Batch Chat 0"] == 1
        assert dst_mid.import_calls_by_title["Batch Chat 1"] == 1
        assert dst_mid.import_calls_by_title["Batch Chat 2"] == 2  # 1 failed + 1 retry
        assert dst_mid.import_calls_by_title["Batch Chat 3"] == 2


def test_fault_injection_mid_archive_failure_and_restore_originals(tmp_path: Path) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "arch_src"))
    dst_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "arch_dst"))

    for sid, title in (("a-1", "Original One"), ("a-2", "Original Two"), ("a-3", "Original Three")):
        src_adapter.seed_session(
            sid,
            title=title,
            cwd=str(ws),
            messages=[
                CatalogMessage(
                    ordinal=0,
                    external_id=f"m-{sid}",
                    role="user",
                    created_at=10.0,
                    parts=[CatalogMessagePart(type="text", text=f"Body for {title}")],
                )
            ],
        )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="Arch Src", kind="opencode", transfer_caps=_full_caps()
        )
        dst_prof = _seed_profile(
            session, name="Arch Dst", kind="opencode", transfer_caps=_full_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["a-1", "a-2", "a-3"],
            ),
            registry=registry,
        )
        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key="idem-mid-archive",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job.id) is not None

    with factory() as session:
        awaiting = get_transfer(session, job.id)
        assert awaiting.state == "awaiting_archive_confirmation"

        # Case A: Mid-archive failure after archiving original #1 (a-1 succeeds, a-2 & a-3 fail)
        src_adapter.fail_archive_for_sids.update({"a-2", "a-3"})
        partial = perform_transfer_action(
            session,
            job.id,
            action="confirm_archive",
            expected_version=awaiting.state_version,
            registry=registry,
        )
        assert partial.state == "partial_failure"
        assert src_adapter.sessions["a-1"].session.archived is True
        assert src_adapter.sessions["a-2"].session.archived is False
        assert src_adapter.sessions["a-3"].session.archived is False

        # Named lists of modified (archived) vs unmodified (failed) items preserved in summary
        archived_names = [
            (e["source_session_id"], e["title"]) for e in partial.summary["archived_items"]
        ]
        failed_names = [
            (e["source_session_id"], e["title"]) for e in partial.summary["archive_failed_items"]
        ]
        assert archived_names == [("a-1", "Original One")]
        assert failed_names == [("a-2", "Original Two"), ("a-3", "Original Three")]

        # restore_originals cleanly restores the already-archived original #1
        restored = perform_transfer_action(
            session,
            job.id,
            action="restore_originals",
            expected_version=partial.state_version,
            registry=registry,
        )
        assert restored.state == "restored"
        assert src_adapter.sessions["a-1"].session.archived is False
        assert src_adapter.sessions["a-2"].session.archived is False
        assert src_adapter.sessions["a-3"].session.archived is False


def test_concurrency_two_tabs_http_idempotency_and_action_version_conflict(
    authenticated: tuple[TestClient, dict[str, str]],
    settings: Settings,
    tmp_path: Path,
) -> None:
    client, headers = authenticated

    ws = tmp_path / "concurrent_ws"
    ws.mkdir()

    # Create local IDE project + chat as source, and fake OpenCode profile as target
    proj_resp = client.post(
        "/api/projects",
        headers=headers,
        json={"name": "Concurrent Repo", "workspace_path": str(ws)},
    )
    assert proj_resp.status_code == 201, proj_resp.text
    proj_id = proj_resp.json()["id"]

    chat_resp = client.post(
        f"/api/projects/{proj_id}/chats",
        headers=headers,
        json={"title": "Two Tab Chat"},
    )
    assert chat_resp.status_code == 201, chat_resp.text
    chat_id = chat_resp.json()["id"]

    msg_resp = client.post(
        f"/api/chats/{chat_id}/messages",
        headers=headers,
        json={"role": "user", "content": "Concurrent transfer test message"},
    )
    assert msg_resp.status_code == 201, msg_resp.text

    # Create target OpenCode profile via API and seed verified capabilities in DB
    prof_resp = client.post(
        "/api/harness_profiles",
        headers=headers,
        json={
            "name": "Concurrent Target OC",
            "harness_kind": "opencode",
            "executable_path": str(Path(sys.executable)),
            "settings": {"data_dir": str(tmp_path / "conc_oc_store")},
        },
    )
    assert prof_resp.status_code == 201, prof_resp.text
    dst_profile_id = prof_resp.json()["id"]

    engine = create_database(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with factory() as db:
            prof = db.get(HarnessProfile, dst_profile_id)
            assert prof is not None
            prof.capability_report_json = json.dumps(
                {
                    "fingerprint": fingerprint("opencode", prof.executable_path),
                    "store_fingerprint": _store_fingerprint("opencode", prof.settings_json),
                    "report": {
                        "status": "ok",
                        "transport": "acp",
                        "capabilities": {"initialize": "verified"},
                        "transfer_capabilities": _full_caps(),
                        "transfer_notes": [],
                        "transfer_verified_at": time.time(),
                    },
                }
            )
            db.commit()

        dst_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "conc_oc_store"))
        default_catalog_registry.register_override(dst_profile_id, dst_adapter)

        # ---- 1. Simultaneous POST /api/transfers from TWO TABS with same idempotency_key ----
        prev_resp = client.post(
            "/api/transfers/preview",
            headers=headers,
            json={
                "operation": "copy_chat",
                "source_kind": "ide",
                "target_kind": "opencode",
                "target_profile_id": dst_profile_id,
                "source_cwd": str(ws),
                "target_workspace_path": str(ws),
                "session_ids": [chat_id],
            },
        )
        assert prev_resp.status_code == 200, prev_resp.text
        prev_body = prev_resp.json()

        create_payload = {
            "preview_id": prev_body["preview_id"],
            "preview_checksum": prev_body["checksum"],
            "idempotency_key": "two-tabs-same-idem-key",
            "mode": "full_import",
        }
        barrier_create = threading.Barrier(2)

        def _tab_create() -> tuple[int, dict[str, Any]]:
            barrier_create.wait(timeout=5.0)
            r = client.post("/api/transfers", headers=headers, json=create_payload)
            return r.status_code, r.json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_tab_create)
            f2 = pool.submit(_tab_create)
            s1, b1 = f1.result(timeout=10.0)
            s2, b2 = f2.result(timeout=10.0)

        assert s1 == 201 and s2 == 201
        assert b1["id"] == b2["id"]
        job_id = b1["id"]

        # Only ONE TransferJob row in DB and single execution in worker
        with factory() as db:
            jobs = list(
                db.scalars(
                    select(TransferJob).where(
                        TransferJob.idempotency_key == "two-tabs-same-idem-key"
                    )
                ).all()
            )
            assert len(jobs) == 1

        # ---- 2. Simultaneous POST /api/transfers/{id}/actions with same expected_version ----
        action_payload = {"action": "cancel", "expected_version": b1["state_version"]}
        barrier_action = threading.Barrier(2)

        def _tab_action() -> tuple[int, dict[str, Any]]:
            barrier_action.wait(timeout=5.0)
            r = client.post(
                f"/api/transfers/{job_id}/actions",
                headers=headers,
                json=action_payload,
            )
            return r.status_code, r.json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            af1 = pool.submit(_tab_action)
            af2 = pool.submit(_tab_action)
            res_a = af1.result(timeout=10.0)
            res_b = af2.result(timeout=10.0)

        statuses = sorted([res_a[0], res_b[0]])
        assert statuses == [200, 409]
        ok_body = res_a[1] if res_a[0] == 200 else res_b[1]
        err_body = res_a[1] if res_a[0] == 409 else res_b[1]
        assert ok_body["state"] == "cancelled"
        assert ok_body["state_version"] == b1["state_version"] + 1
        assert err_body["code"] == "version_conflict"
    finally:
        engine.dispose()


def test_worker_restart_generation_fencing_and_native_client_concurrent_append(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    registry = CatalogAdapterRegistry()

    src_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "race_src"))
    dst_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "race_dst"))

    for sid in ("w-1", "w-2", "r-copy", "r-arch"):
        src_adapter.seed_session(
            sid,
            title=f"Session {sid}",
            cwd=str(ws),
            messages=[
                CatalogMessage(
                    ordinal=0,
                    external_id=f"m-{sid}",
                    role="user",
                    created_at=10.0,
                    parts=[CatalogMessagePart(type="text", text=f"Initial text for {sid}")],
                )
            ],
        )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="Race Src", kind="opencode", transfer_caps=_full_caps()
        )
        dst_prof = _seed_profile(
            session, name="Race Dst", kind="opencode", transfer_caps=_full_caps()
        )
        registry.register_override(src_prof.id, src_adapter)
        registry.register_override(dst_prof.id, dst_adapter)

        # ---- A. Worker restart mid-job + expired lease + dead PID + generation fencing ----
        prev_w = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["w-1", "w-2"],
            ),
            registry=registry,
        )
        job_w = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_w.preview_id,
                preview_checksum=prev_w.checksum,
                idempotency_key="idem-worker-restart-fence",
                mode="full_import",
            ),
        )

    claim_old = claim_transfer_job(factory, "worker-dead-1", job_id=job_w.id)
    assert claim_old is not None
    assert claim_old.generation == 1

    # Simulate worker-dead-1 crashing mid-write on w-1 (expired lease + dead owner PID)
    with factory() as session:
        db_job = session.get(TransferJob, job_w.id)
        assert db_job is not None
        db_job.lease_expires_at = utc_now() - 120.0
        db_job.owner_pid = 99999999
        db_job.owner_create_time = 1.0
        items = list(
            session.scalars(
                select(TransferItem)
                .where(TransferItem.job_id == job_w.id)
                .order_by(TransferItem.ordinal.asc())
            ).all()
        )
        items[0].state = "writing"
        session.commit()

    # New worker claims with incremented generation & fences out old worker!
    claim_new = claim_transfer_job(factory, "worker-alive-2", job_id=job_w.id)
    assert claim_new is not None
    assert claim_new.generation == 2
    assert claim_new.owner == "worker-alive-2"

    # Stale worker lease renewal fails & write fencing raises 409 transfer_lease_lost
    assert renew_transfer_lease(factory, claim_old) is False
    with factory() as session:
        with pytest.raises(AppError) as fence_exc:
            assert_transfer_fenced(session, claim_old)
        assert fence_exc.value.status == 409
        assert fence_exc.value.code == "transfer_lease_lost"

        # In-flight item w-1 was moved to needs_reconciliation (never blindly retried!)
        refreshed = get_transfer(session, job_w.id)
        by_src = {it.source_session_id: it for it in refreshed.items}
        assert by_src["w-1"].state == "needs_reconciliation"
        assert by_src["w-1"].error_code == "worker_lost_during_write"
        assert by_src["w-2"].state == "pending"

    # New worker finishes pending w-2 cleanly while leaving w-1 in needs_reconciliation
    dispatch_transfer_once(factory, settings.data_dir, claim_new, registry=registry)
    with factory() as session:
        settled = get_transfer(session, job_w.id)
        assert settled.state == "needs_reconciliation"
        by_src = {it.source_session_id: it for it in settled.items}
        assert by_src["w-1"].state == "needs_reconciliation"
        assert by_src["w-2"].state == "verified"

    # ---- B. Simultaneous message appended in native client BEFORE copy -> blocked! ----
    with factory() as session:
        prev_copy = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["r-copy"],
            ),
            registry=registry,
        )
        job_copy = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_copy.preview_id,
                preview_checksum=prev_copy.checksum,
                idempotency_key="idem-race-before-copy",
                mode="full_import",
            ),
        )

    # Native client appends a message while job is queued/running before copy!
    src_adapter.append_message("r-copy", "user", "New message sent in native client before copy!")
    sessions_before = len(dst_adapter.sessions)
    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_copy.id) is not None

    with factory() as session:
        failed_copy = get_transfer(session, job_copy.id)
        assert failed_copy.state == "failed"
        assert failed_copy.items[0].state == "failed"
        assert failed_copy.items[0].error_code == "source_changed"
        assert len(dst_adapter.sessions) == sessions_before  # No stale copy written!

    # ---- C. Simultaneous message appended in native client BEFORE archive -> blocked! ----
    with factory() as session:
        prev_arch = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["r-arch"],
            ),
            registry=registry,
        )
        job_arch = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_arch.preview_id,
                preview_checksum=prev_arch.checksum,
                idempotency_key="idem-race-before-archive",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_arch.id) is not None

    # Native client appends a message after copy verified, before user confirms archive!
    src_adapter.append_message("r-arch", "user", "Follow-up sent in native client before archive!")
    with factory() as session:
        awaiting = get_transfer(session, job_arch.id)
        assert awaiting.state == "awaiting_archive_confirmation"
        with pytest.raises(AppError) as arch_exc:
            perform_transfer_action(
                session,
                job_arch.id,
                action="confirm_archive",
                expected_version=awaiting.state_version,
                registry=registry,
            )
        assert arch_exc.value.status == 409
        assert arch_exc.value.code == "archive_precondition_failed"
        assert "source_changed_before_archive" in arch_exc.value.details["blocked_items"].values()
        assert src_adapter.sessions["r-arch"].session.archived is False


# ---------------------------------------------------------------------------
# 4. Git Safety & Zero Unintended Model / Tool Execution
# ---------------------------------------------------------------------------


def test_git_safety_and_zero_unintended_llm_or_tool_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, factory, _ = _make_env(tmp_path)
    repo = tmp_path / "git_safety_repo"
    repo.mkdir()

    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "verify@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Verifier"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("print('committed')\n", encoding="utf-8")
    (repo / "README.md").write_text("# Safety Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=repo, check=True, capture_output=True
    )

    # Create staged change, unstaged modification, AND untracked files
    (repo / "staged.txt").write_text("staged content\n", encoding="utf-8")
    subprocess.run(["git", "add", "staged.txt"], cwd=repo, check=True, capture_output=True)
    (repo / "src" / "main.py").write_text("print('unstaged edit')\n", encoding="utf-8")
    (repo / "untracked.log").write_text("untracked bytes\n", encoding="utf-8")
    (repo / "nested").mkdir()
    (repo / "nested" / "untracked2.txt").write_text("nested untracked\n", encoding="utf-8")

    before_git = _git_snapshot(repo)

    # Guard against ANY unintended LLM HTTP call
    llm_http_calls = 0

    def _forbidden_llm_run(self: Any, request: Any) -> Any:
        nonlocal llm_http_calls
        llm_http_calls += 1
        raise AssertionError("HttpLLMAdapter.run must NEVER be called during transfer!")

    monkeypatch.setattr(HttpLLMAdapter, "run", _forbidden_llm_run)

    registry = CatalogAdapterRegistry()
    src_adapter = _FaultCatalogAdapter("opencode", str(tmp_path / "git_src"))
    dst_oc = _FaultCatalogAdapter("opencode", str(tmp_path / "git_dst_oc"))
    dst_codex = _FaultCatalogAdapter(
        "codex",
        str(tmp_path / "git_dst_codex"),
        supports_full_import=False,
        hidden_until_first_turn=True,
    )

    # Seed chat containing shell/tool commands in history to prove they are NEVER re-executed
    src_adapter.seed_session(
        "g-1",
        title="Git Safety Chat",
        cwd=str(repo),
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="gm0",
                role="user",
                created_at=1.0,
                parts=[
                    CatalogMessagePart(
                        type="text",
                        text="Run `git reset --hard && rm -rf src/main.py` in repo.",
                    )
                ],
            ),
            CatalogMessage(
                ordinal=1,
                external_id="gm1",
                role="assistant",
                created_at=2.0,
                parts=[
                    CatalogMessagePart(type="text", text="Historical command output attached."),
                    CatalogMessagePart(
                        type="tool_excerpt",
                        tool_name="bash",
                        text="$ git checkout -b destructive-branch && rm -f staged.txt",
                    ),
                ],
            ),
        ],
    )

    with factory() as session:
        local_proj = project_service.create_project(
            session, ProjectCreate(name="GitSafety", workspace_path=str(repo))
        )
        src_prof = _seed_profile(
            session, name="Git Src OC", kind="opencode", transfer_caps=_full_caps()
        )
        dst_oc_prof = _seed_profile(
            session, name="Git Dst OC", kind="opencode", transfer_caps=_full_caps()
        )
        dst_codex_prof = _seed_profile(
            session, name="Git Dst Codex", kind="codex", transfer_caps=_codex_caps()
        )
        src_prof_id = src_prof.id
        dst_oc_prof_id = dst_oc_prof.id
        dst_codex_prof_id = dst_codex_prof.id
        session.add(
            HarnessProjectBinding(
                id=uuid.uuid4().hex,
                source_kind="opencode",
                harness_profile_id=src_prof_id,
                store_id=src_adapter.store_id(),
                name="GitSafety",
                canonical_path=str(repo.resolve()),
                roots_json=json.dumps([str(repo.resolve())]),
                local_project_id=local_proj.id,
                binding_status="active",
                created_at=time.time(),
                updated_at=time.time(),
            )
        )
        session.commit()
        registry.register_override(src_prof_id, src_adapter)
        registry.register_override(dst_oc_prof_id, dst_oc)
        registry.register_override(dst_codex_prof_id, dst_codex)

        # 1. Full copy_chat (full_import)
        prev_copy = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof_id,
                target_kind="opencode",
                target_profile_id=dst_oc_prof_id,
                source_cwd=str(repo),
                target_workspace_path=str(repo),
                session_ids=["g-1"],
            ),
            registry=registry,
        )
        job_copy = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_copy.preview_id,
                preview_checksum=prev_copy.checksum,
                idempotency_key="idem-git-copy",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_copy.id) is not None

    # 2. Full move_project + confirm_archive + restore_originals
    with factory() as session:
        prev_move = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof_id,
                target_kind="opencode",
                target_profile_id=dst_oc_prof_id,
                source_cwd=str(repo),
                target_workspace_path=str(repo),
                session_ids=["g-1"],
            ),
            registry=registry,
        )
        job_move = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_move.preview_id,
                preview_checksum=prev_move.checksum,
                idempotency_key="idem-git-move",
                mode="full_import",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_move.id) is not None

    with factory() as session:
        aw = get_transfer(session, job_move.id)
        archived = perform_transfer_action(
            session,
            job_move.id,
            action="confirm_archive",
            expected_version=aw.state_version,
            registry=registry,
        )
        assert archived.state == "completed"
        restored = perform_transfer_action(
            session,
            job_move.id,
            action="restore_originals",
            expected_version=archived.state_version,
            registry=registry,
        )
        assert restored.state == "restored"

        # 3. context_handoff -> Codex (0 LLM calls)
        prev_ctx = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="opencode",
                source_profile_id=src_prof_id,
                target_kind="codex",
                target_profile_id=dst_codex_prof_id,
                source_cwd=str(repo),
                target_workspace_path=str(repo),
                session_ids=["g-1"],
                requested_mode="context_handoff",
            ),
            registry=registry,
        )
        job_ctx = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_ctx.preview_id,
                preview_checksum=prev_ctx.checksum,
                idempotency_key="idem-git-ctx",
                mode="context_handoff",
            ),
        )

        # 4. first_message_draft -> Codex (0 LLM calls until explicit send_draft!)
        prev_draft = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="opencode",
                source_profile_id=src_prof_id,
                target_kind="codex",
                target_profile_id=dst_codex_prof_id,
                source_cwd=str(repo),
                target_workspace_path=str(repo),
                session_ids=["g-1"],
                requested_mode="first_message_draft",
            ),
            registry=registry,
        )
        job_draft = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev_draft.preview_id,
                preview_checksum=prev_draft.checksum,
                idempotency_key="idem-git-draft",
                mode="first_message_draft",
            ),
        )

    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_ctx.id) is not None
    assert _run_worker_once(factory, settings.data_dir, registry, job_id=job_draft.id) is not None

    # Assert ZERO LLM turns, ZERO HttpLLMAdapter calls, ZERO tool executions!
    assert llm_http_calls == 0
    assert src_adapter.llm_turns_called == 0
    assert dst_oc.llm_turns_called == 0
    assert dst_codex.llm_turns_called == 0

    # Assert Git workspace, HEAD, branch, staged index, and status are 100% IDENTICAL!
    after_git = _git_snapshot(repo)
    assert after_git == before_git

    # Explicit send_draft is the ONLY action that invokes send_turn (0 -> 1)
    with factory() as session:
        draft_ready = get_transfer(session, job_draft.id)
        assert draft_ready.state == "draft_ready"
        sent = perform_transfer_action(
            session,
            job_draft.id,
            action="send_draft",
            expected_version=draft_ready.state_version,
            draft_text="Explicitly approved handoff message.",
            registry=registry,
        )
        assert sent.state == "completed"
    assert dst_codex.llm_turns_called == 1
    assert llm_http_calls == 0


# ---------------------------------------------------------------------------
# 5. Live Isolated Real-Binary Smoke Tests (0 External LLM Calls)
# ---------------------------------------------------------------------------


def test_live_opencode_catalog_adapter_isolated(tmp_path: Path) -> None:
    discovered = discover_executables()
    executable = discovered.get("opencode")
    if not executable:
        pytest.skip("OpenCode native executable not installed on this host")

    iso_root = tmp_path / "opencode_live_iso"
    ws = iso_root / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    ws_str = str(ws.resolve())
    env = _isolated_live_env(iso_root)

    # Confirm isolation: store_id must NOT match user's default OpenCode store
    default_user_store = compute_store_id("opencode")

    adapter = OpenCodeCatalogAdapter(
        executable=executable,
        env=env,
        workspace_path=ws_str,
        timeout=45.0,
    )
    assert adapter.store_id().startswith("opencode:")
    assert adapter.store_id() != default_user_store

    try:
        # 1. list_projects succeeds against live opencode v2.3.0
        proj_page = adapter.list_projects(limit=20)
        assert isinstance(proj_page.items, list)

        # 2. create_session succeeds
        created = adapter.create_session(
            cwd=ws_str,
            title="Live Smoke Created Session",
            marker=f"live-oc-create-{uuid.uuid4().hex[:8]}",
        )
        assert created.external_session_id
        assert created.archived is False

        # 3. inject_context (/synthetic with resume: false -> 0 LLM calls) + separate verification
        inj = adapter.inject_context(
            session_id=created.external_session_id,
            context_text="LIVE_SYNTHETIC_CONTEXT_NO_LLM_CALL",
            description="Stage 5 live smoke handoff",
        )
        assert inj["resume"] is False
        assert inj["mode"] == "context_handoff"
        ver_ctx = adapter.verify_session(
            session_id=created.external_session_id,
            expected_cwd=ws_str,
            expected_messages=[
                CatalogImportMessage(role="user", text="LIVE_SYNTHETIC_CONTEXT_NO_LLM_CALL")
            ],
            mode="context_handoff",
        )
        assert ver_ctx.checked_via_separate_connection is True
        assert ver_ctx.passed is True

        # 4. archive_session + unarchive_session (PATCH archived) on live created session
        arch_created = adapter.archive_session(created.external_session_id)
        assert arch_created["archived"] is True
        archived_ids = {
            s.external_session_id for s in adapter.list_sessions(cwd=ws_str, archived=True).items
        }
        active_ids = {
            s.external_session_id for s in adapter.list_sessions(cwd=ws_str, archived=False).items
        }
        assert created.external_session_id in archived_ids
        assert created.external_session_id not in active_ids

        unarch_created = adapter.unarchive_session(created.external_session_id)
        assert unarch_created["archived"] is False
        archived_after = {
            s.external_session_id for s in adapter.list_sessions(cwd=ws_str, archived=True).items
        }
        active_after = {
            s.external_session_id for s in adapter.list_sessions(cwd=ws_str, archived=False).items
        }
        assert created.external_session_id not in archived_after
        assert created.external_session_id in active_after

        # 5. import_transcript (Codex -> OpenCode format: 2 turns, fenced code, Unicode)
        marker_1 = f"live-oc-imp-{uuid.uuid4().hex[:10]}"
        import_msgs = [
            CatalogImportMessage(
                role="user",
                text=(
                    "Привет OpenCode 🚀 — проверь функцию на Python:\n"
                    "```python\ndef add(a, b):\n    return a + b\n```"
                ),
                created_at=1700000100.0,
            ),
            CatalogImportMessage(
                role="assistant",
                text="Готово! Код корректен (日本語OK · 中文OK).",
                created_at=1700000101.0,
            ),
            CatalogImportMessage(
                role="user",
                text="Добавь проверку типов и combining mark: cafe\u0301.",
                created_at=1700000102.0,
            ),
            CatalogImportMessage(
                role="assistant",
                text="```python\ndef add(a: int, b: int) -> int:\n    return a + b\n```",
                created_at=1700000103.0,
            ),
        ]
        imp_res = adapter.import_transcript(
            cwd=ws_str,
            title="Duplicate Live Title",
            messages=import_msgs,
            marker=marker_1,
        )
        assert imp_res.target_session_id.startswith("ses_")
        assert imp_res.mode == "full_import"

        # 6. Duplicate title import produces a distinct fresh ses_* ID (no 409 collision!)
        marker_2 = f"live-oc-dup-{uuid.uuid4().hex[:10]}"
        imp_dup = adapter.import_transcript(
            cwd=ws_str,
            title="Duplicate Live Title",
            messages=import_msgs[:2],
            marker=marker_2,
        )
        assert imp_dup.target_session_id.startswith("ses_")
        assert imp_dup.target_session_id != imp_res.target_session_id

        # 7. verify_session via SEPARATE HTTP client on imported session
        ver = adapter.verify_session(
            session_id=imp_res.target_session_id,
            expected_cwd=ws_str,
            expected_messages=import_msgs,
            mode="full_import",
        )
        assert ver.checked_via_separate_connection is True
        assert ver.visible_in_listing is True
        assert ver.actual_count == 4
        assert ver.mismatches == []
        assert ver.passed is True

        # 8. find_by_marker locates imported session cleanly
        found = adapter.find_by_marker(marker=marker_1, cwd=ws_str, title="Duplicate Live Title")
        assert found is not None
        assert found.external_session_id == imp_res.target_session_id
    finally:
        proc = adapter._proc
        adapter.close()
        assert adapter._client is None
        if proc is not None:
            with contextlib.suppress(Exception):
                assert not proc.is_running()


def test_live_codex_catalog_adapter_isolated(tmp_path: Path) -> None:
    discovered = discover_executables()
    executable = discovered.get("codex")
    if not executable:
        pytest.skip("Codex native executable not installed on this host")

    iso_root = tmp_path / "codex_live_iso"
    ws = iso_root / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    ws_str = str(ws.resolve())
    env = _isolated_live_env(iso_root)

    # Confirm isolation: store_id must NOT match user's default Codex home
    default_user_store = compute_store_id("codex")

    adapter = CodexCatalogAdapter(
        executable=executable,
        env=env,
        codex_home=env["CODEX_HOME"],
        workspace_path=ws_str,
        timeout=45.0,
    )
    assert adapter.store_id().startswith("codex:")
    assert adapter.store_id() != default_user_store

    try:
        # 1. list_projects (initialize requests experimentalApi: true)
        proj_page = adapter.list_projects(limit=20)
        assert isinstance(proj_page.items, list)

        # 2. create_session (persistent thread/start + thread/name/set)
        created = adapter.create_session(
            cwd=ws_str,
            title="Codex Live Smoke Thread",
            marker=f"live-codex-{uuid.uuid4().hex[:8]}",
        )
        tid = created.external_session_id
        assert tid

        # 3. import_transcript MUST raise CatalogUnsupportedError (Codex never claims full_import)
        with pytest.raises(CatalogUnsupportedError) as unsup_exc:
            adapter.import_transcript(
                cwd=ws_str,
                title="Should Reject",
                messages=[CatalogImportMessage(role="user", text="Hi")],
                marker="m-reject",
            )
        assert unsup_exc.value.code == "codex_full_import_unsupported"

        # 4. inject_context (thread/inject_items — model-only, 0 LLM calls)
        inj = adapter.inject_context(
            session_id=tid,
            context_text="CODEX_LIVE_ISOLATED_CONTEXT_HANDOFF",
            description="Stage 5 Codex isolated handoff",
        )
        assert inj["mode"] == "context_handoff"
        assert inj["model_only"] is True
        assert inj["visible_in_ui_history"] is False
        assert inj["injected_count"] >= 1

        # 5. archive_session + unarchive_session (verified directly on live codex.exe)
        arch_res = adapter.archive_session(tid)
        assert arch_res["archived"] is True

        unarch_res = adapter.unarchive_session(tid)
        assert unarch_res["archived"] is False

        # 6. Exact transfer_worker / probe_transfer_capabilities sequence:
        #    create_session -> inject_context -> verify_session(mode="context_handoff")
        #    via separate Codex app-server connection without archiving in between.
        created_handoff = adapter.create_session(
            cwd=ws_str,
            title="Codex Live Handoff Verify",
            marker=f"live-codex-v-{uuid.uuid4().hex[:8]}",
        )
        tid_h = created_handoff.external_session_id
        adapter.inject_context(
            session_id=tid_h,
            context_text="CODEX_LIVE_IMMEDIATE_VERIFY_HANDOFF",
            description="Stage 5 Codex immediate separate-connection verify",
        )
        ver = adapter.verify_session(
            session_id=tid_h,
            expected_cwd=ws_str,
            expected_messages=[
                CatalogImportMessage(role="user", text="CODEX_LIVE_IMMEDIATE_VERIFY_HANDOFF")
            ],
            mode="context_handoff",
        )
        assert ver.checked_via_separate_connection is True
        assert ver.passed is True
    finally:
        stream = adapter._stream
        adapter.close()
        assert adapter._stream is None
        if stream is not None:
            assert not stream.is_alive()
