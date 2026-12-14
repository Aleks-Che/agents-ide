"""Owned Antigravity CLI (ACP) runtime, settings validation, store identity, and probes.

Stage 0 verified facts for ``agy.exe 1.5.16``:
- CLI ACP command: ``[executable, "acp", "--stdio", "--disable-telemetry", ...]``
- Default stores: ``~/.gemini/antigravity-cli`` (CLI) vs ``~/.gemini/antigravity`` (App).
- App execution over ACP is NOT verified and is strictly gated when ``execution=True``.
- App probes are strictly read-only (SQLite ``?mode=ro`` on ``conversation_summaries.db``).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from agents_ide.adapters.acp import AcpClient, AcpError
from agents_ide.engine.commands import command_environment
from agents_ide.errors import AppError

if TYPE_CHECKING:
    from agents_ide.worker.processes import ProcessRegistryEntry, ProcessSupervisor

ANTIGRAVITY_CLIENT_VARIANTS: tuple[str, ...] = ("cli", "app")
ANTIGRAVITY_PERMISSION_MODES: tuple[str, ...] = ("default", "accept-edits", "plan", "bypass")
SUPPORTED_APP_DB_USER_VERSION = 3
DEFAULT_START_TIMEOUT_SECONDS = 30.0
DEFAULT_PROBE_TIMEOUT_SECONDS = 10.0
_MODELS_PROBE_TIMEOUT_SECONDS = 5.0
_VERSION_PROBE_TIMEOUT_SECONDS = 5.0
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", ""})
_STRING_SETTING_KEYS = (
    "gemini_dir",
    "app_data_dir",
    "ls_address",
    "ls_csrf_token",
    "cloud_code_endpoint",
)
_FLAG_TOKEN = re.compile(r"^--?[A-Za-z0-9][A-Za-z0-9._:=/-]{0,127}\Z")
_VERSION_PATTERN = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?)\b")


def _canonical_path(path: str | Path) -> str:
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return os.path.abspath(os.path.expanduser(str(path)))


def _path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(_canonical_path(path)))


def _normalize_remote_ls_address(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    candidate = text if "://" in text else f"http://{text}"
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return None
    scheme = (parsed.scheme or "http").lower()
    port = parsed.port
    return f"{scheme}://{host}:{port}" if port else f"{scheme}://{host}"


def validate_settings(settings: dict[str, Any], *, execution: bool = True) -> None:
    """Validate Antigravity harness profile settings."""
    if not isinstance(settings, dict):
        raise AppError("configuration_invalid", "Antigravity settings must be an object", 409)
    if settings.get("env"):
        raise AppError(
            "configuration_invalid",
            "Antigravity environment is server-managed",
            409,
        )

    raw_variant = settings.get("client_variant")
    variant = "cli" if raw_variant is None else raw_variant
    if not isinstance(variant, str) or variant not in ANTIGRAVITY_CLIENT_VARIANTS:
        raise AppError(
            "configuration_invalid",
            f"Unsupported Antigravity client_variant: {variant!r}",
            409,
        )
    if execution and variant == "app":
        raise AppError(
            "antigravity_app_execution_unsupported",
            "Antigravity App execution via ACP is not verified; use client_variant='cli'",
            422,
        )

    raw_mode = settings.get("permission_mode")
    mode = "default" if raw_mode is None else raw_mode
    if not isinstance(mode, str) or mode not in ANTIGRAVITY_PERMISSION_MODES:
        raise AppError(
            "configuration_invalid",
            f"Invalid Antigravity permission_mode: {mode!r}",
            409,
        )

    for bool_key in ("auto_approve", "sandbox"):
        if (
            bool_key in settings
            and settings[bool_key] is not None
            and type(settings[bool_key]) is not bool
        ):
            raise AppError(
                "configuration_invalid",
                f"Antigravity {bool_key} must be a boolean",
                409,
            )

    for str_key in _STRING_SETTING_KEYS:
        if str_key in settings and settings[str_key] is not None:
            value = settings[str_key]
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise AppError(
                    "configuration_invalid",
                    f"Antigravity {str_key} must be a non-empty string",
                    409,
                )

    app_data_dir = settings.get("app_data_dir")
    if isinstance(app_data_dir, str):
        app_path = Path(app_data_dir.strip())
        if app_path.is_absolute() or ".." in app_path.parts:
            raise AppError(
                "configuration_invalid",
                "Antigravity app_data_dir must be a relative subpath without '..'",
                409,
            )

    endpoint = settings.get("cloud_code_endpoint")
    if isinstance(endpoint, str):
        parsed = urlsplit(endpoint.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise AppError(
                "configuration_invalid",
                "Antigravity cloud_code_endpoint must be a valid http(s) URL",
                409,
            )

    extra_args = settings.get("extra_args")
    if extra_args is not None:
        if not isinstance(extra_args, list) or len(extra_args) > 32:
            raise AppError(
                "configuration_invalid",
                "Antigravity extra_args must be a list of up to 32 strings",
                409,
            )
        for item in extra_args:
            if not isinstance(item, str) or not item or "\x00" in item:
                raise AppError(
                    "configuration_invalid",
                    "Antigravity extra_args entries must be non-empty strings",
                    409,
                )
            if not _FLAG_TOKEN.fullmatch(item):
                raise AppError(
                    "configuration_invalid",
                    f"Invalid Antigravity extra flag: {item!r}",
                    409,
                )


def resolve_store_root(settings: dict[str, Any] | None) -> Path:
    """Resolve the physical Antigravity store root directory."""
    cfg = settings or {}
    variant = cfg.get("client_variant") or "cli"
    gemini_raw = cfg.get("gemini_dir")
    gemini_dir = (
        Path(gemini_raw.strip()).expanduser()
        if isinstance(gemini_raw, str) and gemini_raw.strip()
        else Path.home() / ".gemini"
    )
    default_subpath = "antigravity" if variant == "app" else "antigravity-cli"
    app_data_raw = cfg.get("app_data_dir")
    app_data_subpath = (
        app_data_raw.strip()
        if isinstance(app_data_raw, str) and app_data_raw.strip()
        else default_subpath
    )
    return Path(_canonical_path(gemini_dir / app_data_subpath))


def antigravity_store_id(settings: dict[str, Any] | None) -> str:
    """Compute a canonical, deterministic Antigravity store identifier.

    Two configurations pointing to the same physical store produce the exact same
    ``store_id``. If a non-loopback ``ls_address`` is configured, it is included.
    """
    cfg = settings or {}
    root = resolve_store_root(cfg)
    path_key = _path_key(root)
    remote_ls = _normalize_remote_ls_address(
        cfg.get("ls_address") if isinstance(cfg.get("ls_address"), str) else None
    )
    if remote_ls:
        canonical = f"antigravity-store:{path_key}|ls:{remote_ls}"
    else:
        canonical = f"antigravity-store:{path_key}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"antigravity:{digest}"


def antigravity_environment() -> dict[str, str]:
    """Minimal safe OS environment for Antigravity subprocesses."""
    env = command_environment()
    for key in (
        "USERPROFILE",
        "HOME",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def build_acp_command(executable: str, settings: dict[str, Any] | None = None) -> list[str]:
    """Build the validated ``agy acp`` command line."""
    cfg = dict(settings or {})
    validate_settings(cfg, execution=True)
    argv = [executable, "acp", "--stdio", "--disable-telemetry"]
    gemini_dir = cfg.get("gemini_dir")
    if isinstance(gemini_dir, str) and gemini_dir.strip():
        argv.extend(["--gemini-dir", gemini_dir.strip()])
    app_data_dir = cfg.get("app_data_dir")
    if isinstance(app_data_dir, str) and app_data_dir.strip():
        argv.extend(["--app-data-dir", app_data_dir.strip()])
    if cfg.get("sandbox") is True:
        argv.append("--sandbox")
    if cfg.get("permission_mode") == "bypass":
        argv.append("--dangerously-skip-permissions")
    endpoint = cfg.get("cloud_code_endpoint")
    if isinstance(endpoint, str) and endpoint.strip():
        argv.extend(["--cloud_code_endpoint", endpoint.strip()])
    extra_args = cfg.get("extra_args")
    if isinstance(extra_args, list):
        argv.extend(extra_args)
    return argv


def _run_short_command(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    timeout: float,
    check: Callable[[], None] | None = None,
) -> tuple[int | None, str, str]:
    from agents_ide.worker.processes import ProcessGroup

    group = ProcessGroup()
    try:
        proc = group.popen_stdio(argv, cwd, env)
        deadline = time.monotonic() + timeout
        while True:
            if check:
                check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "", ""
            try:
                stdout, stderr = proc.communicate(timeout=min(0.1, remaining))
                return proc.returncode, stdout or "", stderr or ""
            except subprocess.TimeoutExpired:
                continue
    except OSError:
        return None, "", ""
    finally:
        group.close()


def _extract_version(text: str) -> str | None:
    for line in text.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        match = _VERSION_PATTERN.search(cleaned)
        if match:
            return match.group(1)
    for line in text.splitlines():
        cleaned = line.strip()
        if cleaned and cleaned.isprintable():
            return cleaned[:128]
    return None


def fetch_antigravity_version(
    executable: str,
    *,
    check: Callable[[], None] | None = None,
    timeout: float = _VERSION_PROBE_TIMEOUT_SECONDS,
) -> str | None:
    code, stdout, stderr = _run_short_command(
        [executable, "--version"],
        Path(executable).parent if Path(executable).parent.exists() else Path.cwd(),
        antigravity_environment(),
        timeout=timeout,
        check=check,
    )
    if code != 0:
        return None
    return _extract_version(stdout or stderr)


def _parse_models_output(raw_output: str) -> list[dict[str, Any]]:
    text = raw_output.strip()
    if not text:
        return []
    # 1. JSON array or object payload
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if parsed is not None:
        items: list[Any]
        if isinstance(parsed, list):
            items = parsed
        elif isinstance(parsed, dict):
            raw_models = parsed.get("models") or parsed.get("data") or parsed.get("availableModels")
            items = raw_models if isinstance(raw_models, list) else []
        else:
            items = []
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            if isinstance(item, str) and item.strip():
                mid = item.strip()
                if mid not in seen:
                    seen.add(mid)
                    result.append({"id": mid, "name": mid, "metadata": {"source": "cli_models"}})
            elif isinstance(item, dict):
                mid_val = item.get("id") or item.get("modelId") or item.get("name")
                if not isinstance(mid_val, str) or not mid_val.strip():
                    continue
                mid = mid_val.strip()
                if mid in seen:
                    continue
                seen.add(mid)
                name = str(item.get("name") or item.get("displayName") or mid)
                meta = {
                    k: v
                    for k, v in item.items()
                    if k not in {"id", "modelId", "name", "displayName"}
                }
                meta.setdefault("source", "cli_models")
                result.append({"id": mid, "name": name, "metadata": meta})
        return result

    # 2. Plain text lines / table fallback (e.g., "model-id  Display Name")
    models: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if (
            not stripped
            or stripped.startswith(("#", "-", "="))
            or stripped.lower().startswith(("available models", "models:", "id ", "model "))
        ):
            continue
        cleaned = stripped.lstrip("*-• ").strip()
        if not cleaned:
            continue
        parts = re.split(r"\s{2,}|\t", cleaned, maxsplit=1)
        token = parts[0].split()[0] if parts else ""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{1,127}", token):
            continue
        if token in seen_ids:
            continue
        seen_ids.add(token)
        display = parts[1].strip() if len(parts) > 1 and parts[1].strip() else token
        models.append({"id": token, "name": display, "metadata": {"source": "cli_models"}})
    return models


def _query_cli_models(
    executable: str,
    settings: dict[str, Any],
    workspace: Path,
    *,
    timeout: float = _MODELS_PROBE_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    argv = [executable, "models"]
    gemini_dir = settings.get("gemini_dir")
    if isinstance(gemini_dir, str) and gemini_dir.strip():
        argv.extend(["--gemini-dir", gemini_dir.strip()])
    app_data_dir = settings.get("app_data_dir")
    if isinstance(app_data_dir, str) and app_data_dir.strip():
        argv.extend(["--app-data-dir", app_data_dir.strip()])
    endpoint = settings.get("cloud_code_endpoint")
    if isinstance(endpoint, str) and endpoint.strip():
        argv.extend(["--cloud_code_endpoint", endpoint.strip()])
    code, stdout, _ = _run_short_command(
        argv, workspace, antigravity_environment(), timeout=timeout
    )
    if code != 0 or not stdout.strip():
        return []
    return _parse_models_output(stdout)


def _check_app_db_readonly(store_root: Path) -> int | None:
    """Inspect conversation_summaries.db strictly read-only without creating or mutating it."""
    db_path = store_root / "conversation_summaries.db"
    if not db_path.is_file():
        return None
    encoded = quote(db_path.resolve().as_posix(), safe="/:")
    uri = f"file:{encoded}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        version = int(row[0]) if row else 0
    finally:
        conn.close()
    if version != SUPPORTED_APP_DB_USER_VERSION:
        raise AppError(
            "antigravity_unsupported_schema",
            f"Unsupported Antigravity conversation_summaries.db user_version={version} "
            f"(supported: {SUPPORTED_APP_DB_USER_VERSION})",
            422,
        )
    return version


def _validate_native_executable(executable: str) -> Path:
    path = Path(executable)
    if (
        not path.is_absolute()
        or not path.is_file()
        or path.suffix.lower() in {".ps1", ".cmd", ".bat"}
    ):
        raise AppError(
            "configuration_invalid",
            "Use the absolute native Antigravity executable path",
            409,
        )
    return path


def probe_executable(
    executable: str,
    *,
    settings: dict[str, Any] | None = None,
    workspace_path: str | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Probe an Antigravity CLI or App installation safely (0 LLM calls).

    - ``cli``: runs ``--version``, runs ACP ``initialize`` with ``--disable-telemetry``
      (and configured store/endpoint overrides), and best-effort queries ``models``.
    - ``app``: runs ``language_server -stamp`` or ``agentapi --help`` and performs a
      read-only ``PRAGMA user_version`` check on ``conversation_summaries.db`` (v3).
    """
    cfg = dict(settings or {})
    validate_settings(cfg, execution=False)
    path = _validate_native_executable(executable)
    variant = cfg.get("client_variant") or "cli"

    if variant == "app":
        store_root = resolve_store_root(cfg)
        _check_app_db_readonly(store_root)
        env = antigravity_environment()
        cwd = Path(workspace_path) if workspace_path else path.parent
        name_lower = path.name.lower()
        if "language_server" in name_lower:
            code, stdout, stderr = _run_short_command(
                [str(path), "-stamp"], cwd, env, timeout=_VERSION_PROBE_TIMEOUT_SECONDS
            )
            if code is None:
                raise AppError(
                    "antigravity_probe_failed", "Antigravity App binary did not respond", 409
                )
            version = _extract_version(stdout or stderr)
            return version, []
        code, stdout, stderr = _run_short_command(
            [str(path), "--help"], cwd, env, timeout=_VERSION_PROBE_TIMEOUT_SECONDS
        )
        if code is None:
            raise AppError(
                "antigravity_probe_failed", "Antigravity App binary did not respond", 409
            )
        version = _extract_version(stdout or stderr)
        return version, []

    # CLI variant: safe ACP initialize probe (never uses bypass or sandbox mutation).
    probe_cfg: dict[str, Any] = {"client_variant": "cli", "permission_mode": "default"}
    for key in ("gemini_dir", "app_data_dir", "cloud_code_endpoint", "extra_args"):
        if key in cfg and cfg[key] is not None:
            probe_cfg[key] = cfg[key]

    cli_version = fetch_antigravity_version(str(path))
    temp_ctx: contextlib.AbstractContextManager[str] | None = None
    if workspace_path:
        ws = Path(workspace_path)
    else:
        temp_ctx = tempfile.TemporaryDirectory(prefix="agents-ide-agy-probe-")
        ws = Path(temp_ctx.__enter__())
    try:
        runtime = AntigravityRuntime.start(
            executable=str(path),
            workspace_path=ws,
            settings=probe_cfg,
            start_timeout=DEFAULT_PROBE_TIMEOUT_SECONDS,
        )
        try:
            agent_version = runtime.agent_info.get("version")
            version = (
                cli_version
                or (
                    str(agent_version) if isinstance(agent_version, str) and agent_version else None
                )
                or runtime.server_version
            )
        finally:
            runtime.close()
        models = _query_cli_models(str(path), probe_cfg, ws)
        return version, models
    finally:
        if temp_ctx is not None:
            temp_ctx.__exit__(None, None, None)


