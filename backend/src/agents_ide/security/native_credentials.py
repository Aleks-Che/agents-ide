"""Change detection for native auth/config files, without storing their content."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _antigravity_paths(user: Path, settings: Mapping[str, Any] | None) -> list[Path]:
    configured_gemini = (settings or {}).get("gemini_dir")
    if isinstance(configured_gemini, str) and configured_gemini.strip():
        gemini_dir = Path(configured_gemini.strip()).expanduser()
    else:
        gemini_dir = Path(os.environ.get("GEMINI_DIR", user / ".gemini")).expanduser()

    paths = [
        gemini_dir / "antigravity-cli" / "settings.json",
        gemini_dir / "config" / "mcp_config.json",
    ]
    configured_app_data = (settings or {}).get("app_data_dir")
    if isinstance(configured_app_data, str) and configured_app_data.strip():
        app_data_dir = Path(configured_app_data.strip()).expanduser()
        paths.append(app_data_dir / "settings.json")
    return paths


def fingerprint(
    kind: str,
    executable: str | None,
    settings: Mapping[str, Any] | None = None,
) -> str:
    user = Path.home()
    extra_fields: list[tuple[str, str]] = []
    if kind == "codex":
        root = Path(os.environ.get("CODEX_HOME", user / ".codex"))
        paths = [root / name for name in ("auth.json", "config.toml")]
    elif kind == "opencode":
        data = Path(os.environ.get("XDG_DATA_HOME", user / ".local/share")) / "opencode"
        config = Path(os.environ.get("XDG_CONFIG_HOME", user / ".config")) / "opencode"
        paths = [
            data / "auth.json",
            *(config / name for name in ("opencode.json", "opencode.jsonc", "config.json")),
        ]
    elif kind == "antigravity":
        paths = _antigravity_paths(user, settings)
        cfg = settings or {}
        for key in ("gemini_dir", "app_data_dir", "client_variant", "ls_address"):
            value = cfg.get(key)
            if isinstance(value, str) and value.strip():
                extra_fields.append((key, value.strip()))
    else:
        raise ValueError(f"Unsupported harness kind for credential fingerprint: {kind}")

    digest = hashlib.sha256()
    digest.update(f"kind:{kind}\0".encode())
    digest.update((executable or "").encode())
    if executable:
        try:
            stat = Path(executable).stat()
            digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
        except OSError:
            digest.update(b"executable-unavailable")
    for key, value in extra_fields:
        digest.update(f"cfg:{key}={value}\0".encode())
    for path in paths:
        digest.update(str(path).encode())
        try:
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        except OSError:
            digest.update(b"unavailable")
    return digest.hexdigest()
