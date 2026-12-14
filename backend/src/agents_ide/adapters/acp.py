"""Generic Agent Client Protocol (ACP) JSON-RPC 2.0 over NDJSON stdio client.

Protocol invariants:
- Separate daemon reader threads for stdout (JSON-RPC NDJSON) and stderr (bounded ring).
- stdout and stderr are never mixed; stderr lines are redacted on diagnostic retrieval.
- Incoming server requests (e.g., ``session/request_permission``) execute in worker
  threads so waiting on interactive approval never deadlocks the stdout reader.
- Notifications execute in-order on the reader thread so streaming deltas preserve FIFO
  ordering relative to request responses.
- Oversized and malformed non-JSON lines on stdout are safely dropped and counted without
  corrupting protocol state or logging raw content/secrets.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_ide.engine.artifacts import sanitize

if TYPE_CHECKING:
    from types import TracebackType

    from agents_ide.worker.processes import ProcessGroup

logger = logging.getLogger(__name__)

DEFAULT_MAX_LINE_BYTES = 8 * 1024 * 1024  # 8 MiB per NDJSON line
DEFAULT_MAX_STDERR_LINES = 200
DEFAULT_MAX_STDERR_BYTES = 64 * 1024  # 64 KiB bounded stderr tail
_DRAIN_CHUNK_SIZE = 65536
_POLL_INTERVAL_SECONDS = 0.05

NotificationHandler = Callable[[str, dict[str, Any]], None]
ServerRequestHandler = Callable[[Any, str, dict[str, Any]], Any]


class AcpError(RuntimeError):
    """Structured JSON-RPC / ACP error."""

    def __init__(self, code: int | None, message: str, data: Any = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(f"ACP error ({code}): {message}" if code is not None else message)


class AcpTransportError(AcpError):
    """Raised when the underlying ACP stdio transport closes or fails mid-exchange."""

    def __init__(self, message: str = "ACP transport closed", data: Any = None) -> None:
        super().__init__(None, message, data=data)


class AcpTimeoutError(AcpError, TimeoutError):
    """Raised when an ACP JSON-RPC request exceeds its deadline."""

    def __init__(self, message: str = "ACP request timed out", data: Any = None) -> None:
        super().__init__(None, message, data=data)


@dataclass
class _PendingCall:
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: AcpError | None = None


class AcpClient:
    """Thread-safe ACP JSON-RPC 2.0 client over NDJSON stdio."""

    def __init__(
        self,
        process: subprocess.Popen[Any],
        *,
        group: ProcessGroup | None = None,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        max_stderr_lines: int = DEFAULT_MAX_STDERR_LINES,
        max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
    ) -> None:
        if process.stdin is None or process.stdout is None:
            raise OSError("ACP subprocess stdin/stdout must be piped")
        if max_line_bytes < 1024:
            raise ValueError("max_line_bytes must be at least 1024")
        self.process = process
        self.group = group
        self._max_line_bytes = max_line_bytes
        self._max_stderr_lines = max(1, max_stderr_lines)
        self._max_stderr_bytes = max(256, max_stderr_bytes)

        self._handler_lock = threading.RLock()
        self._on_notification: NotificationHandler | None = on_notification
        self._on_server_request: ServerRequestHandler | None = on_server_request

        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, _PendingCall] = {}
        self._next_id = 0

        self._stderr_lock = threading.Lock()
        self._stderr_lines: deque[str] = deque()
        self._stderr_bytes = 0

        self._closed = False
        self._eof = threading.Event()
        self._malformed_lines = 0
        self._oversized_lines = 0

        self._worker_lock = threading.Lock()
        self._workers: list[threading.Thread] = []

        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name="acp-stdout-reader", daemon=True
        )
        self._stderr_thread: threading.Thread | None = None
        if process.stderr is not None:
            self._stderr_thread = threading.Thread(
                target=self._read_stderr, name="acp-stderr-reader", daemon=True
            )
        self._stdout_thread.start()
        if self._stderr_thread is not None:
            self._stderr_thread.start()

    @classmethod
    def from_process(
        cls,
        process: subprocess.Popen[Any],
        *,
        group: ProcessGroup | None = None,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> AcpClient:
        return cls(
            process,
            group=group,
            on_notification=on_notification,
            on_server_request=on_server_request,
            max_line_bytes=max_line_bytes,
        )

    @classmethod
    def open(
        cls,
        argv: list[str],
        cwd: str | Path,
        env: dict[str, str] | None = None,
        *,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> AcpClient:
        from agents_ide.worker.processes import ProcessGroup

        group = ProcessGroup()
        try:
            process = group.popen_stdio(argv, Path(cwd), env)
            return cls(
                process,
                group=group,
                on_notification=on_notification,
                on_server_request=on_server_request,
                max_line_bytes=max_line_bytes,
            )
        except BaseException:
            group.close()
            raise

    def __enter__(self) -> AcpClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def malformed_line_count(self) -> int:
        return self._malformed_lines

    @property
    def oversized_line_count(self) -> int:
        return self._oversized_lines

    def set_handlers(
        self,
        *,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
    ) -> None:
        with self._handler_lock:
            self._on_notification = on_notification
            self._on_server_request = on_server_request

    def is_alive(self) -> bool:
        return not self._closed and not self._eof.is_set() and self.process.poll() is None

    def stderr_tail(self) -> str:
        """Return bounded, redacted stderr diagnostic lines (never mixed with stdout)."""
        with self._stderr_lock:
            raw = "\n".join(self._stderr_lines)
        return str(sanitize(raw))

    def _allocate_id(self) -> int:
        with self._pending_lock:
            self._next_id += 1
            return self._next_id

    def _send_envelope(self, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            if self._closed or self._eof.is_set() or self.process.stdin is None:
                raise AcpTransportError("ACP transport closed")
            try:
                stdin = self.process.stdin
                if hasattr(stdin, "encoding") and stdin.encoding:
                    stdin.write(encoded)
                else:
                    stdin.write(encoded.encode("utf-8"))
                stdin.flush()
            except (OSError, ValueError) as exc:
                raise AcpTransportError("ACP transport write failed") from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        envelope: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            envelope["params"] = params
        self._send_envelope(envelope)

    def respond(self, req_id: Any, result: Any) -> None:
        self._send_envelope({"jsonrpc": "2.0", "id": req_id, "result": result})

    def respond_error(self, req_id: Any, code: int, message: str, data: Any = None) -> None:
        error_obj: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error_obj["data"] = data
        self._send_envelope({"jsonrpc": "2.0", "id": req_id, "error": error_obj})

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> Any:
        req_id = self._allocate_id()
        pending = _PendingCall()
        with self._pending_lock:
            if self._closed or self._eof.is_set():
                raise AcpTransportError("ACP transport closed")
            self._pending[req_id] = pending

        envelope: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            envelope["params"] = params

        try:
            self._send_envelope(envelope)
        except BaseException:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise

        deadline = time.monotonic() + timeout if timeout is not None else float("inf")
        try:
            while True:
                if cancel_check is not None:
                    cancel_check()
                elif stop_event is not None and stop_event.is_set():
                    raise InterruptedError("ACP request interrupted")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AcpTimeoutError(f"ACP request timed out: {method}")
                if pending.event.wait(timeout=min(_POLL_INTERVAL_SECONDS, remaining)):
                    break
                if self._eof.is_set() and not pending.event.is_set():
                    raise AcpTransportError("ACP transport closed")
        except BaseException:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise

        if pending.error is not None:
            raise pending.error
        return pending.result

    def _fail_all_pending(self, reason: str) -> None:
        error = AcpTransportError(reason)
        with self._pending_lock:
            waiters = list(self._pending.values())
            self._pending.clear()
        for waiter in waiters:
            if waiter.error is None:
                waiter.error = error
            waiter.event.set()

    def _read_stdout(self) -> None:
        stdout = self.process.stdout
        assert stdout is not None
        limit = self._max_line_bytes
        try:
            while not self._closed:
                raw_line = stdout.readline(limit + 1)
                if not raw_line:
                    break
                if isinstance(raw_line, bytes):
                    newline = b"\n"
                    is_oversized = len(raw_line) > limit or (
                        len(raw_line) == limit + 1 and not raw_line.endswith(newline)
                    )
                    if is_oversized:
                        self._drain_oversized_line(stdout, newline)
                        self._oversized_lines += 1
                        logger.warning(
                            "ACP stdout line exceeded limit (%d bytes); dropped",
                            limit,
                        )
                        continue
                    text_line = raw_line.decode("utf-8", errors="replace")
                else:
                    is_oversized = len(raw_line) > limit or (
                        len(raw_line) == limit + 1 and not raw_line.endswith("\n")
                    )
                    if is_oversized:
                        self._drain_oversized_line(stdout, "\n")
                        self._oversized_lines += 1
                        logger.warning(
                            "ACP stdout line exceeded limit (%d chars); dropped",
                            limit,
                        )
                        continue
                    text_line = raw_line

                stripped = text_line.strip()
                if not stripped:
                    continue
                try:
                    message = json.loads(stripped)
                except ValueError:
                    self._malformed_lines += 1
                    logger.warning(
                        "ACP stdout non-JSON line ignored (length=%d)",
                        len(stripped),
                    )
                    continue
                if not isinstance(message, dict):
                    self._malformed_lines += 1
                    logger.warning("ACP stdout non-object JSON message ignored")
                    continue
                self._dispatch_message(message)
        except (OSError, ValueError):
            pass
        finally:
            self._eof.set()
            self._fail_all_pending("ACP transport closed")

    def _drain_oversized_line(self, stream: Any, newline: str | bytes) -> None:
        while not self._closed:
            chunk = stream.readline(_DRAIN_CHUNK_SIZE)
            if not chunk or chunk.endswith(newline):
                return

    def _dispatch_message(self, message: dict[str, Any]) -> None:
        has_id = "id" in message
        method = message.get("method")

        if has_id and isinstance(method, str):
            # Server-initiated JSON-RPC request (e.g., session/request_permission).
            # Dispatch in a dedicated worker thread so interactive waiting does not block stdout.
            req_id = message["id"]
            params = message.get("params")
            safe_params = params if isinstance(params, dict) else {}
            worker = threading.Thread(
                target=self._handle_server_request,
                args=(req_id, method, safe_params),
                name=f"acp-srv-req-{req_id}",
                daemon=True,
            )
            with self._worker_lock:
                self._workers = [t for t in self._workers if t.is_alive()]
                self._workers.append(worker)
            worker.start()
            return

        if has_id and method is None:
            # Response to a client request.
            req_id = message["id"]
            with self._pending_lock:
                waiter = self._pending.pop(req_id, None) if isinstance(req_id, int) else None
            if waiter is None:
                return
            err = message.get("error")
            if isinstance(err, dict):
                raw_code = err.get("code")
                code = raw_code if type(raw_code) is int else None
                msg = str(err.get("message") or "ACP error")
                waiter.error = AcpError(code, msg, data=err.get("data"))
            else:
                waiter.result = message.get("result")
            waiter.event.set()
            return

        if isinstance(method, str):
            # Notification from agent.
            params = message.get("params")
            safe_params = params if isinstance(params, dict) else {}
            with self._handler_lock:
                handler = self._on_notification
            if handler is not None:
                try:
                    handler(method, safe_params)
                except Exception:
                    logger.warning(
                        "ACP notification handler raised an error for method=%s",
                        method,
                    )

    def _handle_server_request(self, req_id: Any, method: str, params: dict[str, Any]) -> None:
        with self._handler_lock:
            handler = self._on_server_request
        if handler is None:
            with contextlib.suppress(AcpTransportError, OSError):
                self.respond_error(req_id, -32601, f"Method not supported: {method}")
            return
        try:
            result = handler(req_id, method, params)
        except AcpError as exc:
            with contextlib.suppress(AcpTransportError, OSError):
                self.respond_error(
                    req_id,
                    exc.code if exc.code is not None else -32000,
                    exc.message,
                    data=exc.data,
                )
            return
        except Exception:
            logger.warning("ACP server request handler failed for method=%s", method)
            with contextlib.suppress(AcpTransportError, OSError):
                self.respond_error(req_id, -32603, "Internal client handler error")
            return
        with contextlib.suppress(AcpTransportError, OSError):
            self.respond(req_id, result)

    def _read_stderr(self) -> None:
        stderr = self.process.stderr
        if stderr is None:
            return
        try:
            while not self._closed:
                raw_line = stderr.readline(4096)
                if not raw_line:
                    break
                if isinstance(raw_line, bytes):
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                else:
                    line = raw_line.rstrip("\r\n")
                line_bytes = len(line.encode("utf-8", errors="replace"))
                with self._stderr_lock:
                    self._stderr_lines.append(line)
                    self._stderr_bytes += line_bytes
                    while (
                        len(self._stderr_lines) > self._max_stderr_lines
                        or self._stderr_bytes > self._max_stderr_bytes
                    ) and self._stderr_lines:
                        dropped = self._stderr_lines.popleft()
                        self._stderr_bytes -= len(dropped.encode("utf-8", errors="replace"))
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._eof.set()
        self._fail_all_pending("ACP client closed")

        if self.group is not None:
            with contextlib.suppress(Exception):
                self.group.close()

        if self.process.poll() is None:
            with contextlib.suppress(OSError):
                self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    self.process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    self.process.wait(timeout=2)

        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError, ValueError):
                    pipe.close()

        self._stdout_thread.join(timeout=1.5)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.5)
        with self._worker_lock:
            workers = list(self._workers)
        for worker in workers:
            worker.join(timeout=1.0)
