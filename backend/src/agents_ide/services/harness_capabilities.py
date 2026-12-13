"""Observed capabilities of a particular local installation. No model turns are started."""

import json
import queue
import re
import secrets
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from agents_ide.domain.common import utc_datetime
from agents_ide.domain.schemas import HarnessCapabilityReport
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


def _empty(kind: str) -> HarnessCapabilityReport:
    keys = ["initialize", "resume_session", "permission_requests", "write_isolation"]
    keys.extend(["image_prompts"] if kind == "opencode" else ["model_catalog"])
    return HarnessCapabilityReport(
        status="untested",
        transport="acp" if kind == "opencode" else "codex_app_server",
        capabilities={key: "unverified" for key in keys},
    )


def read_report(session: Session, harness_id: str) -> HarnessCapabilityReport:
    profile = get_or_404(session, HarnessProfile, harness_id)
    if not profile.capability_report_json:
        return _empty(profile.harness_kind)
    saved = json.loads(profile.capability_report_json)
    if saved["fingerprint"] != fingerprint(profile.harness_kind, profile.executable_path):
        report = _empty(profile.harness_kind)
        report.status = "stale"
        report.detail = "Установка или конфигурация изменилась. Повторите проверку."
        return report
    return HarnessCapabilityReport.model_validate(saved["report"])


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


def _observe(kind: str, executable: str, report: HarnessCapabilityReport) -> None:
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
    expected = fingerprint(kind, executable)
    prior = profile.capability_report_json
    session.rollback()
    report = _empty(kind)
    problem = executable_problem(executable)
    if problem or not executable:
        report.status, report.detail = "failed", problem
    else:
        try:
            _observe(kind, executable, report)
            report.status = "ok"
        except (AppError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            report = _empty(kind)
            report.status = "failed"
            is_timeout = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or (
                isinstance(exc, AppError) and "timeout" in exc.code
            )
            report.detail = (
                "Истекло время ожидания ответа harness."
                if is_timeout
                else "Harness не подтвердила инициализацию выбранного протокола."
            )
    report.tested_at = utc_datetime()
    begin_write(session)
    session.refresh(profile)
    if profile.archived_at is not None or (
        expected != fingerprint(profile.harness_kind, profile.executable_path)
        or prior != profile.capability_report_json
    ):
        raise AppError("version_conflict", "Установка или результат проверки изменились", 409)
    profile.capability_report_json = json.dumps(
        {
            "fingerprint": expected,
            "report": report.model_dump(mode="json"),
        }
    )
    session.flush()
    return report
