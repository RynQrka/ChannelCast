"""
core/monitor.py

Background monitoring loop.

Runs concurrently with the Scheduler. Periodically checks:
  1. Upload failure rate (last 1 hour) vs configurable threshold
  2. Stale accounts (no successful poll in N hours)
  3. Local Bot API reachability
  4. DLQ auto-retry trigger (every 24 hours)

These checks are all pull-based — they query the DB and push alerts
via core.alerting when thresholds are crossed.

The monitor is intentionally lightweight. It checks every 5 minutes
and does not block the Scheduler.
"""

from __future__ import annotations

import asyncio

import httpx
from datetime import datetime, timezone

from core.alerting import (
    alert_bot_api_unreachable,
    alert_account_stale,
    alert_upload_failure_rate,
    alert_owner,
)
from core.config import LOCAL_API_URL, LOCAL_BOT_API_REQUIRED
from core.logger import get_logger
from core.shutdown import is_shutdown_requested
from db.init import get_config_int
from db.queries.lifecycle import get_all_full_accounts
from workers.dlq_worker import run_dlq_cycle
from db.queries.stats import (
    get_last_poll_within_hours,
    get_upload_failure_rate_last_hour,
)

log = get_logger(__name__)

_CHECK_INTERVAL_SECONDS = 300  # 5 minutes
_DLQ_RETRY_INTERVAL_HOURS = 24
_last_dlq_retry: datetime | None = None


async def run_monitor() -> None:
    """
    Main monitoring loop. Runs until shutdown is requested.
    Checks all metrics every _CHECK_INTERVAL_SECONDS.
    """
    log.info("Monitor: starting background checks (interval: %ds)", _CHECK_INTERVAL_SECONDS)

    while not is_shutdown_requested():
        try:
            await _run_checks()
        except Exception as exc:
            log.error("Monitor: unexpected error in check cycle: %s", exc)

        # Sleep in 1s chunks to respond quickly to shutdown
        for _ in range(_CHECK_INTERVAL_SECONDS):
            if is_shutdown_requested():
                break
            await asyncio.sleep(1)

    log.info("Monitor: stopped")


async def _run_checks() -> None:
    """Run one complete check cycle."""
    await _check_failure_rate()
    await _check_stale_accounts()
    await _check_bot_api()
    await _check_dlq_auto_retry()
    await _check_userbot_session()


async def _check_failure_rate() -> None:
    """Alert if upload failure rate in the last hour exceeds threshold."""
    threshold = get_config_int("upload_failure_rate_threshold", fallback=5)
    rate = get_upload_failure_rate_last_hour()
    if rate > threshold:
        await alert_upload_failure_rate(rate, float(threshold))


async def _check_stale_accounts() -> None:
    """Alert for any active account with no successful poll in N hours."""
    stale_hours = get_config_int("no_poll_alert_hours", fallback=24)
    accounts = get_all_full_accounts(status="active")
    for account in accounts:
        account_id = account.get("account_id")
        username   = account.get("ig_username", "unknown")
        if account_id and not get_last_poll_within_hours(account_id, stale_hours):
            await alert_account_stale(username, stale_hours)


async def _check_bot_api() -> None:
    """Check local Bot API server reachability."""
    if not LOCAL_BOT_API_REQUIRED:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            resp = await client.get(f"{LOCAL_API_URL}/")
            # Any HTTP response means the server is up
            return
    except httpx.ConnectError:
        await alert_bot_api_unreachable(LOCAL_API_URL)
    except Exception:
        pass  # Timeout or other — not alertable


async def _check_dlq_auto_retry() -> None:
    """Run DLQ auto-retry cycle every 24 hours."""
    global _last_dlq_retry

    interval_hours = get_config_int("dlq_auto_retry_interval_hours", fallback=24)
    now = datetime.now(timezone.utc)

    if _last_dlq_retry is not None:
        elapsed_hours = (now - _last_dlq_retry).total_seconds() / 3600
        if elapsed_hours < interval_hours:
            return

    _last_dlq_retry = now
    log.info("Monitor: triggering DLQ auto-retry cycle")

    try:
        summary = await run_dlq_cycle()
        log.info("Monitor: DLQ cycle result: %s", summary)
    except Exception as exc:
        log.error("Monitor: DLQ cycle error: %s", exc)


_last_userbot_ping: datetime | None = None


async def _check_userbot_session() -> None:
    """Proactively verify the Pyrogram Userbot session health every 60 minutes."""
    global _last_userbot_ping
    now = datetime.now(timezone.utc)
    if _last_userbot_ping is not None:
        elapsed = (now - _last_userbot_ping).total_seconds() / 3600
        if elapsed < 1.0:
            return

    _last_userbot_ping = now
    log.info("Monitor: running proactive Userbot session health check")
    from userbot.session import check_session_health
    ok, msg = await check_session_health()
    if not ok:
        await alert_owner(
            "userbot_session_unhealthy",
            f"Proactive Userbot session health check failed.\n\n"
            f"Error: {msg}\n\n"
            "This will block new /add operations! Please check the Pyrogram session."
        )
