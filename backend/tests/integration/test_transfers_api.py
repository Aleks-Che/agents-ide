"""HTTP API integration tests for Native Chats & Harness Transfers."""

from __future__ import annotations

import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient

from agents_ide.adapters.base import ExternalOutcome, LLMResult
from agents_ide.adapters.catalog import (
    CatalogActivity,
    CatalogImportMessage,
    CatalogImportResult,
    CatalogMessage,
    CatalogMessagePart,
    CatalogNotFoundError,
    CatalogPage,
    CatalogProject,
    CatalogSession,
    CatalogTurnResult,
    CatalogUnsupportedError,
    CatalogVerificationResult,
    HarnessCatalogAdapter,
    SourceKind,
    TransferMode,
    compute_store_id,
    default_catalog_registry,
)
from agents_ide.adapters.llm_http import HttpLLMAdapter
from agents_ide.config import Settings
from agents_ide.engine.transfer_worker import claim_transfer_job, dispatch_transfer_once
from agents_ide.services import harness_capabilities
from agents_ide.services.native_chats import clear_native_turn_registry


@pytest.fixture(autouse=True)
def _isolate_catalog_and_turns() -> Any:
    default_catalog_registry.clear_overrides()
    clear_native_turn_registry()
    try:
        yield
    finally:
        default_catalog_registry.clear_overrides()
        clear_native_turn_registry()


@dataclass
class _StoredSession:
    session: CatalogSession
    messages: list[CatalogMessage] = field(default_factory=list)
    injected_context: list[str] = field(default_factory=list)
    marker: str | None = None
    visible_in_listing: bool = True


