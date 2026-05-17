"""
core/checksum.py

SHA-256 checksum computation for downloaded media files.

Computed before handoff to Upload Worker. Stored in media_ledger and dlq.
Used to detect corrupted downloads on DLQ retry (if checksums match across
two separate downloads, the file is confirmed corrupt on Instagram's side).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from core.logger import get_logger

log = get_logger(__name__)

_CHUNK_SIZE = 65536  # 64 KB read chunks


def compute_file_checksum(path: str | Path) -> str:
    """
    Compute and return the SHA-256 hex digest of a file.

    Args:
        path: Absolute path to the file.

    Returns:
        Lowercase hex string, e.g. "a3f1b2..."

    Raises:
        FileNotFoundError: if the file does not exist.
        OSError: on any read failure.
    """
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Cannot checksum: file not found at {file_path}")

    sha256 = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            sha256.update(chunk)

    digest = sha256.hexdigest()
    log.debug("Checksum %s → %s", file_path.name, digest[:12] + "...")
    return digest


def verify_file_checksum(path: str | Path, expected: str) -> bool:
    """
    Verify a file's SHA-256 checksum against an expected value.

    Returns True if match, False if mismatch or file missing.
    Does not raise — safe to call in retry/DLQ paths.
    """
    try:
        actual = compute_file_checksum(path)
        match = actual.lower() == expected.lower()
        if not match:
            log.warning(
                "Checksum mismatch for %s — expected %s, got %s",
                Path(path).name,
                expected[:12] + "...",
                actual[:12] + "...",
            )
        return match
    except FileNotFoundError:
        log.warning("Checksum verify: file not found at %s", path)
        return False
    except OSError as exc:
        log.error("Checksum verify OSError for %s: %s", path, exc)
        return False
