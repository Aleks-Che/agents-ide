"""Unit tests for Stage 3 (Antigravity CLI) & Stage 5 (Antigravity App) Catalog Adapters."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agents_ide.adapters.acp import AcpClient
from agents_ide.adapters.catalog import (
    CatalogAdapterRegistry,
    CatalogImportMessage,
    CatalogNotFoundError,
    CatalogUnavailableError,
    CatalogUnsupportedError,
    compute_store_id,
)
from agents_ide.adapters.catalog_antigravity import (
    APP_CONV_SUPPORTED_USER_VERSION,
    APP_INDEX_SUPPORTED_USER_VERSION,
    AntigravityAppCatalogAdapter,
    AntigravityCliCatalogAdapter,
)
from agents_ide.persistence.models import HarnessProfile
from agents_ide.services.native_chats import _BackgroundTurnAdapter

# ------------------------------------------------------------------ Mock ACP NDJSON Server

_MOCK_ACP_SERVER_SCRIPT = textwrap.dedent(
    """
    import json
    import os
    import sys
    import time
    from pathlib import Path

    state_path = Path(sys.argv[1])

    def load_state():
        return json.loads(state_path.read_text(encoding="utf-8"))

    def save_state(data):
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(state_path)

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if req_id is None:
            # Notification (e.g. session/cancel)
            continue

        if method == "initialize":
            st = load_state()
            st.setdefault("pids", []).append(os.getpid())
            save_state(st)
            load_cap = bool(st.get("load_session_cap", True))
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "Mock Antigravity ACP", "version": "1.5.16-mock"},
                    "agentCapabilities": {
                        "loadSession": load_cap,
                        "sessionCapabilities": {
                            "list": {},
                            "load": {} if load_cap else False,
                            "resume": {},
                            "close": {},
                        },
                    },
                },
            })
            continue

        if method == "session/list":
            st = load_state()
            page_size = int(st.get("list_page_size", 40))
            sessions = [s for s in st.get("sessions", []) if not s.get("hidden_until_first_turn")]
            cwd_filter = params.get("cwd")
            if cwd_filter:
                sessions = [s for s in sessions if s.get("cwd") == cwd_filter]
            start = int(params.get("cursor") or 0)
            chunk = sessions[start : start + page_size]
            nxt = str(start + page_size) if start + page_size < len(sessions) else None
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"sessions": chunk, "nextCursor": nxt},
            })
            continue

        if method == "session/new":
            st = load_state()
            seq = int(st.get("seq", 0)) + 1
            st["seq"] = seq
            sid = f"agy_sess_{seq:04d}"
            entry = {
                "sessionId": sid,
                "cwd": params.get("cwd") or "",
                "title": f"Session {seq}",
                "createdAt": int(time.time()),
                "updatedAt": int(time.time()),
                "hidden_until_first_turn": True,
            }
            st.setdefault("sessions", []).append(entry)
            st.setdefault("replays", {})[sid] = []
            save_state(st)
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "sessionId": sid,
                    "cwd": entry["cwd"],
                    "configOptions": [{"id": "model", "category": "model", "name": "Model"}],
                },
            })
            continue

        if method in ("session/load", "session/resume"):
            st = load_state()
            sid = params.get("sessionId")
            found = next((s for s in st.get("sessions", []) if s.get("sessionId") == sid), None)
            if found is None:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": f"Session not found: {sid}"},
                })
                continue
            if method == "session/load":
                for upd in st.get("replays", {}).get(sid, []):
                    send({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {"sessionId": sid, "update": upd},
                    })
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "sessionId": sid,
                    "cwd": found.get("cwd"),
                    "title": found.get("title"),
                },
            })
            continue

        if method in ("session/set_model", "session/set_config_option", "session/set_mode"):
            st = load_state()
            st.setdefault("calls", []).append({"method": method, "params": params})
            save_state(st)
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        if method == "session/prompt":
            st = load_state()
            sid = params.get("sessionId")
            found = next((s for s in st.get("sessions", []) if s.get("sessionId") == sid), None)
            if found is None:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": f"Session not found: {sid}"},
                })
                continue
            delay = float(st.get("prompt_delay_seconds", 0.0))
            prompt_blocks = params.get("prompt") or []
            user_text = "".join(
                b.get("text", "") for b in prompt_blocks if isinstance(b, dict)
            )
            reply_parts = ["Echo: ", user_text]
            for idx, part in enumerate(reply_parts):
                if delay > 0 and idx == 1:
                    time.sleep(delay)
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": part},
                        },
                    },
                })
            found["hidden_until_first_turn"] = False
            st.setdefault("replays", {}).setdefault(sid, []).extend([
                {
                    "sessionUpdate": "user_message_chunk",
                    "content": {"type": "text", "text": user_text},
                },
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "".join(reply_parts)},
                },
            ])
            save_state(st)
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue

        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        })
    """
).strip()


def _make_mock_acp_adapter(
    tmp_path: Path,
    initial_state: dict[str, Any],
    *,
    timeout: float = 15.0,
) -> tuple[AntigravityCliCatalogAdapter, Path]:
    script_path = tmp_path / "mock_acp_server.py"
    script_path.write_text(_MOCK_ACP_SERVER_SCRIPT, encoding="utf-8")
    state_path = tmp_path / "mock_acp_state.json"
    state_path.write_text(json.dumps(initial_state), encoding="utf-8")
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")

    def client_factory(_argv: list[str], cwd: str, env: dict[str, str]) -> AcpClient:
        return AcpClient.open([sys.executable, "-u", str(script_path), str(state_path)], cwd, env)

    adapter = AntigravityCliCatalogAdapter(
        str(fake_exe),
        settings={"gemini_dir": str(tmp_path / "gemini"), "app_data_dir": "antigravity-cli"},
        workspace_path=str(tmp_path),
        timeout=timeout,
        client_factory=client_factory,
    )
    return adapter, state_path


# ----------------------------------------------------------------------------- Stage 3 CLI Tests


def test_cli_list_sessions_and_projects_over_200_no_drops_or_duplicates(tmp_path: Path) -> None:
    proj_a = str(tmp_path / "repo-alpha")
    proj_b = str(tmp_path / "repo-beta")
    proj_missing = str(tmp_path / "missing-worktree")
    (tmp_path / "repo-alpha").mkdir()
    (tmp_path / "repo-beta").mkdir()
    cwds = [proj_a, proj_b, proj_missing]

    sessions = [
        {
            "sessionId": f"s_{i:04d}",
            "cwd": cwds[i % 3],
            "title": f"Chat #{i}",
            "createdAt": 1_700_000_000 + i,
            "updatedAt": 1_700_001_000 + i,
        }
        for i in range(235)
    ]
    adapter, _ = _make_mock_acp_adapter(
        tmp_path,
        {"sessions": sessions, "list_page_size": 37, "replays": {}},
    )
    with adapter:
        assert adapter.source_kind() == "antigravity"
        assert adapter.create_project("ignored", [proj_a], "k1") is None
        assert adapter.list_sessions(archived=True).items == []

        # Paginate all 235 sessions with small page limit (50) and verify order + uniqueness.
        collected_ids: list[str] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = adapter.list_sessions(cursor=cursor, limit=50)
            for item in page.items:
                assert item.metadata["client_variant"] == "cli"
                assert item.metadata["resume_command"] == f"agy --resume {item.external_session_id}"
                collected_ids.append(item.external_session_id)
            if not page.has_more:
                assert page.next_cursor is None
                break
            assert page.next_cursor is not None
            assert page.next_cursor not in seen_cursors
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor

        expected_ids = [f"s_{i:04d}" for i in range(235)]
        assert collected_ids == expected_ids
        assert len(set(collected_ids)) == 235

        # Projects derived from all 235 sessions include missing worktree cleanly.
        proj_page = adapter.list_projects(limit=10)
        assert len(proj_page.items) == 3
        assert not proj_page.has_more
        for proj in proj_page.items:
            assert proj.source_kind == "antigravity"
            assert proj.metadata["origin"] == "derived_from_sessions"
            assert proj.metadata["client_variant"] == "cli"
            assert proj.external_project_id is not None
            assert proj.external_project_id.startswith("cwd:")

        # Filter sessions by project_id (case-insensitive path match on Windows).
        alpha_proj = next(p for p in proj_page.items if p.name == "repo-alpha")
        alpha_sessions: list[str] = []
        acursor: str | None = None
        while True:
            apage = adapter.list_sessions(
                project_id=alpha_proj.external_project_id, cursor=acursor, limit=30
            )
            alpha_sessions.extend(s.external_session_id for s in apage.items)
            if not apage.has_more:
                break
            acursor = apage.next_cursor
        assert alpha_sessions == [f"s_{i:04d}" for i in range(235) if i % 3 == 0]


def test_cli_replay_over_200_messages_coalescing_and_pagination(tmp_path: Path) -> None:
    replays: list[dict[str, Any]] = []
    # 110 user + 110 assistant = 220 messages, with multi-chunk streaming + thought + tool call.
    for idx in range(110):
        replays.append(
            {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": f"U{idx}-part1 "},
            }
        )
        replays.append(
            {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": f"U{idx}-part2"},
            }
        )
        if idx == 0:
            replays.append(
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "internal thought"},
                }
            )
        replays.append(
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"A{idx}-a"},
            }
        )
        replays.append(
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "-b"},
            }
        )

    # Add a tool_call + tool_call_update pair at the end (coalesced into 1 tool_excerpt note).
    replays.append(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc_1",
            "kind": "read",
            "title": "Read README.md",
            "status": "in_progress",
        }
    )
    replays.append(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc_1",
            "status": "completed",
            "content": "done",
        }
    )

    state = {
        "sessions": [{"sessionId": "s_big", "cwd": str(tmp_path), "title": "Long History"}],
        "replays": {"s_big": replays},
    }
    adapter, _ = _make_mock_acp_adapter(tmp_path, state)
    with adapter:
        sess, all_msgs, warnings = adapter.read_all_messages("s_big")
        assert sess.external_session_id == "s_big"
        assert len(all_msgs) == 221  # 220 user/assistant + 1 coalesced tool_excerpt
        assert all_msgs[0].role == "user"
        assert all_msgs[0].text == "U0-part1 U0-part2"
        assert all_msgs[1].role == "assistant"
        assert all_msgs[1].text == "A0-a-b"
        assert all_msgs[218].role == "user"
        assert all_msgs[219].role == "assistant"
        assert all_msgs[219].text == "A109-a-b"
        assert all_msgs[220].role == "note"
        assert all_msgs[220].parts[0].type == "tool_excerpt"
        assert all_msgs[220].parts[0].tool_name == "read"
        assert "Read README.md" in (all_msgs[220].parts[0].text or "")
        assert "[completed]" in (all_msgs[220].parts[0].text or "")
        assert any(w.get("type") == "agent_thought" for w in warnings)

        # Verify list_messages cursor pagination produces exact same 221 records.
        paged_ordinals: list[int] = []
        cursor: str | None = None
        while True:
            page = adapter.list_messages("s_big", cursor=cursor, limit=60)
            paged_ordinals.extend(m.ordinal for m in page.items)
            if not page.has_more:
                break
            cursor = page.next_cursor
        assert paged_ordinals == list(range(221))


def test_cli_limited_export_warning_when_load_session_unavailable(tmp_path: Path) -> None:
    state = {
        "load_session_cap": False,
        "sessions": [{"sessionId": "s_noload", "cwd": str(tmp_path), "title": "No Load"}],
        "replays": {},
    }
    adapter, _ = _make_mock_acp_adapter(tmp_path, state)
    with adapter:
        _, msgs, warnings = adapter.read_all_messages("s_noload")
        assert msgs == []
        assert any(w.get("code") == "limited_export" for w in warnings)


def test_cli_create_get_0turn_turn_background_verify_and_unsupported_gates(tmp_path: Path) -> None:
    work = tmp_path / "workspace"
    work.mkdir()
    adapter, state_path = _make_mock_acp_adapter(
        tmp_path,
        {"sessions": [], "replays": {}, "prompt_delay_seconds": 0.25},
    )
    assert isinstance(adapter, _BackgroundTurnAdapter)

    with adapter:
        created = adapter.create_session(cwd=str(work), title="Draft Session")
        sid = created.external_session_id
        assert created.metadata["client_variant"] == "cli"
        assert created.metadata["hidden_until_first_turn"] is True
        assert created.metadata["resume_command"] == f"agy --resume {sid}"

        # 0-turn session is hidden from session/list, but get_session finds it via session/load!
        assert adapter.list_sessions().items == []
        fetched = adapter.get_session(sid)
        assert fetched is not None
        assert fetched.external_session_id == sid
        assert adapter.get_session("nonexistent-session-id") is None

        # verify_session opens a FRESH separate ACP process (distinct PID!)
        v0 = adapter.verify_session(
            session_id=sid,
            expected_cwd=str(work),
            expected_messages=[],
            mode="first_message_draft",
        )
        assert v0.passed is True
        assert v0.checked_via_separate_connection is True
        assert v0.visible_in_listing is False
        st = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(set(st["pids"])) >= 2

        # Missing session fails verification cleanly across separate connection.
        v_missing = adapter.verify_session(
            session_id="missing-id",
            expected_cwd=str(work),
            expected_messages=[],
            mode="first_message_draft",
        )
        assert v_missing.passed is False
        assert "session_not_found" in v_missing.mismatches

        # Background-safe start_turn + wait_for_turn_completion
        turn_id, base_ids, base_idle, immediate = adapter.start_turn(
            sid, "hello world", model="gemini-2.5-pro"
        )
        assert immediate is None
        assert adapter.check_activity(sid).active is True

        short_res = adapter.wait_for_turn_completion(
            session_id=sid,
            turn_id=turn_id,
            baseline_ids=base_ids,
            baseline_idle=base_idle,
            timeout=0.05,
            fail_on_timeout=False,
        )
        assert short_res.status == "running"

        progress_updates: list[str] = []
        final_res = adapter.wait_for_turn_completion(
            session_id=sid,
            turn_id=turn_id,
            baseline_ids=base_ids,
            baseline_idle=base_idle,
            timeout=10.0,
            on_progress=lambda r: progress_updates.append(r.status),
            fail_on_timeout=True,
        )
        assert final_res.status == "completed"
        assert final_res.assistant_text == "Echo: hello world"
        assert "completed" in progress_updates
        assert adapter.check_activity(sid).active is False

        # After first turn, session becomes visible in listing on separate verification!
        v1 = adapter.verify_session(
            session_id=sid,
            expected_cwd=str(work),
            expected_messages=[],
            mode="first_message_draft",
        )
        assert v1.passed is True
        assert v1.visible_in_listing is True
        assert v1.actual_count == 2

        # Synchronous send_turn also works end-to-end.
        sync_res = adapter.send_turn(sid, "second message")
        assert sync_res.status == "completed"
        assert sync_res.assistant_text == "Echo: second message"

        # Unsupported operations strictly raise CatalogUnsupportedError.
        assert adapter.supports_conditional_archive() is False
        assert adapter.find_by_marker(marker="m1") is None
        assert adapter.list_dependent_children(sid) == ([], True)

        with pytest.raises(CatalogUnsupportedError) as imp_err:
            adapter.import_transcript(
                cwd=str(work),
                title="t",
                messages=[CatalogImportMessage(role="user", text="hi")],
                marker="m1",
            )
        assert imp_err.value.code == "antigravity_full_import_unsupported"

        with pytest.raises(CatalogUnsupportedError) as inj_err:
            adapter.inject_context(session_id=sid, context_text="ctx", description="desc")
        assert inj_err.value.code == "antigravity_context_handoff_unsupported"

        with pytest.raises(CatalogUnsupportedError) as arc_err:
            adapter.archive_session(sid)
        assert arc_err.value.code == "antigravity_archive_unsupported"

        with pytest.raises(CatalogUnsupportedError):
            adapter.unarchive_session(sid)


# ----------------------------------------------------------------------------- Stage 5 App Tests


def _create_app_store_db(
    store_root: Path,
    *,
    row_count: int = 230,
    user_version: int = APP_INDEX_SUPPORTED_USER_VERSION,
) -> tuple[Path, list[Path]]:
    store_root.mkdir(parents=True, exist_ok=True)
    db_path = store_root / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute(f"PRAGMA user_version = {user_version};")
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            preview TEXT NOT NULL,
            step_count INTEGER NOT NULL,
            last_modified_time datetime NOT NULL,
            workspace_uris TEXT NOT NULL,
            status TEXT NOT NULL,
            source TEXT NOT NULL,
            project_id TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            parent_conversation_id TEXT NOT NULL,
            nesting_depth INTEGER NOT NULL,
            battle_id TEXT NOT NULL,
            winning_conversation_id TEXT NOT NULL,
            not_fully_idle numeric NOT NULL,
            killed numeric NOT NULL,
            last_user_input_time datetime NOT NULL,
            last_user_input_step_index INTEGER NOT NULL,
            app_data_dir TEXT NOT NULL,
            raw_summary BLOB,
            group_id TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE conversation_parents (
            conversation_id TEXT PRIMARY KEY NOT NULL,
            parent_id TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE conversations_fts (
            conversation_id TEXT,
            archived TEXT,
            title TEXT,
            user_body TEXT,
            agent_body TEXT
        );
        """
    )

    ws_a = store_root / "ws_alpha"
    ws_b = store_root / "ws_beta"
    ws_c = store_root / "ws_missing_folder"
    ws_a.mkdir(exist_ok=True)
    ws_b.mkdir(exist_ok=True)
    uri_a = ws_a.resolve().as_uri()
    uri_b = ws_b.resolve().as_uri()
    # Percent-encoded Windows drive URI + missing folder URI.
    uri_c = ws_c.resolve().as_uri().replace(":", "%3A", 1)

    base_dt = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    for i in range(row_count):
        cid = f"app_conv_{i:04d}"
        ts = (base_dt + timedelta(seconds=i)).isoformat()
        if i % 3 == 0:
            uris = json.dumps([uri_a, uri_b])  # Multi-root workspace
            pid = "proj_native_alpha"
        elif i % 3 == 1:
            uris = json.dumps([uri_b])
            pid = ""
        else:
            uris = json.dumps([uri_c])
            pid = ""

        parent_col = "app_conv_0000" if i == 1 else ""
        depth = 1 if i in {1, 2} else 0
        status = "CASCADE_RUN_STATUS_RUNNING" if i == 0 else "CASCADE_RUN_STATUS_IDLE"
        not_idle = 1 if i == 3 else 0

        conn.execute(
            """
            INSERT INTO conversation_summaries VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, 0, ?, 0, 'antigravity', NULL, ''
            )
            """,
            (
                cid,
                f"App Chat {i}",
                f"Preview text {i}",
                4,
                ts,
                uris,
                status,
                "app",
                pid,
                "antigravity",
                parent_col,
                depth,
                not_idle,
                ts,
            ),
        )
        if i == 2:
            conn.execute(
                "INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                (cid, "app_conv_0000"),
            )
        if i == 5:
            # Partial FTS table marks only conv 5 as archived and contains body text.
            conn.execute(
                "INSERT INTO conversations_fts "
                "VALUES (?, '1', ?, 'FTS USER BODY', 'FTS AGENT BODY')",
                (cid, f"App Chat {i}"),
            )
        elif i == 0:
            conn.execute(
                "INSERT INTO conversations_fts "
                "VALUES (?, '0', ?, 'SECRET FTS USER', 'SECRET FTS AGENT')",
                (cid, f"App Chat {i}"),
            )

    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    conn.close()

    # Create conversations/app_conv_0000.db (user_version=1, step_format=0 BLOB).
    conv_dir = store_root / "conversations"
    conv_dir.mkdir(exist_ok=True)
    conv_db = conv_dir / "app_conv_0000.db"
    c2 = sqlite3.connect(str(conv_db))
    c2.execute("PRAGMA journal_mode = WAL;")
    c2.execute(f"PRAGMA user_version = {APP_CONV_SUPPORTED_USER_VERSION};")
    c2.execute(
        """
        CREATE TABLE steps (
            idx INTEGER PRIMARY KEY,
            step_type INTEGER NOT NULL,
            status INTEGER NOT NULL,
            has_subtrajectory numeric NOT NULL,
            step_payload BLOB,
            step_format INTEGER NOT NULL
        );
        """
    )
    c2.execute(
        "INSERT INTO steps VALUES (0, 1, 2, 0, ?, 0), (1, 2, 2, 0, ?, 0)",
        (b"\x08\x01\x12\x05proto", b"\x08\x02\x12\x06binary"),
    )
    c2.commit()
    c2.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    c2.close()

    return db_path, [ws_a, ws_b, ws_c]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_app_readonly_sqlite_over_200_sessions_projects_and_limited_export(tmp_path: Path) -> None:
    gemini_dir = tmp_path / "gemini_app"
    store_root = gemini_dir / "antigravity"
    db_path, workspaces = _create_app_store_db(store_root, row_count=230)
    conv_db = store_root / "conversations" / "app_conv_0000.db"

    index_hash_before = _sha256_file(db_path)
    index_mtime_before = db_path.stat().st_mtime_ns
    conv_hash_before = _sha256_file(conv_db)
    conv_mtime_before = conv_db.stat().st_mtime_ns

    adapter = AntigravityAppCatalogAdapter(
        executable=None,
        settings={"gemini_dir": str(gemini_dir), "app_data_dir": "antigravity"},
    )
    with adapter:
        assert adapter.source_kind() == "antigravity"
        assert adapter.diagnostics == []
        assert adapter.supports_conditional_archive() is False
        assert adapter.create_project("p", [str(workspaces[0])], "k") is None

        # Projects extracted from workspace_uris (Windows file:/// URIs, multi-root, missing).
        proj_page = adapter.list_projects(limit=20)
        assert len(proj_page.items) == 3
        alpha_proj = next(
            p for p in proj_page.items if p.metadata.get("native_project_id") == "proj_native_alpha"
        )
        assert alpha_proj.metadata["client_variant"] == "app"
        assert alpha_proj.metadata["experimental"] is True
        assert alpha_proj.metadata["schema_user_version"] == APP_INDEX_SUPPORTED_USER_VERSION
        assert len(alpha_proj.roots) == 2  # Multi-root preserved!

        # Paginate all non-archived sessions (229 of 230; conv 5 is archived via conversations_fts).
        active_ids: list[str] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = adapter.list_sessions(archived=False, cursor=cursor, limit=45)
            active_ids.extend(s.external_session_id for s in page.items)
            if not page.has_more:
                assert page.next_cursor is None
                break
            assert page.next_cursor is not None
            assert page.next_cursor not in seen_cursors
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor

        assert len(active_ids) == 229
        assert len(set(active_ids)) == 229
        assert "app_conv_0005" not in active_ids
        # Ordered by last_modified_time DESC -> app_conv_0229 is first.
        assert active_ids[0] == "app_conv_0229"

        # Archived query returns conv 5 and marks fts_is_partial=True.
        archived_page = adapter.list_sessions(archived=True, limit=50)
        assert [s.external_session_id for s in archived_page.items] == ["app_conv_0005"]
        assert archived_page.items[0].metadata["fts_is_partial"] is True

        # Parent/branch relationships from both parent_conversation_id & conversation_parents.
        s1 = adapter.get_session("app_conv_0001")
        s2 = adapter.get_session("app_conv_0002")
        assert (
            s1 is not None
            and s1.parent_session_id == "app_conv_0000"
            and s1.session_kind == "branch"
        )
        assert (
            s2 is not None
            and s2.parent_session_id == "app_conv_0000"
            and s2.session_kind == "branch"
        )
        children, complete = adapter.list_dependent_children("app_conv_0000")
        assert complete is True
        assert children == ["app_conv_0001", "app_conv_0002"]

        # Activity detection for RUNNING and not_fully_idle vs idle.
        assert adapter.check_activity("app_conv_0000").active is True
        assert adapter.check_activity("app_conv_0003").active is True
        assert adapter.check_activity("app_conv_0004").active is False
        with pytest.raises(CatalogNotFoundError):
            adapter.check_activity("does-not-exist")

        # Stage 5 CRITICAL rule: read_all_messages NEVER uses conversations_fts body as export
        # and ALWAYS emits explicit limited_export warning.
        sess0, msgs0, warnings0 = adapter.read_all_messages("app_conv_0000")
        assert sess0.external_session_id == "app_conv_0000"
        assert msgs0 == []
        assert any(
            w.get("code") == "limited_export"
            and w.get("reason") == "app_protobuf_history_unverified"
            and w.get("conversation_user_version") == APP_CONV_SUPPORTED_USER_VERSION
            and w.get("step_count") == 2
            and w.get("step_format") == 0
            for w in warnings0
        )
        assert adapter.list_messages("app_conv_0000").items == []

        # Verification against read-only index succeeds without mutation.
        ver = adapter.verify_session(
            session_id="app_conv_0000",
            expected_cwd=str(workspaces[0]),
            expected_messages=[],
            mode="first_message_draft",
        )
        assert ver.passed is True
        assert ver.visible_in_listing is True
        assert ver.checked_via_separate_connection is True

    # Strictly read-only: index DB and conversation DB untouched!
    assert _sha256_file(db_path) == index_hash_before
    assert db_path.stat().st_mtime_ns == index_mtime_before
    assert _sha256_file(conv_db) == conv_hash_before
    assert conv_db.stat().st_mtime_ns == conv_mtime_before


