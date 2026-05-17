"""
core/session_rotation.py

Proactive instaloader session rotation logic.

Rotation is triggered by the Scheduler when the system is idle
(no active scraping in progress). This module provides the check
and execution logic; the Scheduler decides when to call it.

Rules:
- Rotation only during fully idle windows
- Never mid-scrape, never mid-bootstrap
- On rotation failure → raises SessionExpiredError (Scheduler halts + alerts)
- Every rotation logged to session_log table
"""

from __future__ import annotations

from core.instaloader_client import _client, SessionExpiredError, rotate_if_due
from core.logger import get_logger

log = get_logger(__name__)


def check_and_rotate_if_idle(is_idle: bool) -> bool:
    """
    Check whether rotation is due and perform it if the system is idle.

    Args:
        is_idle: True when no account is currently being scraped.

    Returns:
        True if rotation was performed, False otherwise.

    Raises:
        SessionExpiredError: if rotation fails (caller must halt and alert).
    """
    if not is_idle:
        return False

    if not _client.rotation_due():
        return False

    log.info("Session rotation due — system is idle, rotating now")
    _client.rotate_session(reason="scheduled")
    return True


def force_rotation() -> None:
    """
    Force an immediate session rotation regardless of schedule.
    Used when the operator manually requests rotation via bot command.

    Raises:
        SessionExpiredError: if rotation fails.
    """
    log.info("Forcing immediate session rotation")
    _client.rotate_session(reason="forced")


def days_until_rotation() -> float:
    """
    Return approximate days until next scheduled rotation.
    Used by /status and /stats displays.
    """
    from datetime import datetime, timezone
    if _client._next_rotation is None:
        return 0.0
    delta = _client._next_rotation - datetime.now(timezone.utc)
    return max(0.0, delta.total_seconds() / 86400)