class _FakeCatalogAdapter(HarnessCatalogAdapter):
    """Stateful in-memory catalog adapter for HTTP API integration testing."""

    def __init__(
        self,
        kind: Literal["codex", "opencode"],
        store_key: str,
        *,
        supports_full_import: bool = True,
        supports_context_handoff: bool = True,
    ) -> None:
        self._kind: SourceKind = kind
        self._store_id = compute_store_id(kind, home_dir=store_key, data_dir=store_key)
        self.supports_full_import = supports_full_import
        self.supports_context_handoff = supports_context_handoff
        self.projects: dict[str, CatalogProject] = {}
        self.sessions: dict[str, _StoredSession] = {}

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return self._kind

    def seed_project(self, project_id: str, name: str, path: Path) -> CatalogProject:
        canonical = str(path.resolve())
        proj = CatalogProject(
            external_project_id=project_id,
            name=name,
            canonical_path=canonical,
            roots=[canonical],
            source_kind=self._kind,
            store_id=self._store_id,
        )
        self.projects[project_id] = proj
        return proj

    def seed_session(
        self,
        sid: str,
        *,
        title: str,
        cwd: Path,
        messages: list[CatalogMessage],
        project_id: str | None = None,
        archived: bool = False,
    ) -> CatalogSession:
        now = time.time()
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=None,
            session_kind="main",
            cwd=str(cwd.resolve()),
            title=title,
            archived=archived,
            created_at=now,
            updated_at=now,
            message_count=len(messages),
            version=1,
            metadata={"store_id": self._store_id},
        )
        self.sessions[sid] = _StoredSession(session=sess, messages=list(messages))
        return sess

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        offset = int(cursor) if cursor is not None else 0
        items = list(self.projects.values())
        chunk = items[offset : offset + limit]
        has_more = offset + limit < len(items)
        return CatalogPage(
            items=chunk,
            next_cursor=str(offset + len(chunk)) if has_more else None,
            has_more=has_more,
        )

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        pid = f"{self._kind}-proj-{uuid.uuid4().hex[:8]}"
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
        sid = f"{self._kind}-ses-{uuid.uuid4().hex[:8]}"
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
            metadata={
                "store_id": self._store_id,
                **({"agents_ide_marker": marker} if marker else {}),
            },
        )
        self.sessions[sid] = _StoredSession(session=sess, messages=[], marker=marker)
        return sess

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        now = time.time()
        stored.messages.append(
            CatalogMessage(
                ordinal=len(stored.messages),
                external_id=f"msg-{uuid.uuid4().hex[:8]}",
                role="user",
                created_at=now,
                parts=[CatalogMessagePart(type="text", text=text)],
            )
        )
        reply = f"Echo({model or 'default'}): {text}"
        stored.messages.append(
            CatalogMessage(
                ordinal=len(stored.messages),
                external_id=f"msg-{uuid.uuid4().hex[:8]}",
                role="assistant",
                created_at=now + 0.001,
                parts=[CatalogMessagePart(type="text", text=reply)],
            )
        )
        stored.session.message_count = len(stored.messages)
        stored.session.updated_at = now + 0.001
        return CatalogTurnResult(
            turn_id=f"turn-{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            status="completed",
            assistant_text=reply,
            events=[{"type": "turn.completed", "status": "completed"}],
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
        if not self.supports_full_import:
            raise CatalogUnsupportedError("import_unsupported", "Full import unsupported")
        sid = f"{self._kind}-imp-{uuid.uuid4().hex[:8]}"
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
            metadata={"store_id": self._store_id, "agents_ide_marker": marker},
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
        if not self.supports_context_handoff:
            raise CatalogUnsupportedError("context_handoff_unsupported", "Unsupported")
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
            actual_count=len(stored.messages)
            if mode == "full_import"
            else len(stored.injected_context),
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

    def supports_conditional_archive(self) -> bool:
        return True

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = True
        return {"session_id": session_id, "archived": True}

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = False
        return {"session_id": session_id, "archived": False}

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        return [], True

    def check_activity(self, session_id: str) -> CatalogActivity:
        return CatalogActivity(active=False, has_open_approval=False, known=True)

    def close(self) -> None:
        return None


def _create_profile(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    kind: Literal["codex", "opencode"],
    settings_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resp = client.post(
        "/api/harness_profiles",
        headers=headers,
        json={
            "name": name,
            "harness_kind": kind,
            "executable_path": str(Path(sys.executable)),
            "settings": settings_dict or {},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ------------------------------------------------------------------ 1. Auth & CSRF perimeter


def test_transfers_and_catalog_require_auth_and_csrf(
    client: TestClient,
    settings: Settings,
) -> None:
    origin_only = {"Origin": settings.origin}

    # Unauthenticated GET & POST requests return 401
    assert client.get("/api/catalog/projects").status_code == 401
    assert client.get("/api/catalog/sessions").status_code == 401
    assert client.get("/api/transfers").status_code == 401
    assert (
        client.post(
            "/api/transfers/preview",
            headers=origin_only,
            json={
                "operation": "copy_chat",
                "source_kind": "ide",
                "target_kind": "ide",
                "session_ids": ["chat-1"],
            },
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/transfers",
            headers=origin_only,
            json={
                "preview_id": "p1",
                "preview_checksum": "abc",
                "idempotency_key": "k1",
                "mode": "full_import",
            },
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/transfers/t1/actions",
            headers=origin_only,
            json={"action": "cancel", "expected_version": 1},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/harness_profiles/p1/capabilities/transfer_probe",
            headers=origin_only,
        ).status_code
        == 401
    )

    # Missing Origin on mutating endpoints returns 403 before auth
    assert client.post("/api/transfers/preview", json={}).status_code == 403

    # Pair to obtain cookie session, then verify missing/invalid CSRF returns 403
    code = (settings.data_dir / "runtime/pair-code").read_text()
    pair = client.post("/api/auth/pair", json={"code": code}, headers=origin_only)
    assert pair.status_code == 200

    for method, path, body in (
        (
            "POST",
            "/api/transfers/preview",
            {
                "operation": "copy_chat",
                "source_kind": "ide",
                "target_kind": "ide",
                "session_ids": ["chat-1"],
            },
        ),
        (
            "POST",
            "/api/transfers",
            {
                "preview_id": "p1",
                "preview_checksum": "abc",
                "idempotency_key": "k1",
                "mode": "full_import",
            },
        ),
        (
            "POST",
            "/api/transfers/t1/actions",
            {"action": "cancel", "expected_version": 1},
        ),
        (
            "POST",
            "/api/catalog/inspect_workspace",
            {"path": str(settings.data_dir)},
        ),
        ("DELETE", "/api/transfers/snapshots/snap-1", None),
    ):
        missing_csrf = client.request(method, path, headers=origin_only, json=body)
        assert missing_csrf.status_code == 403, f"{method} {path}: {missing_csrf.text}"
        assert missing_csrf.json()["code"] == "csrf_invalid"

        wrong_csrf = client.request(
            method,
            path,
            headers={**origin_only, "X-CSRF-Token": "wrong-token"},
            json=body,
        )
        assert wrong_csrf.status_code == 403
        assert wrong_csrf.json()["code"] == "csrf_invalid"


# ------------------------------------------------------------------ 2. Native Catalog & Sessions


def test_native_catalog_sessions_turns_and_cross_store_rejection(
    authenticated: tuple[TestClient, dict[str, str]],
    tmp_path: Path,
) -> None:
    client, headers = authenticated

    ws_main = tmp_path / "repo-alpha"
    ws_main.mkdir()
    ws_other = tmp_path / "repo-beta"
    ws_other.mkdir()

    # Create local IDE project & chat for ws_main
    proj_resp = client.post(
        "/api/projects",
        headers=headers,
        json={"name": "Repo Alpha", "workspace_path": str(ws_main)},
    )
    assert proj_resp.status_code == 201, proj_resp.text
    local_project_id = proj_resp.json()["id"]

    chat_resp = client.post(
        f"/api/projects/{local_project_id}/chats",
        headers=headers,
        json={"title": "IDE Chat"},
    )
    assert chat_resp.status_code == 201, chat_resp.text
    local_chat_id = chat_resp.json()["id"]

    # Create two harness profiles with distinct stores
    codex_profile = _create_profile(
        client,
        headers,
        name="Codex Primary",
        kind="codex",
        settings_dict={"codex_home": str(tmp_path / "codex-store")},
    )
    opencode_profile = _create_profile(
        client,
        headers,
        name="OpenCode Secondary",
        kind="opencode",
        settings_dict={"data_dir": str(tmp_path / "opencode-store")},
    )
    codex_id = codex_profile["id"]
    opencode_id = opencode_profile["id"]

    codex_adapter = _FakeCatalogAdapter("codex", str(tmp_path / "codex-store"))
    codex_adapter.seed_project("c-proj-1", "Repo Alpha", ws_main)
    codex_adapter.seed_session(
        "c-ses-1",
        title="Codex Native Thread",
        cwd=ws_main,
        project_id="c-proj-1",
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="m0",
                role="user",
                created_at=1000.0,
                parts=[CatalogMessagePart(type="text", text="Hello Codex")],
            ),
            CatalogMessage(
                ordinal=1,
                external_id="m1",
                role="assistant",
                created_at=1001.0,
                parts=[CatalogMessagePart(type="text", text="Hi from Codex")],
            ),
        ],
    )

    opencode_adapter = _FakeCatalogAdapter("opencode", str(tmp_path / "opencode-store"))
    opencode_adapter.seed_project("oc-proj-1", "Repo Beta", ws_other)
    opencode_adapter.seed_session(
        "oc-ses-1",
        title="OpenCode Exclusive Session",
        cwd=ws_other,
        project_id="oc-proj-1",
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="om0",
                role="user",
                created_at=1002.0,
                parts=[CatalogMessagePart(type="text", text="Private to OpenCode")],
            )
        ],
    )

    default_catalog_registry.register_override(codex_id, codex_adapter)
    default_catalog_registry.register_override(opencode_id, opencode_adapter)

    # 1. Unified "Все" project catalog deduplicates ws_main across IDE + Codex
    unified_projects = client.get("/api/catalog/projects")
    assert unified_projects.status_code == 200, unified_projects.text
    up_body = unified_projects.json()
    assert up_body["warnings"] == []
    by_local = {item["local_project_id"]: item for item in up_body["items"]}
    assert local_project_id in by_local
    alpha_sources = {s["source_kind"] for s in by_local[local_project_id]["sources"]}
    assert alpha_sources == {"ide", "codex"}
    assert len(up_body["items"]) == 2

    # 2. Workspace inspection & comparison
    inspect_resp = client.post(
        "/api/catalog/inspect_workspace",
        headers=headers,
        json={"path": str(ws_other), "source_path": str(ws_main)},
    )
    assert inspect_resp.status_code == 200, inspect_resp.text
    inspect_body = inspect_resp.json()
    assert inspect_body["inspection"]["exists"] is True
    assert inspect_body["comparison"]["same_directory"] is False
    assert inspect_body["comparison"]["source_inspection"]["matched_local_project_id"] == (
        local_project_id
    )

    # 3. Profile projects & sessions
    prof_projects = client.get(f"/api/harness_profiles/{codex_id}/projects")
    assert prof_projects.status_code == 200, prof_projects.text
    assert len(prof_projects.json()["items"]) == 1
    assert prof_projects.json()["items"][0]["external_project_id"] == "c-proj-1"

    codex_sessions = client.get(f"/api/harness_profiles/{codex_id}/sessions")
    assert codex_sessions.status_code == 200, codex_sessions.text
    assert [s["external_session_id"] for s in codex_sessions.json()["items"]] == ["c-ses-1"]

    # Index OpenCode sessions too so cross-store rejection is verified against indexed sessions
    oc_sessions = client.get(f"/api/harness_profiles/{opencode_id}/sessions")
    assert oc_sessions.status_code == 200, oc_sessions.text
    assert [s["external_session_id"] for s in oc_sessions.json()["items"]] == ["oc-ses-1"]

    # Unified sessions aggregates IDE + Codex + OpenCode
    all_sessions = client.get("/api/catalog/sessions")
    assert all_sessions.status_code == 200, all_sessions.text
    all_ids = {item["external_session_id"] for item in all_sessions.json()["items"]}
    assert {local_chat_id, "c-ses-1", "oc-ses-1"}.issubset(all_ids)

    # 4. Profile session messages
    msgs_resp = client.get(f"/api/harness_profiles/{codex_id}/sessions/c-ses-1/messages")
    assert msgs_resp.status_code == 200, msgs_resp.text
    msgs_body = msgs_resp.json()
    assert msgs_body["session_id"] == "c-ses-1"
    assert [m["role"] for m in msgs_body["items"]] == ["user", "assistant"]
    assert [m["text"] for m in msgs_body["items"]] == ["Hello Codex", "Hi from Codex"]

    # 5. Create native session -> send turn -> reconnect/poll turn
    created_sess = client.post(
        f"/api/harness_profiles/{codex_id}/sessions",
        headers=headers,
        json={"cwd": str(ws_main), "title": "Fresh Native Session", "project_id": "c-proj-1"},
    )
    assert created_sess.status_code == 201, created_sess.text
    new_sid = created_sess.json()["external_session_id"]
    assert created_sess.json()["title"] == "Fresh Native Session"

    turn_resp = client.post(
        f"/api/harness_profiles/{codex_id}/sessions/{new_sid}/turns",
        headers=headers,
        json={"text": "Run diagnostics", "model": "gpt-5-codex"},
    )
    assert turn_resp.status_code == 201, turn_resp.text
    turn_body = turn_resp.json()
    assert turn_body["status"] == "completed"
    assert turn_body["assistant_text"] == "Echo(gpt-5-codex): Run diagnostics"
    turn_id = turn_body["turn_id"]

    poll_resp = client.get(f"/api/harness_profiles/{codex_id}/sessions/{new_sid}/turns/{turn_id}")
    assert poll_resp.status_code == 200, poll_resp.text
    assert poll_resp.json() == turn_body

    # Wrong profile/session for turn lookup returns 404
    wrong_turn = client.get(
        f"/api/harness_profiles/{opencode_id}/sessions/{new_sid}/turns/{turn_id}"
    )
    assert wrong_turn.status_code == 404

    # 6. Cross-store rejection returns 403 (OpenCode session or IDE chat via Codex profile)
    cross_harness = client.get(f"/api/harness_profiles/{codex_id}/sessions/oc-ses-1/messages")
    assert cross_harness.status_code == 403, cross_harness.text
    assert cross_harness.json()["code"] == "session_store_mismatch"

    cross_ide = client.get(f"/api/harness_profiles/{codex_id}/sessions/{local_chat_id}/messages")
    assert cross_ide.status_code == 403, cross_ide.text
    assert cross_ide.json()["code"] == "session_store_mismatch"

    cross_turn = client.post(
        f"/api/harness_profiles/{codex_id}/sessions/oc-ses-1/turns",
        headers=headers,
        json={"text": "Attempt cross-store turn"},
    )
    assert cross_turn.status_code == 403, cross_turn.text
    assert cross_turn.json()["code"] == "session_store_mismatch"


