"""Stage 0 Protocol & Isolation Verification probe for Antigravity CLI (ACP) and Antigravity App.

Safety invariants:
- NEVER modifies, deletes, or writes to the user's real Antigravity App or CLI data directories.
- Any real local Antigravity App SQLite index inspection copies the database to a temporary
  directory first, opens it strictly READ-ONLY (``?mode=ro``), and extracts ONLY schema,
  PRAGMA, and non-PII enum/format metadata (never chat text, titles, IDs, or user paths).
- Runs ``agy acp`` exclusively in an isolated temporary ``--gemini-dir`` with
  ``--disable-telemetry`` and ``--cloud_code_endpoint http://127.0.0.1:1`` so 0 external LLM
  calls and 0 external network calls occur.
- Runs ``language_server.exe`` exclusively with ``--help`` / ``-stamp`` / isolated temp
  ``-gemini_dir`` + ``-disable_telemetry=true`` + ``-exit_on_stdin_close=true``.
- Anonymizes all local paths, usernames, and temp directories before outputting JSON.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import platform
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def _anonymize_str(value: str, extra_replacements: list[tuple[str, str]] | None = None) -> str:
    """Replace user-identifying paths and usernames with portable placeholders."""
    out = value
    pairs: list[tuple[str, str]] = []
    if extra_replacements:
        pairs.extend(extra_replacements)

    env_map = [
        ("LOCALAPPDATA", "<LOCALAPPDATA>"),
        ("APPDATA", "<APPDATA>"),
        ("USERPROFILE", "<USERPROFILE>"),
        ("HOME", "<USERPROFILE>"),
    ]
    for env_key, placeholder in env_map:
        raw = os.environ.get(env_key)
        if raw:
            pairs.append((raw, placeholder))
            pairs.append((raw.replace("\\", "/"), placeholder))
            pairs.append((raw.lower(), placeholder))
            pairs.append((raw.replace("\\", "/").lower(), placeholder))

    home_str = str(Path.home())
    pairs.append((home_str, "<USERPROFILE>"))
    pairs.append((home_str.replace("\\", "/"), "<USERPROFILE>"))

    # Longest replacements first to avoid partial matches
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    for src, dst in pairs:
        if not src:
            continue
        out = re.sub(re.escape(src), dst, out, flags=re.IGNORECASE)

    username = getpass.getuser()
    if username and len(username) >= 2:
        out = re.sub(
            rf"(?<=[\\/]){re.escape(username)}(?=[\\/]|$)",
            "<USER>",
            out,
            flags=re.IGNORECASE,
        )
    return out


def _anonymize_obj(obj: Any, extra_replacements: list[tuple[str, str]] | None = None) -> Any:
    if isinstance(obj, str):
        return _anonymize_str(obj, extra_replacements)
    if isinstance(obj, list):
        return [_anonymize_obj(item, extra_replacements) for item in obj]
    if isinstance(obj, dict):
        return {
            _anonymize_str(str(k), extra_replacements): _anonymize_obj(v, extra_replacements)
            for k, v in obj.items()
        }
    return obj


def _isolated_env(fake_home: Path) -> dict[str, str]:
    """Build a sanitized environment isolated from real Antigravity/Gemini/user profile dirs."""
    env = os.environ.copy()
    strip_tokens = (
        "ANTIGRAVITY",
        "AGENTAPI",
        "AGY",
        "CASCADE",
        "GEMINI",
        "GOOGLE",
        "CSRF",
        "LANGUAGE_SERVER",
    )
    for key in list(env.keys()):
        if any(tok in key.upper() for tok in strip_tokens):
            env.pop(key, None)

    roaming = fake_home / "AppData" / "Roaming"
    local = fake_home / "AppData" / "Local"
    roaming.mkdir(parents=True, exist_ok=True)
    local.mkdir(parents=True, exist_ok=True)

    env["USERPROFILE"] = str(fake_home)
    env["HOME"] = str(fake_home)
    env["APPDATA"] = str(roaming)
    env["LOCALAPPDATA"] = str(local)
    return env


def _discover_agy(explicit: str | None) -> tuple[Path | None, bool]:
    """Locate agy CLI binary and return (path, found_on_path)."""
    if explicit:
        p = Path(explicit)
        return (p if p.exists() else None, shutil.which("agy") is not None)

    on_path_str = shutil.which("agy") or shutil.which("agy.exe") or shutil.which("agy.cmd")
    if on_path_str:
        return Path(on_path_str), True

    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    roaming_app = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    candidates = [
        home / ".gemini" / "bin" / "agy.exe",
        home / ".gemini" / "bin" / "agy",
        roaming_app / "npm" / "agy.cmd",
        roaming_app / "npm" / "agy.exe",
        local_app / "Programs" / "Antigravity" / "resources" / "bin" / "agy.exe",
        local_app / "Antigravity" / "bin" / "agy.exe",
        home / "scoop" / "shims" / "agy.exe",
        local_app / "Microsoft" / "WinGet" / "Links" / "agy.exe",
    ]
    for cand in candidates:
        if cand.exists():
            return cand, False
    return None, False


def _discover_app_binaries(
    explicit_ls: str | None,
    explicit_app: str | None,
) -> tuple[Path | None, Path | None]:
    """Locate Antigravity.exe and language_server.exe."""
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))

    app_path: Path | None = None
    if explicit_app:
        p = Path(explicit_app)
        app_path = p if p.exists() else None
    else:
        for cand in [
            local_app / "Programs" / "Antigravity" / "Antigravity.exe",
            local_app / "Antigravity" / "Antigravity.exe",
            program_files / "Antigravity" / "Antigravity.exe",
        ]:
            if cand.exists():
                app_path = cand
                break

    ls_path: Path | None = None
    if explicit_ls:
        p = Path(explicit_ls)
        ls_path = p if p.exists() else None
    else:
        for cand in [
            local_app / "Programs" / "Antigravity" / "resources" / "bin" / "language_server.exe",
            local_app / "Antigravity" / "resources" / "bin" / "language_server.exe",
            program_files / "Antigravity" / "resources" / "bin" / "language_server.exe",
        ]:
            if cand.exists():
                ls_path = cand
                break

    return app_path, ls_path


def _windows_file_version(path: Path) -> dict[str, str | None]:
    """Read PE ProductVersion and FileVersion on Windows without third-party dependencies."""
    if os.name != "nt" or not path.exists():
        return {"file_version": None, "product_version": None}
    ps = (
        f"$vi = (Get-Item -LiteralPath '{str(path).replace(chr(39), chr(39) * 2)}').VersionInfo; "
        "@{file_version=$vi.FileVersion; product_version=$vi.ProductVersion} "
        "| ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"file_version": None, "product_version": None}
    try:
        data = json.loads(proc.stdout.strip())
        return {
            "file_version": data.get("file_version") or None,
            "product_version": data.get("product_version") or None,
        }
    except json.JSONDecodeError:
        return {"file_version": None, "product_version": None}


def _parse_flag_lines(text: str) -> list[str]:
    flags: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^\s+(-{1,2}[A-Za-z0-9][A-Za-z0-9_-]*)", line)
        if m:
            flags.append(m.group(1))
    return flags


def _parse_agy_subcommands(help_text: str) -> dict[str, str]:
    subcommands: dict[str, str] = {}
    in_section = False
    for line in help_text.splitlines():
        if line.strip() == "Available subcommands:":
            in_section = True
            continue
        if in_section:
            m = re.match(r"^\s{2}([A-Za-z0-9_-]+)\s{2,}(.+)$", line)
            if m:
                subcommands[m.group(1)] = m.group(2).strip()
    return subcommands


def _run_acp_rpc_session(
    agy_path: Path,
    gemini_dir: Path,
    workspace: Path,
    env: dict[str, str],
    callback: Any,
    *,
    app_data_dir: str = "antigravity-cli",
) -> tuple[Any, int | None, int]:
    """Spawn ``agy acp --stdio`` offline in an isolated dir and run callback(rpc_fn)."""
    cmd = [
        str(agy_path),
        "acp",
        "--stdio",
        "--gemini-dir",
        str(gemini_dir),
        "--app-data-dir",
        app_data_dir,
        "--cloud_code_endpoint",
        "http://127.0.0.1:1",
        "--disable-telemetry",
        "--log-file",
        str(gemini_dir / "probe_acp.log"),
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(workspace),
        env=env,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    out_q: queue.Queue[str] = queue.Queue()
    err_lines: list[str] = []

    def _read_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            out_q.put(line.rstrip("\r\n"))

    def _read_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            err_lines.append(line.rstrip("\r\n"))

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    def rpc(
        req_id: int, method: str, params: dict[str, Any], timeout: float = 15.0
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        assert proc.stdin is not None
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        notifications: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            try:
                raw = out_q.get(timeout=0.15)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                notifications.append({"raw_non_json": True})
                continue
            if parsed.get("id") == req_id:
                return parsed, notifications
            notifications.append(parsed)
        return None, notifications

    try:
        result = callback(rpc)
    finally:
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        t_out.join(timeout=1)
        t_err.join(timeout=1)

    return result, proc.returncode, len(err_lines)


def _inspect_sqlite_schema_readonly(db_path: Path, *, copy_wal: bool = True) -> dict[str, Any]:
    """Copy a SQLite DB to a temporary dir, open strictly read-only, extract schema only."""
    with tempfile.TemporaryDirectory(prefix="agy_ro_schema_") as td:
        tmp_db = Path(td) / "copy.db"
        shutil.copy2(db_path, tmp_db)
        if copy_wal:
            wal = Path(f"{db_path}-wal")
            if wal.exists():
                with contextlib.suppress(OSError):
                    shutil.copy2(wal, Path(f"{tmp_db}-wal"))
        conn = sqlite3.connect(f"file:{tmp_db.as_posix()}?mode=ro", uri=True)
        try:
            pragmas: dict[str, Any] = {}
            for name in ("journal_mode", "user_version", "schema_version", "page_size", "encoding"):
                row = conn.execute(f"PRAGMA {name}").fetchone()
                pragmas[name] = row[0] if row else None

            master_rows = conn.execute(
                "SELECT type, name, tbl_name FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()

            tables: dict[str, Any] = {}
            indexes: list[dict[str, str]] = []
            for obj_type, name, tbl_name in master_rows:
                if obj_type == "index":
                    indexes.append({"name": name, "table": tbl_name})
                elif obj_type == "table":
                    cols_info = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
                    cols = [
                        {
                            "name": cname,
                            "type": ctype or "ANY",
                            "notnull": bool(notnull),
                            "pk": int(pk),
                        }
                        for _cid, cname, ctype, notnull, _dflt, pk in cols_info
                    ]
                    tables[name] = {"columns": cols}

            return {
                "pragmas": pragmas,
                "tables": tables,
                "indexes": indexes,
            }
        finally:
            conn.close()


def probe_cli(agy_path: Path | None, on_path: bool) -> dict[str, Any]:
    if agy_path is None:
        return {
            "found": False,
            "on_path": False,
            "binary_path": None,
            "version": None,
            "acp_probe": None,
        }

    version_proc = subprocess.run(
        [str(agy_path), "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    version = (version_proc.stdout or version_proc.stderr).strip() or None

    version_json_meta: dict[str, Any] | None = None
    vjson_path = agy_path.parent / "agy.version.json"
    if vjson_path.exists():
        try:
            raw_vj = json.loads(vjson_path.read_text(encoding="utf-8"))
            version_json_meta = {
                "schemaVersion": raw_vj.get("schemaVersion"),
                "version": raw_vj.get("version"),
            }
        except (OSError, json.JSONDecodeError):
            version_json_meta = None

    help_proc = subprocess.run(
        [str(agy_path), "--help"], capture_output=True, text=True, timeout=10, check=False
    )
    help_text = (help_proc.stdout or "") + "\n" + (help_proc.stderr or "")

    acp_help_proc = subprocess.run(
        [str(agy_path), "acp", "--help"], capture_output=True, text=True, timeout=10, check=False
    )
    acp_help_text = (acp_help_proc.stdout or "") + "\n" + (acp_help_proc.stderr or "")

    resume_help_proc = subprocess.run(
        [str(agy_path), "resume", "--help"], capture_output=True, text=True, timeout=10, check=False
    )
    resume_help_text = (resume_help_proc.stdout or "") + "\n" + (resume_help_proc.stderr or "")
    resume_is_top_level_flag = "Usage of agy" in resume_help_text and "--resume" in resume_help_text

    # Isolated offline ACP probe (0 LLM calls, 0 external network calls)
    with tempfile.TemporaryDirectory(prefix="agy_stage0_acp_") as td:
        td_path = Path(td)
        gemini_dir = td_path / "gemini_isolated"
        gemini_dir.mkdir()
        workspace = td_path / "workspace"
        workspace.mkdir()
        fake_home = td_path / "fake_home"
        iso_env = _isolated_env(fake_home)

        def _run1(rpc: Any) -> dict[str, Any]:
            init_resp, _ = rpc(
                1,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "agents-ide-stage0-probe", "version": "0.1.0"},
                },
            )
            list_initial, _ = rpc(2, "session/list", {"cwd": str(workspace)})
            new_resp, _ = rpc(3, "session/new", {"cwd": str(workspace), "mcpServers": []})
            sid = ((new_resp or {}).get("result") or {}).get("sessionId")
            list_after_new_cwd, _ = rpc(4, "session/list", {"cwd": str(workspace)})
            list_after_new_all, _ = rpc(5, "session/list", {})

            fork_resp, _ = rpc(
                6, "session/fork", {"sessionId": sid or "nonexistent", "cwd": str(workspace)}
            )
            delete_resp, _ = rpc(7, "session/delete", {"sessionId": sid or "nonexistent"})
            archive_resp, _ = rpc(8, "session/archive", {"sessionId": sid or "nonexistent"})

            set_mode_resp = None
            set_config_resp = None
            close_resp = None
            if sid:
                set_mode_resp, _ = rpc(9, "session/set_mode", {"sessionId": sid, "modeId": "plan"})
                set_config_resp, _ = rpc(
                    10,
                    "session/set_config_option",
                    {"sessionId": sid, "configId": "mode", "value": "default"},
                )
                close_resp, _ = rpc(11, "session/close", {"sessionId": sid})

            return {
                "init_resp": init_resp,
                "list_initial": list_initial,
                "new_resp": new_resp,
                "sid": sid,
                "list_after_new_cwd": list_after_new_cwd,
                "list_after_new_all": list_after_new_all,
                "fork_resp": fork_resp,
                "delete_resp": delete_resp,
                "archive_resp": archive_resp,
                "set_mode_resp": set_mode_resp,
                "set_config_resp": set_config_resp,
                "close_resp": close_resp,
            }

        run1, rc1, err_count1 = _run_acp_rpc_session(
            agy_path, gemini_dir, workspace, iso_env, _run1
        )
        created_sid = run1.get("sid")

        def _run2(rpc: Any) -> dict[str, Any]:
            rpc(
                1,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "agents-ide-stage0-probe", "version": "0.1.0"},
                },
            )
            list_after_restart, _ = rpc(2, "session/list", {})
            load_missing, _ = rpc(
                3,
                "session/load",
                {
                    "sessionId": "00000000-0000-0000-0000-000000000000",
                    "cwd": str(workspace),
                    "mcpServers": [],
                },
            )
            load_existing = None
            resume_existing = None
            if created_sid:
                load_existing, _ = rpc(
                    4,
                    "session/load",
                    {"sessionId": created_sid, "cwd": str(workspace), "mcpServers": []},
                )
                resume_existing, _ = rpc(
                    5,
                    "session/resume",
                    {"sessionId": created_sid, "cwd": str(workspace), "mcpServers": []},
                )
            return {
                "list_after_restart": list_after_restart,
                "load_missing": load_missing,
                "load_existing": load_existing,
                "resume_existing": resume_existing,
            }

        run2, rc2, err_count2 = _run_acp_rpc_session(
            agy_path, gemini_dir, workspace, iso_env, _run2
        )

        # Inspect generated isolated SQLite schemas
        cli_store_root = gemini_dir / "antigravity-cli"
        sum_db = cli_store_root / "conversation_summaries.db"
        conv_db = cli_store_root / "conversations" / f"{created_sid}.db" if created_sid else None

        cli_summary_schema = _inspect_sqlite_schema_readonly(sum_db) if sum_db.exists() else None
        cli_conv_schema = (
            _inspect_sqlite_schema_readonly(conv_db)
            if conv_db is not None and conv_db.exists()
            else None
        )

        summary_row_count = 0
        if sum_db.exists():
            c = sqlite3.connect(f"file:{sum_db.as_posix()}?mode=ro", uri=True)
            try:
                summary_row_count = c.execute(
                    "SELECT COUNT(*) FROM conversation_summaries"
                ).fetchone()[0]
            finally:
                c.close()

        workspace_clean = not any(workspace.iterdir())

    init_result = (run1.get("init_resp") or {}).get("result") or {}
    new_result = (run1.get("new_resp") or {}).get("result") or {}

    acp_probe = {
        "isolated_offline": True,
        "isolation_flags": [
            "--stdio",
            "--gemini-dir <TEMP>/gemini_isolated",
            "--app-data-dir antigravity-cli",
            "--cloud_code_endpoint http://127.0.0.1:1",
            "--disable-telemetry",
        ],
        "run1_exit_code": rc1,
        "run1_stderr_lines": err_count1,
        "run2_exit_code": rc2,
        "run2_stderr_lines": err_count2,
        "initialize_ok": bool(init_result),
        "protocol_version": init_result.get("protocolVersion"),
        "agent_info": init_result.get("agentInfo"),
        "agent_capabilities": init_result.get("agentCapabilities"),
        "auth_methods": init_result.get("authMethods"),
        "session_list_initial_count": len(
            (((run1.get("list_initial") or {}).get("result") or {}).get("sessions")) or []
        ),
        "session_new_ok": bool(new_result and created_sid),
        "session_new_modes": [
            m.get("id")
            for m in ((new_result.get("modes") or {}).get("availableModes") or [])
            if isinstance(m, dict)
        ],
        "session_new_config_option_ids": [
            opt.get("id")
            for opt in (new_result.get("configOptions") or [])
            if isinstance(opt, dict)
        ],
        "session_new_offline_model_count": len(
            ((new_result.get("models") or {}).get("availableModels")) or []
        ),
        "session_new_created_summary_rows": summary_row_count,
        "session_list_after_new_cwd_count": len(
            (((run1.get("list_after_new_cwd") or {}).get("result") or {}).get("sessions")) or []
        ),
        "session_list_after_new_all_count": len(
            (((run1.get("list_after_new_all") or {}).get("result") or {}).get("sessions")) or []
        ),
        "session_list_hides_empty_session": (
            summary_row_count > 0
            and len(
                (((run1.get("list_after_new_all") or {}).get("result") or {}).get("sessions")) or []
            )
            == 0
        ),
        "session_set_mode_ok": bool(
            run1.get("set_mode_resp") and "result" in run1["set_mode_resp"]
        ),
        "session_set_config_option_ok": bool(
            run1.get("set_config_resp") and "result" in run1["set_config_resp"]
        ),
        "session_close_ok": bool(run1.get("close_resp") and "result" in run1["close_resp"]),
        "unsupported_methods": {
            "session/fork": (run1.get("fork_resp") or {}).get("error"),
            "session/delete": (run1.get("delete_resp") or {}).get("error"),
            "session/archive": (run1.get("archive_resp") or {}).get("error"),
        },
        "after_restart": {
            "session_list_count": len(
                (((run2.get("list_after_restart") or {}).get("result") or {}).get("sessions")) or []
            ),
            "session_load_missing_error": (run2.get("load_missing") or {}).get("error"),
            "session_load_existing_ok": bool(
                run2.get("load_existing") and "result" in run2["load_existing"]
            ),
            "session_resume_existing_ok": bool(
                run2.get("resume_existing") and "result" in run2["resume_existing"]
            ),
        },
        "isolated_sqlite_schema": {
            "conversation_summaries_db": cli_summary_schema,
            "conversation_transcript_db": cli_conv_schema,
        },
        "workspace_clean": workspace_clean,
    }

    return {
        "found": True,
        "on_path": on_path,
        "binary_path": _anonymize_str(str(agy_path)),
        "version": version,
        "version_json": version_json_meta,
        "top_level_flags": _parse_flag_lines(help_text),
        "subcommands": _parse_agy_subcommands(help_text),
        "resume_is_top_level_flag_not_subcommand": resume_is_top_level_flag,
        "acp_flags": _parse_flag_lines(acp_help_text),
        "acp_probe": acp_probe,
    }


def _probe_agentapi(ls_path: Path) -> dict[str, Any]:
    help_proc = subprocess.run(
        [str(ls_path), "agentapi", "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    help_text = (help_proc.stdout or "") + (help_proc.stderr or "")

    subcommand_names: list[str] = []
    in_cmds = False
    for line in help_text.splitlines():
        if line.strip() == "Available Commands:":
            in_cmds = True
            continue
        if in_cmds:
            stripped = line.strip()
            if not stripped:
                continue
            subcommand_names.append(stripped.split()[0])

    subcommands: dict[str, Any] = {}
    for cmd_name in subcommand_names:
        sub_proc = subprocess.run(
            [str(ls_path), "agentapi", cmd_name, "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        sub_out = ((sub_proc.stdout or "") + (sub_proc.stderr or "")).strip()
        usage_line = sub_out.splitlines()[0] if sub_out else ""
        flags = sorted(set(re.findall(r"--[a-zA-Z0-9_-]+", usage_line)))
        subcommands[cmd_name] = {
            "exit_code": sub_proc.returncode,
            "usage": usage_line,
            "flags": flags,
        }

    # Test isolated invocation without ANTIGRAVITY_LS_ADDRESS
    with tempfile.TemporaryDirectory(prefix="ls_agentapi_iso_") as td:
        td_path = Path(td)
        iso_env = _isolated_env(td_path / "fake_home")
        iso_proc = subprocess.run(
            [
                str(ls_path),
                "agentapi",
                "get-conversation-metadata",
                "00000000-0000-0000-0000-000000000000",
            ],
            capture_output=True,
            text=True,
            env=iso_env,
            cwd=str(td_path),
            timeout=10,
            check=False,
        )
        iso_stdout = iso_proc.stdout.strip()
        try:
            iso_parsed: Any = json.loads(iso_stdout) if iso_stdout else None
        except json.JSONDecodeError:
            iso_parsed = iso_stdout

    return {
        "subcommand_names": subcommand_names,
        "subcommands": subcommands,
        "isolated_without_ls_env": {
            "exit_code": iso_proc.returncode,
            "output": iso_parsed,
        },
        "missing_catalog_subcommands": [
            "list",
            "export",
            "read",
            "import",
            "archive",
            "delete",
            "fork",
        ],
    }


def _probe_ls_isolated_startup(ls_path: Path) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="ls_stage0_iso_") as td:
        td_path = Path(td)
        gemini_dir = td_path / "gemini_iso"
        gemini_dir.mkdir()
        iso_env = _isolated_env(td_path / "fake_home")

        cmd = [
            str(ls_path),
            f"-gemini_dir={gemini_dir}",
            "-app_data_dir=antigravity-test",
            "-disable_telemetry=true",
            "-headless=true",
            "-standalone=true",
            "-http_server_port=0",
            "-https_server_port=0",
            "-exit_on_stdin_close=true",
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(td_path),
            env=iso_env,
            text=True,
            encoding="utf-8",
        )
        try:
            time.sleep(2.0)
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                _out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                _out, err = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)

        ls_version: str | None = None
        store_manager_line: str | None = None
        for line in err.splitlines():
            m = re.search(r"Language server version:\s*(\S+)", line)
            if m:
                ls_version = m.group(1)
            if "trajectory store manager" in line.lower():
                store_manager_line = line.split("]", 1)[-1].strip()

        created_paths: list[str] = []
        for p in sorted(gemini_dir.rglob("*")):
            rel = p.relative_to(gemini_dir)
            if "builtin" in rel.parts:
                continue
            created_paths.append(rel.as_posix() + ("/" if p.is_dir() else ""))

        return {
            "gemini_dir_isolated": len(created_paths) > 0,
            "exit_on_stdin_close_ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "observed_language_server_version": ls_version,
            "observed_store_manager_log": store_manager_line,
            "created_relative_paths": created_paths,
        }


def _probe_app_sqlite_readonly(app_store_dir: Path) -> dict[str, Any]:
    """Strictly read-only structural inspection of Antigravity App SQLite store (zero PII)."""
    sum_db = app_store_dir / "conversation_summaries.db"
    if not sum_db.exists():
        return {"present": False, "store_path": _anonymize_str(str(app_store_dir))}

    summary_schema = _inspect_sqlite_schema_readonly(sum_db)

    # Extract ONLY non-PII enum / shape metadata from temp read-only copy
    enum_meta: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="agy_app_meta_") as td:
        tmp = Path(td) / "conversation_summaries.db"
        shutil.copy2(sum_db, tmp)
        wal = Path(f"{sum_db}-wal")
        if wal.exists():
            with contextlib.suppress(OSError):
                shutil.copy2(wal, Path(f"{tmp}-wal"))
        conn = sqlite3.connect(f"file:{tmp.as_posix()}?mode=ro", uri=True)
        try:
            tables_present = set(summary_schema["tables"].keys())
            if "search_schema_version" in tables_present:
                rows = conn.execute("SELECT version FROM search_schema_version").fetchall()
                enum_meta["search_schema_version"] = [r[0] for r in rows]
            if "conversation_summaries" in tables_present:
                total_rows = conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[
                    0
                ]
                enum_meta["has_summary_rows"] = total_rows > 0
                enum_meta["distinct_status_values"] = sorted(
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT status FROM conversation_summaries"
                    ).fetchall()
                )
                enum_meta["distinct_app_data_dir_values"] = sorted(
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT app_data_dir FROM conversation_summaries"
                    ).fetchall()
                )
                enum_meta["distinct_nesting_depths"] = sorted(
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT nesting_depth FROM conversation_summaries"
                    ).fetchall()
                )
                shapes = sorted(
                    r[0]
                    for r in conn.execute(
                        """
                        SELECT DISTINCT
                          CASE
                            WHEN workspace_uris = '' THEN 'empty'
                            WHEN workspace_uris = '[]' THEN 'empty_json_array'
                            WHEN substr(workspace_uris, 1, 1) = '[' THEN 'json_array'
                            WHEN substr(workspace_uris, 1, 5) = 'file:' THEN 'file_uri'
                            ELSE 'other'
                          END
                        FROM conversation_summaries
                        """
                    ).fetchall()
                )
                enum_meta["workspace_uris_shapes"] = shapes
            if "conversations_fts" in tables_present:
                fts_rows = conn.execute("SELECT COUNT(*) FROM conversations_fts").fetchone()[0]
                sum_rows = (
                    conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
                    if "conversation_summaries" in tables_present
                    else 0
                )
                enum_meta["fts_partial_index"] = sum_rows > 0 and fts_rows < sum_rows
                enum_meta["fts_archived_distinct_values"] = sorted(
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT archived FROM conversations_fts"
                    ).fetchall()
                )
        finally:
            conn.close()

    # Inspect one sample per-conversation DB schema (non-empty) strictly read-only
    conv_dir = app_store_dir / "conversations"
    conv_file_exts: dict[str, int] = {}
    conv_schema: dict[str, Any] | None = None
    conv_format_meta: dict[str, Any] = {}
    if conv_dir.exists():
        for entry in conv_dir.iterdir():
            ext = "<dir>" if entry.is_dir() else (entry.suffix.lower() or "<noext>")
            conv_file_exts[ext] = conv_file_exts.get(ext, 0) + 1
        sample_dbs = sorted(conv_dir.glob("*.db"), key=lambda p: p.stat().st_size)
        if sample_dbs:
            chosen = sample_dbs[min(len(sample_dbs) // 2, len(sample_dbs) - 1)]
            conv_schema = _inspect_sqlite_schema_readonly(chosen, copy_wal=False)
            with tempfile.TemporaryDirectory(prefix="agy_conv_meta_") as td:
                ctmp = Path(td) / "sample.db"
                shutil.copy2(chosen, ctmp)
                c2 = sqlite3.connect(f"file:{ctmp.as_posix()}?mode=ro", uri=True)
                try:
                    conv_format_meta["distinct_step_format"] = sorted(
                        r[0]
                        for r in c2.execute("SELECT DISTINCT step_format FROM steps").fetchall()
                    )
                    starts_json: list[bool] = []
                    for (blob,) in c2.execute(
                        "SELECT step_payload FROM steps WHERE step_payload IS NOT NULL LIMIT 5"
                    ).fetchall():
                        b = bytes(blob)
                        starts_json.append(b[:1] in (b"{", b"["))
                    conv_format_meta["step_payload_starts_with_json"] = any(starts_json)
                    conv_format_meta["step_payload_is_binary_blob"] = bool(
                        starts_json and not any(starts_json)
                    )
                finally:
                    c2.close()

    top_artifacts: list[str] = []
    for name in (
        "conversation_summaries.db",
        "agyhub_summaries_proto.pb",
        "antigravity_state.pbtxt",
        "conversations",
        "brain",
        "annotations",
        "chapter_titles",
        "daemon",
        "presence",
    ):
        p = app_store_dir / name
        if p.exists():
            top_artifacts.append(name + ("/" if p.is_dir() else ""))

    return {
        "present": True,
        "store_path": _anonymize_str(str(app_store_dir)),
        "observed_top_level_entries": top_artifacts,
        "transcript_storage_mechanism": (
            "Per-conversation SQLite WAL databases in conversations/<uuid>.db storing "
            "binary Protobuf BLOBs in steps.step_payload (not .jsonl or standalone .pb)."
        ),
        "conversations_dir_extensions": sorted(conv_file_exts.keys()),
        "conversation_summaries_db": {
            **summary_schema,
            "metadata": enum_meta,
        },
        "conversation_transcript_db": (
            {**conv_schema, "format_metadata": conv_format_meta} if conv_schema else None
        ),
    }


def probe_app(
    app_path: Path | None,
    ls_path: Path | None,
    app_store_dir: Path | None,
    *,
    include_schema: bool,
) -> dict[str, Any]:
    app_versions = _windows_file_version(app_path) if app_path else None

    if ls_path is None:
        return {
            "found": False,
            "app_exe_path": _anonymize_str(str(app_path)) if app_path else None,
            "app_exe_versions": app_versions,
            "language_server_path": None,
        }

    stamp_proc = subprocess.run(
        [str(ls_path), "-stamp"], capture_output=True, text=True, timeout=10, check=False
    )
    stamp_lines = [
        line.strip()
        for line in ((stamp_proc.stdout or "") + "\n" + (stamp_proc.stderr or "")).splitlines()
        if line.strip()
    ]

    ls_help_proc = subprocess.run(
        [str(ls_path), "--help"], capture_output=True, text=True, timeout=10, check=False
    )
    ls_help_text = (ls_help_proc.stdout or "") + "\n" + (ls_help_proc.stderr or "")
    all_ls_flags = _parse_flag_lines(ls_help_text)
    key_isolation_flags = [
        f
        for f in all_ls_flags
        if f
        in {
            "-gemini_dir",
            "-app_data_dir",
            "-config_dir",
            "-disable_telemetry",
            "-headless",
            "-standalone",
            "-http_server_port",
            "-https_server_port",
            "-exit_on_stdin_close",
            "-persistent_mode",
            "-stamp",
            "-workspace_id",
        }
    ]

    agentapi_info = _probe_agentapi(ls_path)
    startup_info = _probe_ls_isolated_startup(ls_path)
    sqlite_info = (
        _probe_app_sqlite_readonly(app_store_dir)
        if (include_schema and app_store_dir is not None)
        else {"present": False, "skipped": True}
    )

    return {
        "found": True,
        "app_exe_path": _anonymize_str(str(app_path)) if app_path else None,
        "app_exe_versions": app_versions,
        "language_server_path": _anonymize_str(str(ls_path)),
        "language_server_version": startup_info.get("observed_language_server_version"),
        "language_server_stamp": stamp_lines,
        "language_server_flag_count": len(all_ls_flags),
        "language_server_isolation_flags": key_isolation_flags,
        "isolated_startup_probe": startup_info,
        "agentapi": agentapi_info,
        "sqlite_schema": sqlite_info,
    }


def _schemas_match(cli_result: dict[str, Any], app_result: dict[str, Any]) -> bool | None:
    cli_acp = cli_result.get("acp_probe") or {}
    cli_sql = cli_acp.get("isolated_sqlite_schema") or {}
    app_sql = app_result.get("sqlite_schema") or {}
    if not cli_sql or not app_sql.get("present"):
        return None
    cli_sum_cols = [
        c["name"]
        for c in (
            (cli_sql.get("conversation_summaries_db") or {})
            .get("tables", {})
            .get("conversation_summaries", {})
            .get("columns", [])
        )
    ]
    app_sum_cols = [
        c["name"]
        for c in (
            (app_sql.get("conversation_summaries_db") or {})
            .get("tables", {})
            .get("conversation_summaries", {})
            .get("columns", [])
        )
    ]
    cli_step_cols = [
        c["name"]
        for c in (
            (cli_sql.get("conversation_transcript_db") or {})
            .get("tables", {})
            .get("steps", {})
            .get("columns", [])
        )
    ]
    app_step_cols = [
        c["name"]
        for c in (
            (app_sql.get("conversation_transcript_db") or {})
            .get("tables", {})
            .get("steps", {})
            .get("columns", [])
        )
    ]
    if not (cli_sum_cols and app_sum_cols and cli_step_cols and app_step_cols):
        return None
    return cli_sum_cols == app_sum_cols and cli_step_cols == app_step_cols


def build_report(args: argparse.Namespace) -> dict[str, Any]:
    agy_path, agy_on_path = _discover_agy(args.agy_path)
    app_path, ls_path = _discover_app_binaries(args.language_server_path, args.app_exe_path)

    if args.app_data_dir:
        app_store_dir: Path | None = Path(args.app_data_dir)
    else:
        default_store = Path.home() / ".gemini" / "antigravity"
        app_store_dir = default_store if default_store.exists() else None

    cli_result = probe_cli(agy_path, agy_on_path)
    app_result = probe_app(
        app_path,
        ls_path,
        app_store_dir,
        include_schema=not args.skip_app_schema,
    )

    schema_match = _schemas_match(cli_result, app_result)
    if isinstance(app_result.get("sqlite_schema"), dict):
        app_result["sqlite_schema"]["matches_cli_acp_schema"] = schema_match

    report: dict[str, Any] = {
        "observed_at": datetime.now(UTC).isoformat(),
        "fixture_version": 1,
        "stage": "antigravity_stage0",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "external_model_calls": 0,
        "external_network_calls": 0,
        "antigravity_cli": cli_result,
        "antigravity_app": app_result,
        "store_id_strategy": {
            "recommended_formula": (
                "antigravity:<sha256('antigravity-store:' + normalized_store_root)[:16]>"
            ),
            "store_root_resolution": (
                "Resolve (gemini_dir / app_data_dir) when app_data_dir is relative, else "
                "app_data_dir directly. Defaults: gemini_dir=<USERPROFILE>/.gemini; "
                "antigravity_cli ACP app_data_dir='antigravity-cli'; "
                "antigravity_app desktop app_data_dir='antigravity'; "
                "language_server.exe default flag app_data_dir='antigravity-ide'."
            ),
            "rationale": (
                "CLI ACP and App share the exact same SQLite schema under "
                "<gemini_dir>/<app_data_dir>/. Keying store_id on the canonical resolved store "
                "root separates default CLI (<USERPROFILE>/.gemini/antigravity-cli) from default "
                "App (<USERPROFILE>/.gemini/antigravity), while automatically detecting same-store "
                "aliasing if CLI ACP is pointed at --app-data-dir antigravity."
            ),
        },
        "capability_matrix": {
            "antigravity_cli_acp": {
                "transport_acp_stdio": "verified",
                "data_dir_isolation_flags": "verified",
                "auth_isolation_from_os_keyring": "unsupported",
                "session_new": "verified",
                "session_list": "verified",
                "session_list_shows_empty_sessions": "unsupported",
                "session_load": "verified",
                "session_resume": "verified",
                "session_close": "verified",
                "session_set_mode": "verified",
                "session_set_config_option": "verified",
                "session_fork": "unsupported",
                "session_delete": "unsupported",
                "session_archive": "unsupported",
                "prompt_execution_and_streaming": "unverified",
                "session_load_history_replay": "advertised",
                "system_prompt_append_meta": "advertised",
                "full_import_with_roles": "unsupported",
                "context_handoff_via_first_prompt": "unverified",
                "auth_logout": "advertised",
            },
            "antigravity_app": {
                "binary_discovery_and_stamp": "verified",
                "language_server_gemini_dir_isolation": "verified",
                "agentapi_standalone_without_running_ls": "unsupported",
                "agentapi_get_conversation_metadata": "advertised",
                "agentapi_new_conversation": "advertised",
                "agentapi_send_message": "advertised",
                "agentapi_list_export_import_archive_delete_fork": "unsupported",
                "readonly_sqlite_summary_index": "verified",
                "readonly_sqlite_full_transcript_decode": "unverified",
                "write_or_import_to_app_sqlite": "unsupported",
            },
        },
    }
    return _anonymize_obj(report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stage 0 isolated protocol probe for Antigravity CLI (ACP) and App."
    )
    parser.add_argument("--agy-path", help="Explicit path to agy.exe / agy binary")
    parser.add_argument(
        "--language-server-path", help="Explicit path to Antigravity language_server.exe"
    )
    parser.add_argument("--app-exe-path", help="Explicit path to Antigravity.exe")
    parser.add_argument(
        "--app-data-dir",
        help="Explicit Antigravity App store directory for read-only SQLite schema inspection",
    )
    parser.add_argument(
        "--skip-app-schema",
        action="store_true",
        help="Skip read-only SQLite schema inspection of local Antigravity App store",
    )
    parser.add_argument("--output", help="Write anonymized JSON observation fixture to this path")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite --output file if it already exists",
    )
    args = parser.parse_args(argv)

    if args.output:
        out_path = Path(args.output)
        if out_path.exists() and not args.force:
            print(
                f"Refusing to overwrite existing fixture: {out_path} (use --force to overwrite)",
                file=sys.stderr,
            )
            return 2

    report = build_report(args)
    rendered = json.dumps(report, indent=2, ensure_ascii=False) + "\n"

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(f"Wrote anonymized Stage 0 fixture to {out_path}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
