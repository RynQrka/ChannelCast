"""
workers/cleanup.py

Cleanup Worker — the Janitor.

Responsibilities:
  - Delete local /tmp files the instant Upload Worker signals success
  - Sweep /tmp on startup for orphaned files from previous unclean shutdown
  - Final /tmp sweep on graceful shutdown
  - Handle missing-file gracefully (no crash)

Design:
  The cleanup worker is not a long-running loop. It exposes a single
  coroutine: signal_cleanup(local_path). The Upload Worker calls this
  immediately after receiving 200 OK from the local Bot API.

  os.remove() fires in the same event loop tick — no queue, no delay.

  Startup and shutdown sweeps run once via sweep_tmp_dir().
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from core.config import TMP_DIR
from core.logger import get_logger

log = get_logger(__name__)


async def signal_cleanup(local_path: str) -> None:
    """
    Delete a local media file immediately after confirmed upload success.

    Called by the Upload Worker the moment 200 OK is received.
    Non-blocking — runs in the same event loop tick.
    Handles FileNotFoundError silently (file may have been cleaned already).

    Args:
        local_path: Absolute path to the file to delete.
    """
    try:
        os.remove(local_path)
        log.debug("Cleanup: deleted %s", Path(local_path).name)
    except FileNotFoundError:
        log.debug("Cleanup: %s already gone — skipping", Path(local_path).name)
    except OSError as exc:
        log.error("Cleanup: failed to delete %s: %s", local_path, exc)


def sweep_tmp_dir() -> int:
    """
    Scan /tmp/channelcast for any orphaned media files and delete them.

    Called:
      - On startup (clears files from previous unclean shutdown)
      - On graceful shutdown (clears any in-flight files)

    Returns the count of files deleted.

    Only deletes files matching ChannelCast media patterns (*.jpg, *.mp4).
    Does not delete subdirectories or unrecognised files.
    """
    tmp = Path(TMP_DIR)
    if not tmp.exists():
        return 0

    deleted = 0
    patterns = ["*.jpg", "*.mp4", "*.jpeg", "*.png", "*.mov", "*.avi"]

    for pattern in patterns:
        for f in tmp.glob(pattern):
            try:
                f.unlink()
                log.debug("Sweep: deleted orphaned file %s", f.name)
                deleted += 1
            except FileNotFoundError:
                pass  # Already gone
            except OSError as exc:
                log.warning("Sweep: could not delete %s: %s", f.name, exc)

    if deleted:
        log.info("Sweep: removed %d orphaned file(s) from %s", deleted, tmp)
    else:
        log.debug("Sweep: %s is clean", tmp)

    return deleted


def register_shutdown_sweep() -> None:
    """
    Register a shutdown cleanup hook that sweeps /tmp on exit.
    Call once at startup.
    """
    from core.shutdown import register_cleanup_hook
    register_cleanup_hook(_shutdown_sweep)
    log.debug("Cleanup: shutdown sweep hook registered")


def _shutdown_sweep() -> None:
    """Synchronous shutdown hook — sweeps /tmp before process exit."""
    count = sweep_tmp_dir()
    if count:
        log.info("Shutdown sweep: removed %d orphaned file(s)", count)