@dataclass
class AntigravityRuntime:
    """Owned ``agy acp`` process and negotiated ACP session metadata."""

    workspace_path: Path
    executable: str
    acp_client: AcpClient
    settings: dict[str, Any] = field(default_factory=dict)
    protocol_version: int | None = None
    agent_info: dict[str, Any] = field(default_factory=dict)
    agent_capabilities: dict[str, Any] = field(default_factory=dict)
    auth_methods: list[dict[str, Any]] = field(default_factory=list)
    server_version: str | None = None
    cached_models: tuple[dict[str, Any], ...] = ()
    entry: ProcessRegistryEntry | None = None
    supervisor: ProcessSupervisor | None = None
    _closed: bool = False

    @classmethod
    def start(
        cls,
        *,
        executable: str,
        workspace_path: Path,
        settings: dict[str, Any] | None = None,
        supervisor: ProcessSupervisor | None = None,
        start_timeout: float | None = DEFAULT_START_TIMEOUT_SECONDS,
        attempt_id: str | None = None,
        check_owned: Callable[[], None] | None = None,
        stop_event: threading.Event | None = None,
        command_override: list[str] | None = None,
    ) -> AntigravityRuntime:
        cfg = dict(settings or {})
        validate_settings(cfg, execution=True)
        path = _validate_native_executable(executable)
        deadline = time.monotonic() + start_timeout if start_timeout is not None else float("inf")

        def check() -> None:
            if check_owned:
                check_owned()
            if stop_event and stop_event.is_set():
                raise AppError("dispatch_blocked", "Antigravity startup interrupted", 409)
            if time.monotonic() >= deadline:
                raise AppError(
                    "antigravity_startup_timeout", "Antigravity startup deadline expired", 409
                )

        check()
        argv = (
            list(command_override)
            if command_override is not None
            else build_acp_command(str(path), cfg)
        )
        env = antigravity_environment()
        entry: ProcessRegistryEntry | None = None

        if supervisor is None:
            client = AcpClient.open(argv, workspace_path, env)
        else:
            entry, process = supervisor.start_stdio(
                argv,
                workspace_path,
                env,
                role="antigravity_acp",
                kind="harness",
                attempt_id=attempt_id,
                stdin=subprocess.PIPE,
            )
            try:
                client = AcpClient.from_process(process, group=entry.group)
            except BaseException:
                if entry.group is not None:
                    entry.group.close()
                raise

        runtime = cls(
            workspace_path=workspace_path,
            executable=str(path),
            acp_client=client,
            settings=cfg,
            entry=entry,
            supervisor=supervisor,
        )
        try:
            remaining = max(0.1, deadline - time.monotonic()) if start_timeout is not None else None
            init_result = client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "agents_ide", "version": "0.1.0"},
                    "clientCapabilities": {},
                },
                timeout=remaining,
                stop_event=stop_event,
                cancel_check=check,
            )
            if not isinstance(init_result, dict):
                raise AppError(
                    "antigravity_initialize_failed",
                    "Antigravity ACP initialize returned an invalid payload",
                    502,
                )
            proto = init_result.get("protocolVersion")
            if type(proto) is not int:
                raise AppError(
                    "antigravity_initialize_failed",
                    "Antigravity ACP initialize missing integer protocolVersion",
                    502,
                )
            agent_info = init_result.get("agentInfo")
            agent_caps = init_result.get("agentCapabilities")
            auth_methods = init_result.get("authMethods")
            runtime.protocol_version = proto
            runtime.agent_info = dict(agent_info) if isinstance(agent_info, dict) else {}
            runtime.agent_capabilities = dict(agent_caps) if isinstance(agent_caps, dict) else {}
            runtime.auth_methods = (
                [dict(m) for m in auth_methods if isinstance(m, dict)]
                if isinstance(auth_methods, list)
                else []
            )
            raw_ver = runtime.agent_info.get("version")
            runtime.server_version = (
                str(raw_ver) if isinstance(raw_ver, str) and raw_ver.strip() else None
            )
            check()
            return runtime
        except AcpError as exc:
            runtime.close()
            raise AppError(
                "antigravity_initialize_failed",
                f"Antigravity ACP initialize failed: {exc.message}",
                502,
            ) from None
        except BaseException:
            runtime.close()
            raise

    def is_alive(self) -> bool:
        return not self._closed and self.acp_client.is_alive()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.entry is not None:
            from agents_ide.worker.processes import capture_tree

            with contextlib.suppress(Exception):
                capture_tree(self.entry)
        self.acp_client.close()
        if self.supervisor is not None:
            self.supervisor.refresh_health()

    def to_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "pid": self.acp_client.process.pid,
            "create_time": self.entry.create_time if self.entry else None,
            "server_version": self.server_version,
            "protocol_version": self.protocol_version,
            "agent_info": dict(self.agent_info),
            "workspace_path": str(self.workspace_path),
            "store_id": antigravity_store_id(self.settings),
            "client_variant": self.settings.get("client_variant", "cli"),
            "permission_mode": self.settings.get("permission_mode", "default"),
            "catalog_count": len(self.cached_models),
        }
