"""DPAPI-protected local blob store for transfer transcripts and drafts."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from agents_ide.errors import AppError
from agents_ide.security.filesystem import atomic_write, private_directory

logger = logging.getLogger(__name__)

_BLOB_REF_RE = re.compile(r"^[a-f0-9]{32}$")
_BLOB_SUFFIX = ".dpapi"
_DPAPI_DESCRIPTION = "Agents IDE Transfer"


def transfer_blobs_dir(data_dir: Path) -> Path:
    """Return the canonical transfer blob directory inside an application data_dir."""
    return data_dir / "artifacts" / "transfers"


class TransferBlobStore:
    """User-bound DPAPI encrypted blob store for transfer snapshots and drafts.

    Never registers large transcript payloads in the global secret registry and never
    logs raw payload contents—only blob references, SHA-256 digests, and byte sizes.
    """

    def __init__(self, data_dir_or_directory: Path) -> None:
        if (
            data_dir_or_directory.name == "transfers"
            and data_dir_or_directory.parent.name == "artifacts"
        ):
            self.directory = data_dir_or_directory
        else:
            self.directory = transfer_blobs_dir(data_dir_or_directory)

    @classmethod
    def for_data_dir(cls, data_dir: Path) -> TransferBlobStore:
        return cls(transfer_blobs_dir(data_dir))

    @staticmethod
    def _validate_ref(blob_ref: str) -> str:
        if not isinstance(blob_ref, str) or not _BLOB_REF_RE.fullmatch(blob_ref):
            raise AppError("transfer_blob_invalid", "Invalid transfer blob reference", 422)
        return blob_ref

    def _path_for(self, blob_ref: str) -> Path:
        ref = self._validate_ref(blob_ref)
        return self.directory / f"{ref}{_BLOB_SUFFIX}"

    def put_bytes(self, data: bytes) -> tuple[str, str, int]:
        if os.name != "nt":
            raise AppError("transfer_blob_unavailable", "DPAPI requires Windows", 503)
        import win32crypt

        private_directory(self.directory)
        sha256 = hashlib.sha256(data).hexdigest()
        byte_size = len(data)
        blob_ref = uuid.uuid4().hex
        path = self._path_for(blob_ref)
        try:
            encrypted = win32crypt.CryptProtectData(data, _DPAPI_DESCRIPTION, None, None, None, 1)
            atomic_write(path, bytes(encrypted))
        except AppError:
            raise
        except Exception:
            raise AppError(
                "transfer_blob_unavailable", "Cannot protect transfer payload", 503
            ) from None
        logger.debug(
            "transfer_blob.put ref=%s sha256=%s bytes=%d",
            blob_ref,
            sha256,
            byte_size,
        )
        return blob_ref, sha256, byte_size

    def put_json(self, payload: dict[str, Any]) -> tuple[str, str, int]:
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return self.put_bytes(encoded)

    def get_bytes(self, blob_ref: str) -> bytes:
        path = self._path_for(blob_ref)
        if os.name != "nt":
            raise AppError("transfer_blob_unavailable", "DPAPI requires Windows", 503)
        if path.is_symlink() or not path.exists():
            raise AppError("transfer_blob_not_found", "Transfer blob not found", 404)
        import win32crypt

        try:
            ciphertext = path.read_bytes()
            plaintext = bytes(win32crypt.CryptUnprotectData(ciphertext, None, None, None, 1)[1])
        except FileNotFoundError:
            raise AppError("transfer_blob_not_found", "Transfer blob not found", 404) from None
        except Exception:
            # Never destroy existing ciphertext when decryption fails.
            raise AppError(
                "transfer_blob_unavailable",
                "Transfer blob cannot be decrypted by this user",
                503,
            ) from None
        logger.debug(
            "transfer_blob.get ref=%s bytes=%d",
            blob_ref,
            len(plaintext),
        )
        return plaintext

    def get_json(self, blob_ref: str) -> dict[str, Any]:
        raw = self.get_bytes(blob_ref)
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise AppError("transfer_blob_corrupt", "Invalid transfer JSON payload", 500) from None
        if not isinstance(decoded, dict):
            raise AppError("transfer_blob_corrupt", "Transfer JSON payload must be an object", 500)
        return decoded

    def delete(self, blob_ref: str) -> bool:
        path = self._path_for(blob_ref)
        if path.is_symlink() or not path.exists():
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        logger.debug("transfer_blob.delete ref=%s", blob_ref)
        return True

    def exists(self, blob_ref: str) -> bool:
        path = self._path_for(blob_ref)
        return path.is_file() and not path.is_symlink()

    def prune_unreferenced(
        self,
        active_refs: set[str],
        older_than_seconds: float,
        *,
        now: float | None = None,
    ) -> int:
        if not self.directory.exists() or self.directory.is_symlink():
            return 0
        current_time = time.time() if now is None else now
        cutoff = current_time - max(0.0, older_than_seconds)
        removed = 0
        for entry in list(self.directory.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            if not entry.name.endswith(_BLOB_SUFFIX):
                continue
            ref = entry.name[: -len(_BLOB_SUFFIX)]
            if not _BLOB_REF_RE.fullmatch(ref):
                continue
            if ref in active_refs:
                continue
            with suppress(FileNotFoundError, OSError):
                if entry.stat().st_mtime <= cutoff:
                    entry.unlink()
                    removed += 1
        if removed:
            logger.debug("transfer_blob.pruned count=%d", removed)
        return removed
