"""Find supported native installations without executing shell wrappers."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path


def native_executable(path: Path) -> bool:
    return path.is_file() and (
        path.suffix.lower() == ".exe" if os.name == "nt" else os.access(path, os.X_OK)
    )


def executable_problem(executable: str | None) -> str | None:
    """The same native-path boundary required by the worker, without launching it."""
    if not executable:
        return "Путь к исполняемому файлу не задан."
    path = Path(executable)
    if not path.is_absolute():
        return "Нужен абсолютный путь к исполняемому файлу агента."
    if path.suffix.lower() in {".cmd", ".bat", ".ps1"}:
        return "Указан скрипт запуска; нужен нативный исполняемый файл агента."
    try:
        if not path.is_file():
            return "Исполняемый файл отсутствует. Возможно, агент обновился и путь изменился."
        if not native_executable(path):
            return "Файл не является доступным нативным исполняемым файлом агента."
    except OSError:
        return "Не удалось проверить доступ к исполняемому файлу агента."
    return None


def resolve_installation(kind: str, path: Path) -> Path | None:
    if native_executable(path):
        return path.resolve()
    # npm exposes .cmd/.ps1 shims on Windows. Locate their package's native
    # executable; never parse or execute a wrapper as shell code.
    root = path.parent / "node_modules"
    if kind == "opencode":
        patterns: tuple[str, ...] = (
            "@opencode/cli/bin/opencode.exe",
            "opencode-ai/bin/opencode.exe",
            "opencode-ai/node_modules/opencode-*/bin/opencode.exe",
        )
    elif kind == "codex":
        patterns = (
            "@openai/codex/vendor/*/codex/codex.exe",
            "@openai/codex/node_modules/@openai/codex-*/vendor/*/codex/codex.exe",
            "@openai/codex-*/vendor/*/codex/codex.exe",
        )
    elif kind == "antigravity":
        patterns = (
            "@google/antigravity/bin/agy.exe",
            "@google/antigravity/bin/agy",
            "@google/antigravity-*/bin/agy.exe",
            "antigravity/bin/agy.exe",
            "antigravity/bin/agy",
            "@antigravity/cli/bin/agy.exe",
            "@antigravity/cli/bin/agy",
        )
    else:
        return None
    for pattern in patterns:
        for candidate in sorted(root.glob(pattern)):
            if native_executable(candidate):
                return candidate.resolve()
    return None


def _local_app_data(user: Path) -> Path | None:
    raw = os.environ.get("LOCALAPPDATA")
    if raw:
        return Path(raw)
    if os.name == "nt":
        return user / "AppData/Local"
    return None


def _antigravity_cli_candidates(user: Path) -> list[Path]:
    found = shutil.which("agy")
    candidates: list[Path] = [Path(found)] if found else []
    directories = [
        user / ".gemini/bin",
        user / ".local/bin",
        user / "scoop/shims",
        user / ".bun/bin",
    ]
    if os.environ.get("APPDATA"):
        directories.append(Path(os.environ["APPDATA"]) / "npm")
    for directory in directories:
        candidates.extend(directory / f"agy{suffix}" for suffix in (".exe", ".cmd", ""))
    local_app_data = _local_app_data(user)
    if local_app_data is not None:
        app_root = local_app_data / "Programs/Antigravity"
        for subdir in (app_root / "resources/bin", app_root / "bin", app_root):
            candidates.extend(subdir / f"agy{suffix}" for suffix in (".exe", ".cmd", ""))
    return candidates


def _read_json_version(path: Path, keys: tuple[str, ...]) -> str | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    if isinstance(raw, dict):
        for key in keys:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def discover_executables() -> dict[str, str]:
    user = Path.home()
    directories = [
        user / ".local/bin",
        user / ".opencode/bin",
        user / "scoop/shims",
        user / ".bun/bin",
    ]
    if os.environ.get("APPDATA"):
        directories.append(Path(os.environ["APPDATA"]) / "npm")
    result: dict[str, str] = {}
    for kind in ("codex", "opencode", "antigravity"):
        if kind == "antigravity":
            candidates = _antigravity_cli_candidates(user)
        elif kind == "codex":
            found = shutil.which("codex")
            candidates = [Path(found)] if found else []
            for directory in directories:
                candidates.extend(directory / f"codex{suffix}" for suffix in (".exe", ".cmd", ""))
            if os.environ.get("LOCALAPPDATA"):
                bundled = Path(os.environ["LOCALAPPDATA"]) / "OpenAI/Codex/bin"
                candidates.extend(
                    sorted(
                        bundled.glob("*/codex.exe"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                )
        elif kind == "opencode":
            found = shutil.which("opencode")
            candidates = [Path(found)] if found else []
            for directory in directories:
                candidates.extend(
                    directory / f"opencode{suffix}" for suffix in (".exe", ".cmd", "")
                )
        else:
            continue
        for candidate in candidates:
            resolved = resolve_installation(kind, candidate)
            if resolved is not None:
                result[kind] = str(resolved)
                break
    return result


def discover_antigravity_variants() -> dict[str, dict[str, str | None]]:
    """Discover both Antigravity CLI (agy) and Antigravity App installations."""
    user = Path.home()

    cli_exe: str | None = None
    for candidate in _antigravity_cli_candidates(user):
        resolved = resolve_installation("antigravity", candidate)
        if resolved is not None:
            cli_exe = str(resolved)
            break

    version_files: list[Path] = []
    if cli_exe is not None:
        version_files.append(Path(cli_exe).parent / "agy.version.json")
    version_files.extend(
        [
            user / ".gemini/bin/agy.version.json",
            user / ".gemini/antigravity-cli/agy.version.json",
        ]
    )
    cli_version: str | None = None
    for vf in version_files:
        cli_version = _read_json_version(vf, ("version", "cliVersion", "current"))
        if cli_version is not None:
            break

    cli_diagnostic: str | None = (
        None
        if cli_exe is not None
        else (
            "Antigravity CLI (agy) не найден в PATH, ~/.gemini/bin, "
            "%LOCALAPPDATA%\\Programs\\Antigravity и %APPDATA%\\npm. "
            "Установите Antigravity CLI или укажите путь к agy.exe вручную."
        )
    )

    app_ls_exe: str | None = None
    app_main_exe: str | None = None
    app_version: str | None = None
    local_app_data = _local_app_data(user)
    if local_app_data is not None:
        app_root = local_app_data / "Programs/Antigravity"
        for ls_name in ("language_server.exe", "language_server"):
            ls_candidate = app_root / "resources/bin" / ls_name
            if native_executable(ls_candidate):
                app_ls_exe = str(ls_candidate.resolve())
                break
        for app_name in ("Antigravity.exe", "Antigravity", "antigravity"):
            app_candidate = app_root / app_name
            if native_executable(app_candidate):
                app_main_exe = str(app_candidate.resolve())
                break
        for app_vf in (app_root / "resources/app/package.json", app_root / "version.json"):
            app_version = _read_json_version(app_vf, ("version",))
            if app_version is not None:
                break

    if app_ls_exe is not None:
        app_diagnostic: str | None = None
    elif app_main_exe is not None:
        app_diagnostic = (
            "Найден Antigravity.exe, но отсутствует resources/bin/language_server.exe. "
            "Проверьте целостность установки Antigravity App или укажите путь вручную."
        )
    else:
        app_diagnostic = (
            "Antigravity App не найден в %LOCALAPPDATA%\\Programs\\Antigravity. "
            "Установите Antigravity App или укажите путь к language_server.exe вручную."
        )

    return {
        "cli": {
            "executable_path": cli_exe,
            "version": cli_version,
            "diagnostic": cli_diagnostic,
        },
        "app": {
            "executable_path": app_ls_exe,
            "app_executable_path": app_main_exe,
            "version": app_version,
            "diagnostic": app_diagnostic,
        },
    }
