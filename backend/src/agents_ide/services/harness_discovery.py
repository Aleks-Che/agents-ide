"""Find supported native installations without executing shell wrappers."""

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
    patterns = (
        (
            "@opencode/cli/bin/opencode.exe",
            "opencode-ai/bin/opencode.exe",
            "opencode-ai/node_modules/opencode-*/bin/opencode.exe",
        )
        if kind == "opencode"
        else (
            "@openai/codex/vendor/*/codex/codex.exe",
            "@openai/codex/node_modules/@openai/codex-*/vendor/*/codex/codex.exe",
            "@openai/codex-*/vendor/*/codex/codex.exe",
        )
    )
    for pattern in patterns:
        for candidate in sorted(root.glob(pattern)):
            if native_executable(candidate):
                return candidate.resolve()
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
    for kind in ("codex", "opencode"):
        found = shutil.which(kind)
        candidates = [Path(found)] if found else []
        for directory in directories:
            candidates.extend(directory / (kind + suffix) for suffix in (".exe", ".cmd", ""))
        if kind == "codex" and os.environ.get("LOCALAPPDATA"):
            bundled = Path(os.environ["LOCALAPPDATA"]) / "OpenAI/Codex/bin"
            candidates.extend(
                sorted(bundled.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
            )
        for candidate in candidates:
            resolved = resolve_installation(kind, candidate)
            if resolved is not None:
                result[kind] = str(resolved)
                break
    return result
