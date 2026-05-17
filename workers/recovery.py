"""
workers/recovery.py

Recovery Worker — auto-recovery polling for private/unavailable accounts.

Rules:
  - Checks private/unavailable accounts every 5–7 days (random per account)
  - Check fires ONLY during a fully idle window:
      * No account is currently being polled (Scheduler is idle)
      * Not during or immediately before/after polling any active account
  - On recovery (account is public again):
      * Status reset to 'active'
      * Normal polling resumes
      * Bot owner alerted
  - On deleted account:
      * Status stays 'deleted' permanently
      * Never auto-recovered
  - Recovery attempts logged to metrics

The recovery worker does not run as a separate loop. It exposes:
  - check_recovery_due(account) → bool  (should this account be checked now?)
  - run_recovery_check(account)         (perform the check)
  - run_recovery_cycle()                (check all eligible accounts)

The Scheduler calls run_recovery_cycle() when it detects an idle window
between polls. This ensures recovery never interrupts active accounts.
"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone, timedelta
from typing import Any

import instaloader

from core.alerting import alert_account_status_change
from core.instaloader_client import get_loader
from core.logger import get_logger
from db.init import get_config_int, get_db
from db.queries.lifecycle import get_all_full_accounts, set_entity_status
from db.queries.media_ledger import insert_metric

log = get_logger(__name__)


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------

def check_recovery_due(account: dict[str, Any]) -> bool:
    """
    Return True if this account is due for a recovery check.

    An account is due if:
      - Its status is 'private' or 'unavailable' (not 'deleted')
      - next_recovery_check_at is in the past (or None)
    """
    status = account.get("status")
    if status not in ("private", "unavailable"):
        return False

    next_check = account.get("next_recovery_check_at")
    if next_check is None:
        return True  # Never scheduled — check immediately

    try:
        next_dt = datetime.fromisoformat(next_check.replace("Z", "+00:00"))
        return datetime.now(timezone.utc) >= next_dt
    except (ValueError, AttributeError):
        return True  # Malformed timestamp — treat as due


async def run_recovery_check(account: dict[str, Any]) -> str:
    """
    Perform a recovery check for one account.

    Returns: 'recovered' | 'still_private' | 'deleted' | 'error'
    """
    username = account["ig_username"]
    log.info("Recovery: checking @%s (status: %s)", username, account.get("status"))

    loader = get_loader()
    loop = asyncio.get_running_loop()

    try:
        profile = await loop.run_in_executor(
            None,
            lambda: instaloader.Profile.from_username(loader.context, username),
        )
    except instaloader.exceptions.ProfileNotExistsException:
        log.info("Recovery: @%s no longer exists — marking deleted", username)
        _update_status(username, account.get("status", "unavailable"), "deleted")
        await alert_account_status_change(username, account.get("status", "unavailable"), "deleted")
        _log_metric(account.get("account_id"), "account_status_change", detail="deleted")
        return "deleted"
    except instaloader.exceptions.PrivateProfileNotFollowedException:
        log.info("Recovery: @%s still private", username)
        _schedule_next_recovery(username)
        _log_metric(account.get("account_id"), "account_status_change", detail="still_private")
        return "still_private"
    except Exception as exc:
        log.error("Recovery: error checking @%s: %s", username, exc)
        _schedule_next_recovery(username)
        return "error"

    # Profile loaded — check if public
    if profile.is_private:
        log.info("Recovery: @%s still private", username)
        _schedule_next_recovery(username)
        _log_metric(account.get("account_id"), "account_status_change", detail="still_private")
        return "still_private"

    # Public! Recover the account
    old_status = account.get("status", "unavailable")
    log.info("Recovery: @%s is now public — restoring to active", username)
    _update_status(username, old_status, "active")
    await alert_account_status_change(username, old_status, "active")
    _log_metric(account.get("account_id"), "account_status_change", detail="recovered")
    return "recovered"


async def run_recovery_cycle(is_idle: bool = True) -> dict[str, int]:
    """
    Check all accounts that are due for recovery, but ONLY when idle.

    Args:
        is_idle: Must be True — recovery never runs mid-poll.

    Returns summary: {recovered, still_private, deleted, error, skipped}
    """
    if not is_idle:
        return {"recovered": 0, "still_private": 0, "deleted": 0, "error": 0, "skipped": 1}

    all_accounts = get_all_full_accounts()
    due = [a for a in all_accounts if check_recovery_due(a)]

    if not due:
        log.debug("Recovery cycle: no accounts due for check")
        return {"recovered": 0, "still_private": 0, "deleted": 0, "error": 0, "skipped": 0}

    log.info("Recovery cycle: %d account(s) due for check", len(due))
    summary = {"recovered": 0, "still_private": 0, "deleted": 0, "error": 0, "skipped": 0}

    for account in due:
        try:
            outcome = await run_recovery_check(account)
        except Exception as exc:
            log.error(
                "Recovery cycle: error checking @%s: %s",
                account.get("ig_username", "unknown"), exc,
            )
            outcome = "error"
        summary[outcome] = summary.get(outcome, 0) + 1

    log.info(
        "Recovery cycle complete: recovered=%d still_private=%d deleted=%d error=%d",
        summary["recovered"], summary["still_private"],
        summary["deleted"], summary["error"],
    )
    return summary


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _update_status(username: str, old_status: str, new_status: str) -> None:
    """Update entity status and reset next_recovery_check_at if recovering."""
    set_entity_status(username, new_status)

    if new_status == "active":
        # Clear recovery schedule — normal polling resumes
        with get_db() as db:
            db.execute(
                "UPDATE accounts SET next_recovery_check_at = NULL "
                "WHERE ig_username = ?",
                (username,),
            )
    elif new_status in ("private", "unavailable"):
        _schedule_next_recovery(username)


def _schedule_next_recovery(username: str) -> None:
    """Set the next recovery check timestamp (5–7 days from now)."""
    min_days = get_config_int("recovery_check_min_days", fallback=5)
    max_days = get_config_int("recovery_check_max_days", fallback=7)
    days = random.uniform(min_days, max_days)
    next_check = datetime.now(timezone.utc) + timedelta(days=days)
    next_iso = next_check.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    with get_db() as db:
        db.execute(
            "UPDATE accounts SET next_recovery_check_at = ? WHERE ig_username = ?",
            (next_iso, username),
        )

    log.debug("Recovery: @%s next check in %.1f days", username, days)


def _log_metric(account_id: str | None, event_type: str, detail: str = "") -> None:
    try:
        insert_metric(
            event_type=event_type,
            account_id=account_id,
            detail=detail,
        )
    except Exception as exc:
        log.error("Recovery: failed to log metric: %s", exc)
