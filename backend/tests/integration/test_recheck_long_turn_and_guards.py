"""Regression tests for Recheck Defects B, C, and D.

- Defect B: `concurrent_write_guard` capability gating & atomic IDE `archive_session_checked`.
- Defect C: Background ownership for long-running OpenCode turns (>60s), error/interrupt cleanup.
- Defect D: Persistent `metadata.agents_ide_marker` in `OpenCodeCatalogAdapter.create_session`.
"""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    AgentsIdeCatalogAdapter,
    CatalogAdapterRegistry,
    CatalogConflictError,
    CatalogSession,
    CatalogTransportError,
    CatalogTurnResult,
    CodexCatalogAdapter,
    OpenCodeCatalogAdapter,
    compute_store_id,
)
from agents_ide.config import Settings
from agents_ide.domain.common import new_id, to_json, utc_now
from agents_ide.domain.schemas import ChatArchive, MessageCreate
from agents_ide.persistence.database import create_database, migrate
from agents_ide.persistence.models import (
    Chat as ChatModel,
)
from agents_ide.persistence.models import (
    HarnessProfile as HarnessProfileModel,
)
from agents_ide.persistence.models import (
    HarnessSessionIndex as HarnessSessionIndexModel,
)
from agents_ide.persistence.models import (
    PipelineBinding,
    PipelineTemplate,
    PipelineVersion,
    Run,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.services import chats as chat_service
from agents_ide.services import harness_capabilities as hc
from agents_ide.services import native_chats as native_svc
from agents_ide.services.harness_discovery import discover_executables
from tests.integration.test_native_chats import FakeHarnessCatalogAdapter
from tests.unit.test_catalog_adapters import MockCodexServerState, MockOpenCodeServer


@pytest.fixture
def db_env(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], Path]]:
    native_svc.stop_background_turns(timeout=5.0)
    native_svc.clear_native_turn_registry()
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
        native_svc.stop_background_turns(timeout=5.0)
        native_svc.clear_native_turn_registry()
        engine.dispose()


def _open_session(factory: sessionmaker[Session], data_dir: Path) -> Session:
    session = factory()
    session.info["data_dir"] = data_dir
    return session


def _create_profile(
    session: Session,
    *,
    name: str,
    kind: str,
    executable_path: str,
    settings: dict[str, Any] | None = None,
) -> HarnessProfileModel:
    now = utc_now()
    row = HarnessProfileModel(
        id=new_id(),
        name=name,
        harness_kind=kind,
        executable_path=executable_path,
        settings_json=json.dumps(settings or {}),
        catalog_models_json="[]",
        catalog_metadata_json="{}",
        catalog_ttl_seconds=900,
        archived_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.commit()
    return row


class _ThreadingMockServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_delayed_mock_openai_server(
    *,
    reply_text: str,
    delay_seconds: float,
    abort_event: threading.Event,
) -> tuple[_ThreadingMockServer, int, list[dict[str, Any]], list[str]]:
    recorded: list[dict[str, Any]] = []
    connection_errors: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", "replace")
            parsed = json.loads(raw) if raw else {}
            recorded.append({"path": self.path, "stream": bool(parsed.get("stream"))})
            model_name = str(parsed.get("model") or "mock-model")

            # Wait for the configured delay unless the test aborts early.
            if delay_seconds > 0 and abort_event.wait(delay_seconds):
                return

            now_sec = int(time.time())
            try:
                if parsed.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    chunks = [
                        {
                            "id": "cmpl-recheck-c",
                            "object": "chat.completion.chunk",
                            "created": now_sec,
                            "model": model_name,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": reply_text},
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": "cmpl-recheck-c",
                            "object": "chat.completion.chunk",
                            "created": now_sec,
                            "model": model_name,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {
                                "prompt_tokens": 10,
                                "completion_tokens": 9,
                                "total_tokens": 19,
                            },
                        },
                    ]
                    for chunk in chunks:
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    resp = {
                        "id": "cmpl-recheck-c",
                        "object": "chat.completion",
                        "created": now_sec,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": reply_text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 9,
                            "total_tokens": 19,
                        },
                    }
                    encoded = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError, OSError) as exc:
                connection_errors.append(type(exc).__name__)

    server = _ThreadingMockServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, recorded, connection_errors


