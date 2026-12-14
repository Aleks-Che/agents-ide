"""Unit tests for Harness Catalog & History Adapters and Transfer Capabilities."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters import catalog as catalog_mod
from agents_ide.adapters.catalog import (
    AgentsIdeCatalogAdapter,
    CatalogAdapterRegistry,
    CatalogConflictError,
    CatalogImportMessage,
    CatalogUnsupportedError,
    CodexCatalogAdapter,
    OpenCodeCatalogAdapter,
    compute_store_id,
)
from agents_ide.domain.common import new_id
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    Base,
    HarnessProfile,
    PipelineBinding,
    PipelineTemplate,
    PipelineVersion,
    Run,
)
from agents_ide.services import harness_capabilities as hc


@pytest.fixture
def sqlite_factory(tmp_path: Path) -> Callable[[], Session]:
    db_path = tmp_path / "ide_catalog.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


# ----------------------------------------------------------------------------- Fake Codex JSON-RPC


class FakeCodexStream:
    """In-memory JSON-RPC transport implementing the CodexStream interface."""

    def __init__(self, handler: Callable[[dict[str, Any], FakeCodexStream], None]) -> None:
        self._handler = handler
        self.queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.lock = threading.RLock()
        self.closed = False
        self.initialized = False
        self._seq = 0
        self.sent: list[dict[str, Any]] = []

    def is_alive(self) -> bool:
        return not self.closed

    def next_id(self) -> int:
        self._seq += 1
        return self._seq

    def send(self, message: dict[str, Any]) -> None:
        if self.closed:
            raise OSError("Closed")
        self.sent.append(message)
        self._handler(message, self)

    def push(self, message: dict[str, Any]) -> None:
        self.queue.put(message)

    def receive(self, timeout: float) -> dict[str, Any]:
        msg = self.queue.get(timeout=timeout)
        if msg is None:
            raise OSError("Closed")
        return msg

    def close(self) -> None:
        self.closed = True


class MockCodexServerState:
    """Stateful fake Codex App Server honoring Stage 0 protocol quirks."""

    def __init__(
        self,
        *,
        support_experimental_projects: bool = True,
        require_experimental_flag: bool = True,
    ) -> None:
        self.support_experimental_projects = support_experimental_projects
        self.require_experimental_flag = require_experimental_flag
        self.connections: list[FakeCodexStream] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.projects: dict[str, dict[str, Any]] = {}
        self.threads: dict[str, dict[str, Any]] = {}
        self.turns: dict[str, list[dict[str, Any]]] = {}
        self.injected: dict[str, list[dict[str, Any]]] = {}
        self._seq = 0

    def open_stream(self, argv: list[str], cwd: str, env: dict[str, str]) -> Any:
        state = self
        exp_enabled = False

        def handle(msg: dict[str, Any], stream: FakeCodexStream) -> None:
            nonlocal exp_enabled
            method = msg.get("method")
            if not isinstance(method, str):
                return
            params = msg.get("params") or {}
            state.requests.append((method, dict(params)))
            rid = msg.get("id")
            if rid is None:
                return

            if method == "initialize":
                caps = params.get("capabilities") or {}
                exp_enabled = bool(caps.get("experimentalApi"))
                stream.push(
                    {
                        "id": rid,
                        "result": {
                            "serverInfo": {"version": "0.177.4"},
                            "codexHome": env.get("CODEX_HOME"),
                        },
                    }
                )
                return

            if method == "project/list":
                if not state.support_experimental_projects or (
                    state.require_experimental_flag and not exp_enabled
                ):
                    stream.push(
                        {
                            "id": rid,
                            "error": {
                                "code": -32600,
                                "message": "project/list requires experimentalApi capability",
                            },
                        }
                    )
                    return
                items = list(state.projects.values())
                stream.push({"id": rid, "result": {"data": items, "nextCursor": None}})
                return

            if method == "project/create":
                if not state.support_experimental_projects or (
                    state.require_experimental_flag and not exp_enabled
                ):
                    stream.push(
                        {
                            "id": rid,
                            "error": {
                                "code": -32600,
                                "message": "project/create requires experimentalApi capability",
                            },
                        }
                    )
                    return
                state._seq += 1
                pid = f"proj_{state._seq}"
                proj = {
                    "id": pid,
                    "name": params["name"],
                    "roots": params.get("roots", []),
                    "recencyAt": None,
                }
                state.projects[pid] = proj
                stream.push({"id": rid, "result": {"project": proj}})
                return

            if method == "thread/start":
                state._seq += 1
                tid = f"thr_{state._seq}"
                thread = {
                    "id": tid,
                    "cwd": params.get("cwd"),
                    "projectId": params.get("projectId"),
                    "source": "vscode",  # Stage 0 quirk: app-server threads get source="vscode"
                    "name": None,
                    "archived": False,
                    "hasRealTurn": False,
                    "createdAt": int(time.time()),
                    "updatedAt": int(time.time()),
                    "status": {"type": "idle"},
                }
                state.threads[tid] = thread
                state.turns[tid] = []
                state.injected[tid] = []
                stream.push({"id": rid, "result": {"thread": dict(thread)}})
                return

            if method == "thread/name/set":
                tid = params["threadId"]
                state.threads[tid]["name"] = params["name"]
                stream.push({"id": rid, "result": {}})
                return

            if method == "thread/list":
                # Stage 0 quirk: sourceKinds=["appServer"] misses vscode-tagged threads
                source_kinds = params.get("sourceKinds")
                archived_filter = params.get("archived")
                cwd_filter = params.get("cwd")
                parent_filter = params.get("parentThreadId")
                attached_filter = params.get("attachedToThreadId")
                ancestor_filter = params.get("ancestorThreadId")

                matched: list[dict[str, Any]] = []
                for t in state.threads.values():
                    # Inject-only threads without a real turn are hidden from active thread/list
                    if not t.get("hasRealTurn", True) and not t.get("archived"):
                        continue
                    if source_kinds is not None and t.get("source") not in source_kinds:
                        continue
                    if archived_filter is not None and bool(t.get("archived")) != bool(
                        archived_filter
                    ):
                        continue
                    if cwd_filter is not None and t.get("cwd") != cwd_filter:
                        continue
                    if parent_filter is not None and t.get("parentThreadId") != parent_filter:
                        continue
                    if (
                        attached_filter is not None
                        and t.get("attachedToThreadId") != attached_filter
                    ):
                        continue
                    if ancestor_filter is not None and t.get("ancestorThreadId") != ancestor_filter:
                        continue
                    matched.append(dict(t))

                start = int(params.get("cursor") or 0)
                limit = int(params.get("limit") or 50)
                page = matched[start : start + limit]
                nxt = str(start + limit) if start + limit < len(matched) else None
                stream.push({"id": rid, "result": {"data": page, "nextCursor": nxt}})
                return

            if method == "thread/read":
                tid = params["threadId"]
                t = state.threads.get(tid)
                if t is None:
                    stream.push(
                        {"id": rid, "error": {"code": -32600, "message": "thread not found"}}
                    )
                    return
                body = dict(t)
                if params.get("includeTurns"):
                    body["turns"] = list(state.turns.get(tid, []))
                stream.push({"id": rid, "result": {"thread": body}})
                return

            if method == "thread/turns/list":
                tid = params["threadId"]
                if tid not in state.threads:
                    stream.push(
                        {"id": rid, "error": {"code": -32600, "message": "thread not found"}}
                    )
                    return
                all_turns = state.turns.get(tid, [])
                start = int(params.get("cursor") or 0)
                limit = int(params.get("limit") or 100)
                page = all_turns[start : start + limit]
                nxt = str(start + limit) if start + limit < len(all_turns) else None
                stream.push({"id": rid, "result": {"data": page, "nextCursor": nxt}})
                return

            if method == "thread/inject_items":
                tid = params["threadId"]
                if tid not in state.threads:
                    stream.push(
                        {"id": rid, "error": {"code": -32600, "message": "thread not found"}}
                    )
                    return
                state.injected[tid].extend(params.get("items", []))
                stream.push({"id": rid, "result": {}})
                return

            if method == "thread/resume":
                tid = params["threadId"]
                if tid not in state.threads:
                    stream.push(
                        {"id": rid, "error": {"code": -32600, "message": "thread not found"}}
                    )
                    return
                stream.push({"id": rid, "result": {"thread": dict(state.threads[tid])}})
                return

            if method == "thread/archive":
                tid = params["threadId"]
                if tid not in state.threads:
                    stream.push(
                        {"id": rid, "error": {"code": -32600, "message": "thread not found"}}
                    )
                    return
                state.threads[tid]["archived"] = True
                stream.push({"id": rid, "result": {}})
                return

            if method == "thread/unarchive":
                tid = params["threadId"]
                if tid not in state.threads:
                    stream.push(
                        {"id": rid, "error": {"code": -32600, "message": "thread not found"}}
                    )
                    return
                state.threads[tid]["archived"] = False
                stream.push({"id": rid, "result": {}})
                return

            stream.push(
                {"id": rid, "error": {"code": -32601, "message": f"Unknown method {method}"}}
            )

        stream = FakeCodexStream(handle)
        self.connections.append(stream)
        return stream


# ----------------------------------------------------------------------------- Fake OpenCode HTTP


class MockOpenCodeServer:
    """Stateful httpx.MockTransport emulating OpenCode v2.3.0 /api/* quirks."""

    def __init__(self, *, v2: bool = True, break_import_readback: bool = False) -> None:
        self.v2 = v2
        self.break_import_readback = break_import_readback
        self.requests: list[tuple[str, str, dict[str, list[str]], Any]] = []
        self.projects: list[dict[str, Any]] = []
        self.sessions: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.inbox: dict[str, list[dict[str, Any]]] = {}
        self._seq = 0
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        parsed = urlsplit(str(request.url))
        qs = parse_qs(parsed.query)
        body: Any = None
        if request.content:
            body = json.loads(request.content.decode("utf-8"))
        self.requests.append((request.method, parsed.path, qs, body))

        if parsed.path == "/api/info":
            if not self.v2:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json={"version": "2.3.0"})

        if parsed.path == "/global/health":
            return httpx.Response(200, json={"healthy": True, "version": "1.9.0"})

        if parsed.path == "/api/project" and request.method == "GET":
            return httpx.Response(200, json={"data": list(self.projects), "cursor": {"next": None}})

        if parsed.path == "/api/session" and request.method == "GET":
            archived_vals = qs.get("archived")
            dir_vals = qs.get("directory")
            parent_vals = qs.get("parentID")
            matched = []
            for s in self.sessions.values():
                is_arch = bool((s.get("time") or {}).get("archived"))
                # OpenCode quirk: omitting archived returns BOTH!
                if archived_vals is not None:
                    want = archived_vals[0].lower() == "true"
                    if is_arch != want:
                        continue
                if dir_vals is not None:
                    sdir = (s.get("location") or {}).get("directory")
                    if sdir != dir_vals[0]:
                        continue
                if parent_vals is not None and s.get("parentID") != parent_vals[0]:
                    continue
                matched.append(s)
            start = int(qs["cursor"][0]) if "cursor" in qs else 0
            limit = int(qs["limit"][0]) if "limit" in qs else 50
            page = matched[start : start + limit]
            nxt = str(start + limit) if start + limit < len(matched) else None
            return httpx.Response(200, json={"data": page, "cursor": {"next": nxt}})

        if parsed.path == "/api/session" and request.method == "POST":
            self._seq += 1
            sid = f"ses_created_{self._seq}"
            now_ms = int(time.time() * 1000)
            sess: dict[str, Any] = {
                "id": sid,
                "projectID": "proj_oc",
                "title": body.get("title", sid),
                "location": body.get("location", {}),
                "time": {"created": now_ms, "updated": now_ms, "archived": None},
                "metadata": {},
            }
            if body.get("parentID"):
                sess["parentID"] = body["parentID"]
            self.sessions[sid] = sess
            self.messages[sid] = []
            self.inbox[sid] = []
            return httpx.Response(200, json={"data": sess})

        if parsed.path == "/api/experimental/session/import" and request.method == "POST":
            info = body["info"]
            sid = info["id"]
            if sid in self.sessions:
                return httpx.Response(409, json={"error": "ConflictError"})
            sess = {
                **info,
                "location": body.get("location") or info.get("location") or {},
                "time": {**(info.get("time") or {}), "archived": None},
            }
            self.sessions[sid] = sess
            if self.break_import_readback:
                self.messages[sid] = []
            else:
                self.messages[sid] = list(body.get("messages", []))
            self.inbox[sid] = []
            return httpx.Response(200, json={"data": sess})

        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "session"]:
            sid = parts[2]
            if request.method == "GET":
                s = self.sessions.get(sid)
                if s is None:
                    return httpx.Response(404, json={"error": "not found"})
                return httpx.Response(200, json={"data": s})
            if request.method == "PATCH":
                s = self.sessions.get(sid)
                if s is None:
                    return httpx.Response(404, json={"error": "not found"})
                s.setdefault("time", {})["archived"] = (
                    int(time.time() * 1000) if body.get("archived") else None
                )
                return httpx.Response(204)

        if len(parts) == 4 and parts[:2] == ["api", "session"] and parts[3] == "message":
            sid = parts[2]
            if sid not in self.sessions:
                return httpx.Response(404, json={"error": "not found"})
            # Stage 0 quirk: sending both order and cursor returns 400 InvalidCursorError!
            if "cursor" in qs and "order" in qs:
                return httpx.Response(400, json={"error": "InvalidCursorError"})
            all_msgs = self.messages.get(sid, [])
            start = int(qs["cursor"][0]) if "cursor" in qs else 0
            limit = int(qs["limit"][0]) if "limit" in qs else 100
            page = all_msgs[start : start + limit]
            nxt = str(start + limit) if start + limit < len(all_msgs) else None
            return httpx.Response(200, json={"data": page, "cursor": {"next": nxt}})

        if len(parts) == 4 and parts[:2] == ["api", "session"] and parts[3] == "synthetic":
            sid = parts[2]
            if sid not in self.sessions:
                return httpx.Response(404, json={"error": "not found"})
            self.inbox.setdefault(sid, []).append(body)
            return httpx.Response(200, json={"data": {"queued": True}})

        if len(parts) == 4 and parts[:2] == ["api", "session"] and parts[3] == "inbox":
            sid = parts[2]
            if sid not in self.sessions:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json={"data": list(self.inbox.get(sid, []))})

        if len(parts) == 4 and parts[:2] == ["api", "session"] and parts[3] == "prompt":
            sid = parts[2]
            if sid not in self.sessions:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json={"data": {"id": "turn_oc_1"}})

        return httpx.Response(404, json={"error": "unhandled"})


# ------------------------------------------------------------------ Tests: store_id & registry


def test_compute_store_id_deterministic_across_equivalent_paths(tmp_path: Path) -> None:
    codex_dir = tmp_path / "CodexHome"
    codex_dir.mkdir()
    id_a = compute_store_id("codex", home_dir=str(codex_dir))
    id_b = compute_store_id("codex", home_dir=str(codex_dir) + "/.")
    assert id_a == id_b
    assert id_a.startswith("codex:")

    oc_a = compute_store_id("opencode", server_url="http://127.0.0.1:4096/")
    oc_b = compute_store_id("opencode", server_url="HTTP://127.0.0.1:4096")
    assert oc_a == oc_b
    assert oc_a.startswith("opencode:")


def test_catalog_adapter_registry_overrides(
    sqlite_factory: Callable[[], Session], tmp_path: Path
) -> None:
    registry = CatalogAdapterRegistry()
    ide_adapter = registry.get("ide", session_factory=sqlite_factory, data_dir=tmp_path)
    assert isinstance(ide_adapter, AgentsIdeCatalogAdapter)

    profile = HarnessProfile(
        id="hp_test_1",
        name="Codex Local",
        harness_kind="codex",
        executable_path=sys.executable,
        settings_json="{}",
    )
    built = registry.get(profile)
    assert isinstance(built, CodexCatalogAdapter)

    sentinel = AgentsIdeCatalogAdapter(sqlite_factory, tmp_path)
    registry.register_override("hp_test_1", sentinel)
    assert registry.get(profile) is sentinel
    registry.clear_overrides()
    assert isinstance(registry.get(profile), CodexCatalogAdapter)


# ------------------------------------------------------------------ Tests: AgentsIdeCatalogAdapter


def test_ide_adapter_pagination_monotonic_import_and_verification(
    sqlite_factory: Callable[[], Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    adapter = AgentsIdeCatalogAdapter(sqlite_factory, tmp_path / "data")

    proj = adapter.create_project("Demo IDE", [str(ws)], idempotency_key="k1")
    assert proj is not None
    # Idempotent reuse on same workspace directory
    proj_again = adapter.create_project("Demo IDE 2", [str(ws)], idempotency_key="k2")
    assert proj_again is not None
    assert proj_again.external_project_id == proj.external_project_id

    projects_page = adapter.list_projects(limit=10)
    assert len(projects_page.items) == 1
    assert projects_page.items[0].external_project_id == proj.external_project_id

    # Freeze utc_now() to simulate Windows coarse clock ticks during bulk import of >200 messages!
    monkeypatch.setattr(catalog_mod, "utc_now", lambda: 1765000000.0)
    import_msgs = [
        CatalogImportMessage(
            role="user" if idx % 2 == 0 else "assistant",
            text=f"Message #{idx:03d}\r\nLine2",
        )
        for idx in range(235)
    ]

    res1 = adapter.import_transcript(
        cwd=str(ws),
        title="Shared Title",
        messages=import_msgs,
        marker="marker-ide-001",
    )
    assert res1.target_title == "Shared Title"
    assert res1.visible_in_target_client is True

    # Duplicate title suffixing handles uq_chats_project_title
    res2 = adapter.import_transcript(
        cwd=str(ws),
        title="Shared Title",
        messages=import_msgs[:2],
        marker="marker-ide-002",
        conflict_resolution="suffix",
    )
    res3 = adapter.import_transcript(
        cwd=str(ws),
        title="Shared Title",
        messages=import_msgs[:2],
        marker="marker-ide-003",
        conflict_resolution="suffix",
    )
    assert res2.target_title == "Shared Title (копия)"
    assert res3.target_title == "Shared Title (копия 2)"

    with pytest.raises(CatalogConflictError):
        adapter.import_transcript(
            cwd=str(ws),
            title="Shared Title",
            messages=import_msgs[:1],
            marker="marker-ide-err",
            conflict_resolution="error",
        )

    # Paginated reading (>200 messages) preserves exact monotonic order!
    page1 = adapter.list_messages(res1.target_session_id, limit=100)
    assert len(page1.items) == 100 and page1.has_more is True and page1.next_cursor is not None
    page2 = adapter.list_messages(res1.target_session_id, cursor=page1.next_cursor, limit=100)
    assert len(page2.items) == 100 and page2.has_more is True
    page3 = adapter.list_messages(res1.target_session_id, cursor=page2.next_cursor, limit=100)
    assert len(page3.items) == 35 and page3.has_more is False

    sess, all_msgs, excluded = adapter.read_all_messages(res1.target_session_id)
    assert sess.external_session_id == res1.target_session_id
    assert excluded == []
    assert len(all_msgs) == 235
    assert [m.ordinal for m in all_msgs] == list(range(235))
    assert [m.text for m in all_msgs] == [m.text for m in import_msgs]
    assert [m.role for m in all_msgs] == [m.role for m in import_msgs]

    # Separate-connection verification checks CRLF/LF equivalence and committed data
    expected_lf = [
        CatalogImportMessage(role=m.role, text=m.text.replace("\r\n", "\n")) for m in import_msgs
    ]
    ver = adapter.verify_session(
        session_id=res1.target_session_id,
        expected_cwd=str(ws),
        expected_messages=expected_lf,
        mode="full_import",
    )
    assert ver.passed is True
    assert ver.checked_via_separate_connection is True
    assert ver.visible_in_listing is True
    assert ver.actual_count == 235

    found = adapter.find_by_marker(marker="marker-ide-001")
    assert found is not None and found.external_session_id == res1.target_session_id


def test_ide_adapter_activity_and_versioned_archive(
    sqlite_factory: Callable[[], Session],
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_act"
    ws.mkdir()
    adapter = AgentsIdeCatalogAdapter(sqlite_factory, tmp_path / "data")
    proj = adapter.create_project("Activity Proj", [str(ws)], idempotency_key="k-act")
    assert proj is not None and proj.external_project_id is not None
    chat = adapter.create_session(
        cwd=str(ws), title="Active Chat", project_id=proj.external_project_id
    )

    assert adapter.check_activity(chat.external_session_id).active is False

    # Insert an active waiting_input Run bound to this chat
    with sqlite_factory() as db:
        tmpl = PipelineTemplate(id=new_id(), name="T", schema_version="1.0.0")
        db.add(tmpl)
        ver = PipelineVersion(
            id=new_id(),
            template_id=tmpl.id,
            version_number=1,
            schema_version="1.0.0",
            graph_json="{}",
            execution_hash="a" * 64,
            policy_hash="b" * 64,
        )
        db.add(ver)
        binding = PipelineBinding(
            id=new_id(),
            version_id=ver.id,
            project_id=proj.external_project_id,
            name="B",
        )
        db.add(binding)
        run = Run(
            id=new_id(),
            idempotency_key="run-idem-1",
            project_id=proj.external_project_id,
            chat_id=chat.external_session_id,
            pipeline_version_id=ver.id,
            binding_id=binding.id,
            state="waiting_input",
            schema_version="1.0.0",
            execution_hash="a" * 64,
            policy_hash="b" * 64,
            snapshot_json="{}",
            resolved_settings_json="{}",
        )
        db.add(run)
        db.commit()
        run_id = run.id

    act = adapter.check_activity(chat.external_session_id)
    assert act.active is True
    assert act.has_open_approval is True
    assert act.known is True

    # Archiving fails while active run exists
    with pytest.raises(AppError) as exc_active:
        adapter.archive_session(chat.external_session_id, expected_version=chat.version)
    assert exc_active.value.code == "chat_has_active_runs"

    # Mark run completed
    with sqlite_factory() as db:
        run_row = db.get(Run, run_id)
        assert run_row is not None
        run_row.state = "completed"
        db.commit()

    assert adapter.check_activity(chat.external_session_id).active is False

    # Stale version rejected
    with pytest.raises(AppError) as exc_ver:
        adapter.archive_session(chat.external_session_id, expected_version=999)
    assert exc_ver.value.code == "version_conflict"

    # Valid version archive & unarchive
    arch = adapter.archive_session(chat.external_session_id, expected_version=chat.version)
    assert arch["archived"] is True
    active_ids = [
        s.external_session_id for s in adapter.list_sessions(cwd=str(ws), archived=False).items
    ]
    archived_ids = [
        s.external_session_id for s in adapter.list_sessions(cwd=str(ws), archived=True).items
    ]
    assert chat.external_session_id not in active_ids
    assert chat.external_session_id in archived_ids

    restored = adapter.unarchive_session(chat.external_session_id)
    assert restored["archived"] is False
    active_after = [
        s.external_session_id for s in adapter.list_sessions(cwd=str(ws), archived=False).items
    ]
    assert chat.external_session_id in active_after


# ------------------------------------------------------------------ Tests: CodexCatalogAdapter


def test_codex_adapter_projects_fallback_pagination_and_quirks(tmp_path: Path) -> None:
    ws = tmp_path / "codex_ws"
    ws.mkdir()
    state = MockCodexServerState(support_experimental_projects=True)
    adapter = CodexCatalogAdapter(
        sys.executable,
        codex_home=str(tmp_path / "codex_home"),
        workspace_path=str(ws),
        stream_factory=state.open_stream,
    )
    try:
        # experimentalApi=true sent during initialize -> project/create & project/list work
        proj = adapter.create_project("Codex Proj", [str(ws)], idempotency_key="idem-p1")
        assert proj is not None and proj.name == "Codex Proj"
        init_calls = [p for m, p in state.requests if m == "initialize"]
        assert init_calls[0]["capabilities"] == {"experimentalApi": True}
        assert len(adapter.list_projects().items) == 1

        # Create thread & populate 3 turns (including tool execution to exclude!)
        sess = adapter.create_session(
            cwd=str(ws), title="Main Thread", project_id=proj.external_project_id
        )
        tid = sess.external_session_id
        state.threads[tid]["hasRealTurn"] = True
        state.turns[tid] = [
            {
                "id": "turn_1",
                "status": "completed",
                "items": [
                    {
                        "id": "u1",
                        "type": "userMessage",
                        "content": [{"type": "text", "text": "Hello"}],
                    },
                    {"id": "tool1", "type": "commandExecution", "command": "ls"},
                    {"id": "a1", "type": "agentMessage", "text": "Hi there"},
                ],
            },
            {
                "id": "turn_2",
                "status": "completed",
                "items": [
                    {
                        "id": "u2",
                        "type": "userMessage",
                        "content": [{"type": "text", "text": "Next"}],
                    },
                    {"id": "a2", "type": "agentMessage", "text": "Done"},
                ],
            },
        ]

        # thread/list MUST NOT pass sourceKinds=["appServer"] (threads have source="vscode")
        listed = adapter.list_sessions(cwd=str(ws), archived=False)
        assert [s.external_session_id for s in listed.items] == [tid]
        list_calls = [p for m, p in state.requests if m == "thread/list"]
        assert all("sourceKinds" not in p for p in list_calls)
        assert list_calls[-1]["archived"] is False

        # Multi-page thread/turns/list + tool exclusion
        p1 = adapter.list_messages(tid, limit=1)
        assert len(p1.items) == 2 and p1.has_more is True
        _, all_msgs, excluded = adapter.read_all_messages(tid)
        assert [(m.role, m.text) for m in all_msgs] == [
            ("user", "Hello"),
            ("assistant", "Hi there"),
            ("user", "Next"),
            ("assistant", "Done"),
        ]
        assert len(excluded) == 1 and excluded[0]["type"] == "commandExecution"

        # full_import is ALWAYS unsupported for Codex (model-only inject_items)
        with pytest.raises(CatalogUnsupportedError):
            adapter.import_transcript(
                cwd=str(ws),
                title="No Go",
                messages=[CatalogImportMessage(role="user", text="hi")],
                marker="m-nogo",
            )

        # context_handoff via thread/inject_items + separate-connection verification
        handoff_sess = adapter.create_session(cwd=str(ws), title="Handoff Target")
        inj = adapter.inject_context(
            session_id=handoff_sess.external_session_id,
            context_text="Summary context",
            description="Handoff",
            messages=[
                CatalogImportMessage(role="user", text="Q1"),
                CatalogImportMessage(role="assistant", text="A1"),
            ],
        )
        assert inj["model_only"] is True
        assert inj["visible_in_ui_history"] is False
        assert len(state.injected[handoff_sess.external_session_id]) == 3
        assert (
            state.injected[handoff_sess.external_session_id][2]["content"][0]["type"]
            == "output_text"
        )

        conns_before = len(state.connections)
        ver = adapter.verify_session(
            session_id=handoff_sess.external_session_id,
            expected_cwd=str(ws),
            expected_messages=[CatalogImportMessage(role="user", text="Summary context")],
            mode="context_handoff",
        )
        assert ver.passed is True
        assert ver.checked_via_separate_connection is True
        assert ver.visible_in_listing is False  # Stage 0 quirk accurately reported
        assert len(state.connections) == conns_before + 1

        # Dependent children & partial cascade coverage
        child_id = "thr_attached_child"
        state.threads[child_id] = {
            "id": child_id,
            "cwd": str(ws),
            "source": "vscode",
            "attachedToThreadId": tid,
            "archived": False,
            "hasRealTurn": True,
        }
        children, complete = adapter.list_dependent_children(tid)
        assert children == [child_id]
        assert complete is False  # subAgentThreadSpawn cascade unverified!

        # Archive & unarchive
        arch = adapter.archive_session(tid)
        assert arch["archived"] is True and arch["cascade_coverage"] == "partial"
        assert tid in [s.external_session_id for s in adapter.list_sessions(archived=True).items]
        unarch = adapter.unarchive_session(tid)
        assert unarch["archived"] is False
        assert tid in [s.external_session_id for s in adapter.list_sessions(archived=False).items]
    finally:
        adapter.close()


def test_codex_adapter_project_list_falls_back_to_cwd(tmp_path: Path) -> None:
    ws = tmp_path / "fallback_ws"
    ws.mkdir()
    state = MockCodexServerState(support_experimental_projects=False)
    state.threads["thr_existing"] = {
        "id": "thr_existing",
        "cwd": str(ws),
        "source": "cli",
        "name": "Existing",
        "archived": False,
        "hasRealTurn": True,
    }
    adapter = CodexCatalogAdapter(
        sys.executable,
        codex_home=str(tmp_path / "codex_home"),
        workspace_path=str(ws),
        stream_factory=state.open_stream,
    )
    try:
        page = adapter.list_projects()
        assert len(page.items) == 1
        assert page.items[0].external_project_id is None
        assert page.items[0].metadata["derived_from_cwd"] is True
        assert Path(page.items[0].canonical_path).resolve() == ws.resolve()
        assert adapter.create_project("Empty", [str(ws)], "k") is None
    finally:
        adapter.close()


# ------------------------------------------------------------------ Tests: OpenCodeCatalogAdapter


def test_opencode_adapter_v2_quirks_import_synthetic_archive_and_verify(tmp_path: Path) -> None:
    ws = tmp_path / "oc_ws"
    ws.mkdir()
    mock_srv = MockOpenCodeServer(v2=True)
    mock_srv.projects.append({"id": "proj_1", "name": "OC Proj", "worktree": str(ws)})
    adapter = OpenCodeCatalogAdapter(
        base_url="http://127.0.0.1:4096",
        username="opencode",
        password="secret",
        workspace_path=str(ws),
        transport=mock_srv.transport,
    )
    try:
        projs = adapter.list_projects()
        assert len(projs.items) == 1 and projs.items[0].external_project_id == "proj_1"

        # Import transcript generates fresh ses_* / msg_* IDs + embeds marker metadata
        msgs = [
            CatalogImportMessage(role="user", text="Hello OpenCode\r\n```py\nprint(1)\n```"),
            CatalogImportMessage(role="assistant", text="Ответ 🚀"),
            CatalogImportMessage(role="note", text="System note"),
        ]
        imp1 = adapter.import_transcript(
            cwd=str(ws),
            title="Imported Chat",
            messages=msgs,
            marker="marker-oc-111",
        )
        imp2 = adapter.import_transcript(
            cwd=str(ws),
            title="Imported Chat",
            messages=msgs,
            marker="marker-oc-222",
        )
        assert imp1.target_session_id.startswith("ses_")
        assert imp1.target_session_id != imp2.target_session_id
        stored_msgs = mock_srv.messages[imp1.target_session_id]
        assert all(m["id"].startswith("msg_") for m in stored_msgs)
        assert (
            mock_srv.sessions[imp1.target_session_id]["metadata"]["agents_ide_marker"]
            == "marker-oc-111"
        )

        # Inject idle marker & tool part to verify filtering + multi-page message cursor quirk
        mock_srv.messages[imp1.target_session_id].insert(1, {"id": "idle_1", "type": "idle"})
        mock_srv.messages[imp1.target_session_id][2]["content"].append(
            {"type": "tool", "tool": "bash", "output": "secret"}
        )

        # Paginate messages with limit=2: page 1 sends order=asc, page 2 MUST OMIT order!
        mock_srv.requests.clear()
        p1 = adapter.list_messages(imp1.target_session_id, limit=2)
        assert p1.has_more is True and p1.next_cursor is not None
        p2 = adapter.list_messages(imp1.target_session_id, cursor=p1.next_cursor, limit=2)
        assert p2.has_more is False
        msg_reqs = [qs for m, path, qs, _ in mock_srv.requests if path.endswith("/message")]
        assert msg_reqs[0].get("order") == ["asc"] and "cursor" not in msg_reqs[0]
        assert "cursor" in msg_reqs[1] and "order" not in msg_reqs[1]

        # read_all_messages skips idle markers & excludes tool parts cleanly
        _, all_msgs, excluded = adapter.read_all_messages(imp1.target_session_id)
        assert [m.role for m in all_msgs] == ["user", "assistant", "note"]
        assert len(excluded) == 1 and excluded[0]["type"] == "tool"

        # Separate-connection verification succeeds (normalizing CRLF -> LF)
        ver = adapter.verify_session(
            session_id=imp1.target_session_id,
            expected_cwd=str(ws),
            expected_messages=[
                CatalogImportMessage(role=m.role, text=m.text.replace("\r\n", "\n")) for m in msgs
            ],
            mode="full_import",
        )
        assert ver.passed is True
        assert ver.checked_via_separate_connection is True
        assert ver.visible_in_listing is True

        # find_by_marker works even after clearing in-memory marker cache!
        adapter._marker_index.clear()
        recovered = adapter.find_by_marker(marker="marker-oc-111", cwd=str(ws))
        assert recovered is not None and recovered.external_session_id == imp1.target_session_id

        # GET /api/session ALWAYS passes explicit archived=false or archived=true
        mock_srv.requests.clear()
        adapter.list_sessions(cwd=str(ws), archived=False)
        adapter.list_sessions(cwd=str(ws), archived=True)
        sess_reqs = [
            qs for m, path, qs, _ in mock_srv.requests if m == "GET" and path == "/api/session"
        ]
        assert sess_reqs[0]["archived"] == ["false"]
        assert sess_reqs[1]["archived"] == ["true"]

        # Synthetic context handoff sends resume=False
        syn_sess = adapter.create_session(cwd=str(ws), title="Synthetic Host")
        syn_res = adapter.inject_context(
            session_id=syn_sess.external_session_id,
            context_text="Handoff summary",
            description="Transfer handoff",
        )
        assert syn_res["resume"] is False
        assert mock_srv.inbox[syn_sess.external_session_id][0]["resume"] is False
        syn_ver = adapter.verify_session(
            session_id=syn_sess.external_session_id,
            expected_cwd=str(ws),
            expected_messages=[CatalogImportMessage(role="user", text="Handoff summary")],
            mode="context_handoff",
        )
        assert syn_ver.passed is True

        # Children & archive/unarchive
        child = adapter.create_session(
            cwd=str(ws), title="Child", parent_session_id=imp1.target_session_id
        )
        children, complete = adapter.list_dependent_children(imp1.target_session_id)
        assert children == [child.external_session_id]
        assert complete is True

        adapter.archive_session(imp1.target_session_id)
        assert imp1.target_session_id not in [
            s.external_session_id for s in adapter.list_sessions(cwd=str(ws), archived=False).items
        ]
        assert imp1.target_session_id in [
            s.external_session_id for s in adapter.list_sessions(cwd=str(ws), archived=True).items
        ]
        adapter.unarchive_session(imp1.target_session_id)
        assert imp1.target_session_id in [
            s.external_session_id for s in adapter.list_sessions(cwd=str(ws), archived=False).items
        ]
    finally:
        adapter.close()


# ------------------------------------------------------------------ Tests: harness_capabilities


def test_capabilities_backward_compat_probe_and_staleness(
    sqlite_factory: Callable[[], Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = tmp_path / "fake_harness.exe"
    exe.write_bytes(b"v1")
    codex_home_1 = tmp_path / "ch1"
    codex_home_2 = tmp_path / "ch2"
    codex_home_1.mkdir()
    codex_home_2.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home_1))

    with sqlite_factory() as db:
        # 1. Backward compatibility: legacy JSON report without store_fingerprint or transfer fields
        legacy_fp = hc.fingerprint("codex", str(exe))
        legacy_profile = HarnessProfile(
            id="hp_legacy",
            name="Legacy Codex",
            harness_kind="codex",
            executable_path=str(exe),
            settings_json="{}",
            capability_report_json=json.dumps(
                {
                    "fingerprint": legacy_fp,
                    "report": {
                        "status": "ok",
                        "transport": "codex_app_server",
                        "version": "codex-cli 0.177.4",
                        "capabilities": {"initialize": "verified", "model_catalog": "verified"},
                    },
                }
            ),
        )
        db.add(legacy_profile)
        db.commit()

        read = hc.read_report(db, "hp_legacy")
        assert read.status == "ok"
        assert read.version == "codex-cli 0.177.4"
        assert read.store_id is not None and read.store_id.startswith("codex:")
        assert set(read.transfer_capabilities.keys()) == set(hc.TRANSFER_CAPABILITY_KEYS)
        assert all(v == "unverified" for v in read.transfer_capabilities.values())

        # 2. Isolated transfer probe for Codex (import_with_roles == unsupported, others verified)
        codex_state = MockCodexServerState(support_experimental_projects=True)
        report_cx = hc.probe_transfer_capabilities(
            db,
            "hp_legacy",
            adapter_factory=lambda kind, path, ws, env: CodexCatalogAdapter(
                path,
                env=env,
                codex_home=env["CODEX_HOME"],
                workspace_path=str(ws),
                stream_factory=codex_state.open_stream,
            ),
        )
        db.commit()
        assert report_cx.transfer_capabilities["list_projects"] == "verified"
        assert report_cx.transfer_capabilities["list_sessions"] == "verified"
        assert report_cx.transfer_capabilities["read_history"] == "verified"
        assert report_cx.transfer_capabilities["create_session"] == "verified"
        assert report_cx.transfer_capabilities["import_with_roles"] == "unsupported"
        assert report_cx.transfer_capabilities["context_handoff"] == "verified"
        assert report_cx.transfer_capabilities["first_message_draft"] == "verified"
        assert report_cx.transfer_capabilities["archive_session"] == "verified"
        assert report_cx.transfer_capabilities["restore_session"] == "verified"
        assert report_cx.transfer_verified_at is not None

        # Persisted and readable
        reloaded = hc.read_report(db, "hp_legacy")
        assert reloaded.transfer_capabilities == report_cx.transfer_capabilities

        # Staleness invalidation when CODEX_HOME changes!
        monkeypatch.setenv("CODEX_HOME", str(codex_home_2))
        stale_store = hc.read_report(db, "hp_legacy")
        assert stale_store.status == "stale"
        assert all(v == "unverified" for v in stale_store.transfer_capabilities.values())

        # Restore CODEX_HOME, then change binary -> also stale!
        monkeypatch.setenv("CODEX_HOME", str(codex_home_1))
        assert hc.read_report(db, "hp_legacy").status == "ok"
        exe.write_bytes(b"v2-upgraded-binary")
        assert hc.read_report(db, "hp_legacy").status == "stale"


def test_probe_transfer_capabilities_opencode_verified_vs_advertised(
    sqlite_factory: Callable[[], Session],
    tmp_path: Path,
) -> None:
    exe = tmp_path / "opencode.exe"
    exe.write_bytes(b"oc")
    with sqlite_factory() as db:
        p_ok = HarnessProfile(
            id="hp_oc_ok",
            name="OC Verified",
            harness_kind="opencode",
            executable_path=str(exe),
            settings_json="{}",
        )
        p_adv = HarnessProfile(
            id="hp_oc_adv",
            name="OC Advertised Only",
            harness_kind="opencode",
            executable_path=str(exe),
            settings_json="{}",
        )
        db.add_all([p_ok, p_adv])
        db.commit()

        srv_ok = MockOpenCodeServer(v2=True, break_import_readback=False)
        rep_ok = hc.probe_transfer_capabilities(
            db,
            "hp_oc_ok",
            adapter_factory=lambda kind, path, ws, env: OpenCodeCatalogAdapter(
                base_url="http://127.0.0.1:4096",
                workspace_path=str(ws),
                env=env,
                transport=srv_ok.transport,
            ),
        )
        db.commit()
        assert rep_ok.transfer_capabilities["concurrent_write_guard"] == "unsupported"
        assert all(
            v == "verified"
            for k, v in rep_ok.transfer_capabilities.items()
            if k != "concurrent_write_guard"
        )

        # Broken readback: import accepted 200 but separate-connection verify fails -> advertised
        srv_adv = MockOpenCodeServer(v2=True, break_import_readback=True)
        rep_adv = hc.probe_transfer_capabilities(
            db,
            "hp_oc_adv",
            adapter_factory=lambda kind, path, ws, env: OpenCodeCatalogAdapter(
                base_url="http://127.0.0.1:4096",
                workspace_path=str(ws),
                env=env,
                transport=srv_adv.transport,
            ),
        )
        db.commit()
        assert rep_adv.transfer_capabilities["import_with_roles"] == "advertised"


def test_transfer_matrix_gating_rules() -> None:
    all_verified = {k: "verified" for k in hc.TRANSFER_CAPABILITY_KEYS}
    codex_caps = {**all_verified, "import_with_roles": "unsupported"}
    advertised_import = {**all_verified, "import_with_roles": "advertised"}
    no_restore = {**all_verified, "restore_session": "unverified"}
    no_read = {**all_verified, "read_history": "unverified"}

    # Codex -> OpenCode: all 4 allowed
    m_cx_oc = hc.transfer_matrix_for("codex", codex_caps, "opencode", all_verified)
    assert all(m_cx_oc[k]["allowed"] for k in m_cx_oc)

    # OpenCode -> Codex: full_import BLOCKED, others allowed
    m_oc_cx = hc.transfer_matrix_for("opencode", all_verified, "codex", codex_caps)
    assert m_oc_cx["full_import"]["allowed"] is False
    assert m_oc_cx["context_handoff"]["allowed"] is True
    assert m_oc_cx["first_message_draft"]["allowed"] is True
    assert m_oc_cx["archive_and_restore"]["allowed"] is True

    # Advertised (not verified) import_with_roles MUST block full_import!
    m_adv = hc.transfer_matrix_for("ide", None, "opencode", advertised_import)
    assert m_adv["full_import"]["allowed"] is False
    assert "target_import_with_roles_not_verified:advertised" in m_adv["full_import"]["reasons"]

    # Missing restore_session MUST block archive_and_restore!
    m_no_restore = hc.transfer_matrix_for("codex", no_restore, "ide", None)
    assert m_no_restore["full_import"]["allowed"] is True
    assert m_no_restore["archive_and_restore"]["allowed"] is False
    assert (
        "source_restore_session_not_verified:unverified"
        in m_no_restore["archive_and_restore"]["reasons"]
    )

    # Missing source read_history blocks ALL modes
    m_no_read = hc.transfer_matrix_for("opencode", no_read, "ide", None)
    assert all(not m_no_read[k]["allowed"] for k in m_no_read)
