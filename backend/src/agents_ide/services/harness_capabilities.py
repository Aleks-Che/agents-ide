"""Observed capabilities of a particular local installation. No model turns are started."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from pydantic import Field
from sqlalchemy.orm import Session

from agents_ide.adapters.catalog import (
    CatalogError,
    CatalogImportMessage,
    CatalogUnsupportedError,
    CodexCatalogAdapter,
    HarnessCatalogAdapter,
    OpenCodeCatalogAdapter,
    compute_store_id,
)
from agents_ide.adapters.catalog_antigravity import (
    AntigravityAppCatalogAdapter,
    AntigravityCliCatalogAdapter,
)
from agents_ide.domain.common import utc_datetime
from agents_ide.domain.schemas import (
    HarnessCapabilityReport as _BaseHarnessCapabilityReport,
)
from agents_ide.engine import antigravity_runtime
from agents_ide.engine.codex_runtime import CodexRuntime
from agents_ide.engine.opencode_runtime import server_environment
from agents_ide.errors import AppError
from agents_ide.persistence.models import HarnessProfile
from agents_ide.security.native_credentials import fingerprint
from agents_ide.services.harness_discovery import executable_problem
from agents_ide.services.mapping import get_or_404
from agents_ide.services.transactions import begin_write
from agents_ide.worker.processes import ProcessGroup

PROBE_TIMEOUT = 15.0
MAX_ACP_LINE = 128 * 1024

TransferCapabilityStatus = Literal["verified", "advertised", "unsupported", "unverified"]

TRANSFER_CAPABILITY_KEYS: tuple[str, ...] = (
    "list_projects",
    "list_sessions",
    "read_history",
    "create_session",
    "import_with_roles",
    "context_handoff",
    "first_message_draft",
    "archive_session",
    "restore_session",
    "concurrent_write_guard",
)

IDE_TRANSFER_CAPABILITIES: dict[str, TransferCapabilityStatus] = {
    key: "verified" for key in TRANSFER_CAPABILITY_KEYS
}


class HarnessCapabilityReport(_BaseHarnessCapabilityReport):
    """Extended capability report adding store identity and transfer capabilities."""

    store_id: str | None = None
    transfer_capabilities: dict[str, TransferCapabilityStatus] = Field(default_factory=dict)
    transfer_notes: list[str] = Field(default_factory=list)
    transfer_verified_at: float | None = None


def _parse_settings(settings_json: str | None) -> dict[str, Any]:
    if not settings_json:
        return {}
    try:
        parsed = json.loads(settings_json)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _profile_store_id(kind: str, settings: Mapping[str, Any]) -> str:
    if kind == "codex":
        codex_home = settings.get("codex_home")
        return compute_store_id(
            "codex",
            home_dir=str(codex_home) if isinstance(codex_home, str) and codex_home else None,
        )
    if kind == "opencode":
        base_url = settings.get("base_url") or settings.get("server_url")
        data_dir = settings.get("data_dir") or settings.get("opencode_data_dir")
        return compute_store_id(
            "opencode",
            server_url=str(base_url) if isinstance(base_url, str) and base_url else None,
            data_dir=str(data_dir) if isinstance(data_dir, str) and data_dir else None,
        )
    if kind == "antigravity":
        return compute_store_id("antigravity", settings=dict(settings))
    return compute_store_id("ide")


def _antigravity_variant(settings: Mapping[str, Any] | None) -> str:
    raw = (settings or {}).get("client_variant")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return "cli"


def _store_fingerprint(kind: str, settings_json: str | None) -> str:
    """Hash store identity and store-relevant settings to invalidate stale reports."""
    settings = _parse_settings(settings_json)
    store_id = _profile_store_id(kind, settings)
    if kind == "antigravity":
        raw_csrf = settings.get("ls_csrf_token")
        csrf_present = isinstance(raw_csrf, str) and bool(raw_csrf.strip())
        csrf_sha256 = (
            hashlib.sha256(raw_csrf.strip().encode("utf-8")).hexdigest()
            if isinstance(raw_csrf, str) and raw_csrf.strip()
            else None
        )
        relevant: dict[str, Any] = {
            "kind": kind,
            "store_id": store_id,
            "client_variant": _antigravity_variant(settings),
            "gemini_dir": settings.get("gemini_dir"),
            "app_data_dir": settings.get("app_data_dir"),
            "ls_address": settings.get("ls_address"),
            "sandbox": settings.get("sandbox"),
            "cloud_code_endpoint": settings.get("cloud_code_endpoint"),
            "has_ls_csrf_token": csrf_present,
            "ls_csrf_token_sha256": csrf_sha256,
            "env_gemini_dir": os.environ.get("GEMINI_DIR"),
        }
    else:
        relevant = {
            "kind": kind,
            "store_id": store_id,
            "codex_home": settings.get("codex_home"),
            "data_dir": settings.get("data_dir"),
            "opencode_data_dir": settings.get("opencode_data_dir"),
            "base_url": settings.get("base_url"),
            "server_url": settings.get("server_url"),
            "env_codex_home": os.environ.get("CODEX_HOME") if kind == "codex" else None,
            "env_xdg_data_home": os.environ.get("XDG_DATA_HOME") if kind == "opencode" else None,
            "env_xdg_config_home": (
                os.environ.get("XDG_CONFIG_HOME") if kind == "opencode" else None
            ),
        }
    encoded = json.dumps(relevant, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _default_transfer_capabilities() -> dict[str, TransferCapabilityStatus]:
    return {key: "unverified" for key in TRANSFER_CAPABILITY_KEYS}


def _empty(
    kind: str,
    *,
    store_id: str | None = None,
    settings: Mapping[str, Any] | None = None,
) -> HarnessCapabilityReport:
    if kind == "antigravity":
        variant = _antigravity_variant(settings)
        if variant == "app":
            keys = [
                "list_sessions",
                "read_full_history",
                "create_session",
                "send_turn",
                "structured_output",
                "model_catalog",
            ]
            transport: Literal["acp", "codex_app_server", "antigravity_acp", "antigravity_app"] = (
                "antigravity_app"
            )
        else:
            keys = [
                "prompt",
                "load_session",
                "list_sessions",
                "resume_session",
                "cancel",
                "permission_request",
                "image_prompts",
                "structured_output",
                "model_catalog",
            ]
            transport = "antigravity_acp"
        return HarnessCapabilityReport(
            status="untested",
            transport=transport,
            capabilities={key: "unverified" for key in keys},
            notes=[],
            store_id=store_id,
            transfer_capabilities=_default_transfer_capabilities(),
            transfer_notes=[],
            transfer_verified_at=None,
        )

    keys = ["initialize", "resume_session", "permission_requests", "write_isolation"]
    keys.extend(["image_prompts"] if kind == "opencode" else ["model_catalog"])
    return HarnessCapabilityReport(
        status="untested",
        transport="acp" if kind == "opencode" else "codex_app_server",
        capabilities={key: "unverified" for key in keys},
        notes=[],
        store_id=store_id,
        transfer_capabilities=_default_transfer_capabilities(),
        transfer_notes=[],
        transfer_verified_at=None,
    )


def _hydrate_report(raw_report: dict[str, Any], *, store_id: str | None) -> HarnessCapabilityReport:
    report = HarnessCapabilityReport.model_validate(raw_report)
    if report.store_id is None:
        report.store_id = store_id
    merged_transfer = _default_transfer_capabilities()
    merged_transfer.update(report.transfer_capabilities)
    report.transfer_capabilities = merged_transfer
    return report


def read_report(session: Session, harness_id: str) -> HarnessCapabilityReport:
    profile = get_or_404(session, HarnessProfile, harness_id)
    settings = _parse_settings(profile.settings_json)
    store_id = _profile_store_id(profile.harness_kind, settings)
    if not profile.capability_report_json:
        return _empty(profile.harness_kind, store_id=store_id, settings=settings)
    saved = json.loads(profile.capability_report_json)
    expected_fp = fingerprint(profile.harness_kind, profile.executable_path, settings=settings)
    expected_store_fp = _store_fingerprint(profile.harness_kind, profile.settings_json)
    if saved.get("fingerprint") != expected_fp or (
        "store_fingerprint" in saved and saved["store_fingerprint"] != expected_store_fp
    ):
        report = _empty(profile.harness_kind, store_id=store_id, settings=settings)
        report.status = "stale"
        report.detail = "Установка или конфигурация изменилась. Повторите проверку."
        return report
    return _hydrate_report(saved["report"], store_id=store_id)


def _acp_initialize(executable: str, workspace: Path) -> dict[str, Any]:
    # This profile probe belongs to the API process, outside any run. Use the same
    # suspended-start Windows Job used for the native model catalogue probes.
    group = ProcessGroup()
    result: queue.Queue[dict[str, Any] | Exception] = queue.Queue(maxsize=1)
    env = server_environment(secrets.token_urlsafe(24))
    try:
        proc = group.popen_stdio([executable, "acp"], workspace, env, stderr=subprocess.DEVNULL)
        assert proc.stdin is not None and proc.stdout is not None
        writer, reader = proc.stdin, proc.stdout

        def exchange() -> None:
            try:
                writer.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": 1, "clientCapabilities": {}},
                        }
                    )
                    + "\n"
                )
                writer.flush()
                for _ in range(32):
                    line = reader.readline(MAX_ACP_LINE + 1)
                    if not line.endswith("\n") or len(line) > MAX_ACP_LINE:
                        raise ValueError("Invalid ACP line")
                    message = json.loads(line)
                    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                        raise ValueError("Invalid ACP envelope")
                    if "id" not in message and isinstance(message.get("method"), str):
                        continue
                    body = message.get("result")
                    if (
                        type(message.get("id")) is not int
                        or message["id"] != 1
                        or "method" in message
                        or "error" in message
                        or not isinstance(body, dict)
                        or type(body.get("protocolVersion")) is not int
                        or body["protocolVersion"] != 1
                        or not isinstance(body.get("agentCapabilities", {}), dict)
                    ):
                        raise ValueError("Unexpected ACP initialize result")
                    result.put(body)
                    return
                raise ValueError("Too many ACP notifications")
            except (OSError, ValueError, RecursionError) as exc:
                result.put(exc)

        thread = threading.Thread(target=exchange, name="harness-acp-probe", daemon=True)
        thread.start()
        try:
            try:
                received = result.get(timeout=PROBE_TIMEOUT)
            except queue.Empty as exc:
                raise TimeoutError("ACP initialize timed out") from exc
            if isinstance(received, Exception):
                raise ValueError("OpenCode ACP initialization failed") from received
            return received
        finally:
            group.close()
            proc.wait(timeout=3)
            thread.join(timeout=2)
            writer.close()
            reader.close()
    finally:
        group.close()


def _inspect_app_index_readonly(
    store_root: Path,
) -> tuple[bool, int | None, str | None]:
    """Inspect Antigravity App conversation_summaries.db strictly read-only.

    Returns ``(ok, user_version, diagnostic_note)``. Never creates or mutates any file.
    """
    db_path = store_root / "conversation_summaries.db"
    if not db_path.is_file():
        return (
            False,
            None,
            "Индекс Antigravity App (conversation_summaries.db) не найден в указанном хранилище.",
        )
    encoded = quote(db_path.resolve().as_posix(), safe="/:")
    uri = f"file:{encoded}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            conn.execute("PRAGMA query_only = ON;")
            row = conn.execute("PRAGMA user_version").fetchone()
            version = int(row[0]) if row is not None else 0
            supported_ver = antigravity_runtime.SUPPORTED_APP_DB_USER_VERSION
            if version != supported_ver:
                return (
                    False,
                    version,
                    f"Неподдерживаемая версия схемы conversation_summaries.db: "
                    f"user_version={version} "
                    f"(поддерживается user_version={supported_ver}).",
                )
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                ).fetchall()
            }
            if "conversation_summaries" not in tables:
                return (
                    False,
                    version,
                    "В conversation_summaries.db отсутствует таблица conversation_summaries.",
                )
            return True, version, None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return (
            False,
            None,
            "Не удалось открыть conversation_summaries.db в режиме только чтения "
            f"({type(exc).__name__}).",
        )


def _observe_antigravity_cli(
    executable: str,
    workspace: Path,
    report: HarnessCapabilityReport,
    settings: Mapping[str, Any],
) -> None:
    probe_cfg: dict[str, Any] = {"client_variant": "cli", "permission_mode": "default"}
    for key in ("gemini_dir", "app_data_dir", "cloud_code_endpoint", "extra_args"):
        if key in settings and settings[key] is not None:
            probe_cfg[key] = settings[key]

    runtime = antigravity_runtime.AntigravityRuntime.start(
        executable=executable,
        workspace_path=workspace,
        settings=probe_cfg,
        start_timeout=PROBE_TIMEOUT,
    )
    try:
        report.protocol_version = runtime.protocol_version
        agent_info = runtime.agent_info
        agent_caps = runtime.agent_capabilities
        raw_auth = runtime.auth_methods
        version = agent_info.get("version") if isinstance(agent_info, dict) else None
        if isinstance(version, str) and version.strip() and version.isprintable():
            report.version = version.strip()[:128]
        elif runtime.server_version and runtime.server_version.isprintable():
            report.version = runtime.server_version[:128]
    finally:
        runtime.close()

    if report.version is None:
        cli_ver = antigravity_runtime.fetch_antigravity_version(executable)
        if isinstance(cli_ver, str) and cli_ver.isprintable():
            report.version = cli_ver[:128]

    methods: list[str] = []
    for entry in raw_auth:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,100}", entry["id"])
        ):
            methods.append(entry["id"])
    report.auth_methods = list(dict.fromkeys(methods))[:32]

    prompt_caps = agent_caps.get("promptCapabilities")
    if not isinstance(prompt_caps, dict):
        prompt_caps = {}
    session_caps = agent_caps.get("sessionCapabilities")
    if not isinstance(session_caps, dict):
        session_caps = {}

    load_supported = agent_caps.get("loadSession") is True or (
        "load" in session_caps and session_caps.get("load") is not False
    )
    list_supported = "list" in session_caps and session_caps.get("list") is not False
    resume_supported = "resume" in session_caps and session_caps.get("resume") is not False

    report.capabilities["prompt"] = "verified"
    report.capabilities["load_session"] = "verified" if load_supported else "unsupported"
    report.capabilities["list_sessions"] = "verified" if list_supported else "unsupported"
    report.capabilities["resume_session"] = "verified" if resume_supported else "unsupported"
    report.capabilities["cancel"] = "advertised"
    report.capabilities["permission_request"] = "advertised"
    report.capabilities["image_prompts"] = (
        "advertised" if prompt_caps.get("image") is True else "unsupported"
    )
    report.capabilities["structured_output"] = (
        "advertised" if prompt_caps.get("structuredOutput") is True else "unverified"
    )
    report.capabilities["model_catalog"] = "advertised"

    notes: list[str] = []
    if not load_supported:
        notes.append("ACP-сервер не объявил loadSession; воспроизведение истории ограничено.")
    if not list_supported:
        notes.append("ACP-сервер не объявил sessionCapabilities.list.")
    if "close" in session_caps and session_caps.get("close") is not False:
        notes.append("Поддерживается session/close (не является обратимым архивированием).")
    report.notes = notes


def _observe_antigravity_app(
    executable: str | None,
    workspace: Path,
    report: HarnessCapabilityReport,
    settings: Mapping[str, Any],
) -> None:
    supported_ver = antigravity_runtime.SUPPORTED_APP_DB_USER_VERSION
    notes: list[str] = [
        (
            "Экспериментальный профиль Antigravity App: поддерживается read-only чтение индекса "
            f"conversation_summaries.db (user_version={supported_ver}); "
            "прямая запись в SQLite запрещена."
        )
    ]
    if executable:
        path = Path(executable)
        if executable_problem(executable) is None:
            env = antigravity_runtime.antigravity_environment()
            name_lower = path.name.lower()
            cmd = (
                [str(path), "-stamp"] if "language_server" in name_lower else [str(path), "--help"]
            )
            code, stdout, stderr = antigravity_runtime._run_short_command(
                cmd,
                workspace,
                env,
                timeout=antigravity_runtime._VERSION_PROBE_TIMEOUT_SECONDS,
            )
            if code is not None:
                ver = antigravity_runtime._extract_version(stdout or stderr)
                if ver and ver.isprintable():
                    report.version = ver[:128]
            else:
                notes.append("Исполняемый файл Antigravity App (language_server.exe) не ответил.")
        else:
            notes.append(
                "Путь к language_server.exe недоступен; "
                "выполнена только read-only проверка индекса."
            )
    else:
        notes.append(
            "Путь к language_server.exe не задан; доступна только read-only проверка индекса."
        )

    store_root = antigravity_runtime.resolve_store_root(dict(settings))
    db_ok, _, db_note = _inspect_app_index_readonly(store_root)
    if db_note:
        notes.append(db_note)

    has_ls_address = isinstance(settings.get("ls_address"), str) and bool(
        str(settings["ls_address"]).strip()
    )
    report.capabilities["list_sessions"] = "verified" if db_ok else "unverified"
    report.capabilities["read_full_history"] = "unverified"
    report.capabilities["create_session"] = "unsupported"
    report.capabilities["send_turn"] = "advertised" if has_ls_address else "unsupported"
    report.capabilities["structured_output"] = "unsupported"
    report.capabilities["model_catalog"] = "unsupported"
    notes.append(
        "Antigravity App agentapi new-conversation требует немедленной отправки первого "
        "сообщения модели и не поддерживает создание пустого диалога."
    )
    report.notes = notes


def _observe(
    kind: str,
    executable: str,
    report: HarnessCapabilityReport,
    settings: Mapping[str, Any] | None = None,
) -> None:
    with tempfile.TemporaryDirectory(prefix="agents-ide-capabilities-") as directory:
        workspace = Path(directory)
        if kind == "codex":
            runtime = CodexRuntime.start(
                executable=executable, workspace_path=workspace, start_timeout=PROBE_TIMEOUT
            )
            try:
                report.version = runtime.server_version
                report.capabilities.update(initialize="verified", model_catalog="verified")
            finally:
                runtime.close()
            return
        if kind == "antigravity":
            cfg = dict(settings or {})
            if _antigravity_variant(cfg) == "app":
                _observe_antigravity_app(executable or None, workspace, report, cfg)
            else:
                _observe_antigravity_cli(executable, workspace, report, cfg)
            return
        body = _acp_initialize(executable, workspace)
    capabilities = body.get("agentCapabilities", {})
    prompt = capabilities.get("promptCapabilities", {})
    info = body.get("agentInfo", {})
    auth = body.get("authMethods", [])
    if not isinstance(prompt, dict) or not isinstance(info, dict) or not isinstance(auth, list):
        raise ValueError("Malformed ACP capabilities")
    methods = []
    for entry in auth:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise ValueError("Invalid ACP auth method")
        # Show identifiers only. Command-based authentication metadata can contain secrets.
        if re.fullmatch(r"[a-zA-Z0-9._:/-]{1,100}", entry["id"]):
            methods.append(entry["id"])
    version = info.get("version")
    if isinstance(version, str) and version.isprintable():
        report.version = version[:128]
    report.protocol_version = body["protocolVersion"]
    report.auth_methods = list(dict.fromkeys(methods))[:32]
    report.capabilities["initialize"] = "verified"
    if capabilities.get("loadSession") is True:
        report.capabilities["resume_session"] = "advertised"
    if prompt.get("image") is True:
        report.capabilities["image_prompts"] = "advertised"


def probe(session: Session, harness_id: str) -> HarnessCapabilityReport:
    profile = get_or_404(session, HarnessProfile, harness_id)
    if profile.archived_at is not None:
        raise AppError("harness_archived", "Архивный профиль недоступен", 409)
    kind, executable = profile.harness_kind, profile.executable_path
    settings_json = profile.settings_json
    settings = _parse_settings(settings_json)
    store_id = _profile_store_id(kind, settings)
    expected = fingerprint(kind, executable, settings=settings)
    expected_store = _store_fingerprint(kind, settings_json)
    prior = profile.capability_report_json

    # Carry forward previously verified transfer capabilities if neither the
    # executable, observed version, nor the store configuration has changed.
    preserved_transfer: (
        tuple[
            str | None,
            str | None,
            dict[str, TransferCapabilityStatus],
            list[str],
            float | None,
        ]
        | None
    ) = None
    if prior:
        with contextlib.suppress(ValueError, KeyError):
            saved = json.loads(prior)
            if (
                isinstance(saved, dict)
                and saved.get("fingerprint") == expected
                and saved.get("store_fingerprint") == expected_store
                and isinstance(saved.get("report"), dict)
            ):
                prior_report = _hydrate_report(saved["report"], store_id=store_id)
                if prior_report.transfer_verified_at is not None or any(
                    status != "unverified" for status in prior_report.transfer_capabilities.values()
                ):
                    preserved_transfer = (
                        prior_report.version,
                        prior_report.store_id or store_id,
                        dict(prior_report.transfer_capabilities),
                        list(prior_report.transfer_notes),
                        prior_report.transfer_verified_at,
                    )

    session.rollback()
    report = _empty(kind, store_id=store_id, settings=settings)
    is_antigravity_app = kind == "antigravity" and _antigravity_variant(settings) == "app"
    problem = None if is_antigravity_app and not executable else executable_problem(executable)
    if not is_antigravity_app and (problem or not executable):
        report.status, report.detail = "failed", problem
    else:
        try:
            if kind == "antigravity":
                _observe(kind, executable or "", report, settings=settings)
            else:
                _observe(kind, executable or "", report)
            report.status = "ok"
        except (AppError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            report = _empty(kind, store_id=store_id, settings=settings)
            report.status = "failed"
            is_timeout = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or (
                isinstance(exc, AppError) and "timeout" in exc.code
            )
            report.detail = (
                "Истекло время ожидания ответа harness."
                if is_timeout
                else "Harness не подтвердила инициализацию выбранного протокола."
            )
    if report.status == "ok" and preserved_transfer is not None:
        prior_version, prev_store_id, prev_caps, prev_notes, prev_verified_at = preserved_transfer
        if prior_version is None or report.version is None or prior_version == report.version:
            report.store_id = prev_store_id
            report.transfer_capabilities = prev_caps
            report.transfer_notes = prev_notes
            report.transfer_verified_at = prev_verified_at
    report.tested_at = utc_datetime()
    begin_write(session)
    session.refresh(profile)
    latest_settings = _parse_settings(profile.settings_json)
    if profile.archived_at is not None or (
        expected
        != fingerprint(profile.harness_kind, profile.executable_path, settings=latest_settings)
        or expected_store != _store_fingerprint(profile.harness_kind, profile.settings_json)
        or prior != profile.capability_report_json
    ):
        raise AppError("version_conflict", "Установка или результат проверки изменились", 409)
    profile.capability_report_json = json.dumps(
        {
            "fingerprint": expected,
            "store_fingerprint": expected_store,
            "report": report.model_dump(mode="json"),
        }
    )
    session.flush()
    return report


def _isolated_probe_env(root: Path) -> dict[str, str]:
    """Build a hermetically isolated environment with 0 external provider credentials."""
    env = dict(os.environ)
    for key in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CODEX_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENCODE_SERVER_PASSWORD",
        "OPENCODE_SERVER_USERNAME",
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_CONTENT",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "GEMINI_DIR",
        "CLOUD_CODE_ENDPOINT",
        "ANTIGRAVITY_CLOUD_CODE_ENDPOINT",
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
        "gemini",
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
        GEMINI_DIR=str(root / "gemini"),
        OPENCODE_DISABLE_AUTOUPDATE="true",
        OPENCODE_DISABLE_SHARE="true",
        OPENCODE_DISABLE_MODELS_FETCH="true",
    )
    return env


def _build_isolated_adapter(
    kind: str,
    executable: str,
    workspace: Path,
    env: dict[str, str],
    settings: Mapping[str, Any] | None = None,
) -> HarnessCatalogAdapter:
    if kind == "codex":
        return CodexCatalogAdapter(
            executable,
            env=env,
            codex_home=env["CODEX_HOME"],
            workspace_path=str(workspace),
            timeout=PROBE_TIMEOUT,
        )
    if kind == "opencode":
        return OpenCodeCatalogAdapter(
            executable,
            env=env,
            workspace_path=str(workspace),
            timeout=PROBE_TIMEOUT,
        )
    if kind == "antigravity":
        variant = _antigravity_variant(settings)
        if variant == "app":
            return AntigravityAppCatalogAdapter(
                executable=executable or None,
                settings=dict(settings or {"client_variant": "app"}),
                timeout=PROBE_TIMEOUT,
            )
        iso_settings: dict[str, Any] = {
            "client_variant": "cli",
            "permission_mode": "default",
            "gemini_dir": env["GEMINI_DIR"],
            "app_data_dir": "antigravity-cli",
            "cloud_code_endpoint": "http://127.0.0.1:1",
        }
        return AntigravityCliCatalogAdapter(
            executable,
            settings=iso_settings,
            workspace_path=str(workspace),
            timeout=PROBE_TIMEOUT,
        )
    raise CatalogUnsupportedError("unsupported_harness_kind", f"Unsupported harness kind: {kind}")


def _probe_app_transfer_capabilities(
    executable: str | None,
    settings: Mapping[str, Any],
) -> tuple[dict[str, TransferCapabilityStatus], list[str]]:
    """Inspect Antigravity App transfer capabilities strictly read-only without mutating SQLite."""
    caps: dict[str, TransferCapabilityStatus] = _default_transfer_capabilities()
    notes: list[str] = []
    cfg = dict(settings)
    cfg["client_variant"] = "app"
    store_root = antigravity_runtime.resolve_store_root(cfg)
    db_ok, _, db_note = _inspect_app_index_readonly(store_root)

    adapter = AntigravityAppCatalogAdapter(
        executable=executable,
        settings=cfg,
        timeout=PROBE_TIMEOUT,
    )
    try:
        if db_ok:
            adapter.list_projects(limit=5)
            adapter.list_sessions(archived=False, limit=10)
            if any(
                d.get("code")
                in {"schema_version_mismatch", "schema_table_missing", "schema_columns_missing"}
                for d in adapter.diagnostics
            ):
                caps["list_projects"] = "unverified"
                caps["list_sessions"] = "unverified"
                for diag in adapter.diagnostics:
                    msg = diag.get("message")
                    if isinstance(msg, str) and msg:
                        notes.append(msg)
            else:
                caps["list_projects"] = "verified"
                caps["list_sessions"] = "verified"
                supported_ver = antigravity_runtime.SUPPORTED_APP_DB_USER_VERSION
                notes.append(
                    "Подтверждено read-only чтение индекса Antigravity App "
                    f"(conversation_summaries.db user_version={supported_ver})."
                )
        else:
            caps["list_projects"] = "unverified"
            caps["list_sessions"] = "unverified"
            if db_note:
                notes.append(db_note)
    except (CatalogError, AppError, OSError, ValueError) as exc:
        caps["list_projects"] = "unverified"
        caps["list_sessions"] = "unverified"
        notes.append(
            f"Read-only проверка индекса Antigravity App завершилась ошибкой: {type(exc).__name__}."
        )
    finally:
        adapter.close()

    caps["read_history"] = "unverified"
    notes.append(
        "Чтение полной истории Antigravity App не подтверждено (бинарный Protobuf step_format=0; "
        "conversations_fts не используется как полный экспорт)."
    )
    caps["create_session"] = "unsupported"
    caps["first_message_draft"] = "unsupported"
    notes.append(
        "Antigravity App agentapi new-conversation требует немедленной отправки первого "
        "сообщения модели и не поддерживает создание пустого диалога или черновика."
    )
    caps["import_with_roles"] = "unsupported"
    caps["context_handoff"] = "unsupported"
    caps["archive_session"] = "unsupported"
    caps["restore_session"] = "unsupported"
    caps["concurrent_write_guard"] = "unsupported"
    notes.append(
        "Клиент не поддерживает атомарный контроль конкурентной записи при архивировании "
        "(доступно только копирование)."
    )
    return caps, notes


def _verify_transfer_roundtrip(
    adapter: HarnessCatalogAdapter,
    workspace: Path,
) -> tuple[dict[str, TransferCapabilityStatus], list[str]]:
    """Run an isolated, 0-LLM-call end-to-end transfer capability verification."""
    caps: dict[str, TransferCapabilityStatus] = _default_transfer_capabilities()
    notes: list[str] = []
    ws_str = str(workspace)
    is_antigravity = adapter.source_kind() == "antigravity"

    # 1. list_projects
    try:
        adapter.list_projects(limit=5)
        caps["list_projects"] = "verified"
    except CatalogUnsupportedError:
        caps["list_projects"] = "unsupported"
        notes.append("Project listing is unsupported by this harness.")
    except (CatalogError, AppError, OSError, ValueError):
        notes.append("Project listing probe failed.")

    # 2. create_session (+ first_message_draft)
    created_sid: str | None = None
    try:
        created = adapter.create_session(
            cwd=ws_str,
            title="Transfer Probe Session",
            marker=f"probe-create-{secrets.token_hex(6)}",
        )
        if created.external_session_id:
            created_sid = created.external_session_id
            if is_antigravity:
                draft_ver = adapter.verify_session(
                    session_id=created_sid,
                    expected_cwd=ws_str,
                    expected_messages=[],
                    mode="first_message_draft",
                )
                if draft_ver.passed and draft_ver.checked_via_separate_connection:
                    caps["create_session"] = "verified"
                    caps["first_message_draft"] = "verified"
                    if not draft_ver.visible_in_listing:
                        notes.append(
                            "Antigravity CLI скрывает пустые сессии (0 ходов) из session/list "
                            "до отправки первого сообщения."
                        )
                else:
                    caps["create_session"] = "advertised"
                    caps["first_message_draft"] = "advertised"
                    notes.append(
                        "Session created, but separate-process ACP verification failed "
                        f"({','.join(draft_ver.mismatches) or 'unverified'})."
                    )
            else:
                caps["create_session"] = "verified"
                caps["first_message_draft"] = "verified"
    except CatalogUnsupportedError:
        caps["create_session"] = "unsupported"
        caps["first_message_draft"] = "unsupported"
        notes.append("Session creation is unsupported by this harness.")
    except (CatalogError, AppError, OSError, ValueError):
        notes.append("Session creation probe failed.")

    # 3. list_sessions
    try:
        adapter.list_sessions(cwd=ws_str, archived=False, limit=10)
        caps["list_sessions"] = "verified"
    except CatalogUnsupportedError:
        caps["list_sessions"] = "unsupported"
        notes.append("Session listing is unsupported by this harness.")
    except (CatalogError, AppError, OSError, ValueError):
        notes.append("Session listing probe failed.")

    # 4. read_history
    if created_sid:
        try:
            sess = adapter.get_session(created_sid)
            adapter.list_messages(created_sid, limit=10)
            if is_antigravity:
                _, _, read_warnings = adapter.read_all_messages(created_sid)
                has_limited = any(w.get("code") == "limited_export" for w in read_warnings)
                if has_limited:
                    caps["read_history"] = "advertised"
                    notes.append(
                        "Воспроизведение истории через session/load ограничено (limited_export)."
                    )
                elif sess is not None:
                    caps["read_history"] = "verified"
                else:
                    caps["read_history"] = "advertised"
                    notes.append("Session metadata could not be read back after creation.")
            elif sess is not None:
                caps["read_history"] = "verified"
            else:
                caps["read_history"] = "advertised"
                notes.append("Session metadata could not be read back after creation.")
        except CatalogUnsupportedError:
            caps["read_history"] = "unsupported"
            notes.append("History reading is unsupported by this harness.")
        except (CatalogError, AppError, OSError, ValueError):
            notes.append("History reading probe failed.")

    # 5. import_with_roles
    imported_sid: str | None = None
    sample_messages = [
        CatalogImportMessage(role="user", text="PROBE_USER_MESSAGE_01"),
        CatalogImportMessage(role="assistant", text="PROBE_ASSISTANT_MESSAGE_01"),
    ]
    try:
        imp = adapter.import_transcript(
            cwd=ws_str,
            title="Transfer Probe Import",
            messages=sample_messages,
            marker=f"probe-import-{secrets.token_hex(6)}",
        )
        imported_sid = imp.target_session_id
        verification = adapter.verify_session(
            session_id=imported_sid,
            expected_cwd=ws_str,
            expected_messages=sample_messages,
            mode="full_import",
        )
        if (
            verification.passed
            and verification.checked_via_separate_connection
            and verification.visible_in_listing
        ):
            caps["import_with_roles"] = "verified"
        else:
            caps["import_with_roles"] = "advertised"
            notes.append(
                "Import method accepted payload, but separate-connection round-trip verification "
                f"did not pass ({','.join(verification.mismatches) or 'not_visible'})."
            )
    except CatalogUnsupportedError:
        caps["import_with_roles"] = "unsupported"
        notes.append(
            "Full history import with visible roles is unsupported; "
            "use context_handoff or first_message_draft."
        )
    except (CatalogError, AppError, OSError, ValueError):
        notes.append("Full history import probe failed.")

    # 6. context_handoff
    if created_sid:
        try:
            adapter.inject_context(
                session_id=created_sid,
                context_text="PROBE_CONTEXT_HANDOFF_01",
                description="Isolated transfer capability probe",
            )
            ctx_ver = adapter.verify_session(
                session_id=created_sid,
                expected_cwd=ws_str,
                expected_messages=[
                    CatalogImportMessage(role="user", text="PROBE_CONTEXT_HANDOFF_01")
                ],
                mode="context_handoff",
            )
            if ctx_ver.passed and ctx_ver.checked_via_separate_connection:
                caps["context_handoff"] = "verified"
                if not ctx_ver.visible_in_listing:
                    notes.append(
                        "Context handoff is model-only and hidden from listing until first turn."
                    )
            else:
                caps["context_handoff"] = "advertised"
                notes.append(
                    "Context handoff accepted, but separate-connection verification failed "
                    f"({','.join(ctx_ver.mismatches) or 'unverified'})."
                )
        except CatalogUnsupportedError:
            caps["context_handoff"] = "unsupported"
            notes.append("Context handoff is unsupported by this harness.")
        except (CatalogError, AppError, OSError, ValueError):
            notes.append("Context handoff probe failed.")

    # 7. archive_session & restore_session
    archive_target = imported_sid or created_sid
    if archive_target:
        try:
            adapter.archive_session(archive_target)
            archived_page = adapter.list_sessions(cwd=ws_str, archived=True, limit=50)
            active_page = adapter.list_sessions(cwd=ws_str, archived=False, limit=50)
            in_archived = any(s.external_session_id == archive_target for s in archived_page.items)
            in_active = any(s.external_session_id == archive_target for s in active_page.items)
            sess_after_arch = adapter.get_session(archive_target)
            is_archived = (in_archived and not in_active) or (
                sess_after_arch is not None and sess_after_arch.archived and not in_active
            )
            caps["archive_session"] = "verified" if is_archived else "advertised"
            if not is_archived:
                notes.append("Archive call succeeded, but archived state was not confirmed.")

            try:
                adapter.unarchive_session(archive_target)
                archived_after = adapter.list_sessions(cwd=ws_str, archived=True, limit=50)
                active_after = adapter.list_sessions(cwd=ws_str, archived=False, limit=50)
                still_archived = any(
                    s.external_session_id == archive_target for s in archived_after.items
                )
                now_active = any(
                    s.external_session_id == archive_target for s in active_after.items
                )
                sess_after_unarch = adapter.get_session(archive_target)
                is_restored = (not still_archived) and (
                    now_active or (sess_after_unarch is not None and not sess_after_unarch.archived)
                )
                caps["restore_session"] = "verified" if is_restored else "advertised"
                if not is_restored:
                    notes.append("Restore call succeeded, but active state was not confirmed.")
            except CatalogUnsupportedError:
                caps["restore_session"] = "unsupported"
                notes.append("Session restore/unarchive is unsupported by this harness.")
            except (CatalogError, AppError, OSError, ValueError):
                notes.append("Session restore probe failed.")

            _, complete_deps = adapter.list_dependent_children(archive_target)
            if not complete_deps:
                notes.append(
                    "Archive dependency coverage is partial (subagent spawn cascade unverified)."
                )
        except CatalogUnsupportedError:
            caps["archive_session"] = "unsupported"
            caps["restore_session"] = "unsupported"
            notes.append("Session archiving is unsupported by this harness.")
        except (CatalogError, AppError, OSError, ValueError):
            notes.append("Session archive probe failed.")

    # 8. concurrent_write_guard
    if adapter.supports_conditional_archive():
        caps["concurrent_write_guard"] = "verified"
    else:
        caps["concurrent_write_guard"] = "unsupported"
        notes.append(
            "Клиент не поддерживает атомарный контроль конкурентной записи при архивировании "
            "(доступно только копирование)."
        )

    return caps, notes


def probe_transfer_capabilities(
    session: Session,
    harness_id: str,
    *,
    adapter_factory: Callable[[str, str, Path, dict[str, str]], HarnessCatalogAdapter]
    | None = None,
) -> HarnessCapabilityReport:
    """Run an isolated, zero-LLM-call transfer capability round-trip probe and persist results."""
    profile = get_or_404(session, HarnessProfile, harness_id)
    if profile.archived_at is not None:
        raise AppError("harness_archived", "Архивный профиль недоступен", 409)
    kind = profile.harness_kind
    executable = profile.executable_path
    settings_json = profile.settings_json
    settings = _parse_settings(settings_json)
    store_id = _profile_store_id(kind, settings)
    expected = fingerprint(kind, executable, settings=settings)
    expected_store = _store_fingerprint(kind, settings_json)
    prior = profile.capability_report_json

    # Preserve previously observed handshake fields if the installation hasn't changed.
    report = _empty(kind, store_id=store_id, settings=settings)
    if prior:
        with contextlib.suppress(ValueError, KeyError):
            saved = json.loads(prior)
            if saved.get("fingerprint") == expected and (
                "store_fingerprint" not in saved or saved["store_fingerprint"] == expected_store
            ):
                report = _hydrate_report(saved["report"], store_id=store_id)

    # Release SQLite transaction before spawning any external harness processes.
    session.rollback()

    is_antigravity_app = kind == "antigravity" and _antigravity_variant(settings) == "app"
    if is_antigravity_app and adapter_factory is None:
        transfer_caps, notes = _probe_app_transfer_capabilities(executable, settings)
        report.transfer_capabilities = transfer_caps
        report.transfer_notes = notes
        report.transfer_verified_at = time.time()
        report.store_id = store_id
        if report.status in {"untested", "stale"} and any(
            v == "verified" for v in transfer_caps.values()
        ):
            report.status = "ok"
            report.detail = None
    else:
        problem = None if adapter_factory is not None else executable_problem(executable)
        if problem or (adapter_factory is None and not executable):
            report.status = "failed"
            report.detail = problem or "Исполняемый файл harness не указан."
            report.transfer_capabilities = _default_transfer_capabilities()
            report.transfer_notes = ["Executable is unavailable for isolated transfer probe."]
        else:
            with tempfile.TemporaryDirectory(
                prefix="agents-ide-transfer-probe-", ignore_cleanup_errors=True
            ) as directory:
                root = Path(directory)
                workspace = root / "workspace"
                workspace.mkdir(parents=True, exist_ok=True)
                isolated_env = _isolated_probe_env(root)
                adapter: HarnessCatalogAdapter | None = None
                try:
                    if adapter_factory is not None:
                        adapter = adapter_factory(kind, executable or "", workspace, isolated_env)
                    elif kind == "antigravity":
                        adapter = _build_isolated_adapter(
                            kind,
                            executable or "",
                            workspace,
                            isolated_env,
                            settings=settings,
                        )
                    else:
                        adapter = _build_isolated_adapter(
                            kind,
                            executable or "",
                            workspace,
                            isolated_env,
                        )
                    transfer_caps, notes = _verify_transfer_roundtrip(adapter, workspace)
                    report.transfer_capabilities = transfer_caps
                    report.transfer_notes = notes
                    report.transfer_verified_at = time.time()
                    report.store_id = store_id
                    if report.status in {"untested", "stale"} and any(
                        v == "verified" for v in transfer_caps.values()
                    ):
                        report.status = "ok"
                        report.detail = None
                except (
                    AppError,
                    OSError,
                    ValueError,
                    RuntimeError,
                    subprocess.SubprocessError,
                ) as exc:
                    report.transfer_capabilities = _default_transfer_capabilities()
                    report.transfer_notes = [
                        f"Isolated transfer probe failed: {type(exc).__name__}"
                    ]
                    if report.status == "untested":
                        report.status = "failed"
                        report.detail = "Не удалось выполнить изолированную проверку переноса."
                finally:
                    if adapter is not None:
                        with contextlib.suppress(Exception):
                            adapter.close()

    report.tested_at = utc_datetime()
    begin_write(session)
    session.refresh(profile)
    latest_settings = _parse_settings(profile.settings_json)
    if profile.archived_at is not None or (
        expected
        != fingerprint(profile.harness_kind, profile.executable_path, settings=latest_settings)
        or expected_store != _store_fingerprint(profile.harness_kind, profile.settings_json)
        or prior != profile.capability_report_json
    ):
        raise AppError("version_conflict", "Установка или результат проверки изменились", 409)
    profile.capability_report_json = json.dumps(
        {
            "fingerprint": expected,
            "store_fingerprint": expected_store,
            "report": report.model_dump(mode="json"),
        }
    )
    session.flush()
    return report


def transfer_matrix_for(
    source_kind: str,
    source_caps: Mapping[str, str] | None,
    target_kind: str,
    target_caps: Mapping[str, str] | None,
) -> dict[str, dict[str, Any]]:
    """Pure gating decision matrix for transfer modes between a source and target.

    Rules:
    - All modes require verified source `list_sessions` and `read_history`.
    - `full_import` is NEVER allowed unless target `import_with_roles == "verified"`.
    - `context_handoff` requires target `create_session == "verified"` and
      `context_handoff == "verified"`.
    - `first_message_draft` requires target `create_session == "verified"` and
      `first_message_draft == "verified"`.
    - `archive_and_restore` is NEVER allowed unless source `archive_session == "verified"`
      AND source `restore_session == "verified"` AND (for non-IDE sources)
      `concurrent_write_guard == "verified"`.
    """
    src: Mapping[str, str] = (
        IDE_TRANSFER_CAPABILITIES
        if source_caps is None and source_kind == "ide"
        else (source_caps or {})
    )
    dst: Mapping[str, str] = (
        IDE_TRANSFER_CAPABILITIES
        if target_caps is None and target_kind == "ide"
        else (target_caps or {})
    )

    source_read_reasons: list[str] = []
    if src.get("list_sessions") != "verified":
        source_read_reasons.append(
            f"source_list_sessions_not_verified:{src.get('list_sessions', 'unverified')}"
        )
    if src.get("read_history") != "verified":
        source_read_reasons.append(
            f"source_read_history_not_verified:{src.get('read_history', 'unverified')}"
        )

    def _entry(reasons: list[str]) -> dict[str, Any]:
        allowed = len(reasons) == 0
        return {
            "allowed": allowed,
            "status": "allowed" if allowed else "blocked",
            "reason": reasons[0] if reasons else None,
            "reasons": reasons,
        }

    # full_import
    full_reasons = list(source_read_reasons)
    if dst.get("import_with_roles") != "verified":
        full_reasons.append(
            f"target_import_with_roles_not_verified:{dst.get('import_with_roles', 'unverified')}"
        )

    # context_handoff
    ctx_reasons = list(source_read_reasons)
    if dst.get("create_session") != "verified":
        ctx_reasons.append(
            f"target_create_session_not_verified:{dst.get('create_session', 'unverified')}"
        )
    if dst.get("context_handoff") != "verified":
        ctx_reasons.append(
            f"target_context_handoff_not_verified:{dst.get('context_handoff', 'unverified')}"
        )

    # first_message_draft
    draft_reasons = list(source_read_reasons)
    if dst.get("create_session") != "verified":
        draft_reasons.append(
            f"target_create_session_not_verified:{dst.get('create_session', 'unverified')}"
        )
    if dst.get("first_message_draft") != "verified":
        draft_status = dst.get("first_message_draft", "unverified")
        draft_reasons.append(f"target_first_message_draft_not_verified:{draft_status}")

    # archive_and_restore
    archive_reasons = list(source_read_reasons)
    if src.get("archive_session") != "verified":
        archive_reasons.append(
            f"source_archive_session_not_verified:{src.get('archive_session', 'unverified')}"
        )
    if src.get("restore_session") != "verified":
        archive_reasons.append(
            f"source_restore_session_not_verified:{src.get('restore_session', 'unverified')}"
        )
    if source_kind != "ide" and src.get("concurrent_write_guard") != "verified":
        archive_reasons.append("source_lacks_concurrent_write_guard")

    return {
        "full_import": _entry(full_reasons),
        "context_handoff": _entry(ctx_reasons),
        "first_message_draft": _entry(draft_reasons),
        "archive_and_restore": _entry(archive_reasons),
    }