class _SlowBackgroundAdapter(FakeHarnessCatalogAdapter):
    """Fake adapter implementing start_turn + wait_for_turn_completion for Defect C tests."""

    def __init__(
        self,
        *,
        store: str,
        sessions: list[CatalogSession],
        release_event: threading.Event,
        reply_text: str = "Completed slow background reply",
        crash_on_background_wait: bool = False,
        never_complete: bool = False,
    ) -> None:
        super().__init__(kind="opencode", store=store, sessions=sessions)
        self.release_event = release_event
        self.reply_text = reply_text
        self.crash_on_background_wait = crash_on_background_wait
        self.never_complete = never_complete
        self.close_called = threading.Event()
        self.close_count = 0
        self.wait_calls = 0

    def start_turn(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
    ) -> tuple[str, set[str], float | None, CatalogTurnResult | None]:
        self._seq += 1
        turn_id = f"oc_slow_turn_{self._seq}"
        return turn_id, set(), None, None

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
    ) -> CatalogTurnResult:
        self.wait_calls += 1
        events: list[dict[str, Any]] = [{"type": "turn.started", "turn_id": turn_id}]
        if on_progress is not None:
            on_progress(
                CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="running",
                    assistant_text=None,
                    events=list(events),
                )
            )
        if self.crash_on_background_wait and self.wait_calls >= 2:
            raise CatalogTransportError(
                "opencode_server_exited",
                "OpenCode server exited unexpectedly in background",
            )

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if stop_event is not None and stop_event.is_set():
                events.append(
                    {
                        "type": "turn.failed",
                        "turn_id": turn_id,
                        "status": "failed",
                        "reason": "interrupted",
                    }
                )
                return CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="failed",
                    assistant_text=None,
                    events=list(events),
                )
            if not self.never_complete and self.release_event.is_set():
                events.append({"type": "turn.completed", "turn_id": turn_id, "status": "completed"})
                return CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="completed",
                    assistant_text=self.reply_text,
                    events=list(events),
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return CatalogTurnResult(
                    turn_id=turn_id,
                    session_id=session_id,
                    status="running",
                    assistant_text=None,
                    events=list(events),
                )
            step = min(0.02, remaining)
            if stop_event is not None:
                stop_event.wait(step)
            else:
                time.sleep(step)

    def close(self) -> None:
        self.close_count += 1
        self.close_called.set()


# ------------------------------------------------------------------ Defect C Tests


