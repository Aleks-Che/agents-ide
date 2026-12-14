"""Stage 0 isolated protocol verification for cross-harness chat transfer.

Verifies Codex App Server, OpenCode v2 HTTP/CLI/ACP, and Agents IDE SQLite
transfer primitives in strictly isolated temporary profiles and workspaces
against an in-process loopback OpenAI-compatible mock LLM provider.

Safety invariants:
- Never reads, writes, or modifies real user Codex/OpenCode home or data dirs.
- Never invokes external LLM APIs (0 external model calls).
- Terminates all spawned child process trees via ProcessGroup in finally blocks.
- Sanitizes all local paths and hostnames before writing the JSON report.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import queue
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from agents_ide.api.app import create_app
from agents_ide.config import Settings
from agents_ide.domain.schemas import (
    ChatArchive,
    ChatCreate,
    MessageCreate,
    ProjectCreate,
)
from agents_ide.errors import AppError
from agents_ide.persistence.models import Message as MessageModel
from agents_ide.services import chats as chat_service
from agents_ide.services import projects as project_service
from agents_ide.services.harness_discovery import discover_executables
from agents_ide.worker.processes import ProcessGroup

DUPLICATE_TITLE = "Duplicate Chat Title"
PYTHON_SNIPPET_CODEX = (
    "```python\ndef fib(n: int) -> int:\n    return n if n < 2 else fib(n - 1) + fib(n - 2)\n```"
)
PYTHON_SNIPPET_OPENCODE = "```python\ndef mul(a: int, b: int) -> int:\n    return a * b\n```"
PYTHON_SNIPPET_IDE = "```python\ndef greet(name: str) -> str:\n    return f'Hello, {name}!'\n```"
UNICODE_SAMPLE = "Привет, мир! 🚀"


class MockLLMServer:
    """Loopback OpenAI-compatible mock serving both /v1/responses and /v1/chat/completions."""

    def __init__(self) -> None:
        self.recorded: list[dict[str, Any]] = []
        self.reply_queue: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.recorded.append({"path": self.path, "body": body})
                idx = len(outer.recorded)
                reply_text = outer.reply_queue.pop(0) if outer.reply_queue else f"MOCK_REPLY_{idx}"

                if self.path.endswith("/responses"):
                    self._handle_responses(body, idx, reply_text)
                    return
                if self.path.endswith("/chat/completions"):
                    self._handle_chat_completions(body, idx, reply_text)
                    return
                self.send_response(404)
                self.end_headers()

            def _handle_responses(self, body: dict[str, Any], idx: int, reply_text: str) -> None:
                resp_id = f"resp_mock_{idx}"
                item_id = f"msg_mock_{idx}"
                model = body.get("model", "mock-codex")
                msg_item = {
                    "id": item_id,
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": reply_text, "annotations": []}],
                }
                if body.get("stream", True):
                    events = [
                        (
                            "response.created",
                            {
                                "type": "response.created",
                                "response": {
                                    "id": resp_id,
                                    "object": "response",
                                    "status": "in_progress",
                                    "model": model,
                                    "output": [],
                                },
                            },
                        ),
                        (
                            "response.output_item.added",
                            {
                                "type": "response.output_item.added",
                                "output_index": 0,
                                "item": {
                                    "id": item_id,
                                    "type": "message",
                                    "status": "in_progress",
                                    "role": "assistant",
                                    "content": [],
                                },
                            },
                        ),
                        (
                            "response.content_part.added",
                            {
                                "type": "response.content_part.added",
                                "item_id": item_id,
                                "output_index": 0,
                                "content_index": 0,
                                "part": {"type": "output_text", "text": "", "annotations": []},
                            },
                        ),
                        (
                            "response.output_text.delta",
                            {
                                "type": "response.output_text.delta",
                                "item_id": item_id,
                                "output_index": 0,
                                "content_index": 0,
                                "delta": reply_text,
                            },
                        ),
                        (
                            "response.output_text.done",
                            {
                                "type": "response.output_text.done",
                                "item_id": item_id,
                                "output_index": 0,
                                "content_index": 0,
                                "text": reply_text,
                            },
                        ),
                        (
                            "response.content_part.done",
                            {
                                "type": "response.content_part.done",
                                "item_id": item_id,
                                "output_index": 0,
                                "content_index": 0,
                                "part": {
                                    "type": "output_text",
                                    "text": reply_text,
                                    "annotations": [],
                                },
                            },
                        ),
                        (
                            "response.output_item.done",
                            {
                                "type": "response.output_item.done",
                                "output_index": 0,
                                "item": msg_item,
                            },
                        ),
                        (
                            "response.completed",
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": resp_id,
                                    "object": "response",
                                    "status": "completed",
                                    "model": model,
                                    "output": [msg_item],
                                    "usage": {
                                        "input_tokens": 12,
                                        "output_tokens": 6,
                                        "total_tokens": 18,
                                    },
                                },
                            },
                        ),
                    ]
                    payload = "".join(
                        f"event: {ev}\ndata: {json.dumps(data)}\n\n" for ev, data in events
                    ).encode("utf-8")
                    content_type = "text/event-stream"
                else:
                    payload = json.dumps(
                        {
                            "id": resp_id,
                            "object": "response",
                            "status": "completed",
                            "model": model,
                            "output": [msg_item],
                            "usage": {
                                "input_tokens": 12,
                                "output_tokens": 6,
                                "total_tokens": 18,
                            },
                        }
                    ).encode("utf-8")
                    content_type = "application/json"
                self._write(200, content_type, payload)

            def _handle_chat_completions(
                self, body: dict[str, Any], idx: int, reply_text: str
            ) -> None:
                common = {
                    "id": f"chatcmpl-mock-{idx}",
                    "model": body.get("model", "mock-oc"),
                    "created": int(time.time()),
                }
                if body.get("stream"):
                    chunks = [
                        {
                            **common,
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": reply_text},
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            **common,
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {
                                "prompt_tokens": 12,
                                "completion_tokens": 6,
                                "total_tokens": 18,
                            },
                        },
                    ]
                    payload = (
                        "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    content_type = "text/event-stream"
                else:
                    payload = json.dumps(
                        {
                            **common,
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": reply_text},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 12,
                                "completion_tokens": 6,
                                "total_tokens": 18,
                            },
                        }
                    ).encode("utf-8")
                    content_type = "application/json"
                self._write(200, content_type, payload)

            def _write(self, status: int, content_type: str, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.server.server_port)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def make_isolated_base_env(root: Path) -> dict[str, str]:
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


def make_codex_env(root: Path, mock_port: int) -> dict[str, str]:
    env = make_isolated_base_env(root)
    codex_home = Path(env["CODEX_HOME"])
    (codex_home / "config.toml").write_text(
        (
            'model = "mock-codex"\n'
            'model_provider = "localmock"\n\n'
            "[model_providers.localmock]\n"
            'name = "Local Mock"\n'
            f'base_url = "http://127.0.0.1:{mock_port}/v1"\n'
            'env_key = "MOCK_LOCAL_KEY"\n'
            'wire_api = "responses"\n'
        ),
        encoding="utf-8",
    )
    env["MOCK_LOCAL_KEY"] = "sk-local-mock"
    return env


def make_opencode_env(root: Path, mock_port: int) -> dict[str, str]:
    env = make_isolated_base_env(root)
    cfg_dir = Path(env["XDG_CONFIG_HOME"]) / "opencode"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "provider": {
            "localmock": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Local Mock",
                "options": {
                    "baseURL": f"http://127.0.0.1:{mock_port}/v1",
                    "apiKey": "sk-local-mock",
                },
                "models": {
                    "mock-oc": {
                        "name": "Mock OC",
                        "limit": {"context": 32768, "output": 4096},
                    }
                },
            }
        },
        "enabled_providers": ["localmock"],
        "model": "localmock/mock-oc",
        "small_model": "localmock/mock-oc",
        "permission": {"*": "deny"},
        "autoupdate": False,
        "share": "disabled",
        "mcp": {},
        "lsp": False,
        "formatter": False,
    }
    (cfg_dir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return env


def init_git_workspace(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    return path


def git_status_clean(path: Path) -> bool:
    res = subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip() == ""


class CodexRpcClient:
    """Minimal JSON-RPC client for isolated codex app-server stdio."""

    def __init__(
        self,
        executable: Path,
        workspace: Path,
        env: dict[str, str],
        *,
        experimental: bool = True,
    ) -> None:
        self.group = ProcessGroup()
        self.proc = self.group.popen_stdio(
            [str(executable), "app-server", "--listen", "stdio://"],
            workspace,
            env,
        )
        self.messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self.notifications: list[dict[str, Any]] = []
        self.request_id = 0

        def _read() -> None:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                with contextlib.suppress(ValueError):
                    self.messages.put(json.loads(line))
            self.messages.put({"_eof": True})

        self.reader = threading.Thread(target=_read, daemon=True)
        self.reader.start()

        init_params: dict[str, Any] = {
            "clientInfo": {"name": "agents_ide_stage0_probe", "version": "0.1.0"}
        }
        if experimental:
            init_params["capabilities"] = {"experimentalApi": True}
        self.init_response = self.call("initialize", init_params)
        self.notify("initialized", {})

    def notify(self, method: str, params: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"method": method, "params": params}) + "\n")
        self.proc.stdin.flush()

    def call(self, method: str, params: dict[str, Any], timeout: float = 25.0) -> dict[str, Any]:
        self.request_id += 1
        rid = self.request_id
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"id": rid, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.messages.get(timeout=max(0.05, deadline - time.monotonic()))
            if msg.get("_eof"):
                raise EOFError(f"Codex app-server closed while waiting for {method}")
            if "method" in msg:
                self.notifications.append(msg)
                continue
            if msg.get("id") == rid:
                return msg
        raise TimeoutError(f"Codex RPC timeout on {method}")

    def wait_turn(self, turn_id: str, timeout: float = 25.0) -> dict[str, Any]:
        for note in self.notifications:
            if (
                note.get("method") == "turn/completed"
                and note.get("params", {}).get("turn", {}).get("id") == turn_id
            ):
                return dict(note["params"]["turn"])
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.messages.get(timeout=max(0.05, deadline - time.monotonic()))
            if msg.get("_eof"):
                raise EOFError("Codex app-server closed while waiting for turn completion")
            if "method" in msg:
                self.notifications.append(msg)
                if (
                    msg.get("method") == "turn/completed"
                    and msg.get("params", {}).get("turn", {}).get("id") == turn_id
                ):
                    return dict(msg["params"]["turn"])
        raise TimeoutError(f"Codex turn timeout for {turn_id}")

    def close(self) -> None:
        self.group.close()
        with contextlib.suppress(Exception):
            self.proc.wait(timeout=5)
        self.reader.join(timeout=2)


class IsolatedOpenCodeServer:
    """Managed isolated opencode serve v2 process."""

    def __init__(self, executable: Path, workspace: Path, base_env: dict[str, str]) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = int(sock.getsockname()[1])
        self.password = secrets.token_urlsafe(24)
        self.env = dict(base_env)
        self.env["OPENCODE_SERVER_USERNAME"] = "opencode"
        self.env["OPENCODE_SERVER_PASSWORD"] = self.password
        self.group = ProcessGroup()
        self.proc = self.group.start(
            [str(executable), "serve", "--hostname", "127.0.0.1", "--port", str(self.port)],
            workspace,
            self.env,
        )
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.client = httpx.Client(
            base_url=self.base_url,
            auth=("opencode", self.password),
            timeout=25.0,
            trust_env=False,
        )
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            try:
                resp = self.client.get("/api/info", timeout=1.0)
                if resp.status_code == 200:
                    self.server_info = resp.json()
                    return
            except httpx.HTTPError:
                time.sleep(0.15)
        self.close()
        raise TimeoutError("Timed out waiting for isolated opencode serve /api/info")

    def wait_idle(self, session_id: str, timeout: float = 25.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            info = self.client.get(f"/api/session/{session_id}").json()["data"]
            times = info.get("time", {})
            if times.get("idle") and times.get("busy") and times["idle"] >= times["busy"]:
                return dict(info)
            time.sleep(0.15)
        raise TimeoutError(f"Timed out waiting for OpenCode session {session_id} idle")

    def close(self) -> None:
        self.client.close()
        self.group.close()
        with contextlib.suppress(Exception):
            self.proc.wait(timeout=5)


def inspect_codex_schema(executable: Path, root: Path, env: dict[str, str]) -> dict[str, Any]:
    out_normal = root / "codex_schema_normal"
    out_exp = root / "codex_schema_exp"
    out_normal.mkdir(parents=True, exist_ok=True)
    out_exp.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [str(executable), "app-server", "generate-json-schema", "--out", str(out_normal)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            str(executable),
            "app-server",
            "generate-json-schema",
            "--experimental",
            "--out",
            str(out_exp),
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    def _methods(schema_dir: Path) -> set[str]:
        bundle = json.loads(
            (schema_dir / "codex_app_server_protocol.schemas.json").read_text(encoding="utf-8")
        )
        client_req = bundle.get("definitions", {}).get("ClientRequest", {})
        result: set[str] = set()
        for variant in client_req.get("oneOf", []):
            vals = variant.get("properties", {}).get("method", {}).get("enum", [])
            if vals:
                result.add(vals[0])
        return result

    normal = _methods(out_normal)
    exp = _methods(out_exp)
    checked = [
        "thread/list",
        "thread/read",
        "thread/turns/list",
        "thread/items/list",
        "thread/start",
        "thread/resume",
        "thread/inject_items",
        "thread/archive",
        "thread/unarchive",
        "thread/fork",
        "thread/name/set",
        "thread/delete",
        "project/list",
        "project/create",
        "project/import",
    ]
    return {
        "normal_method_count": len(normal),
        "experimental_method_count": len(exp),
        "checked_methods": {
            m: ("normal" if m in normal else ("experimental_only" if m in exp else "absent"))
            for m in checked
        },
    }


def read_codex_transcript_paginated(
    rpc: CodexRpcClient, thread_id: str
) -> tuple[list[dict[str, str]], int]:
    """Read all turns of a Codex thread using paginated thread/turns/list(limit=1)."""
    messages: list[dict[str, str]] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "limit": 1,
            "itemsView": "full",
            "sortDirection": "asc",
        }
        if cursor is not None:
            params["cursor"] = cursor
        res = rpc.call("thread/turns/list", params)["result"]
        pages += 1
        for turn in res.get("data", []):
            for item in turn.get("items", []):
                if item.get("type") == "userMessage":
                    text = "\n".join(
                        part.get("text", "")
                        for part in item.get("content", [])
                        if part.get("type") == "text"
                    )
                    messages.append({"role": "user", "text": text})
                elif item.get("type") == "agentMessage":
                    messages.append({"role": "assistant", "text": item.get("text", "")})
        cursor = res.get("nextCursor")
        if not cursor:
            break
    return messages, pages


def build_opencode_transfer_payload(
    *,
    session_id: str,
    title: str,
    directory: str,
    messages: list[dict[str, str]],
    parent_id: str | None = None,
) -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    info: dict[str, Any] = {
        "id": session_id,
        "projectID": "global",
        "model": {"id": "mock-oc", "providerID": "localmock", "variant": "default"},
        "cost": 0,
        "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        "time": {"created": now_ms, "updated": now_ms},
        "title": title,
        "location": {"directory": directory},
    }
    if parent_id:
        info["parentID"] = parent_id
    oc_messages: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        ts = now_ms + idx + 1
        mid = f"msg_{secrets.token_hex(10)}"
        if msg["role"] == "user":
            oc_messages.append(
                {
                    "id": mid,
                    "type": "user",
                    "time": {"created": ts},
                    "text": msg["text"],
                }
            )
        else:
            oc_messages.append(
                {
                    "id": mid,
                    "type": "assistant",
                    "time": {"created": ts, "completed": ts + 1},
                    "agent": "build",
                    "model": {"id": "mock-oc", "providerID": "localmock", "variant": "default"},
                    "content": [{"type": "text", "text": msg["text"]}],
                    "finish": "stop",
                    "cost": 0,
                    "tokens": {
                        "input": 0,
                        "output": 0,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                }
            )
    return {"info": info, "messages": oc_messages}


def extract_opencode_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for msg in raw_messages:
        mtype = msg.get("type")
        if mtype == "user":
            out.append({"role": "user", "text": msg.get("text", "")})
        elif mtype == "assistant":
            text = "\n".join(
                part.get("text", "")
                for part in msg.get("content", [])
                if isinstance(part, dict) and part.get("type") == "text"
            )
            out.append({"role": "assistant", "text": text})
    return out


def to_codex_inject_items(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in messages:
        if msg["role"] == "user":
            items.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": msg["text"]}],
                }
            )
        else:
            items.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": msg["text"]}],
                }
            )
    return items


def probe_opencode_acp(
    executable: Path,
    workspace: Path,
    env: dict[str, str],
    imported_session_id: str,
) -> dict[str, Any]:
    group = ProcessGroup()
    proc = group.popen_stdio([str(executable), "acp"], workspace, env)
    q: queue.Queue[dict[str, Any]] = queue.Queue()

    def _read() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            with contextlib.suppress(ValueError):
                q.put(json.loads(line))
        q.put({"_eof": True})

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()

    def _call(rid: int, method: str, params: dict[str, Any]) -> tuple[dict[str, Any], list[dict]]:
        assert proc.stdin is not None
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n"
        )
        proc.stdin.flush()
        notifs: list[dict[str, Any]] = []
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            msg = q.get(timeout=max(0.05, deadline - time.monotonic()))
            if msg.get("_eof"):
                raise EOFError(f"ACP EOF waiting for {method}")
            if msg.get("id") == rid:
                return msg, notifs
            notifs.append(msg)
        raise TimeoutError(f"ACP timeout on {method}")

    try:
        init_res, _ = _call(
            1,
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "agents_ide_stage0_probe", "version": "0.1.0"},
            },
        )
        list_res, _ = _call(2, "session/list", {"cwd": str(workspace)})
        sessions = list_res.get("result", {}).get("sessions", [])
        imported_visible = any(s.get("sessionId") == imported_session_id for s in sessions)
        load_res, load_notifs = _call(
            3,
            "session/load",
            {"sessionId": imported_session_id, "cwd": str(workspace), "mcpServers": []},
        )
        replayed_types = [
            n.get("params", {}).get("update", {}).get("sessionUpdate")
            for n in load_notifs
            if n.get("method") == "session/update"
        ]
        new_res, _ = _call(4, "session/new", {"cwd": str(workspace), "mcpServers": []})
        agent_caps = init_res.get("result", {}).get("agentCapabilities", {})
        return {
            "protocol_version": init_res.get("result", {}).get("protocolVersion"),
            "agent_info": init_res.get("result", {}).get("agentInfo"),
            "load_session_supported": bool(agent_caps.get("loadSession")),
            "session_capabilities": sorted(agent_caps.get("sessionCapabilities", {}).keys()),
            "session_list_count": len(sessions),
            "imported_session_visible_in_acp": imported_visible,
            "session_load_ok": "result" in load_res,
            "session_load_replayed_updates": replayed_types,
            "session_new_ok": bool(new_res.get("result", {}).get("sessionId")),
        }
    finally:
        group.close()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        reader.join(timeout=2)


def run_probe(codex_exe: Path, opencode_exe: Path) -> dict[str, Any]:
    mock = MockLLMServer()
    try:
        with tempfile.TemporaryDirectory(
            prefix="agents-ide-stage0-transfer-", ignore_cleanup_errors=True
        ) as td:
            root = Path(td)
            base_env = make_isolated_base_env(root / "inspect")
            codex_version = subprocess.run(
                [str(codex_exe), "--version"],
                env=base_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            opencode_version = subprocess.run(
                [str(opencode_exe), "--version"],
                env=base_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            # Verify OpenCode path isolation via `opencode debug paths`
            oc_paths_out = subprocess.run(
                [str(opencode_exe), "debug", "paths"],
                env=base_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            oc_paths_isolated = all(
                str(root / "inspect") in line
                for line in oc_paths_out.splitlines()
                if any(
                    line.startswith(prefix)
                    for prefix in ("home ", "data ", "cache ", "config ", "state ", "db ")
                )
            )

            codex_schema = inspect_codex_schema(codex_exe, root / "inspect", base_env)

            # -----------------------------------------------------------------
            # A. CODEX SOURCE PROFILE & PRIMITIVES
            # -----------------------------------------------------------------
            ws_codex = init_git_workspace(root / "ws_codex")
            env_codex_src = make_codex_env(root / "codex_src", mock.port)

            rpc_no_exp = CodexRpcClient(codex_exe, ws_codex, env_codex_src, experimental=False)
            try:
                proj_without_exp = rpc_no_exp.call("project/list", {})
            finally:
                rpc_no_exp.close()

            rpc = CodexRpcClient(codex_exe, ws_codex, env_codex_src, experimental=True)
            try:
                codex_home_isolated = (
                    Path(rpc.init_response["result"]["codexHome"]).resolve()
                    == (root / "codex_src" / "codex_home").resolve()
                )

                proj_create = rpc.call(
                    "project/create",
                    {
                        "idempotencyKey": "stage0-proj-1",
                        "name": "Stage0 Codex Project",
                        "roots": [{"path": str(ws_codex)}],
                    },
                )
                proj_id = proj_create["result"]["project"]["id"]
                empty_project_recency = proj_create["result"]["project"]["recencyAt"]

                t1 = rpc.call(
                    "thread/start",
                    {
                        "cwd": str(ws_codex),
                        "model": "mock-codex",
                        "modelProvider": "localmock",
                        "sandbox": "read-only",
                        "approvalPolicy": "never",
                        "ephemeral": False,
                        "projectId": proj_id,
                    },
                )["result"]["thread"]
                tid1 = t1["id"]
                rpc.call("thread/name/set", {"threadId": tid1, "name": DUPLICATE_TITLE})

                mock.reply_queue.append(f"CODEX_ANS_ALPHA_01\n{PYTHON_SNIPPET_CODEX}")
                tr1 = rpc.call(
                    "turn/start",
                    {
                        "threadId": tid1,
                        "input": [
                            {
                                "type": "text",
                                "text": f"CODEX_CTRL_ALPHA_01\n{PYTHON_SNIPPET_CODEX}",
                            }
                        ],
                    },
                )
                rpc.wait_turn(tr1["result"]["turn"]["id"])

                mock.reply_queue.append(f"CODEX_ANS_BETA_02 {UNICODE_SAMPLE}")
                tr2 = rpc.call(
                    "turn/start",
                    {
                        "threadId": tid1,
                        "input": [{"type": "text", "text": f"CODEX_CTRL_BETA_02 {UNICODE_SAMPLE}"}],
                    },
                )
                rpc.wait_turn(tr2["result"]["turn"]["id"])

                # Second thread with duplicate title
                t2 = rpc.call(
                    "thread/start",
                    {
                        "cwd": str(ws_codex),
                        "model": "mock-codex",
                        "modelProvider": "localmock",
                        "sandbox": "read-only",
                        "approvalPolicy": "never",
                        "ephemeral": False,
                        "projectId": proj_id,
                    },
                )["result"]["thread"]
                tid2 = t2["id"]
                dup_name_resp = rpc.call(
                    "thread/name/set", {"threadId": tid2, "name": DUPLICATE_TITLE}
                )
                mock.reply_queue.append("CODEX_DUP_ANS_03")
                tr3 = rpc.call(
                    "turn/start",
                    {"threadId": tid2, "input": [{"type": "text", "text": "CODEX_DUP_GAMMA_03"}]},
                )
                rpc.wait_turn(tr3["result"]["turn"]["id"])

                # Paginated reads & filters
                tl_default_providers = rpc.call("thread/list", {"cwd": str(ws_codex)})["result"][
                    "data"
                ]
                tl_empty_providers = rpc.call(
                    "thread/list", {"cwd": str(ws_codex), "modelProviders": []}
                )["result"]["data"]
                tl_p1 = rpc.call(
                    "thread/list",
                    {"cwd": str(ws_codex), "modelProviders": ["localmock"], "limit": 1},
                )["result"]
                tl_p2 = rpc.call(
                    "thread/list",
                    {
                        "cwd": str(ws_codex),
                        "modelProviders": ["localmock"],
                        "limit": 1,
                        "cursor": tl_p1["nextCursor"],
                    },
                )["result"]
                tl_source_appserver = rpc.call(
                    "thread/list",
                    {"modelProviders": ["localmock"], "sourceKinds": ["appServer"]},
                )["result"]["data"]
                tl_source_vscode = rpc.call(
                    "thread/list",
                    {"modelProviders": ["localmock"], "sourceKinds": ["vscode"]},
                )["result"]["data"]

                codex_transcript, turns_pages = read_codex_transcript_paginated(rpc, tid1)
                items_p1 = rpc.call(
                    "thread/items/list", {"threadId": tid1, "limit": 2, "sortDirection": "asc"}
                )["result"]
                items_p2 = rpc.call(
                    "thread/items/list",
                    {
                        "threadId": tid1,
                        "limit": 2,
                        "sortDirection": "asc",
                        "cursor": items_p1["nextCursor"],
                    },
                )["result"]
                thread_read_meta = rpc.call(
                    "thread/read", {"threadId": tid1, "includeTurns": False}
                )["result"]["thread"]

                # project/import existing vs unknown thread ID
                proj_imp_ok = rpc.call(
                    "project/import",
                    {
                        "idempotencyKey": "stage0-imp-ok",
                        "name": "Stage0 Imported Proj",
                        "roots": [{"path": str(ws_codex)}],
                        "threads": [tid2],
                    },
                )
                proj_imp_bad = rpc.call(
                    "project/import",
                    {
                        "idempotencyKey": "stage0-imp-bad",
                        "name": "Stage0 Bad Proj",
                        "roots": [{"path": str(ws_codex)}],
                        "threads": ["foreign-nonexistent-id"],
                    },
                )

                # Fork (ordinary + attachToSource) + archive/unarchive
                fork_ord = rpc.call(
                    "thread/fork", {"threadId": tid1, "cwd": str(ws_codex), "ephemeral": False}
                )["result"]["thread"]
                fork_att = rpc.call(
                    "thread/fork",
                    {
                        "threadId": tid1,
                        "cwd": str(ws_codex),
                        "ephemeral": False,
                        "attachToSource": True,
                    },
                )["result"]["thread"]
                rpc.call("thread/archive", {"threadId": tid1})
                active_ids = {
                    x["id"]
                    for x in rpc.call(
                        "thread/list", {"archived": False, "modelProviders": ["localmock"]}
                    )["result"]["data"]
                }
                archived_ids = {
                    x["id"]
                    for x in rpc.call(
                        "thread/list", {"archived": True, "modelProviders": ["localmock"]}
                    )["result"]["data"]
                }
                att_archived = {
                    x["id"]
                    for x in rpc.call(
                        "thread/list",
                        {
                            "attachedToThreadId": tid1,
                            "archived": True,
                            "modelProviders": ["localmock"],
                        },
                    )["result"]["data"]
                }
                att_active = {
                    x["id"]
                    for x in rpc.call(
                        "thread/list",
                        {
                            "attachedToThreadId": tid1,
                            "archived": False,
                            "modelProviders": ["localmock"],
                        },
                    )["result"]["data"]
                }
            finally:
                rpc.close()

            # Restart Codex source app-server to verify persistence + unarchive + resume + turn
            rpc_restart = CodexRpcClient(codex_exe, ws_codex, env_codex_src, experimental=True)
            try:
                projects_after_restart = [
                    p["name"] for p in rpc_restart.call("project/list", {})["result"]["data"]
                ]
                archived_after_restart = {
                    x["id"]
                    for x in rpc_restart.call(
                        "thread/list", {"archived": True, "modelProviders": ["localmock"]}
                    )["result"]["data"]
                }
                unarch_resp = rpc_restart.call("thread/unarchive", {"threadId": tid1})
                active_after_unarchive = {
                    x["id"]
                    for x in rpc_restart.call(
                        "thread/list", {"archived": False, "modelProviders": ["localmock"]}
                    )["result"]["data"]
                }
                resumed_after_unarch = rpc_restart.call(
                    "thread/resume",
                    {
                        "threadId": tid1,
                        "cwd": str(ws_codex),
                        "model": "mock-codex",
                        "modelProvider": "localmock",
                    },
                )
                mock.reply_queue.append("CODEX_POST_UNARCH_REPLY")
                tr_post_unarch = rpc_restart.call(
                    "turn/start",
                    {
                        "threadId": tid1,
                        "input": [{"type": "text", "text": "CODEX_POST_UNARCH_TURN"}],
                    },
                )
                post_unarch_turn = rpc_restart.wait_turn(tr_post_unarch["result"]["turn"]["id"])
            finally:
                rpc_restart.close()

            codex_primitives = {
                "codex_home_isolated": codex_home_isolated,
                "default_thread_source_for_app_server": t1.get("source"),
                "history_mode": t1.get("historyMode"),
                "duplicate_titles_allowed": "result" in dup_name_resp,
                "thread_list_default_providers_count": len(tl_default_providers),
                "thread_list_empty_providers_count": len(tl_empty_providers),
                "thread_list_paginated_limit_1": {
                    "page1_count": len(tl_p1["data"]),
                    "page1_has_next_cursor": bool(tl_p1.get("nextCursor")),
                    "page1_has_backwards_cursor": bool(tl_p1.get("backwardsCursor")),
                    "page2_count": len(tl_p2["data"]),
                    "page2_has_next_cursor": bool(tl_p2.get("nextCursor")),
                },
                "thread_list_source_kinds_quirk": {
                    "appServer_count": len(tl_source_appserver),
                    "vscode_count": len(tl_source_vscode),
                },
                "thread_turns_list_pages_read": turns_pages,
                "thread_items_list_paginated_counts": [
                    len(items_p1["data"]),
                    len(items_p2["data"]),
                ],
                "thread_read_metadata_name": thread_read_meta.get("name"),
                "experimental_projects": {
                    "without_experimental_api_error": proj_without_exp.get("error"),
                    "empty_project_created": bool(proj_id),
                    "empty_project_recency_is_null": empty_project_recency is None,
                    "persisted_after_restart": "Stage0 Codex Project" in projects_after_restart,
                    "project_import_existing_thread_ok": "result" in proj_imp_ok,
                    "project_import_foreign_id_error": proj_imp_bad.get("error"),
                },
                "fork_and_archive": {
                    "ordinary_fork_created": bool(fork_ord.get("id")),
                    "ordinary_fork_parent_field": fork_ord.get("forkedFromId") == tid1,
                    "attached_fork_created": bool(fork_att.get("id")),
                    "attached_fork_parent_field": fork_att.get("attachedToThreadId") == tid1,
                    "parent_archived": tid1 in archived_ids and tid1 not in active_ids,
                    "ordinary_fork_cascaded": fork_ord["id"] in archived_ids,
                    "attached_fork_cascaded": fork_att["id"] in att_archived
                    and fork_att["id"] not in att_active,
                    "subagent_spawn_cascade": "unverified",
                    "archived_persisted_after_restart": tid1 in archived_after_restart,
                    "unarchive_ok": "result" in unarch_resp and tid1 in active_after_unarchive,
                    "resume_and_turn_after_unarchive_ok": (
                        "result" in resumed_after_unarch
                        and post_unarch_turn.get("status") == "completed"
                    ),
                },
                "workspace_git_clean": git_status_clean(ws_codex),
            }

            # -----------------------------------------------------------------
            # B. OPENCODE SOURCE PROFILE & PRIMITIVES
            # -----------------------------------------------------------------
            ws_oc_src = init_git_workspace(root / "ws_oc_src")
            env_oc_src = make_opencode_env(root / "oc_src", mock.port)
            srv_src = IsolatedOpenCodeServer(opencode_exe, ws_oc_src, env_oc_src)
            try:
                unauth_api_info = srv_src.client.get("/api/info", auth=None)
                unauth_api_session = srv_src.client.get("/api/session", auth=None)
                openapi_spec = srv_src.client.get("/openapi.json").json()
                openapi_paths = set(openapi_spec.get("paths", {}).keys())

                oc_s1 = srv_src.client.post(
                    "/api/session",
                    json={
                        "title": DUPLICATE_TITLE,
                        "location": {"directory": str(ws_oc_src)},
                        "model": {"providerID": "localmock", "id": "mock-oc"},
                    },
                ).json()["data"]
                oc_sid1 = oc_s1["id"]

                mock.reply_queue.append(f"OPENCODE_ANS_ALPHA_01\n{PYTHON_SNIPPET_OPENCODE}")
                srv_src.client.post(
                    f"/api/session/{oc_sid1}/prompt",
                    json={"text": f"OPENCODE_CTRL_ALPHA_01\n{PYTHON_SNIPPET_OPENCODE}"},
                )
                srv_src.wait_idle(oc_sid1)

                mock.reply_queue.append(f"OPENCODE_ANS_BETA_02 {UNICODE_SAMPLE}")
                srv_src.client.post(
                    f"/api/session/{oc_sid1}/prompt",
                    json={"text": f"OPENCODE_CTRL_BETA_02 {UNICODE_SAMPLE}"},
                )
                srv_src.wait_idle(oc_sid1)

                # Duplicate title session
                oc_s2 = srv_src.client.post(
                    "/api/session",
                    json={
                        "title": DUPLICATE_TITLE,
                        "location": {"directory": str(ws_oc_src)},
                        "model": {"providerID": "localmock", "id": "mock-oc"},
                    },
                ).json()["data"]
                oc_sid2 = oc_s2["id"]
                mock.reply_queue.append("OPENCODE_DUP_ANS_03")
                srv_src.client.post(
                    f"/api/session/{oc_sid2}/prompt", json={"text": "OPENCODE_DUP_GAMMA_03"}
                )
                srv_src.wait_idle(oc_sid2)

                # Pagination
                oc_sess_p1 = srv_src.client.get("/api/session", params={"limit": 1}).json()
                oc_sess_p2 = srv_src.client.get(
                    "/api/session", params={"limit": 1, "cursor": oc_sess_p1["cursor"]["next"]}
                ).json()
                oc_msg_p1 = srv_src.client.get(
                    f"/api/session/{oc_sid1}/message", params={"limit": 2, "order": "asc"}
                ).json()
                oc_msg_p2_with_order = srv_src.client.get(
                    f"/api/session/{oc_sid1}/message",
                    params={"limit": 2, "order": "asc", "cursor": oc_msg_p1["cursor"]["next"]},
                )
                oc_msg_p2 = srv_src.client.get(
                    f"/api/session/{oc_sid1}/message",
                    params={"limit": 2, "cursor": oc_msg_p1["cursor"]["next"]},
                ).json()

                # Reference exports (HTTP + CLI)
                oc_http_export = srv_src.client.get(
                    f"/api/experimental/session/{oc_sid1}/export"
                ).json()["data"]
                oc_transcript = extract_opencode_messages(oc_http_export["messages"])
                cli_export = subprocess.run(
                    [
                        str(opencode_exe),
                        "session",
                        "export",
                        "--server",
                        srv_src.base_url,
                        oc_sid1,
                    ],
                    env=srv_src.env,
                    cwd=str(ws_oc_src),
                    capture_output=True,
                    text=True,
                )
                cli_export_matches_http = (
                    cli_export.returncode == 0
                    and json.loads(cli_export.stdout)["info"]["id"] == oc_sid1
                )

                # Fork + subagent child + reversible archive
                oc_fork = srv_src.client.post(f"/api/session/{oc_sid1}/fork", json={}).json()[
                    "data"
                ]
                oc_child = srv_src.client.post(
                    "/api/session", json={"title": "Subagent Child", "parentID": oc_sid1}
                ).json()["data"]
                patch_arch = srv_src.client.patch(
                    f"/api/session/{oc_sid1}", json={"archived": True}
                )
                oc_list_no_param = {
                    x["id"] for x in srv_src.client.get("/api/session").json()["data"]
                }
                oc_list_archived_false = {
                    x["id"]
                    for x in srv_src.client.get(
                        "/api/session", params={"archived": "false"}
                    ).json()["data"]
                }
                oc_list_archived_true = {
                    x["id"]
                    for x in srv_src.client.get("/api/session", params={"archived": "true"}).json()[
                        "data"
                    ]
                }
                oc_fork_archived = bool(
                    srv_src.client.get(f"/api/session/{oc_fork['id']}")
                    .json()["data"]
                    .get("time", {})
                    .get("archived")
                )
                oc_child_archived = bool(
                    srv_src.client.get(f"/api/session/{oc_child['id']}")
                    .json()["data"]
                    .get("time", {})
                    .get("archived")
                )
            finally:
                srv_src.close()

            # Restart OpenCode source server to verify archived persists + unarchive + prompt
            srv_src_restart = IsolatedOpenCodeServer(opencode_exe, ws_oc_src, env_oc_src)
            try:
                oc_arch_persisted = bool(
                    srv_src_restart.client.get(f"/api/session/{oc_sid1}")
                    .json()["data"]
                    .get("time", {})
                    .get("archived")
                )
                patch_unarch = srv_src_restart.client.patch(
                    f"/api/session/{oc_sid1}", json={"archived": False}
                )
                oc_unarch_cleared = (
                    srv_src_restart.client.get(f"/api/session/{oc_sid1}")
                    .json()["data"]
                    .get("time", {})
                    .get("archived")
                    is None
                )
                mock.reply_queue.append("OPENCODE_POST_UNARCH_REPLY")
                srv_src_restart.client.post(
                    f"/api/session/{oc_sid1}/prompt", json={"text": "OPENCODE_POST_UNARCH_PROMPT"}
                )
                oc_post_unarch_info = srv_src_restart.wait_idle(oc_sid1)
            finally:
                srv_src_restart.close()

            opencode_primitives = {
                "paths_isolated": oc_paths_isolated,
                "openapi_endpoint": "/openapi.json",
                "openapi_path_count": len(openapi_paths),
                "v1_legacy_paths_present": {
                    "/session": "/session" in openapi_paths,
                    "/global/health": "/global/health" in openapi_paths,
                    "/doc": "/doc" in openapi_paths,
                },
                "v2_key_paths_present": {
                    p: p in openapi_paths
                    for p in (
                        "/api/info",
                        "/api/project",
                        "/api/session",
                        "/api/session/{sessionID}",
                        "/api/session/{sessionID}/message",
                        "/api/session/{sessionID}/prompt",
                        "/api/session/{sessionID}/synthetic",
                        "/api/session/{sessionID}/fork",
                        "/api/session/{sessionID}/interrupt",
                        "/api/experimental/session/import",
                        "/api/experimental/session/{sessionID}/export",
                    )
                },
                "auth_enforced_401": (
                    unauth_api_info.status_code == 401 and unauth_api_session.status_code == 401
                ),
                "duplicate_titles_allowed": oc_s1["title"] == oc_s2["title"] == DUPLICATE_TITLE,
                "session_list_paginated_limit_1": {
                    "page1_count": len(oc_sess_p1["data"]),
                    "page1_has_next_cursor": bool(oc_sess_p1["cursor"]["next"]),
                    "page2_count": len(oc_sess_p2["data"]),
                },
                "message_list_paginated_limit_2": {
                    "page1_count": len(oc_msg_p1["data"]),
                    "page2_with_order_error_status": oc_msg_p2_with_order.status_code,
                    "page2_without_order_count": len(oc_msg_p2["data"]),
                    "includes_idle_markers": any(
                        m.get("type") == "idle" for m in oc_http_export["messages"]
                    ),
                },
                "cli_export_matches_http": cli_export_matches_http,
                "fork_and_archive": {
                    "patch_archive_status": patch_arch.status_code,
                    "default_list_includes_archived_quirk": oc_sid1 in oc_list_no_param,
                    "archived_false_excludes_archived": oc_sid1 not in oc_list_archived_false,
                    "archived_true_includes_archived": oc_sid1 in oc_list_archived_true,
                    "fork_cascaded": oc_fork_archived,
                    "subagent_child_cascaded": oc_child_archived,
                    "archived_persisted_after_restart": oc_arch_persisted,
                    "patch_unarchive_status": patch_unarch.status_code,
                    "unarchive_clears_timestamp": oc_unarch_cleared,
                    "prompt_after_unarchive_ok": oc_post_unarch_info.get("outcome") == "succeeded",
                },
                "workspace_git_clean": git_status_clean(ws_oc_src),
            }

            # -----------------------------------------------------------------
            # C. CODEX -> OPENCODE (EMPTY TARGET + DUPLICATE + CHILD + SYNTHETIC)
            # -----------------------------------------------------------------
            ws_oc_dst = init_git_workspace(root / "ws_oc_dst")
            env_oc_dst = make_opencode_env(root / "oc_dst", mock.port)
            srv_dst = IsolatedOpenCodeServer(opencode_exe, ws_oc_dst, env_oc_dst)
            try:
                imp_sid_1 = f"ses_{secrets.token_hex(12)}"
                imp_sid_2 = f"ses_{secrets.token_hex(12)}"
                imp_child_sid = f"ses_{secrets.token_hex(12)}"

                payload_1 = build_opencode_transfer_payload(
                    session_id=imp_sid_1,
                    title=DUPLICATE_TITLE,
                    directory=str(ws_oc_dst),
                    messages=codex_transcript,
                )
                mock.recorded.clear()
                r_imp1 = srv_dst.client.post(
                    "/api/experimental/session/import",
                    json={**payload_1, "location": {"directory": str(ws_oc_dst)}},
                )
                llm_calls_during_import = len(mock.recorded)
                r_imp1_dup_id = srv_dst.client.post(
                    "/api/experimental/session/import",
                    json={**payload_1, "location": {"directory": str(ws_oc_dst)}},
                )

                # CLI import with colliding ID (check exit code quirk!)
                f_dup_id = root / "dup_id_import.json"
                f_dup_id.write_text(json.dumps(payload_1), encoding="utf-8")
                cli_dup_id = subprocess.run(
                    [
                        str(opencode_exe),
                        "session",
                        "import",
                        "--server",
                        srv_dst.base_url,
                        "--directory",
                        str(ws_oc_dst),
                        str(f_dup_id),
                    ],
                    env=srv_dst.env,
                    cwd=str(ws_oc_dst),
                    capture_output=True,
                    text=True,
                )

                # CLI import with FRESH ID and SAME title ("Duplicate Chat Title")
                payload_2 = build_opencode_transfer_payload(
                    session_id=imp_sid_2,
                    title=DUPLICATE_TITLE,
                    directory=str(ws_oc_dst),
                    messages=codex_transcript,
                )
                f_fresh = root / "fresh_title_dup_import.json"
                f_fresh.write_text(json.dumps(payload_2), encoding="utf-8")
                cli_fresh = subprocess.run(
                    [
                        str(opencode_exe),
                        "session",
                        "import",
                        "--server",
                        srv_dst.base_url,
                        "--directory",
                        str(ws_oc_dst),
                        str(f_fresh),
                    ],
                    env=srv_dst.env,
                    cwd=str(ws_oc_dst),
                    capture_output=True,
                    text=True,
                )

                # Child session import with parentID linkage
                payload_child = build_opencode_transfer_payload(
                    session_id=imp_child_sid,
                    title="Imported Child Session",
                    directory=str(ws_oc_dst),
                    messages=[{"role": "user", "text": "CHILD_CTRL_01"}],
                    parent_id=imp_sid_1,
                )
                r_imp_child = srv_dst.client.post(
                    "/api/experimental/session/import",
                    json={**payload_child, "location": {"directory": str(ws_oc_dst)}},
                )

                # Synthetic context handoff (resume=False)
                syn_sess = srv_dst.client.post(
                    "/api/session",
                    json={
                        "title": "Codex Handoff Synthetic",
                        "location": {"directory": str(ws_oc_dst)},
                        "model": {"providerID": "localmock", "id": "mock-oc"},
                    },
                ).json()["data"]
                syn_sid = syn_sess["id"]
                mock.recorded.clear()
                r_syn = srv_dst.client.post(
                    f"/api/session/{syn_sid}/synthetic",
                    json={
                        "text": f"HANDOFF_CODEX_CTX_99\n{PYTHON_SNIPPET_CODEX}",
                        "description": "Codex context handoff",
                        "resume": False,
                    },
                )
                llm_calls_during_synthetic = len(mock.recorded)
                syn_msgs_before_restart = srv_dst.client.get(
                    f"/api/session/{syn_sid}/message"
                ).json()["data"]
                syn_inbox_before_restart = srv_dst.client.get(
                    f"/api/session/{syn_sid}/inbox"
                ).json()["data"]
            finally:
                srv_dst.close()

            # Restart OpenCode target server!
            srv_dst_restart = IsolatedOpenCodeServer(opencode_exe, ws_oc_dst, env_oc_dst)
            try:
                dst_sessions_after = srv_dst_restart.client.get("/api/session").json()["data"]
                dst_ids_after = {s["id"] for s in dst_sessions_after}
                dst_children_after = srv_dst_restart.client.get(
                    "/api/session", params={"parentID": imp_sid_1}
                ).json()["data"]
                imp_msgs_after = extract_opencode_messages(
                    srv_dst_restart.client.get(
                        f"/api/session/{imp_sid_1}/message", params={"order": "asc"}
                    ).json()["data"]
                )

                # Follow-up prompt on imported session -> inspect mock LLM input
                mock.recorded.clear()
                mock.reply_queue.append("OC_IMPORTED_FOLLOWUP_OK")
                srv_dst_restart.client.post(
                    f"/api/session/{imp_sid_1}/prompt",
                    json={"text": "FOLLOWUP_AFTER_CODEX_IMPORT"},
                )
                srv_dst_restart.wait_idle(imp_sid_1)
                imp_followup_msgs = (
                    mock.recorded[-1]["body"].get("messages", []) if mock.recorded else []
                )
                imp_non_system_roles = [
                    m.get("role") for m in imp_followup_msgs if m.get("role") != "system"
                ]
                imp_sent_blob = json.dumps(imp_followup_msgs, ensure_ascii=False)

                # Synthetic inbox after restart + follow-up prompt
                syn_inbox_after_restart = srv_dst_restart.client.get(
                    f"/api/session/{syn_sid}/inbox"
                ).json()["data"]
                mock.recorded.clear()
                mock.reply_queue.append("OC_SYNTHETIC_FOLLOWUP_OK")
                srv_dst_restart.client.post(
                    f"/api/session/{syn_sid}/prompt",
                    json={"text": "FOLLOWUP_AFTER_SYNTHETIC"},
                )
                srv_dst_restart.wait_idle(syn_sid)
                syn_sent_blob = (
                    json.dumps(mock.recorded[-1]["body"].get("messages", []), ensure_ascii=False)
                    if mock.recorded
                    else ""
                )
                syn_msgs_after_followup = srv_dst_restart.client.get(
                    f"/api/session/{syn_sid}/message", params={"order": "asc"}
                ).json()["data"]
            finally:
                srv_dst_restart.close()

            # Verify imported session via OpenCode ACP
            acp_result = probe_opencode_acp(opencode_exe, ws_oc_dst, env_oc_dst, imp_sid_1)

            codex_to_opencode = {
                "full_import_http_status": r_imp1.status_code,
                "llm_calls_during_import": llm_calls_during_import,
                "preserves_caller_session_id": (
                    r_imp1.is_success and r_imp1.json()["data"]["id"] == imp_sid_1
                ),
                "duplicate_id_http_conflict_status": r_imp1_dup_id.status_code,
                "duplicate_id_cli_quirk": {
                    "exit_code": cli_dup_id.returncode,
                    "stderr": cli_dup_id.stderr.strip(),
                },
                "duplicate_title_with_fresh_id_cli_ok": (
                    cli_fresh.returncode == 0
                    and imp_sid_2 in cli_fresh.stdout
                    and {imp_sid_1, imp_sid_2}.issubset(dst_ids_after)
                ),
                "child_parent_id_preserved": (
                    r_imp_child.is_success
                    and any(c["id"] == imp_child_sid for c in dst_children_after)
                ),
                "persisted_after_restart": imp_sid_1 in dst_ids_after,
                "exact_transcript_match_after_restart": imp_msgs_after == codex_transcript,
                "followup_llm_verification": {
                    "llm_calls": 1 if imp_followup_msgs else 0,
                    "non_system_roles": imp_non_system_roles,
                    "ctrl_alpha_reached_model": "CODEX_CTRL_ALPHA_01" in imp_sent_blob,
                    "ans_alpha_reached_model": "CODEX_ANS_ALPHA_01" in imp_sent_blob,
                    "ctrl_beta_reached_model": "CODEX_CTRL_BETA_02" in imp_sent_blob,
                    "ans_beta_reached_model": "CODEX_ANS_BETA_02" in imp_sent_blob,
                    "code_block_reached_model": "def fib(n: int) -> int:" in imp_sent_blob,
                    "unicode_reached_model": UNICODE_SAMPLE in imp_sent_blob,
                },
                "synthetic_handoff": {
                    "http_status": r_syn.status_code,
                    "llm_calls_when_resume_false": llm_calls_during_synthetic,
                    "visible_in_messages_before_prompt": len(syn_msgs_before_restart) > 0,
                    "queued_in_inbox_before_restart": len(syn_inbox_before_restart) == 1,
                    "inbox_persisted_after_restart": len(syn_inbox_after_restart) == 1,
                    "context_reached_model_after_restart": (
                        "HANDOFF_CODEX_CTX_99" in syn_sent_blob
                        and "def fib(n: int) -> int:" in syn_sent_blob
                    ),
                    "message_types_after_followup": [
                        m.get("type") for m in syn_msgs_after_followup
                    ],
                },
                "acp_verification": acp_result,
                "workspace_git_clean": git_status_clean(ws_oc_dst),
            }

            # -----------------------------------------------------------------
            # D. OPENCODE -> CODEX (thread/inject_items + RESTART + FOLLOW-UP)
            # -----------------------------------------------------------------
            ws_codex_dst = init_git_workspace(root / "ws_codex_dst")
            env_codex_dst = make_codex_env(root / "codex_dst", mock.port)
            rpc_dst = CodexRpcClient(codex_exe, ws_codex_dst, env_codex_dst, experimental=True)
            try:
                dst_t = rpc_dst.call(
                    "thread/start",
                    {
                        "cwd": str(ws_codex_dst),
                        "model": "mock-codex",
                        "modelProvider": "localmock",
                        "sandbox": "read-only",
                        "approvalPolicy": "never",
                        "ephemeral": False,
                    },
                )["result"]["thread"]
                dst_tid = dst_t["id"]
                rpc_dst.call("thread/name/set", {"threadId": dst_tid, "name": DUPLICATE_TITLE})

                mock.recorded.clear()
                inj_resp = rpc_dst.call(
                    "thread/inject_items",
                    {"threadId": dst_tid, "items": to_codex_inject_items(oc_transcript)},
                )
                llm_calls_during_inject = len(mock.recorded)
                read_before = rpc_dst.call(
                    "thread/read", {"threadId": dst_tid, "includeTurns": True}
                )["result"]["thread"]
                turns_before = rpc_dst.call(
                    "thread/turns/list", {"threadId": dst_tid, "itemsView": "full"}
                )["result"]["data"]
                items_before = rpc_dst.call("thread/items/list", {"threadId": dst_tid})["result"][
                    "data"
                ]
                in_list_before = dst_tid in {
                    x["id"]
                    for x in rpc_dst.call("thread/list", {"modelProviders": ["localmock"]})[
                        "result"
                    ]["data"]
                }
            finally:
                rpc_dst.close()

            # Restart Codex target app-server!
            rpc_dst_restart = CodexRpcClient(
                codex_exe, ws_codex_dst, env_codex_dst, experimental=True
            )
            try:
                in_list_after_restart_pre_turn = dst_tid in {
                    x["id"]
                    for x in rpc_dst_restart.call("thread/list", {"modelProviders": ["localmock"]})[
                        "result"
                    ]["data"]
                }
                read_after_restart = rpc_dst_restart.call(
                    "thread/read", {"threadId": dst_tid, "includeTurns": True}
                )
                resume_after_restart = rpc_dst_restart.call(
                    "thread/resume",
                    {
                        "threadId": dst_tid,
                        "cwd": str(ws_codex_dst),
                        "model": "mock-codex",
                        "modelProvider": "localmock",
                    },
                )
                turns_after_restart = rpc_dst_restart.call(
                    "thread/turns/list", {"threadId": dst_tid, "itemsView": "full"}
                )["result"]["data"]
                items_after_restart = rpc_dst_restart.call(
                    "thread/items/list", {"threadId": dst_tid}
                )["result"]["data"]

                # Follow-up turn against local mock LLM!
                mock.recorded.clear()
                mock.reply_queue.append("CODEX_INJECTED_FOLLOWUP_OK")
                ft = rpc_dst_restart.call(
                    "turn/start",
                    {
                        "threadId": dst_tid,
                        "input": [{"type": "text", "text": "FOLLOWUP_AFTER_OPENCODE_INJECT"}],
                    },
                )
                rpc_dst_restart.wait_turn(ft["result"]["turn"]["id"])
                sent_input = mock.recorded[-1]["body"].get("input", []) if mock.recorded else []
                sent_blob = json.dumps(sent_input, ensure_ascii=False)
                injected_roles_seen_by_model = [
                    item.get("role")
                    for item in sent_input
                    if isinstance(item, dict)
                    and item.get("type") == "message"
                    and item.get("role") in ("user", "assistant")
                    and not any(
                        isinstance(p, dict)
                        and p.get("text", "").startswith("<environment_context>")
                        for p in item.get("content", [])
                    )
                ]
                in_list_after_first_turn = dst_tid in {
                    x["id"]
                    for x in rpc_dst_restart.call("thread/list", {"modelProviders": ["localmock"]})[
                        "result"
                    ]["data"]
                }
                turns_after_followup = rpc_dst_restart.call(
                    "thread/turns/list", {"threadId": dst_tid, "itemsView": "full"}
                )["result"]["data"]
                items_after_followup = rpc_dst_restart.call(
                    "thread/items/list", {"threadId": dst_tid}
                )["result"]["data"]
            finally:
                rpc_dst_restart.close()

            opencode_to_codex = {
                "inject_items_accepted": "result" in inj_resp,
                "llm_calls_during_inject": llm_calls_during_inject,
                "before_restart": {
                    "in_thread_list": in_list_before,
                    "thread_read_turns_count": len(read_before.get("turns", [])),
                    "turns_list_count": len(turns_before),
                    "items_list_count": len(items_before),
                },
                "after_restart_before_first_turn": {
                    "in_thread_list": in_list_after_restart_pre_turn,
                    "thread_read_ok": "result" in read_after_restart,
                    "thread_read_status": read_after_restart.get("result", {})
                    .get("thread", {})
                    .get("status", {})
                    .get("type"),
                    "thread_resume_ok": "result" in resume_after_restart,
                    "turns_list_count": len(turns_after_restart),
                    "items_list_count": len(items_after_restart),
                },
                "followup_llm_verification": {
                    "llm_calls": len(mock.recorded),
                    "conversation_roles_reached_model": injected_roles_seen_by_model,
                    "ctrl_alpha_reached_model": "OPENCODE_CTRL_ALPHA_01" in sent_blob,
                    "ans_alpha_reached_model": "OPENCODE_ANS_ALPHA_01" in sent_blob,
                    "ctrl_beta_reached_model": "OPENCODE_CTRL_BETA_02" in sent_blob,
                    "ans_beta_reached_model": "OPENCODE_ANS_BETA_02" in sent_blob,
                    "code_block_reached_model": "def mul(a: int, b: int) -> int:" in sent_blob,
                    "unicode_reached_model": UNICODE_SAMPLE in sent_blob,
                    "in_thread_list_after_first_turn": in_list_after_first_turn,
                    "turns_list_count_after_followup": len(turns_after_followup),
                    "items_list_types_after_followup": [
                        x["item"]["type"] for x in items_after_followup
                    ],
                    "injected_items_visible_in_ui_history_after_followup": any(
                        "OPENCODE_CTRL_ALPHA_01" in json.dumps(x) for x in items_after_followup
                    ),
                },
                "workspace_git_clean": git_status_clean(ws_codex_dst),
            }

            # -----------------------------------------------------------------
            # E. AGENTS IDE <-> CODEX AND AGENTS IDE <-> OPENCODE
            # -----------------------------------------------------------------
            ws_ide = init_git_workspace(root / "ws_ide")
            settings = Settings(
                data_dir=root / "ide_data", port=18799, frontend_dir=root / "ide_ui"
            )
            app = create_app(settings)
            ide_source_msgs = [
                {"role": "user", "text": f"IDE_CTRL_ALPHA_01\n{PYTHON_SNIPPET_IDE}"},
                {"role": "assistant", "text": f"IDE_ANS_ALPHA_01\n{PYTHON_SNIPPET_IDE}"},
                {"role": "user", "text": f"IDE_CTRL_BETA_02 {UNICODE_SAMPLE}"},
                {"role": "assistant", "text": f"IDE_ANS_BETA_02 {UNICODE_SAMPLE}"},
            ]
            with TestClient(app, base_url=settings.origin):
                sf = app.state.session_factory
                with sf() as db:
                    ide_proj = project_service.create_project(
                        db, ProjectCreate(name="IDE Stage0", workspace_path=str(ws_ide))
                    )
                    ide_chat = chat_service.create_chat(
                        db, ide_proj.id, ChatCreate(title=DUPLICATE_TITLE)
                    )
                    for m in ide_source_msgs:
                        chat_service.add_message(
                            db, ide_chat.id, MessageCreate(role=m["role"], content=m["text"])
                        )
                    db.commit()

                # Check duplicate title constraint + optimistic versioned archive/restore
                dup_title_conflict_code: str | None = None
                with sf() as db:
                    try:
                        chat_service.create_chat(db, ide_proj.id, ChatCreate(title=DUPLICATE_TITLE))
                    except AppError as exc:
                        dup_title_conflict_code = exc.code
                        db.rollback()

                stale_version_code: str | None = None
                with sf() as db:
                    try:
                        chat_service.archive_chat(
                            db, ide_chat.id, ChatArchive(archive=True, expected_version=999)
                        )
                    except AppError as exc:
                        stale_version_code = exc.code
                        db.rollback()

                with sf() as db:
                    archived_chat = chat_service.archive_chat(
                        db,
                        ide_chat.id,
                        ChatArchive(archive=True, expected_version=ide_chat.version),
                    )
                    db.commit()
                with sf() as db:
                    active_ide_chats = [c.id for c in chat_service.list_chats(db, ide_proj.id)]
                    all_ide_chats = [
                        c.id
                        for c in chat_service.list_chats(db, ide_proj.id, include_archived=True)
                    ]
                    restored_chat = chat_service.archive_chat(
                        db,
                        ide_chat.id,
                        ChatArchive(archive=False, expected_version=archived_chat.version),
                    )
                    db.commit()

                # Codex -> Agents IDE and OpenCode -> Agents IDE
                # Test both naive rapid add_message() (exposes Windows timestamp tie + random UUIDv4
                # ordering quirk) and explicit monotonic created_at insertion.
                with sf() as db:
                    c_from_codex_rapid = chat_service.create_chat(
                        db, ide_proj.id, ChatCreate(title=f"{DUPLICATE_TITLE} (from Codex rapid)")
                    )
                    for m in codex_transcript:
                        chat_service.add_message(
                            db,
                            c_from_codex_rapid.id,
                            MessageCreate(role=m["role"], content=m["text"]),
                        )

                    base_ts = time.time()
                    c_from_codex = chat_service.create_chat(
                        db, ide_proj.id, ChatCreate(title=f"{DUPLICATE_TITLE} (from Codex)")
                    )
                    for idx, m in enumerate(codex_transcript):
                        db.add(
                            MessageModel(
                                id=secrets.token_hex(16),
                                chat_id=c_from_codex.id,
                                role=m["role"],
                                content=m["text"],
                                archived_at=None,
                                version=1,
                                created_at=base_ts + idx * 0.001,
                            )
                        )
                    c_from_oc = chat_service.create_chat(
                        db, ide_proj.id, ChatCreate(title=f"{DUPLICATE_TITLE} (from OpenCode)")
                    )
                    for idx, m in enumerate(oc_transcript):
                        db.add(
                            MessageModel(
                                id=secrets.token_hex(16),
                                chat_id=c_from_oc.id,
                                role=m["role"],
                                content=m["text"],
                                archived_at=None,
                                version=1,
                                created_at=base_ts + idx * 0.001,
                            )
                        )
                    db.commit()

                # Read back in a fresh SQLite session (simulating restart)
                with sf() as db:
                    read_from_codex_rapid = [
                        {"role": m.role, "text": m.content}
                        for m in chat_service.list_messages(db, c_from_codex_rapid.id)
                    ]
                    read_from_codex = [
                        {"role": m.role, "text": m.content}
                        for m in chat_service.list_messages(db, c_from_codex.id)
                    ]
                    read_from_oc = [
                        {"role": m.role, "text": m.content}
                        for m in chat_service.list_messages(db, c_from_oc.id)
                    ]

            # Agents IDE -> OpenCode (full import + follow-up)
            srv_ide_to_oc = IsolatedOpenCodeServer(opencode_exe, ws_ide, env_oc_dst)
            try:
                ide_oc_sid = f"ses_{secrets.token_hex(12)}"
                ide_oc_payload = build_opencode_transfer_payload(
                    session_id=ide_oc_sid,
                    title="From Agents IDE",
                    directory=str(ws_ide),
                    messages=ide_source_msgs,
                )
                r_ide_oc = srv_ide_to_oc.client.post(
                    "/api/experimental/session/import",
                    json={**ide_oc_payload, "location": {"directory": str(ws_ide)}},
                )
                mock.recorded.clear()
                mock.reply_queue.append("IDE_TO_OC_FOLLOWUP_OK")
                srv_ide_to_oc.client.post(
                    f"/api/session/{ide_oc_sid}/prompt",
                    json={"text": "FOLLOWUP_IDE_TO_OC"},
                )
                srv_ide_to_oc.wait_idle(ide_oc_sid)
                ide_to_oc_blob = (
                    json.dumps(mock.recorded[-1]["body"].get("messages", []), ensure_ascii=False)
                    if mock.recorded
                    else ""
                )
            finally:
                srv_ide_to_oc.close()

            # Agents IDE -> Codex (context handoff via thread/inject_items + follow-up)
            rpc_ide_to_cx = CodexRpcClient(codex_exe, ws_ide, env_codex_dst, experimental=True)
            try:
                ide_cx_tid = rpc_ide_to_cx.call(
                    "thread/start",
                    {
                        "cwd": str(ws_ide),
                        "model": "mock-codex",
                        "modelProvider": "localmock",
                        "sandbox": "read-only",
                        "approvalPolicy": "never",
                        "ephemeral": False,
                    },
                )["result"]["thread"]["id"]
                inj_ide = rpc_ide_to_cx.call(
                    "thread/inject_items",
                    {"threadId": ide_cx_tid, "items": to_codex_inject_items(ide_source_msgs)},
                )
                mock.recorded.clear()
                mock.reply_queue.append("IDE_TO_CX_FOLLOWUP_OK")
                t_ide = rpc_ide_to_cx.call(
                    "turn/start",
                    {
                        "threadId": ide_cx_tid,
                        "input": [{"type": "text", "text": "FOLLOWUP_IDE_TO_CODEX"}],
                    },
                )
                rpc_ide_to_cx.wait_turn(t_ide["result"]["turn"]["id"])
                ide_to_cx_blob = (
                    json.dumps(mock.recorded[-1]["body"].get("input", []), ensure_ascii=False)
                    if mock.recorded
                    else ""
                )
            finally:
                rpc_ide_to_cx.close()

            agents_ide_results = {
                "duplicate_title_unique_constraint_code": dup_title_conflict_code,
                "optimistic_version_archive_conflict_code": stale_version_code,
                "archive_hides_from_active_list": ide_chat.id not in active_ide_chats
                and ide_chat.id in all_ide_chats,
                "restore_clears_archived": not restored_chat.archived,
                "codex_to_ide_rapid_add_message_preserves_order": (
                    read_from_codex_rapid == codex_transcript
                ),
                "codex_to_ide_monotonic_ts_exact_match": read_from_codex == codex_transcript,
                "opencode_to_ide_monotonic_ts_exact_match": read_from_oc == oc_transcript,
                "ide_to_opencode_full_import_ok": (
                    r_ide_oc.is_success
                    and "IDE_CTRL_ALPHA_01" in ide_to_oc_blob
                    and "IDE_ANS_BETA_02" in ide_to_oc_blob
                    and "def greet(name: str) -> str:" in ide_to_oc_blob
                ),
                "ide_to_codex_context_handoff_ok": (
                    "result" in inj_ide
                    and "IDE_CTRL_ALPHA_01" in ide_to_cx_blob
                    and "IDE_ANS_BETA_02" in ide_to_cx_blob
                    and "def greet(name: str) -> str:" in ide_to_cx_blob
                ),
                "workspace_git_clean": git_status_clean(ws_ide),
            }

            capability_matrix = {
                "codex_to_opencode": {
                    "full_import": "go",
                    "context_handoff": "go",
                    "first_message_draft": "go",
                    "archive_and_restore_source": "go_with_caveats",
                    "notes": (
                        "OpenCode POST /api/experimental/session/import preserves roles, order, "
                        "code blocks, Unicode, restart persistence, ACP visibility, and model "
                        "context with 0 LLM calls. Caller MUST generate a fresh unique ses_* ID "
                        "(colliding ID returns HTTP 409; CLI prints stderr but exits 0). "
                        "Codex source thread/archive+unarchive is reversible across restart; "
                        "fork/attached-fork did not cascade (subagent cascade unverified)."
                    ),
                },
                "opencode_to_codex": {
                    "full_import": "no-go",
                    "context_handoff": "go_with_caveats",
                    "first_message_draft": "go",
                    "archive_and_restore_source": "go",
                    "notes": (
                        "Codex thread/inject_items appends raw Responses API items to model-only "
                        "history (0 LLM calls, survives restart, reaches model with user/assistant "
                        "roles on follow-up turn), but injected items NEVER appear in thread/read, "
                        "thread/turns/list, or thread/items/list, and an inject-only thread is "
                        "omitted from thread/list until its first real turn completes. "
                        "OpenCode source PATCH archived=true/false is reversible across restart "
                        "(note GET /api/session omits filter by default; pass archived=false/true)."
                    ),
                },
                "agents_ide_to_opencode": {
                    "full_import": "go",
                    "context_handoff": "go",
                    "first_message_draft": "go",
                    "archive_and_restore_source": "go",
                    "notes": (
                        "Same OpenCode /api/experimental/session/import and /synthetic primitives; "
                        "Agents IDE archive_chat supports optimistic expected_version + restore."
                    ),
                },
                "opencode_to_agents_ide": {
                    "full_import": "go",
                    "context_handoff": "go",
                    "first_message_draft": "go",
                    "archive_and_restore_source": "go",
                    "notes": (
                        "Agents IDE SQLite Chat/Message stores exact roles/order/text when bulk "
                        "import writes strictly monotonic created_at (naive rapid add_message() "
                        "can tie on Windows clock ticks and reorder by random UUIDv4 id); "
                        "uq_chats_project_title requires title suffixing on duplicate titles."
                    ),
                },
                "agents_ide_to_codex": {
                    "full_import": "no-go",
                    "context_handoff": "go_with_caveats",
                    "first_message_draft": "go",
                    "archive_and_restore_source": "go",
                    "notes": (
                        "Same Codex thread/inject_items model-only limitation; full transcript "
                        "remains stored in Agents IDE."
                    ),
                },
                "codex_to_agents_ide": {
                    "full_import": "go",
                    "context_handoff": "go",
                    "first_message_draft": "go",
                    "archive_and_restore_source": "go_with_caveats",
                    "notes": (
                        "Paginated Codex thread/turns/list -> Agents IDE SQLite Chat/Message; "
                        "bulk import MUST use monotonic created_at (or sequence column) and "
                        "suffix duplicate titles due to uq_chats_project_title."
                    ),
                },
            }

            return {
                "observed_at": datetime.now(UTC).isoformat(),
                "fixture_version": 1,
                "stage": "harness_transfer_stage0",
                "platform": platform.platform(),
                "python": platform.python_version(),
                "external_model_calls": 0,
                "provider": "synthetic loopback OpenAI-compatible (Responses + Chat Completions)",
                "versions": {
                    "codex": codex_version,
                    "opencode": opencode_version,
                },
                "codex_schema": codex_schema,
                "codex_primitives": codex_primitives,
                "opencode_primitives": opencode_primitives,
                "directions": {
                    "codex_to_opencode": codex_to_opencode,
                    "opencode_to_codex": opencode_to_codex,
                    "agents_ide": agents_ide_results,
                },
                "capability_matrix": capability_matrix,
            }
    finally:
        mock.close()


def sanitize_report(obj: Any) -> Any:
    """Recursively strip any accidental local username or Windows home path."""
    home = str(Path.home())
    username = Path.home().name
    if isinstance(obj, dict):
        return {k: sanitize_report(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_report(v) for v in obj]
    if isinstance(obj, str):
        cleaned = obj.replace(home, "<USER_HOME>").replace(home.replace("\\", "/"), "<USER_HOME>")
        if username and len(username) >= 3:
            cleaned = cleaned.replace(f"\\{username}\\", "\\<USER>\\").replace(
                f"/{username}/", "/<USER>/"
            )
        return cleaned
    return obj


def main() -> int:
    discovered = discover_executables()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path, default=discovered.get("codex"))
    parser.add_argument("--opencode", type=Path, default=discovered.get("opencode"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    if not args.codex or not args.codex.is_file():
        parser.error("Provide an existing native codex executable via --codex")
    if not args.opencode or not args.opencode.is_file():
        parser.error("Provide an existing native opencode executable via --opencode")
    if args.output.exists() and not args.overwrite:
        parser.error("Output path already exists; pass --overwrite to replace it")

    report = sanitize_report(run_probe(args.codex.resolve(), args.opencode.resolve()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Saved sanitized Stage 0 report to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