# ------------------------------------------------------------ 3 & 4. Probe + Transfer Lifecycle


def test_transfer_capability_probe_and_full_http_lifecycle(
    authenticated: tuple[TestClient, dict[str, str]],
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = authenticated

    ws = tmp_path / "workspace"
    ws.mkdir()

    src_profile = _create_profile(
        client,
        headers,
        name="Source OpenCode",
        kind="opencode",
        settings_dict={"data_dir": str(tmp_path / "src-store")},
    )
    dst_profile = _create_profile(
        client,
        headers,
        name="Target OpenCode",
        kind="opencode",
        settings_dict={"data_dir": str(tmp_path / "dst-store")},
    )
    src_id = src_profile["id"]
    dst_id = dst_profile["id"]

    # Mock isolated adapter builder used by POST /capabilities/transfer_probe
    def fake_isolated_builder(
        kind: str, executable: str, workspace: Path, env: dict[str, str]
    ) -> HarnessCatalogAdapter:
        assert kind in ("codex", "opencode")
        return _FakeCatalogAdapter(
            "opencode" if kind == "opencode" else "codex",
            str(workspace),
            supports_full_import=True,
            supports_context_handoff=True,
        )

    monkeypatch.setattr(harness_capabilities, "_build_isolated_adapter", fake_isolated_builder)

    # Probe both profiles via HTTP and verify GET /capabilities returns transfer_capabilities
    for pid in (src_id, dst_id):
        probe_resp = client.post(
            f"/api/harness_profiles/{pid}/capabilities/transfer_probe",
            headers=headers,
        )
        assert probe_resp.status_code == 200, probe_resp.text
        probe_body = probe_resp.json()
        assert probe_body["status"] == "ok"
        assert probe_body["store_id"]
        assert probe_body["transfer_verified_at"] is not None
        assert probe_body["transfer_capabilities"]["list_sessions"] == "verified"
        assert probe_body["transfer_capabilities"]["read_history"] == "verified"
        assert probe_body["transfer_capabilities"]["import_with_roles"] == "verified"
        assert probe_body["transfer_capabilities"]["archive_session"] == "verified"
        assert probe_body["transfer_capabilities"]["restore_session"] == "verified"

        get_caps = client.get(f"/api/harness_profiles/{pid}/capabilities")
        assert get_caps.status_code == 200, get_caps.text
        assert get_caps.json() == probe_body

    # Wire live fake adapters for source and target stores
    src_adapter = _FakeCatalogAdapter("opencode", str(tmp_path / "src-store"))
    src_adapter.seed_project("src-proj-1", "Workspace", ws)
    src_adapter.seed_session(
        "src-ses-1",
        title="Refactor Plan",
        cwd=ws,
        project_id="src-proj-1",
        messages=[
            CatalogMessage(
                ordinal=0,
                external_id="sm0",
                role="user",
                created_at=2000.0,
                parts=[CatalogMessagePart(type="text", text="Let's refactor the parser.")],
            ),
            CatalogMessage(
                ordinal=1,
                external_id="sm1",
                role="assistant",
                created_at=2001.0,
                parts=[CatalogMessagePart(type="text", text="Agreed, starting with tokens.")],
            ),
        ],
    )
    dst_adapter = _FakeCatalogAdapter("opencode", str(tmp_path / "dst-store"))
    dst_adapter.seed_project("dst-proj-1", "Workspace", ws)

    default_catalog_registry.register_override(src_id, src_adapter)
    default_catalog_registry.register_override(dst_id, dst_adapter)

    # 1. Preview move_chat
    preview_resp = client.post(
        "/api/transfers/preview",
        headers=headers,
        json={
            "operation": "move_chat",
            "source_kind": "opencode",
            "source_profile_id": src_id,
            "target_kind": "opencode",
            "target_profile_id": dst_id,
            "source_cwd": str(ws),
            "target_workspace_path": str(ws),
            "session_ids": ["src-ses-1"],
            "requested_mode": "full_import",
        },
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    assert preview["blocked"] is False
    assert preview["archive_eligible"] is True
    assert preview["selected_mode"] == "full_import"
    assert len(preview["items"]) == 1
    snapshot_id = preview["items"][0]["snapshot_id"]
    assert snapshot_id

    # 2. Optional opt-in summarize endpoint with a provider connection
    conn_resp = client.post(
        "/api/connections",
        headers=headers,
        json={
            "name": "Local LLM",
            "provider_kind": "loopback",
            "base_url": "http://127.0.0.1:11434",
            "manual_models": ["summary-model"],
        },
    )
    assert conn_resp.status_code == 201, conn_resp.text
    conn_id = conn_resp.json()["id"]

    monkeypatch.setattr(
        HttpLLMAdapter,
        "run",
        lambda self, req: LLMResult(
            outcome=ExternalOutcome.SUCCEEDED,
            raw_text="Parser refactor agreed; tokenizer step next.",
            validated_result=None,
            decision=None,
        ),
    )
    summary_resp = client.post(
        "/api/transfers/summarize",
        headers=headers,
        json={
            "preview_id": preview["preview_id"],
            "session_id": "src-ses-1",
            "provider_profile_id": conn_id,
            "model": "summary-model",
        },
    )
    assert summary_resp.status_code == 200, summary_resp.text
    assert summary_resp.json()["summary_text"] == "Parser refactor agreed; tokenizer step next."
    assert summary_resp.json()["char_count"] == len(summary_resp.json()["summary_text"])

    # 3. Create transfer job + idempotent replay + idempotency mismatch 409
    create_payload = {
        "preview_id": preview["preview_id"],
        "preview_checksum": preview["checksum"],
        "idempotency_key": "idem-move-001",
        "mode": "full_import",
    }
    create_resp = client.post("/api/transfers", headers=headers, json=create_payload)
    assert create_resp.status_code == 201, create_resp.text
    job = create_resp.json()
    job_id = job["id"]
    assert job["state"] == "queued"
    assert job["total_items"] == 1

    replay_resp = client.post("/api/transfers", headers=headers, json=create_payload)
    assert replay_resp.status_code == 201, replay_resp.text
    assert replay_resp.json()["id"] == job_id

    mismatch_resp = client.post(
        "/api/transfers",
        headers=headers,
        json={**create_payload, "mode": "context_handoff"},
    )
    assert mismatch_resp.status_code == 409, mismatch_resp.text
    assert mismatch_resp.json()["code"] == "idempotency_conflict"

    # 4. Run background worker claim + dispatch
    app: Any = client.app
    session_factory = app.state.session_factory
    claim = claim_transfer_job(session_factory, "api-test-worker")
    assert claim is not None and claim.job_id == job_id
    dispatch_transfer_once(session_factory, settings.data_dir, claim)

    # 5. GET /api/transfers & GET /api/transfers/{id}
    list_resp = client.get("/api/transfers")
    assert list_resp.status_code == 200, list_resp.text
    listed = list_resp.json()
    assert len(listed) == 1
    assert listed[0]["id"] == job_id
    assert listed[0]["state"] == "awaiting_archive_confirmation"

    detail_resp = client.get(f"/api/transfers/{job_id}")
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["state"] == "awaiting_archive_confirmation"
    assert detail["verified_items"] == 1
    assert detail["items"][0]["target_session_id"] is not None
    assert src_adapter.sessions["src-ses-1"].session.archived is False
    current_version = detail["state_version"]

    # 6. confirm_archive rejects stale expected_version with 409
    stale_archive = client.post(
        f"/api/transfers/{job_id}/actions",
        headers=headers,
        json={"action": "confirm_archive", "expected_version": current_version + 99},
    )
    assert stale_archive.status_code == 409, stale_archive.text
    assert stale_archive.json()["code"] == "version_conflict"

    # Valid confirm_archive archives original and marks job completed
    archive_resp = client.post(
        f"/api/transfers/{job_id}/actions",
        headers=headers,
        json={"action": "confirm_archive", "expected_version": current_version},
    )
    assert archive_resp.status_code == 200, archive_resp.text
    archived_job = archive_resp.json()
    assert archived_job["state"] == "completed"
    assert archived_job["items"][0]["archive_state"] == "archived"
    assert src_adapter.sessions["src-ses-1"].session.archived is True

    # 7. restore_originals unarchives original
    restore_resp = client.post(
        f"/api/transfers/{job_id}/actions",
        headers=headers,
        json={
            "action": "restore_originals",
            "expected_version": archived_job["state_version"],
        },
    )
    assert restore_resp.status_code == 200, restore_resp.text
    restored_job = restore_resp.json()
    assert restored_job["state"] == "restored"
    assert restored_job["items"][0]["archive_state"] == "restored"
    assert src_adapter.sessions["src-ses-1"].session.archived is False

    # 8. GET and DELETE saved snapshot
    snap_get = client.get(f"/api/transfers/snapshots/{snapshot_id}")
    assert snap_get.status_code == 200, snap_get.text
    snap_body = snap_get.json()
    assert snap_body["id"] == snapshot_id
    assert snap_body["transcript"]["title"] == "Refactor Plan"
    assert len(snap_body["transcript"]["messages"]) == 2

    snap_del = client.delete(f"/api/transfers/snapshots/{snapshot_id}", headers=headers)
    assert snap_del.status_code == 200, snap_del.text
    del_body = snap_del.json()
    assert del_body["snapshot_id"] == snapshot_id
    assert del_body["deleted"] is True
    assert del_body["deleted_at"] > 0

    snap_after = client.get(f"/api/transfers/snapshots/{snapshot_id}")
    assert snap_after.status_code == 404, snap_after.text
    assert snap_after.json()["code"] == "snapshot_not_found"