def test_defect_c_mocked_slow_turn_background_ownership_and_lifecycle(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    """Slow turn hands adapter ownership to background thread and closes ONLY after completion."""
    factory, data_dir = db_env
    ws = tmp_path / "slow_mock_ws"
    ws.mkdir()
    store_id = compute_store_id("opencode", data_dir=str(tmp_path / "oc_slow_store"))
    release_event = threading.Event()
    expected_reply = "Slow reply arrived after foreground return!"

    with _open_session(factory, data_dir) as db:
        profile = _create_profile(
            db,
            name="Slow OpenCode",
            kind="opencode",
            executable_path="C:/fake/opencode.exe",
            settings={"data_dir": str(tmp_path / "oc_slow_store")},
        )
        now = utc_now()
        db.add(
            HarnessSessionIndexModel(
                id=new_id(),
                store_id=store_id,
                harness_kind="opencode",
                external_session_id="ses_slow_1",
                session_kind="main",
                cwd=str(ws),
                title="Slow Session",
                archived=False,
                source_updated_at=now - 100.0,
                provenance_json=to_json({"hidden_until_first_turn": True}),
            )
        )
        db.commit()

        adapter = _SlowBackgroundAdapter(
            store=store_id,
            sessions=[
                CatalogSession(
                    external_session_id="ses_slow_1",
                    external_project_id="proj_1",
                    parent_session_id=None,
                    session_kind="main",
                    cwd=str(ws),
                    title="Slow Session",
                    archived=False,
                    created_at=now - 100.0,
                    updated_at=now - 100.0,
                    message_count=0,
                    version=1,
                )
            ],
            release_event=release_event,
            reply_text=expected_reply,
        )
        registry = CatalogAdapterRegistry()
        registry.register_override(profile.id, adapter)

        t0 = time.monotonic()
        turn = native_svc.send_native_turn(
            db,
            profile.id,
            "ses_slow_1",
            text="Take your time",
            registry=registry,
            initial_wait_seconds=0.1,
            max_wait_seconds=10.0,
        )
        elapsed = time.monotonic() - t0

        # Returned promptly in running state WITHOUT closing the adapter.
        assert elapsed < 2.0
        assert turn.status == "running"
        assert adapter.close_called.is_set() is False

        polled_running = native_svc.get_native_turn(profile.id, "ses_slow_1", turn.turn_id)
        assert polled_running.status == "running"
        assert adapter.close_called.is_set() is False

        # Release the delayed reply -> background thread finishes & closes adapter.
        release_event.set()
        assert native_svc.wait_for_background_turns(timeout=5.0) is True

        polled_done = native_svc.get_native_turn(profile.id, "ses_slow_1", turn.turn_id)
        assert polled_done.status == "completed"
        assert polled_done.assistant_text == expected_reply
        assert adapter.close_called.is_set() is True
        assert adapter.close_count == 1

    # Verify background thread updated HarnessSessionIndex in SQLite!
    with _open_session(factory, data_dir) as check_db:
        idx = check_db.scalar(
            select(HarnessSessionIndexModel).where(
                HarnessSessionIndexModel.store_id == store_id,
                HarnessSessionIndexModel.external_session_id == "ses_slow_1",
            )
        )
        assert idx is not None
        assert idx.source_updated_at is not None and idx.source_updated_at >= now
        prov = json.loads(idx.provenance_json or "{}")
        assert "hidden_until_first_turn" not in prov


def test_defect_c_background_turn_crash_timeout_and_interrupt_never_stay_running(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    """Crashed, timed-out, and interrupted background turns ALWAYS transition to failed."""
    factory, data_dir = db_env
    ws = tmp_path / "fail_bg_ws"
    ws.mkdir()
    store_id = compute_store_id("opencode", data_dir=str(tmp_path / "oc_fail_store"))
    now = utc_now()
    base_session = CatalogSession(
        external_session_id="ses_fail_1",
        external_project_id="proj_1",
        parent_session_id=None,
        session_kind="main",
        cwd=str(ws),
        title="Failure Modes",
        archived=False,
        created_at=now,
        updated_at=now,
        message_count=0,
        version=1,
    )

    with _open_session(factory, data_dir) as db:
        profile = _create_profile(
            db,
            name="Fail OpenCode",
            kind="opencode",
            executable_path="C:/fake/opencode.exe",
            settings={"data_dir": str(tmp_path / "oc_fail_store")},
        )

        # 1. Subprocess crash in background wait -> status == "failed" + adapter closed
        crash_adapter = _SlowBackgroundAdapter(
            store=store_id,
            sessions=[base_session],
            release_event=threading.Event(),
            crash_on_background_wait=True,
        )
        reg = CatalogAdapterRegistry()
        reg.register_override(profile.id, crash_adapter)
        turn_crash = native_svc.send_native_turn(
            db,
            profile.id,
            "ses_fail_1",
            text="Crash please",
            registry=reg,
            initial_wait_seconds=0.05,
            max_wait_seconds=5.0,
        )
        assert turn_crash.status == "running"
        assert native_svc.wait_for_background_turns(timeout=5.0) is True
        crashed = native_svc.get_native_turn(profile.id, "ses_fail_1", turn_crash.turn_id)
        assert crashed.status == "failed"
        assert any(ev.get("type") == "turn.failed" for ev in crashed.events)
        assert crash_adapter.close_called.is_set() is True

        # 2. Exceeding max_wait_seconds -> status == "failed" (reason=turn_wait_timeout) + closed
        timeout_adapter = _SlowBackgroundAdapter(
            store=store_id,
            sessions=[base_session],
            release_event=threading.Event(),
            never_complete=True,
        )
        reg.register_override(profile.id, timeout_adapter)
        turn_timeout = native_svc.send_native_turn(
            db,
            profile.id,
            "ses_fail_1",
            text="Timeout please",
            registry=reg,
            initial_wait_seconds=0.05,
            max_wait_seconds=0.15,
        )
        assert turn_timeout.status == "running"
        assert native_svc.wait_for_background_turns(timeout=5.0) is True
        timed_out = native_svc.get_native_turn(profile.id, "ses_fail_1", turn_timeout.turn_id)
        assert timed_out.status == "failed"
        assert any(ev.get("reason") == "turn_wait_timeout" for ev in timed_out.events)
        assert timeout_adapter.close_called.is_set() is True

        # 3. Interruption via stop_background_turns() -> status == "failed" (reason=interrupted)
        interrupt_adapter = _SlowBackgroundAdapter(
            store=store_id,
            sessions=[base_session],
            release_event=threading.Event(),
            never_complete=True,
        )
        reg.register_override(profile.id, interrupt_adapter)
        turn_int = native_svc.send_native_turn(
            db,
            profile.id,
            "ses_fail_1",
            text="Interrupt please",
            registry=reg,
            initial_wait_seconds=0.05,
            max_wait_seconds=30.0,
        )
        assert turn_int.status == "running"
        assert native_svc.stop_background_turns(timeout=5.0) is True
        interrupted = native_svc.get_native_turn(profile.id, "ses_fail_1", turn_int.turn_id)
        assert interrupted.status == "failed"
        assert any(ev.get("reason") == "interrupted" for ev in interrupted.events)
        assert interrupt_adapter.close_called.is_set() is True


def test_defect_c_live_opencode_long_turn_over_60s_completes_and_persists(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    """LIVE regression against real opencode.exe v2.3.0 with 63s delayed local mock LLM."""
    opencode_exe = discover_executables().get("opencode")
    if not opencode_exe:
        pytest.skip("opencode.exe is not installed in this environment")

    factory, data_dir = db_env
    workspace = tmp_path / "live_long_ws"
    workspace.mkdir()
    isolated_root = tmp_path / "isolated_oc_long"
    for sub in (
        "home",
        "appdata",
        "localappdata",
        "xdg_data",
        "xdg_config",
        "xdg_state",
        "xdg_cache",
    ):
        (isolated_root / sub).mkdir(parents=True, exist_ok=True)

    expected_reply = "Delayed 63s reply preserved by background OpenCode owner!"
    abort_event = threading.Event()
    server, port, recorded_requests, connection_errors = _start_delayed_mock_openai_server(
        reply_text=expected_reply,
        delay_seconds=63.0,
        abort_event=abort_event,
    )
    try:
        oc_config = {
            "permission": {"*": "deny"},
            "autoupdate": False,
            "share": "disabled",
            "mcp": {},
            "lsp": False,
            "formatter": False,
            "model": "mockprov/mock-model",
            "provider": {
                "mockprov": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "MockProv",
                    "options": {
                        "baseURL": f"http://127.0.0.1:{port}/v1",
                        "apiKey": "local-test-key",
                    },
                    "models": {"mock-model": {"name": "Mock Model"}},
                }
            },
        }
        isolated_env = {
            "HOME": str(isolated_root / "home"),
            "USERPROFILE": str(isolated_root / "home"),
            "APPDATA": str(isolated_root / "appdata"),
            "LOCALAPPDATA": str(isolated_root / "localappdata"),
            "XDG_DATA_HOME": str(isolated_root / "xdg_data"),
            "XDG_CONFIG_HOME": str(isolated_root / "xdg_config"),
            "XDG_STATE_HOME": str(isolated_root / "xdg_state"),
            "XDG_CACHE_HOME": str(isolated_root / "xdg_cache"),
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_SHARE": "true",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_CONFIG_CONTENT": json.dumps(oc_config),
        }

        with _open_session(factory, data_dir) as db:
            profile = _create_profile(
                db,
                name="Live OpenCode Long Turn",
                kind="opencode",
                executable_path=opencode_exe,
                settings={"data_dir": str(isolated_root / "xdg_data" / "opencode")},
            )
            registry = CatalogAdapterRegistry()
            registry.register_override(
                profile.id,
                lambda **kwargs: OpenCodeCatalogAdapter(
                    opencode_exe,
                    env=isolated_env,
                    workspace_path=str(workspace),
                    timeout=30.0,
                ),
            )

            created = native_svc.create_native_session(
                db,
                profile.id,
                cwd=str(workspace),
                title="Live 63s Turn Session",
                registry=registry,
            )
            db.commit()

            t0 = time.monotonic()
            turn = native_svc.send_native_turn(
                db,
                profile.id,
                created.external_session_id,
                text="Hold open for 63 seconds please",
                model="mockprov/mock-model",
                registry=registry,
                initial_wait_seconds=1.5,
                max_wait_seconds=120.0,
            )
            db.commit()
            foreground_elapsed = time.monotonic() - t0

            # Foreground call returned running without prematurely killing opencode serve.
            assert turn.status == "running"
            assert foreground_elapsed < 20.0

            # Poll get_native_turn across reconnect until background thread finishes (>63s).
            poll_deadline = time.monotonic() + 110.0
            polled = native_svc.get_native_turn(
                profile.id, created.external_session_id, turn.turn_id
            )
            while polled.status == "running" and time.monotonic() < poll_deadline:
                time.sleep(0.5)
                polled = native_svc.get_native_turn(
                    profile.id, created.external_session_id, turn.turn_id
                )

            assert native_svc.wait_for_background_turns(timeout=15.0) is True
            assert polled.status == "completed", f"Unexpected final turn: {polled}"
            assert polled.assistant_text is not None
            assert expected_reply in polled.assistant_text
            assert connection_errors == [], f"Mock LLM hit connection errors: {connection_errors}"
            assert len(recorded_requests) == 1

            # Brand-new connection proves BOTH user and assistant messages persisted on disk.
            reopened = native_svc.list_session_messages(
                db,
                profile.id,
                created.external_session_id,
                data_dir=data_dir,
                registry=registry,
            )
            roles_and_texts = [(m.role, m.text) for m in reopened.items]
            assert any(
                role == "user" and "Hold open for 63 seconds please" in msg_text
                for role, msg_text in roles_and_texts
            ), f"User message missing after reopen: {roles_and_texts}"
            assert any(
                role == "assistant" and expected_reply in msg_text
                for role, msg_text in roles_and_texts
            ), f"Assistant reply missing after reopen: {roles_and_texts}"
    finally:
        abort_event.set()
        native_svc.stop_background_turns(timeout=10.0)
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------ Defect B Tests


def test_defect_b_ide_archive_session_checked_atomic_guards(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    """AgentsIdeCatalogAdapter.archive_session_checked guards against concurrent changes."""
    factory, data_dir = db_env
    ws = tmp_path / "ide_atomic_ws"
    ws.mkdir()

    ide_adapter = AgentsIdeCatalogAdapter(factory, data_dir)
    oc_adapter = OpenCodeCatalogAdapter(base_url="http://127.0.0.1:4096", workspace_path=str(ws))
    cx_adapter = CodexCatalogAdapter("C:/fake/codex.exe", workspace_path=str(ws))
    assert ide_adapter.supports_conditional_archive() is True
    assert oc_adapter.supports_conditional_archive() is False
    assert cx_adapter.supports_conditional_archive() is False

    proj = ide_adapter.create_project("Atomic IDE Proj", [str(ws)], idempotency_key="atomic-1")
    assert proj is not None and proj.external_project_id is not None
    chat = ide_adapter.create_session(
        cwd=str(ws), title="Guarded Chat", project_id=proj.external_project_id
    )

    with _open_session(factory, data_dir) as db:
        m1 = chat_service.add_message(
            db, chat.external_session_id, MessageCreate(role="user", content="First")
        )
        m2 = chat_service.add_message(
            db, chat.external_session_id, MessageCreate(role="assistant", content="Second")
        )
        db.commit()

    # Concurrent message insert -> archive_session_checked rejects with CatalogConflictError!
    with _open_session(factory, data_dir) as db:
        m3 = chat_service.add_message(
            db, chat.external_session_id, MessageCreate(role="user", content="Concurrent insert")
        )
        db.commit()

    with pytest.raises(CatalogConflictError) as exc_added:
        ide_adapter.archive_session_checked(
            chat.external_session_id,
            expected_version=chat.version,
            expected_message_count=2,
            expected_last_message_id=m2.id,
        )
    assert exc_added.value.code == "source_changed_before_archive"
    assert m1.id != m3.id

    # Chat must still be active after rejected archive.
    with _open_session(factory, data_dir) as db:
        row = db.get(ChatModel, chat.external_session_id)
        assert row is not None and row.archived_at is None

    # Concurrent delete + insert (same count=3, different last_message_id) -> also rejected!
    with _open_session(factory, data_dir) as db:
        chat_service.archive_message(db, m3.id, ChatArchive(archive=True, expected_version=1))
        m4 = chat_service.add_message(
            db, chat.external_session_id, MessageCreate(role="user", content="Replacement")
        )
        db.commit()

    with pytest.raises(CatalogConflictError) as exc_last_id:
        ide_adapter.archive_session_checked(
            chat.external_session_id,
            expected_version=chat.version,
            expected_message_count=3,
            expected_last_message_id=m3.id,
        )
    assert exc_last_id.value.code == "source_changed_before_archive"

    # Stale chat version -> rejected!
    with pytest.raises(CatalogConflictError) as exc_ver:
        ide_adapter.archive_session_checked(
            chat.external_session_id,
            expected_version=(chat.version or 1) + 99,
            expected_message_count=3,
            expected_last_message_id=m4.id,
        )
    assert exc_ver.value.code == "source_changed_before_archive"

    # Active run -> rejected with chat_has_active_runs!
    with _open_session(factory, data_dir) as db:
        tmpl = PipelineTemplate(id=new_id(), name="T", schema_version="1.0.0")
        db.add(tmpl)
        db.flush()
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
        db.flush()
        binding = PipelineBinding(
            id=new_id(),
            version_id=ver.id,
            project_id=proj.external_project_id,
            name="B",
        )
        db.add(binding)
        db.flush()
        run = Run(
            id=new_id(),
            idempotency_key="atomic-run-1",
            project_id=proj.external_project_id,
            chat_id=chat.external_session_id,
            pipeline_version_id=ver.id,
            binding_id=binding.id,
            state="running",
            schema_version="1.0.0",
            execution_hash="a" * 64,
            policy_hash="b" * 64,
            snapshot_json="{}",
            resolved_settings_json="{}",
        )
        db.add(run)
        db.commit()
        run_id = run.id

    with pytest.raises(CatalogConflictError) as exc_run:
        ide_adapter.archive_session_checked(
            chat.external_session_id,
            expected_version=chat.version,
            expected_message_count=3,
            expected_last_message_id=m4.id,
        )
    assert exc_run.value.code == "chat_has_active_runs"

    # Finish run -> unchanged state archives atomically and bumps version!
    with _open_session(factory, data_dir) as db:
        run_row = db.get(Run, run_id)
        assert run_row is not None
        run_row.state = "completed"
        db.commit()

    archived = ide_adapter.archive_session_checked(
        chat.external_session_id,
        expected_version=chat.version,
        expected_message_count=3,
        expected_last_message_id=m4.id,
    )
    assert archived["archived"] is True
    assert archived["version"] == (chat.version or 1) + 1

    with _open_session(factory, data_dir) as db:
        final_chat = db.get(ChatModel, chat.external_session_id)
        assert final_chat is not None
        assert final_chat.archived_at is not None
        assert final_chat.version == archived["version"]


def test_defect_b_probe_and_transfer_matrix_concurrent_write_guard(
    db_env: tuple[sessionmaker[Session], Path],
    tmp_path: Path,
) -> None:
    """Probes report concurrent_write_guard=unsupported for Codex/OpenCode and matrix gates it."""
    factory, data_dir = db_env
    oc_exe = tmp_path / "oc_fake.exe"
    cx_exe = tmp_path / "cx_fake.exe"
    oc_exe.write_bytes(b"oc")
    cx_exe.write_bytes(b"cx")

    with _open_session(factory, data_dir) as db:
        oc_profile = _create_profile(
            db, name="OC Guard", kind="opencode", executable_path=str(oc_exe)
        )
        cx_profile = _create_profile(db, name="CX Guard", kind="codex", executable_path=str(cx_exe))

        oc_srv = MockOpenCodeServer(v2=True)
        oc_rep = hc.probe_transfer_capabilities(
            db,
            oc_profile.id,
            adapter_factory=lambda kind, path, ws, env: OpenCodeCatalogAdapter(
                base_url="http://127.0.0.1:4096",
                workspace_path=str(ws),
                env=env,
                transport=oc_srv.transport,
            ),
        )
        cx_state = MockCodexServerState(support_experimental_projects=True)
        cx_rep = hc.probe_transfer_capabilities(
            db,
            cx_profile.id,
            adapter_factory=lambda kind, path, ws, env: CodexCatalogAdapter(
                path,
                env=env,
                codex_home=env["CODEX_HOME"],
                workspace_path=str(ws),
                stream_factory=cx_state.open_stream,
            ),
        )
        db.commit()

        assert oc_rep.transfer_capabilities["concurrent_write_guard"] == "unsupported"
        assert cx_rep.transfer_capabilities["concurrent_write_guard"] == "unsupported"
        assert any("конкурентной записи" in note for note in oc_rep.transfer_notes)
        assert any("конкурентной записи" in note for note in cx_rep.transfer_notes)

        # OpenCode -> IDE: full_import allowed, archive_and_restore BLOCKED!
        m_oc_ide = hc.transfer_matrix_for("opencode", oc_rep.transfer_capabilities, "ide", None)
        assert m_oc_ide["full_import"]["allowed"] is True
        assert m_oc_ide["archive_and_restore"]["allowed"] is False
        assert "source_lacks_concurrent_write_guard" in m_oc_ide["archive_and_restore"]["reasons"]

        # Codex -> OpenCode: full_import allowed, archive_and_restore BLOCKED!
        m_cx_oc = hc.transfer_matrix_for(
            "codex", cx_rep.transfer_capabilities, "opencode", oc_rep.transfer_capabilities
        )
        assert m_cx_oc["full_import"]["allowed"] is True
        assert m_cx_oc["archive_and_restore"]["allowed"] is False
        assert "source_lacks_concurrent_write_guard" in m_cx_oc["archive_and_restore"]["reasons"]

        # Agents IDE -> OpenCode: archive_and_restore ALLOWED (concurrent_write_guard implicit)!
        m_ide_oc = hc.transfer_matrix_for("ide", None, "opencode", oc_rep.transfer_capabilities)
        assert m_ide_oc["full_import"]["allowed"] is True
        assert m_ide_oc["archive_and_restore"]["allowed"] is True

        # Even if caller passes partial IDE caps omitting concurrent_write_guard, IDE still allows!
        partial_ide = {
            k: "verified" for k in hc.TRANSFER_CAPABILITY_KEYS if k != "concurrent_write_guard"
        }
        m_ide_partial = hc.transfer_matrix_for(
            "ide", partial_ide, "opencode", oc_rep.transfer_capabilities
        )
        assert m_ide_partial["archive_and_restore"]["allowed"] is True


# ------------------------------------------------------------------ Defect D Tests


def test_defect_d_opencode_create_session_persists_marker_mock_and_live(
    tmp_path: Path,
) -> None:
    """OpenCodeCatalogAdapter.create_session persists metadata.agents_ide_marker across connects."""
    ws = tmp_path / "marker_ws"
    ws.mkdir()

    # 1. Mocked HTTP check verifying POST /api/session payload & fresh-adapter find_by_marker
    sessions: dict[str, dict[str, Any]] = {}
    posted_payloads: list[dict[str, Any]] = []
    seq = {"n": 0}

    def marker_transport_handler(request: httpx.Request) -> httpx.Response:
        parsed = urlsplit(str(request.url))
        qs = parse_qs(parsed.query)
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        if parsed.path == "/api/info":
            return httpx.Response(200, json={"version": "2.3.0"})
        if parsed.path == "/api/session" and request.method == "POST":
            assert isinstance(body, dict)
            posted_payloads.append(dict(body))
            seq["n"] += 1
            sid = f"ses_mk_{seq['n']}"
            now_ms = int(time.time() * 1000)
            sess = {
                "id": sid,
                "projectID": "proj_mk",
                "title": body.get("title", sid),
                "location": body.get("location", {}),
                "time": {"created": now_ms, "updated": now_ms, "archived": None},
                "metadata": dict(body.get("metadata") or {}),
            }
            sessions[sid] = sess
            return httpx.Response(200, json={"data": sess})
        if parsed.path == "/api/session" and request.method == "GET":
            want_arch = (qs.get("archived") or ["false"])[0].lower() == "true"
            want_dir = (qs.get("directory") or [None])[0]
            matched = [
                s
                for s in sessions.values()
                if bool((s.get("time") or {}).get("archived")) == want_arch
                and (want_dir is None or (s.get("location") or {}).get("directory") == want_dir)
            ]
            return httpx.Response(200, json={"data": matched, "cursor": {"next": None}})
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "session"] and request.method == "GET":
            s = sessions.get(parts[2])
            if s is None:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json={"data": s})
        return httpx.Response(404, json={"error": "unhandled"})

    transport = httpx.MockTransport(marker_transport_handler)
    marker_val = "recheck-d-mock-marker-001"
    with OpenCodeCatalogAdapter(
        base_url="http://127.0.0.1:4096",
        workspace_path=str(ws),
        transport=transport,
    ) as writer_adapter:
        created = writer_adapter.create_session(
            cwd=str(ws),
            title="Marker Persist Mock",
            marker=marker_val,
        )

    assert len(posted_payloads) == 1
    assert posted_payloads[0].get("metadata") == {"agents_ide_marker": marker_val}

    # Brand-new adapter (empty in-memory _marker_index) finds the session via GET /api/session!
    with OpenCodeCatalogAdapter(
        base_url="http://127.0.0.1:4096",
        workspace_path=str(ws),
        transport=transport,
    ) as reader_adapter:
        assert reader_adapter._marker_index == {}
        found = reader_adapter.find_by_marker(marker=marker_val, cwd=str(ws))
        assert found is not None
        assert found.external_session_id == created.external_session_id
        assert found.metadata.get("agents_ide_marker") == marker_val

    # 2. Live check against real opencode.exe v2.3.0 (0 LLM calls)
    opencode_exe = discover_executables().get("opencode")
    if not opencode_exe:
        return

    isolated_root = tmp_path / "isolated_oc_marker"
    for sub in (
        "home",
        "appdata",
        "localappdata",
        "xdg_data",
        "xdg_config",
        "xdg_state",
        "xdg_cache",
    ):
        (isolated_root / sub).mkdir(parents=True, exist_ok=True)
    live_env = {
        "HOME": str(isolated_root / "home"),
        "USERPROFILE": str(isolated_root / "home"),
        "APPDATA": str(isolated_root / "appdata"),
        "LOCALAPPDATA": str(isolated_root / "localappdata"),
        "XDG_DATA_HOME": str(isolated_root / "xdg_data"),
        "XDG_CONFIG_HOME": str(isolated_root / "xdg_config"),
        "XDG_STATE_HOME": str(isolated_root / "xdg_state"),
        "XDG_CACHE_HOME": str(isolated_root / "xdg_cache"),
        "OPENCODE_DISABLE_AUTOUPDATE": "true",
        "OPENCODE_DISABLE_SHARE": "true",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
    }
    live_marker = "recheck-d-live-marker-999"
    with OpenCodeCatalogAdapter(
        opencode_exe,
        env=live_env,
        workspace_path=str(ws),
        timeout=30.0,
    ) as live_writer:
        live_created = live_writer.create_session(
            cwd=str(ws),
            title="Live Persisted Marker",
            marker=live_marker,
        )
        assert live_created.metadata.get("agents_ide_marker") == live_marker

    # Separate fresh opencode serve process finds the persisted marker on disk!
    with OpenCodeCatalogAdapter(
        opencode_exe,
        env=live_env,
        workspace_path=str(ws),
        timeout=30.0,
    ) as live_reader:
        assert live_reader._marker_index == {}
        live_found = live_reader.find_by_marker(marker=live_marker, cwd=str(ws))
        assert live_found is not None
        assert live_found.external_session_id == live_created.external_session_id
        assert live_found.metadata.get("agents_ide_marker") == live_marker
