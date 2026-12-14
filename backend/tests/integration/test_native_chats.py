"""Integration tests for Native Catalog & Chats Service (Stage 1)."""

from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    CatalogActivity,
    CatalogAdapterRegistry,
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
    CatalogUnsupportedError,
    CatalogVerificationResult,
    HarnessCatalogAdapter,
    SourceKind,
    TransferMode,
    compute_store_id,
)
from agents_ide.config import Settings
from agents_ide.domain.common import new_id, to_json, utc_now
from agents_ide.domain.schemas import ChatCreate, MessageCreate, ProjectCreate
from agents_ide.domain.workspace import collect_workspace, workspace_scope
from agents_ide.errors import AppError
from agents_ide.persistence.database import create_database, migrate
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
    PipelineBinding as PipelineBindingModel,
)
from agents_ide.persistence.models import (
    PipelineTemplate as PipelineTemplateModel,
)
from agents_ide.persistence.models import (
    PipelineVersion as PipelineVersionModel,
)
from agents_ide.persistence.models import (
    Run as RunModel,
)
from agents_ide.persistence.models import (
    TranscriptSnapshot as TranscriptSnapshotModel,
)
from agents_ide.persistence.models import (
    WorkspaceReservation as WorkspaceReservationModel,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.security.transfer_blobs import TransferBlobStore
from agents_ide.services import chats as chat_service
from agents_ide.services import native_chats as svc
from agents_ide.services import projects as project_service

# ----------------------------------------------------------------------------- Fake Harness Adapter


class FakeHarnessCatalogAdapter(HarnessCatalogAdapter):
    """Stateful fake Codex/OpenCode catalog adapter with transaction-boundary checks."""

    def __init__(
        self,
        *,
        kind: SourceKind,
        store: str,
        projects: list[CatalogProject] | None = None,
        sessions: list[CatalogSession] | None = None,
        messages_by_session: dict[str, list[CatalogMessage]] | None = None,
        fail_with: Exception | None = None,
        active_session_probe: Callable[[], None] | None = None,
    ) -> None:
        self._kind = kind
        self._store_id = store
        self.projects: list[CatalogProject] = list(projects or [])
        self.sessions: dict[str, CatalogSession] = {
            s.external_session_id: s for s in (sessions or [])
        }
        self.messages_by_session: dict[str, list[CatalogMessage]] = {
            sid: list(msgs) for sid, msgs in (messages_by_session or {}).items()
        }
        self.fail_with = fail_with
        self._probe = active_session_probe
        self._seq = 0
        self.closed_count = 0

    def _guard(self) -> None:
        if self._probe is not None:
            self._probe()
        if self.fail_with is not None:
            raise self.fail_with

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return self._kind

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        self._guard()
        offset = int(cursor) if cursor is not None else 0
        sliced = self.projects[offset : offset + limit]
        has_more = offset + limit < len(self.projects)
        return CatalogPage(
            items=sliced,
            next_cursor=str(offset + len(sliced)) if has_more else None,
            has_more=has_more,
        )

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        self._guard()
        self._seq += 1
        proj = CatalogProject(
            external_project_id=f"{self._kind}_proj_{self._seq}",
            name=name,
            canonical_path=roots[0],
            roots=list(roots),
            source_kind=self._kind,
            store_id=self._store_id,
        )
        self.projects.append(proj)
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
        self._guard()
        items = [s for s in self.sessions.values() if s.archived == archived]
        if project_id is not None:
            items = [s for s in items if s.external_project_id == project_id]
        if cwd is not None:
            norm_cwd = str(Path(cwd).resolve(strict=False)).lower()
            items = [
                s
                for s in items
                if s.cwd is not None and str(Path(s.cwd).resolve(strict=False)).lower() == norm_cwd
            ]
        items.sort(key=lambda s: (-(s.updated_at or s.created_at or 0.0), s.external_session_id))
        offset = int(cursor) if cursor is not None else 0
        sliced = items[offset : offset + limit]
        has_more = offset + limit < len(items)
        return CatalogPage(
            items=sliced,
            next_cursor=str(offset + len(sliced)) if has_more else None,
            has_more=has_more,
        )

    def get_session(self, session_id: str) -> CatalogSession | None:
        self._guard()
        return self.sessions.get(session_id)

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        self._guard()
        if session_id not in self.sessions and session_id not in self.messages_by_session:
            raise CatalogNotFoundError("session_not_found", "Unknown fake session")
        msgs = self.messages_by_session.get(session_id, [])
        offset = int(cursor) if cursor is not None else 0
        sliced = msgs[offset : offset + limit]
        has_more = offset + limit < len(msgs)
        return CatalogPage(
            items=sliced,
            next_cursor=str(offset + len(sliced)) if has_more else None,
            has_more=has_more,
        )

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        self._guard()
        sess = self.sessions.get(session_id)
        if sess is None:
            raise CatalogNotFoundError("session_not_found", "Unknown fake session")
        return sess, list(self.messages_by_session.get(session_id, [])), []

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        self._guard()
        self._seq += 1
        sid = f"{self._kind}_ses_{self._seq}"
        now = utc_now()
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id or f"{self._kind}_proj_auto",
            parent_session_id=parent_session_id,
            session_kind="branch" if parent_session_id else "main",
            cwd=cwd,
            title=title,
            archived=False,
            created_at=now,
            updated_at=now,
            message_count=0,
            version=1,
            metadata={"marker": marker} if marker else {},
        )
        self.sessions[sid] = sess
        self.messages_by_session.setdefault(sid, [])
        return sess

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        self._guard()
        self._seq += 1
        turn_id = f"{self._kind}_turn_{self._seq}"
        msgs = self.messages_by_session.setdefault(session_id, [])
        msgs.append(
            CatalogMessage(
                ordinal=len(msgs),
                external_id=f"u_{self._seq}",
                role="user",
                created_at=utc_now(),
                parts=[CatalogMessagePart(type="text", text=text)],
            )
        )
        reply = f"ACK[{model or 'default'}]: {len(text)} chars"
        msgs.append(
            CatalogMessage(
                ordinal=len(msgs),
                external_id=f"a_{self._seq}",
                role="assistant",
                created_at=utc_now(),
                parts=[CatalogMessagePart(type="text", text=reply)],
            )
        )
        if session_id in self.sessions:
            self.sessions[session_id].message_count = len(msgs)
            self.sessions[session_id].updated_at = utc_now()
        return CatalogTurnResult(
            turn_id=turn_id,
            session_id=session_id,
            status="completed",
            assistant_text=reply,
            events=[
                {"type": "turn.started", "turn_id": turn_id},
                {"type": "turn.completed", "turn_id": turn_id, "status": "completed"},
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
        raise CatalogUnsupportedError()

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        raise CatalogUnsupportedError()

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        raise CatalogUnsupportedError()

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        return [], True

    def check_activity(self, session_id: str) -> CatalogActivity:
        return CatalogActivity(active=False, known=True)

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        raise CatalogUnsupportedError()

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        raise CatalogUnsupportedError()

    def close(self) -> None:
        self.closed_count += 1


# ----------------------------------------------------------------------------- Fixtures & Helpers


@pytest.fixture
def db_env(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], Path]]:
    svc.clear_native_turn_registry()
    data_dir = tmp_path / "data"
    prepare_data_dir(data_dir)
    app_settings = Settings(
        data_dir=data_dir,
        port=18799,
        frontend_dir=tmp_path / "frontend",
        dev_origin="http://127.0.0.1:5173",
    )
    migrate(app_settings, lock_held=True)
    engine = create_database(app_settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory, data_dir
    finally:
        svc.clear_native_turn_registry()
        engine.dispose()


def _open_session(factory: sessionmaker[Session], data_dir: Path) -> Session:
    session = factory()
    session.info["data_dir"] = data_dir
    return session


def _add_profile(
    session: Session,
    *,
    name: str,
    kind: SourceKind,
    archived: bool = False,
) -> HarnessProfileModel:
    now = utc_now()
    row = HarnessProfileModel(
        id=new_id(),
        name=name,
        harness_kind=kind,
        executable_path=f"C:/fake/{kind}.exe",
        settings_json="{}",
        catalog_models_json="[]",
        catalog_metadata_json="{}",
        catalog_ttl_seconds=900,
        archived_at=now if archived else None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.commit()
    return row


def _git_run(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_git_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo-main"
    repo.mkdir()
    _git_run(repo, "init", "-b", "main")
    _git_run(repo, "config", "user.email", "dev@example.com")
    _git_run(repo, "config", "user.name", "Dev")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git_run(repo, "add", "README.md")
    _git_run(repo, "commit", "-m", "initial")

    wt = tmp_path / "repo-wt"
    _git_run(repo, "worktree", "add", "-b", "feature/wt", str(wt))
    (wt / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git_run(wt, "add", "feature.txt")
    _git_run(wt, "commit", "-m", "wt commit")
    return repo, wt


def _create_reservation_for_workspace(
    session: Session,
    *,
    project_id: str,
    workspace_path: Path,
    worktree_path: Path | None = None,
) -> WorkspaceReservationModel:
    _, normalized, dev, ino, git = collect_workspace(str(workspace_path))
    scope = workspace_scope(Path(normalized), git)
    if worktree_path is not None:
        scope["worktree_path"] = str(worktree_path.resolve())

    now = utc_now()
    tpl = PipelineTemplateModel(
        id=new_id(),
        name=f"tpl-{new_id()[:6]}",
        description="",
        kind="user",
        schema_version="1",
        draft_json="{}",
        version=1,
        created_at=now,
        updated_at=now,
    )
    ver = PipelineVersionModel(
        id=new_id(),
        template_id=tpl.id,
        version_number=1,
        schema_version="1",
        required_features_json="[]",
        graph_json="{}",
        execution_hash=new_id(),
        policy_hash=new_id(),
        created_at=now,
    )
    bnd = PipelineBindingModel(
        id=new_id(),
        version_id=ver.id,
        project_id=project_id,
        name=f"bnd-{new_id()[:6]}",
        created_at=now,
        updated_at=now,
    )
    run = RunModel(
        id=new_id(),
        idempotency_key=new_id(),
        project_id=project_id,
        pipeline_version_id=ver.id,
        binding_id=bnd.id,
        state="running",
        schema_version="1",
        execution_hash=ver.execution_hash,
        policy_hash=ver.policy_hash,
        snapshot_json="{}",
        resolved_settings_json="{}",
        created_at=now,
        updated_at=now,
    )
    res = WorkspaceReservationModel(
        id=new_id(),
        workspace_identity_dev=dev,
        workspace_identity_ino=ino,
        workspace_json=to_json(scope),
        run_id=run.id,
        owner_generation=1,
        lease_expires_at=None,
        created_at=now,
        released_at=None,
    )
    session.add(tpl)
    session.flush()
    session.add(ver)
    session.flush()
    session.add(bnd)
    session.flush()
    session.add(run)
    session.flush()
    session.add(res)
    session.commit()
    return res


# ----------------------------------------------------------------------------- Tests


@pytest.mark.skipif(shutil.which("git") is None, reason="git binary required")
def test_workspace_inspection_and_comparison_with_worktree_and_reservations(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    repo, wt = _create_git_repo_with_worktree(tmp_path)

    with _open_session(factory, data_dir) as session:
        local_proj = project_service.create_project(
            session, ProjectCreate(name="MainRepo", workspace_path=str(repo))
        )
        session.commit()
        _create_reservation_for_workspace(
            session,
            project_id=local_proj.id,
            workspace_path=repo,
            worktree_path=wt,
        )

        # Make worktree dirty
        (wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")

        main_info = svc.inspect_workspace_path(str(repo), session)
        assert main_info.exists is True
        assert main_info.identity_dev is not None and main_info.identity_ino is not None
        assert main_info.git_branch == "main"
        assert main_info.git_head_sha is not None
        assert main_info.git_dirty is False
        assert main_info.is_worktree is False
        assert main_info.matched_local_project_id == local_proj.id
        assert main_info.matched_local_project_name == "MainRepo"
        assert str(wt.resolve()) in main_info.occupied_worktrees

        wt_info = svc.inspect_workspace_path(str(wt), session)
        assert wt_info.exists is True
        assert wt_info.is_worktree is True
        assert wt_info.git_branch == "feature/wt"
        assert wt_info.git_dirty is True
        assert wt_info.matched_local_project_id is None
        assert str(wt.resolve()) in wt_info.occupied_worktrees

        missing_path = str(tmp_path / "does-not-exist-dir")
        missing_info = svc.inspect_workspace_path(missing_path, session)
        assert missing_info.exists is False
        assert missing_info.identity_dev is None
        assert missing_info.identity_ino is None
        assert missing_info.git_root is None
        assert missing_info.matched_local_project_id is None

        same_cmp = svc.compare_workspaces(str(repo), str(repo).upper(), session)
        assert same_cmp.same_directory is True
        assert same_cmp.root_differs is False
        assert same_cmp.head_differs is False
        assert same_cmp.branch_differs is False

        diff_cmp = svc.compare_workspaces(str(repo), str(wt), session)
        assert diff_cmp.same_directory is False
        assert diff_cmp.root_differs is True
        assert diff_cmp.head_differs is True
        assert diff_cmp.branch_differs is True


@pytest.mark.skipif(shutil.which("git") is None, reason="git binary required")
def test_profile_and_unified_projects_dedup_worktrees_hidden_and_missing(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    shared_repo, worktree_dir = _create_git_repo_with_worktree(tmp_path)
    missing_dir = tmp_path / "removed-folder"
    hidden_dir = tmp_path / "hidden-folder"
    hidden_dir.mkdir()

    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "codex-home"))
    opencode_store = compute_store_id("opencode", data_dir=str(tmp_path / "opencode-data"))

    with _open_session(factory, data_dir) as session:
        local_proj = project_service.create_project(
            session, ProjectCreate(name="SharedIDE", workspace_path=str(shared_repo))
        )
        session.commit()

        codex_profile = _add_profile(session, name="Codex Local", kind="codex")
        opencode_profile = _add_profile(session, name="OpenCode Local", kind="opencode")

        # Pre-create a hidden binding for Codex on hidden_dir
        session.add(
            HarnessProjectBindingModel(
                id=new_id(),
                source_kind="codex",
                harness_profile_id=codex_profile.id,
                store_id=codex_store,
                external_project_id="cx_hidden",
                name="HiddenRepo",
                canonical_path=str(hidden_dir.resolve()),
                roots_json=to_json([str(hidden_dir.resolve())]),
                binding_status="hidden",
                hidden_at=utc_now(),
            )
        )
        session.commit()

        # Verify adapter calls NEVER happen inside SQLite BEGIN IMMEDIATE write tx.
        def assert_outside_write_tx() -> None:
            assert not session.info.get("domain_write"), (
                "Adapter call occurred inside SQLite write tx"
            )

        codex_adapter = FakeHarnessCatalogAdapter(
            kind="codex",
            store=codex_store,
            active_session_probe=assert_outside_write_tx,
            projects=[
                CatalogProject(
                    external_project_id="cx_shared",
                    name="shared-codex",
                    canonical_path=str(shared_repo),
                    roots=[str(shared_repo)],
                    source_kind="codex",
                    store_id=codex_store,
                ),
                CatalogProject(
                    external_project_id="cx_wt",
                    name="worktree-codex",
                    canonical_path=str(worktree_dir),
                    roots=[str(worktree_dir)],
                    source_kind="codex",
                    store_id=codex_store,
                ),
                CatalogProject(
                    external_project_id="cx_hidden",
                    name="HiddenRepo",
                    canonical_path=str(hidden_dir),
                    roots=[str(hidden_dir)],
                    source_kind="codex",
                    store_id=codex_store,
                ),
            ],
        )
        opencode_adapter = FakeHarnessCatalogAdapter(
            kind="opencode",
            store=opencode_store,
            active_session_probe=assert_outside_write_tx,
            projects=[
                CatalogProject(
                    external_project_id="oc_shared",
                    name="shared-opencode",
                    canonical_path=str(shared_repo),
                    roots=[str(shared_repo)],
                    source_kind="opencode",
                    store_id=opencode_store,
                ),
                CatalogProject(
                    external_project_id="oc_missing",
                    name="DeletedProject",
                    canonical_path=str(missing_dir),
                    roots=[str(missing_dir)],
                    source_kind="opencode",
                    store_id=opencode_store,
                ),
            ],
        )

        registry = CatalogAdapterRegistry()
        registry.register_override(codex_profile.id, codex_adapter)
        registry.register_override(opencode_profile.id, opencode_adapter)

        # Profile listing excludes hidden by default, includes with include_hidden=True
        codex_page = svc.list_profile_projects(session, codex_profile.id, registry=registry)
        session.commit()
        assert len(codex_page.items) == 2
        assert {item.external_project_id for item in codex_page.items} == {"cx_shared", "cx_wt"}
        shared_binding = next(i for i in codex_page.items if i.external_project_id == "cx_shared")
        assert shared_binding.local_project_id == local_proj.id

        codex_page_with_hidden = svc.list_profile_projects(
            session, codex_profile.id, include_hidden=True, registry=registry
        )
        session.commit()
        hidden_item = next(
            i for i in codex_page_with_hidden.items if i.external_project_id == "cx_hidden"
        )
        assert hidden_item.binding_status == "hidden"

        # Unified "all" deduplicates shared_repo across IDE + Codex + OpenCode,
        # keeps worktree_dir separate, and preserves missing_dir with exists=False.
        unified = svc.list_unified_projects(session, source_filter="all", registry=registry)
        session.commit()
        assert unified.warnings == []
        assert len(unified.items) == 3

        by_path = {item.canonical_path.lower(): item for item in unified.items}
        shared_entry = by_path[str(shared_repo.resolve()).lower()]
        assert shared_entry.local_project_id == local_proj.id
        assert shared_entry.name == "SharedIDE"
        assert {s.source_kind for s in shared_entry.sources} == {"ide", "codex", "opencode"}

        wt_entry = by_path[str(worktree_dir.resolve()).lower()]
        assert wt_entry.workspace.is_worktree is True
        assert [s.source_kind for s in wt_entry.sources] == ["codex"]

        missing_entry = by_path[str(missing_dir.resolve(strict=False)).lower()]
        assert missing_entry.workspace.exists is False
        assert [s.source_kind for s in missing_entry.sources] == ["opencode"]

        # Filtering by source_filter="ide" returns only IDE project
        ide_only = svc.list_unified_projects(session, source_filter="ide", registry=registry)
        assert len(ide_only.items) == 1
        assert [s.source_kind for s in ide_only.items[0].sources] == ["ide"]


def test_ide_only_until_first_message_binding_promotes_on_create_native_session(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    workspace = tmp_path / "pending-project"
    workspace.mkdir()
    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "cx-home"))

    with _open_session(factory, data_dir) as session:
        codex_profile = _add_profile(session, name="Codex", kind="codex")
        binding = HarnessProjectBindingModel(
            id=new_id(),
            source_kind="codex",
            harness_profile_id=codex_profile.id,
            store_id=codex_store,
            external_project_id=None,
            name="PendingProject",
            canonical_path=str(workspace.resolve()),
            roots_json=to_json([str(workspace.resolve())]),
            binding_status="ide_only_until_first_message",
        )
        session.add(binding)
        session.commit()

        # Adapter returns NO native projects yet
        codex_adapter = FakeHarnessCatalogAdapter(
            kind="codex",
            store=codex_store,
            projects=[],
            active_session_probe=lambda: _assert_not_in_write(session),
        )
        registry = CatalogAdapterRegistry()
        registry.register_override(codex_profile.id, codex_adapter)

        before = svc.list_profile_projects(session, codex_profile.id, registry=registry)
        session.commit()
        assert len(before.items) == 1
        assert before.items[0].binding_id == binding.id
        assert before.items[0].binding_status == "ide_only_until_first_message"

        # Creating a native session promotes binding -> active and indexes session without Chat rows
        created = svc.create_native_session(
            session,
            codex_profile.id,
            cwd=str(workspace),
            title="First Native Chat",
            registry=registry,
        )
        session.commit()
        assert created.title == "First Native Chat"
        assert created.source_kind == "codex"
        assert created.profile_id == codex_profile.id
        assert created.store_id == codex_store

        refreshed = session.get(HarnessProjectBindingModel, binding.id)
        assert refreshed is not None
        assert refreshed.binding_status == "active"

        idx_row = session.scalar(
            select(HarnessSessionIndexModel).where(
                HarnessSessionIndexModel.store_id == codex_store,
                HarnessSessionIndexModel.external_session_id == created.external_session_id,
            )
        )
        assert idx_row is not None
        assert idx_row.title == "First Native Chat"
        assert session.scalar(select(func.count(ChatModel.id))) == 0


def test_list_sessions_separates_kinds_surfaces_provenance_and_creates_no_chats(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    workspace = tmp_path / "sessions-ws"
    workspace.mkdir()
    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "cx-s-home"))
    opencode_store = compute_store_id("opencode", data_dir=str(tmp_path / "oc-s-data"))

    with _open_session(factory, data_dir) as session:
        local_proj = project_service.create_project(
            session, ProjectCreate(name="SessionsProj", workspace_path=str(workspace))
        )
        ide_chat = chat_service.create_chat(session, local_proj.id, ChatCreate(title="IDE Chat 1"))
        chat_service.add_message(
            session, ide_chat.id, MessageCreate(role="user", content="Hello IDE")
        )
        session.commit()

        codex_profile = _add_profile(session, name="Codex", kind="codex")
        opencode_profile = _add_profile(session, name="OpenCode", kind="opencode")

        now = utc_now()
        # Seed a Codex pre-first-turn context_handoff session in HarnessSessionIndex
        # (Codex thread/list does NOT return it before the first turn).
        session.add(
            HarnessSessionIndexModel(
                id=new_id(),
                store_id=codex_store,
                harness_kind="codex",
                external_session_id="thr_handoff_hidden",
                external_project_id="cx_p1",
                parent_external_session_id=None,
                session_kind="main",
                cwd=str(workspace.resolve()),
                title="Handoff Ready Thread",
                archived=False,
                message_count=0,
                source_updated_at=now - 5,
                provenance_json=to_json(
                    {
                        "mode": "context_handoff",
                        "hidden_until_first_turn": True,
                        "source_kind": "opencode",
                        "source_session_id": "oc_src_1",
                    }
                ),
            )
        )
        session.commit()

        codex_adapter = FakeHarnessCatalogAdapter(
            kind="codex",
            store=codex_store,
            sessions=[
                CatalogSession(
                    external_session_id="thr_main",
                    external_project_id="cx_p1",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(workspace.resolve()),
                    title="Codex Main",
                    archived=False,
                    created_at=now - 20,
                    updated_at=now - 10,
                    message_count=4,
                    version=1,
                ),
                CatalogSession(
                    external_session_id="thr_branch",
                    external_project_id="cx_p1",
                    parent_session_id="thr_main",
                    session_kind="branch",
                    cwd=str(workspace.resolve()),
                    title="Codex Branch",
                    archived=False,
                    created_at=now - 15,
                    updated_at=now - 12,
                    message_count=2,
                    version=1,
                ),
                CatalogSession(
                    external_session_id="thr_service",
                    external_project_id="cx_p1",
                    parent_session_id=None,
                    session_kind="service",
                    cwd=str(workspace.resolve()),
                    title="Codex Service",
                    archived=False,
                    created_at=now - 18,
                    updated_at=now - 18,
                    message_count=1,
                    version=1,
                ),
                CatalogSession(
                    external_session_id="thr_archived",
                    external_project_id="cx_p1",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(workspace.resolve()),
                    title="Codex Archived",
                    archived=True,
                    created_at=now - 100,
                    updated_at=now - 90,
                    message_count=6,
                    version=1,
                ),
            ],
        )
        opencode_adapter = FakeHarnessCatalogAdapter(
            kind="opencode",
            store=opencode_store,
            sessions=[
                CatalogSession(
                    external_session_id="oc_main_1",
                    external_project_id="oc_p1",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(workspace.resolve()),
                    title="OpenCode Main",
                    archived=False,
                    created_at=now - 2,
                    updated_at=now - 1,
                    message_count=3,
                    version=1,
                )
            ],
        )

        registry = CatalogAdapterRegistry()
        registry.register_override(codex_profile.id, codex_adapter)
        registry.register_override(opencode_profile.id, opencode_adapter)

        initial_chat_count = session.scalar(select(func.count(ChatModel.id)))
        assert initial_chat_count == 1

        # All active sessions for Codex include main, branch, service + hidden_until_first_turn
        all_codex = svc.list_profile_sessions(
            session, codex_profile.id, cwd=str(workspace), registry=registry
        )
        session.commit()
        ids = {s.external_session_id for s in all_codex.items}
        assert ids == {"thr_main", "thr_branch", "thr_service", "thr_handoff_hidden"}
        handoff_item = next(
            s for s in all_codex.items if s.external_session_id == "thr_handoff_hidden"
        )
        assert handoff_item.provenance is not None
        assert handoff_item.provenance["hidden_until_first_turn"] is True

        # Filter by session_kind
        only_branches = svc.list_profile_sessions(
            session, codex_profile.id, session_kind="branch", registry=registry
        )
        assert [s.external_session_id for s in only_branches.items] == ["thr_branch"]
        assert only_branches.items[0].parent_session_id == "thr_main"

        only_service = svc.list_profile_sessions(
            session, codex_profile.id, session_kind="service", registry=registry
        )
        assert [s.external_session_id for s in only_service.items] == ["thr_service"]

        # Archived sessions
        only_archived = svc.list_profile_sessions(
            session, codex_profile.id, archived=True, registry=registry
        )
        assert [s.external_session_id for s in only_archived.items] == ["thr_archived"]
        assert only_archived.items[0].archived is True

        # Confirm NO local Chat rows were created by external session indexing
        assert session.scalar(select(func.count(ChatModel.id))) == 1

        # Unified sessions across IDE + Codex + OpenCode with pagination
        page1 = svc.list_unified_sessions(
            session,
            source_filter="all",
            local_project_id=local_proj.id,
            session_kind="main",
            limit=2,
            registry=registry,
        )
        session.commit()
        assert page1.warnings == []
        assert len(page1.items) == 2
        assert page1.has_more is True
        assert page1.next_cursor is not None

        page2 = svc.list_unified_sessions(
            session,
            source_filter="all",
            local_project_id=local_proj.id,
            session_kind="main",
            limit=10,
            cursor=page1.next_cursor,
            registry=registry,
        )
        session.commit()
        assert page2.has_more is False
        combined = page1.items + page2.items
        assert {i.source_kind for i in combined} == {"ide", "codex", "opencode"}
        assert {i.external_session_id for i in combined} == {
            ide_chat.id,
            "thr_main",
            "thr_handoff_hidden",
            "oc_main_1",
        }


def test_session_messages_pagination_and_saved_history_snapshot_hydration(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "cx-msg-home"))

    with _open_session(factory, data_dir) as session:
        codex_profile = _add_profile(session, name="Codex", kind="codex")

        # 1. Paginated native messages
        native_msgs = [
            CatalogMessage(
                ordinal=i,
                external_id=f"m_{i}",
                role="user" if i % 2 == 0 else "assistant",
                created_at=1000.0 + i,
                parts=[CatalogMessagePart(type="text", text=f"Native message {i}")],
            )
            for i in range(5)
        ]

        # 2. Pre-first-turn handoff session with DPAPI-encrypted saved_history snapshot
        blob_store = TransferBlobStore.for_data_dir(data_dir)
        saved_payload = {
            "schema_version": "TranscriptV1",
            "messages": [
                {"ordinal": 0, "role": "user", "text": "Prior question from OpenCode"},
                {
                    "ordinal": 1,
                    "role": "assistant",
                    "parts": [{"type": "code", "language": "python", "text": "print(42)"}],
                },
            ],
        }
        blob_ref, sha256, byte_size = blob_store.put_json(saved_payload)
        snap = TranscriptSnapshotModel(
            id=new_id(),
            store_id=codex_store,
            source_kind="opencode",
            external_session_id="thr_handoff_1",
            schema_version="TranscriptV1",
            content_sha256=sha256,
            byte_size=byte_size,
            blob_ref=blob_ref,
            retention_kind="saved_history",
            expires_at=None,
            deleted_at=None,
        )
        idx = HarnessSessionIndexModel(
            id=new_id(),
            store_id=codex_store,
            harness_kind="codex",
            external_session_id="thr_handoff_1",
            session_kind="main",
            cwd=str(tmp_path),
            title="Context Handoff Chat",
            archived=False,
            provenance_json=to_json(
                {
                    "mode": "context_handoff",
                    "hidden_until_first_turn": True,
                    "snapshot_id": snap.id,
                    "source_kind": "opencode",
                }
            ),
        )
        session.add_all([snap, idx])
        session.commit()

        codex_adapter = FakeHarnessCatalogAdapter(
            kind="codex",
            store=codex_store,
            sessions=[
                CatalogSession(
                    external_session_id="thr_paginated",
                    external_project_id="cx_p1",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(tmp_path),
                    title="Paginated Chat",
                    archived=False,
                    created_at=1000.0,
                    updated_at=1005.0,
                    message_count=5,
                    version=1,
                )
            ],
            messages_by_session={"thr_paginated": native_msgs},
        )
        registry = CatalogAdapterRegistry()
        registry.register_override(codex_profile.id, codex_adapter)

        p1 = svc.list_session_messages(
            session, codex_profile.id, "thr_paginated", limit=3, registry=registry
        )
        assert [m.text for m in p1.items] == [
            "Native message 0",
            "Native message 1",
            "Native message 2",
        ]
        assert p1.has_more is True
        assert p1.next_cursor is not None

        p2 = svc.list_session_messages(
            session,
            codex_profile.id,
            "thr_paginated",
            cursor=p1.next_cursor,
            limit=3,
            registry=registry,
        )
        assert [m.text for m in p2.items] == ["Native message 3", "Native message 4"]
        assert p2.has_more is False
        assert p2.next_cursor is None

        # Saved history hydration for Codex context_handoff session (0 visible native messages)
        handoff_page = svc.list_session_messages(
            session,
            codex_profile.id,
            "thr_handoff_1",
            data_dir=data_dir,
            registry=registry,
        )
        assert handoff_page.items == []
        assert handoff_page.provenance is not None
        assert handoff_page.provenance["mode"] == "context_handoff"
        assert handoff_page.saved_history_snapshot_id == snap.id
        assert handoff_page.saved_history_messages is not None
        assert len(handoff_page.saved_history_messages) == 2
        assert handoff_page.saved_history_messages[0].role == "user"
        assert handoff_page.saved_history_messages[0].text == "Prior question from OpenCode"
        assert handoff_page.saved_history_messages[1].parts[0].type == "code"
        assert handoff_page.saved_history_messages[1].text == "print(42)"


def test_send_native_turn_updates_index_clears_hidden_flag_and_supports_reconnect(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory, data_dir = db_env
    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "cx-turn-home"))
    secret_prompt = "SUPER_SECRET_USER_PROMPT_DO_NOT_LOG_12345"

    with _open_session(factory, data_dir) as session:
        codex_profile = _add_profile(session, name="Codex", kind="codex")
        idx = HarnessSessionIndexModel(
            id=new_id(),
            store_id=codex_store,
            harness_kind="codex",
            external_session_id="thr_turn_target",
            session_kind="main",
            cwd=str(tmp_path),
            title="Handoff Turn Session",
            archived=False,
            source_updated_at=100.0,
            provenance_json=to_json(
                {
                    "mode": "context_handoff",
                    "hidden_until_first_turn": True,
                    "source_session_id": "oc_1",
                }
            ),
        )
        session.add(idx)
        session.commit()

        codex_adapter = FakeHarnessCatalogAdapter(
            kind="codex",
            store=codex_store,
            active_session_probe=lambda: _assert_not_in_write(session),
            sessions=[
                CatalogSession(
                    external_session_id="thr_turn_target",
                    external_project_id="cx_p1",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(tmp_path),
                    title="Handoff Turn Session",
                    archived=False,
                    created_at=100.0,
                    updated_at=100.0,
                    message_count=0,
                    version=1,
                )
            ],
        )
        registry = CatalogAdapterRegistry()
        registry.register_override(codex_profile.id, codex_adapter)

        with caplog.at_level(logging.DEBUG, logger="agents_ide.services.native_chats"):
            turn = svc.send_native_turn(
                session,
                codex_profile.id,
                "thr_turn_target",
                text=secret_prompt,
                model="gpt-5-codex",
                registry=registry,
            )
            session.commit()

        assert secret_prompt not in caplog.text
        assert turn.status == "completed"
        assert turn.profile_id == codex_profile.id
        assert turn.session_id == "thr_turn_target"
        assert turn.assistant_text is not None and "gpt-5-codex" in turn.assistant_text
        assert len(turn.events) == 2

        # Reconnect / poll by turn_id
        recovered = svc.get_native_turn(codex_profile.id, "thr_turn_target", turn.turn_id)
        assert recovered.turn_id == turn.turn_id
        assert recovered.status == "completed"
        assert recovered.assistant_text == turn.assistant_text
        assert recovered.events == turn.events

        # Wrong profile/session cannot read turn
        with pytest.raises(CatalogNotFoundError):
            svc.get_native_turn("other-profile", "thr_turn_target", turn.turn_id)
        with pytest.raises(CatalogNotFoundError):
            svc.get_native_turn(codex_profile.id, "other-session", turn.turn_id)

        # Index source_updated_at updated & hidden_until_first_turn cleared
        refreshed = session.get(HarnessSessionIndexModel, idx.id)
        assert refreshed is not None
        assert refreshed.source_updated_at is not None
        assert refreshed.source_updated_at > 100.0
        assert refreshed.provenance_json is not None
        assert "hidden_until_first_turn" not in refreshed.provenance_json
        assert "oc_1" in refreshed.provenance_json


def test_graceful_degradation_warnings_on_transport_error(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    workspace = tmp_path / "degrade-ws"
    workspace.mkdir()
    codex_store = compute_store_id("codex", home_dir=str(tmp_path / "cx-d-home"))
    opencode_store = compute_store_id("opencode", data_dir=str(tmp_path / "oc-d-data"))

    with _open_session(factory, data_dir) as session:
        local_proj = project_service.create_project(
            session, ProjectCreate(name="HealthyIDE", workspace_path=str(workspace))
        )
        chat_service.create_chat(session, local_proj.id, ChatCreate(title="Local Chat"))
        session.commit()

        broken_codex = _add_profile(session, name="Offline Codex", kind="codex")
        healthy_opencode = _add_profile(session, name="Healthy OpenCode", kind="opencode")

        broken_adapter = FakeHarnessCatalogAdapter(
            kind="codex",
            store=codex_store,
            fail_with=CatalogTransportError("codex_offline", "Codex binary unreachable"),
        )
        healthy_adapter = FakeHarnessCatalogAdapter(
            kind="opencode",
            store=opencode_store,
            projects=[
                CatalogProject(
                    external_project_id="oc_1",
                    name="HealthyOC",
                    canonical_path=str(workspace),
                    roots=[str(workspace)],
                    source_kind="opencode",
                    store_id=opencode_store,
                )
            ],
            sessions=[
                CatalogSession(
                    external_session_id="oc_ses_ok",
                    external_project_id="oc_1",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(workspace.resolve()),
                    title="OpenCode Alive",
                    archived=False,
                    created_at=utc_now(),
                    updated_at=utc_now(),
                    message_count=1,
                    version=1,
                )
            ],
        )

        registry = CatalogAdapterRegistry()
        registry.register_override(broken_codex.id, broken_adapter)
        registry.register_override(healthy_opencode.id, healthy_adapter)

        proj_list = svc.list_unified_projects(session, source_filter="all", registry=registry)
        session.commit()
        assert len(proj_list.items) == 1
        assert {s.source_kind for s in proj_list.items[0].sources} == {"ide", "opencode"}
        assert len(proj_list.warnings) == 1
        assert proj_list.warnings[0]["profile_id"] == broken_codex.id
        assert proj_list.warnings[0]["code"] == "codex_offline"

        sess_list = svc.list_unified_sessions(
            session, local_project_id=local_proj.id, registry=registry
        )
        session.commit()
        assert {s.source_kind for s in sess_list.items} == {"ide", "opencode"}
        assert len(sess_list.warnings) == 1
        assert sess_list.warnings[0]["profile_id"] == broken_codex.id
        assert sess_list.warnings[0]["code"] == "codex_offline"


def test_store_scoping_security_rejects_cross_store_and_archived_profiles(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    factory, data_dir = db_env
    workspace = tmp_path / "scope-ws"
    workspace.mkdir()
    store_a = compute_store_id("codex", home_dir=str(tmp_path / "store-a"))
    store_b = compute_store_id("opencode", data_dir=str(tmp_path / "store-b"))

    with _open_session(factory, data_dir) as session:
        local_proj = project_service.create_project(
            session, ProjectCreate(name="ScopeProj", workspace_path=str(workspace))
        )
        local_chat = chat_service.create_chat(session, local_proj.id, ChatCreate(title="IDE Only"))
        session.commit()

        profile_a = _add_profile(session, name="Codex A", kind="codex")
        profile_b = _add_profile(session, name="OpenCode B", kind="opencode")
        archived_profile = _add_profile(session, name="Archived Codex", kind="codex", archived=True)

        adapter_a = FakeHarnessCatalogAdapter(
            kind="codex",
            store=store_a,
            sessions=[
                CatalogSession(
                    external_session_id="thr_only_in_a",
                    external_project_id="pa",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(workspace.resolve()),
                    title="Private A Thread",
                    archived=False,
                    created_at=utc_now(),
                    updated_at=utc_now(),
                    message_count=1,
                    version=1,
                )
            ],
            messages_by_session={
                "thr_only_in_a": [
                    CatalogMessage(
                        ordinal=0,
                        external_id="m0",
                        role="user",
                        created_at=utc_now(),
                        parts=[CatalogMessagePart(type="text", text="Store A message")],
                    )
                ]
            },
        )
        adapter_b = FakeHarnessCatalogAdapter(kind="opencode", store=store_b, sessions=[])

        registry = CatalogAdapterRegistry()
        registry.register_override(profile_a.id, adapter_a)
        registry.register_override(profile_b.id, adapter_b)

        # Index thr_only_in_a under store_a
        svc.list_profile_sessions(session, profile_a.id, registry=registry)
        session.commit()

        # Accessing store_a session through profile_b is rejected with 403 session_store_mismatch
        with pytest.raises(CatalogError) as exc_msg:
            svc.list_session_messages(session, profile_b.id, "thr_only_in_a", registry=registry)
        assert exc_msg.value.status == 403
        assert exc_msg.value.code == "session_store_mismatch"

        with pytest.raises(CatalogError) as exc_turn:
            svc.send_native_turn(
                session, profile_b.id, "thr_only_in_a", text="hijack", registry=registry
            )
        assert exc_turn.value.status == 403
        assert exc_turn.value.code == "session_store_mismatch"

        # Accessing a local IDE chat through profile_b is also rejected with 403
        with pytest.raises(CatalogError) as exc_ide:
            svc.list_session_messages(session, profile_b.id, local_chat.id, registry=registry)
        assert exc_ide.value.status == 403
        assert exc_ide.value.code == "session_store_mismatch"

        # Accessing nonexistent session returns 404
        with pytest.raises(CatalogNotFoundError):
            svc.list_session_messages(session, profile_b.id, "totally-unknown", registry=registry)

        # Archived profile rejected with 409
        with pytest.raises(AppError) as exc_arch:
            svc.list_profile_projects(session, archived_profile.id, registry=registry)
        assert exc_arch.value.status == 409
        assert exc_arch.value.code == "harness_archived"


def _assert_not_in_write(session: Session) -> None:
    assert not session.info.get("domain_write"), "External adapter invoked inside SQLite write tx"