def test_app_schema_version_mismatch_degrades_gracefully(tmp_path: Path) -> None:
    gemini_dir = tmp_path / "gemini_bad_schema"
    _create_app_store_db(gemini_dir / "antigravity", row_count=3, user_version=99)

    adapter = AntigravityAppCatalogAdapter(
        settings={"gemini_dir": str(gemini_dir), "app_data_dir": "antigravity"}
    )
    with adapter:
        assert adapter.list_projects().items == []
        assert adapter.list_sessions().items == []
        assert adapter.get_session("app_conv_0000") is None
        assert adapter.list_dependent_children("app_conv_0000") == ([], False)
        act = adapter.check_activity("app_conv_0000")
        assert act.known is False
        assert any(d.get("code") == "schema_version_mismatch" for d in adapter.diagnostics)


def test_app_writes_require_ls_address_and_invoke_agentapi_without_touching_sqlite(
    tmp_path: Path,
) -> None:
    gemini_dir = tmp_path / "gemini_agentapi"
    store_root = gemini_dir / "antigravity"
    db_path, workspaces = _create_app_store_db(store_root, row_count=2)
    hash_before = _sha256_file(db_path)

    # Without ls_address -> CatalogUnsupportedError.
    no_ls = AntigravityAppCatalogAdapter(
        settings={"gemini_dir": str(gemini_dir), "app_data_dir": "antigravity"}
    )
    with pytest.raises(CatalogUnsupportedError) as err1:
        no_ls.create_session(cwd=str(workspaces[0]), title="Test")
    assert err1.value.code == "antigravity_app_empty_session_unsupported"

    with pytest.raises(CatalogUnsupportedError) as err2:
        no_ls.send_turn("app_conv_0000", "hello")
    assert err2.value.code == "antigravity_app_ls_address_required"

    with pytest.raises(CatalogUnsupportedError):
        no_ls.import_transcript(cwd=str(workspaces[0]), title="t", messages=[], marker="m")
    with pytest.raises(CatalogUnsupportedError):
        no_ls.inject_context(session_id="app_conv_0000", context_text="c", description="d")
    with pytest.raises(CatalogUnsupportedError):
        no_ls.archive_session("app_conv_0000")
    with pytest.raises(CatalogUnsupportedError):
        no_ls.unarchive_session("app_conv_0000")

    # Fake agentapi CLI script invoked via platform wrapper.
    log_path = tmp_path / "agentapi_calls.jsonl"
    py_script = tmp_path / "fake_agentapi.py"
    py_script.write_text(
        textwrap.dedent(
            f"""
            import json
            import os
            import sys
            from pathlib import Path

            log_file = Path({str(log_path)!r})
            args = sys.argv[1:]
            entry = {{
                "args": args,
                "ls_address": os.environ.get("ANTIGRAVITY_LS_ADDRESS"),
                "csrf": os.environ.get("ANTIGRAVITY_CSRF_TOKEN"),
            }}
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\\n")

            if len(args) >= 2 and args[0] == "agentapi" and args[1] == "new-conversation":
                print(json.dumps({{"conversation_id": "app_new_999"}}))
            elif len(args) >= 2 and args[0] == "agentapi" and args[1] == "send-message":
                print(json.dumps({{"turn_id": "turn_777", "status": "completed", "reply": "ok"}}))
            elif (
                len(args) >= 2
                and args[0] == "agentapi"
                and args[1] == "get-conversation-metadata"
            ):
                print(json.dumps({{"status": "CASCADE_RUN_STATUS_IDLE"}}))
            else:
                sys.exit(2)
            """
        ).strip(),
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper = tmp_path / "language_server.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = tmp_path / "language_server.sh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

    with_ls = AntigravityAppCatalogAdapter(
        executable=str(wrapper),
        settings={
            "gemini_dir": str(gemini_dir),
            "app_data_dir": "antigravity",
            "ls_address": "127.0.0.1:43210",
            "ls_csrf_token": "tok_test_123",
        },
    )
    with with_ls:
        # Defect 6 fix: App create_session NEVER invokes agentapi new-conversation with title!
        with pytest.raises(CatalogUnsupportedError) as err_create:
            with_ls.create_session(cwd=str(workspaces[0]), title="AgentApiChat")
        assert err_create.value.code == "antigravity_app_empty_session_unsupported"
        assert not log_path.exists()

        turn = with_ls.send_turn("app_conv_0000", "ping")
        assert turn.turn_id == "turn_777"
        assert turn.status == "completed"
        assert turn.assistant_text == "ok"

    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    assert calls[0]["args"] == ["agentapi", "send-message", "app_conv_0000", "ping"]
    assert calls[0]["ls_address"] == "127.0.0.1:43210"
    assert calls[0]["csrf"] == "tok_test_123"
    # SQLite file was never modified by agentapi calls!
    assert _sha256_file(db_path) == hash_before


# ------------------------------------------------------------------ Store ID & Registry Tests


def test_compute_store_id_and_registry_build_for_profile(tmp_path: Path) -> None:
    gemini = str(tmp_path / "gem")

    cli_id = compute_store_id("antigravity", gemini_dir=gemini, client_variant="cli")
    app_id = compute_store_id("antigravity", gemini_dir=gemini, client_variant="app")
    assert cli_id.startswith("antigravity:")
    assert app_id.startswith("antigravity:")
    assert cli_id != app_id

    # Pointing CLI and App at the same physical folder produces identical store_id!
    shared_cli = compute_store_id(
        "antigravity", gemini_dir=gemini, app_data_dir="shared", client_variant="cli"
    )
    shared_app = compute_store_id(
        "antigravity", gemini_dir=gemini, app_data_dir="shared", client_variant="app"
    )
    assert shared_cli == shared_app

    registry = CatalogAdapterRegistry()
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")

    cli_profile = HarnessProfile(
        id="hp_cli",
        name="Antigravity CLI",
        harness_kind="antigravity",
        executable_path=str(fake_exe),
        settings_json=json.dumps({"client_variant": "cli", "gemini_dir": gemini}),
    )
    cli_adapter = registry.build_for_profile(cli_profile, workspace_path=str(tmp_path))
    assert isinstance(cli_adapter, AntigravityCliCatalogAdapter)
    assert cli_adapter.store_id() == cli_id

    cli_no_exe = HarnessProfile(
        id="hp_cli_no_exe",
        name="Antigravity CLI Missing Exe",
        harness_kind="antigravity",
        executable_path=None,
        settings_json=json.dumps({"client_variant": "cli"}),
    )
    with pytest.raises(CatalogUnavailableError):
        registry.build_for_profile(cli_no_exe)

    app_profile = HarnessProfile(
        id="hp_app",
        name="Antigravity App",
        harness_kind="antigravity",
        executable_path=None,
        settings_json=json.dumps({"client_variant": "app", "gemini_dir": gemini}),
    )
    app_adapter = registry.build_for_profile(app_profile)
    assert isinstance(app_adapter, AntigravityAppCatalogAdapter)
    assert app_adapter.store_id() == app_id


# ------------------------------------------------------------------ Optional Live Isolated Test


@pytest.mark.skipif(
    not (Path(os.environ.get("USERPROFILE", "")) / ".gemini" / "bin" / "agy.exe").is_file(),
    reason="Live agy.exe not installed at <USERPROFILE>\\.gemini\\bin\\agy.exe",
)
def test_live_isolated_offline_agy_create_and_verify_across_restart(tmp_path: Path) -> None:
    agy_exe = Path(os.environ["USERPROFILE"]) / ".gemini" / "bin" / "agy.exe"
    isolated_gemini = tmp_path / "isolated_gemini"
    isolated_ws = tmp_path / "isolated_workspace"
    isolated_ws.mkdir()

    adapter = AntigravityCliCatalogAdapter(
        str(agy_exe),
        settings={
            "client_variant": "cli",
            "gemini_dir": str(isolated_gemini),
            "app_data_dir": "antigravity-cli",
            "cloud_code_endpoint": "http://127.0.0.1:1",
        },
        workspace_path=str(isolated_ws),
        timeout=20.0,
    )
    with adapter:
        created = adapter.create_session(cwd=str(isolated_ws), title="Offline Verification")
        assert created.external_session_id
        assert created.metadata["hidden_until_first_turn"] is True

        # Separate offline process verifies persistence across restart with 0 LLM calls.
        ver = adapter.verify_session(
            session_id=created.external_session_id,
            expected_cwd=str(isolated_ws),
            expected_messages=[],
            mode="first_message_draft",
        )
        assert ver.passed is True
        assert ver.checked_via_separate_connection is True
        assert ver.visible_in_listing is False
        assert ver.mismatches == []
