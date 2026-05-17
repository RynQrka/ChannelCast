"""
core/alerting.py

Push-based Telegram alert system for the bot owner.

Phase 10: alerts are now delivered live via bot.send_message().
The _bot_app reference is set at startup by main.py after the PTB
Application is built. If not set, alerts fall back to log+queue.

Deduplication:
  The same alert_type is not sent more than once per _DEDUP_WINDOW_MINUTES
  (default 60). DLQ cleared/abandoned and per-account alerts bypass this
  by using unique type strings (include username/uqid).

State is in-memory — cleared on restart.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any

from core.config import OWNER_CHAT_ID
from core.logger import get_logger

log = get_logger(__name__)

_DEDUP_WINDOW_MINUTES = 60

# Injected at startup by main.py after PTB Application is built
_bot_app: Any | None = None

# Dedup tracker: {alert_type: last_sent_datetime}
_last_sent: dict[str, datetime] = {}

# Pending alerts (fallback when bot not yet connected)
_pending_alerts: list[dict[str, Any]] = []


def set_bot_app(app: Any) -> None:
    """Inject the PTB Application instance. Called once at startup."""
    global _bot_app
    _bot_app = app
    log.info("Alerting: bot application registered")


def _is_deduped(alert_type: str) -> bool:
    last = _last_sent.get(alert_type)
    if last is None:
        return False
    return datetime.now(timezone.utc) - last < timedelta(minutes=_DEDUP_WINDOW_MINUTES)


def _mark_sent(alert_type: str) -> None:
    _last_sent[alert_type] = datetime.now(timezone.utc)


async def alert_owner(alert_type: str, message: str) -> None:
    """
    Send a Telegram message to OWNER_CHAT_ID.

    Dedup: same alert_type suppressed within _DEDUP_WINDOW_MINUTES.
    Falls back to log+queue if PTB Application is not yet connected.
    Never raises — alert delivery is best-effort.
    """
    if _is_deduped(alert_type):
        log.debug("Alert '%s' suppressed (within dedup window)", alert_type)
        return

    _mark_sent(alert_type)
    full_message = f"[ChannelCast]\n\n{message}"

    if _bot_app is not None:
        try:
            await _bot_app.bot.send_message(
                chat_id=OWNER_CHAT_ID,
                text=full_message,
            )
            log.info("Alert sent [%s]", alert_type)
            return
        except Exception as exc:
            log.error("Alert delivery failed [%s]: %s", alert_type, exc)

    # Fallback: log + queue
    log.warning("ALERT [%s]: %s", alert_type, message)
    _pending_alerts.append({
        "type": alert_type,
        "message": message,
        "queued_at": datetime.now(timezone.utc).isoformat(),
    })


def get_pending_alerts() -> list[dict[str, Any]]:
    """Return and clear all pending (undelivered) alerts."""
    alerts = list(_pending_alerts)
    _pending_alerts.clear()
    return alerts


def clear_dedup_for(alert_type: str) -> None:
    _last_sent.pop(alert_type, None)


def clear_all_dedup() -> None:
    _last_sent.clear()
    _pending_alerts.clear()


# ---------------------------------------------------------------------------
# Named alert helpers
# ---------------------------------------------------------------------------

async def alert_session_expired(detail: str) -> None:
    await alert_owner(
        "session_expired",
        f"Instaloader session expired or flagged.\n\nDetail: {detail}\n\n"
        "Scraping is paused. Refresh the session and use /status to confirm recovery.",
    )


async def alert_session_rotated(scheduled: bool = True) -> None:
    reason = "Scheduled rotation" if scheduled else "Forced rotation"
    await alert_owner(
        "session_rotated",
        f"Instaloader session rotated successfully.\n\nReason: {reason}",
    )


async def alert_rate_limit(cooldown_minutes: float) -> None:
    await alert_owner(
        "rate_limit_hit",
        f"Instagram rate limit detected.\n\n"
        f"Cooling down for {cooldown_minutes:.0f} minutes before resuming.",
    )


async def alert_dlq_threshold(count: int, threshold: int) -> None:
    await alert_owner(
        "dlq_threshold",
        f"DLQ threshold crossed: {count} pending items (threshold: {threshold}).\n\n"
        "Use /dlq to inspect and /dlq retry to resolve items.",
    )


async def alert_dlq_cleared(uqid: str, username: str) -> None:
    clear_dedup_for("dlq_item_cleared")
    await alert_owner(
        "dlq_item_cleared",
        f"DLQ item resolved via auto-retry.\n\nUQiD: {uqid}\nAccount: @{username}",
    )


async def alert_dlq_abandoned(uqid: str, ig_media_id: str) -> None:
    clear_dedup_for("dlq_item_abandoned")
    await alert_owner(
        "dlq_item_abandoned",
        f"DLQ item abandoned (confirmed corrupt on Instagram).\n\n"
        f"UQiD     : {uqid}\nMedia ID : {ig_media_id}",
    )


async def alert_upload_failure_rate(rate: float, threshold: float) -> None:
    await alert_owner(
        "upload_failure_rate",
        f"Upload failure rate threshold exceeded.\n\n"
        f"Current rate : {rate:.1f}%\n"
        f"Threshold    : {threshold:.1f}%\n\n"
        "Check /dlq and /stats for details.",
    )


async def alert_bot_api_unreachable(url: str) -> None:
    await alert_owner(
        "bot_api_unreachable",
        f"Local Telegram Bot API server is unreachable at {url}.\n\n"
        "All uploads are blocked. Restart the local API server immediately.",
    )


async def alert_account_stale(username: str, hours: int) -> None:
    clear_dedup_for(f"account_stale_{username}")
    await alert_owner(
        f"account_stale_{username}",
        f"Account @{username} has had no successful polls in {hours} hours.\n\n"
        f"Possible causes: account went private, IG ban, or session issue.\n"
        f"Use /stats @{username} to inspect.",
    )


async def alert_account_status_change(
    username: str,
    old_status: str,
    new_status: str,
) -> None:
    clear_dedup_for(f"account_status_{username}")
    await alert_owner(
        f"account_status_{username}",
        f"Account @{username} status changed.\n\n"
        f"Previous : {old_status}\n"
        f"Current  : {new_status}",
    )


async def alert_shutdown_initiated() -> None:
    clear_dedup_for("shutdown_initiated")
    await alert_owner(
        "shutdown_initiated",
        "ChannelCast graceful shutdown initiated. "
        "Current item will complete before exit.",
    )


async def alert_shutdown_complete() -> None:
    clear_dedup_for("shutdown_complete")
    await alert_owner(
        "shutdown_complete",
        "ChannelCast has shut down cleanly. All workers stopped.",
    )


async def alert_channelcast_folder_missing() -> None:
    """
    Notify the owner that the Telegram chat folder required for /add is missing.

    Clears dedup so each blocked /add attempt can surface an alert when needed.
    """
    clear_dedup_for("channelcast_folder_missing")
    await alert_owner(
        "channelcast_folder_missing",
        "The userbot account does not have a Telegram chat folder titled exactly:\n\n"
        "  ChannelCast\n\n"
        "(Name is case-sensitive — not channelcast or CHANNELCAST.)\n\n"
        "Create this folder in Telegram on the same account as the ChannelCast userbot: "
        "Settings → Chat Folders → Create New Folder, set the title to ChannelCast, "
        "save, then run /add again.",
    )
