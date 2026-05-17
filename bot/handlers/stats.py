"""
bot/handlers/stats.py

/stats command handler.

/stats           → full system dashboard
/stats <username> → per-account breakdown

Data is assembled from multiple DB queries and live system state.
All computation happens here — the formatter receives a clean data dict.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import stats_system, stats_account
from core.logger import get_logger
from core.queue_state import get_state_sync
from core.session_rotation import days_until_rotation
from db.queries.lifecycle import get_full_account
from db.queries.media_ledger import get_dlq_count, get_dlq_for_account
from db.queries.scheduler import COOLDOWN_SECONDS, effective_cooldown, is_eligible
from db.queries.stats import (
    format_bytes,
    get_account_counts,
    get_account_dlq_count,
    get_account_media_breakdown,
    get_account_success_rate,
    get_avg_latency_ms,
    get_bootstrapping_count,
    get_failures_last_24h,
    get_failure_rate_24h,
    get_media_counts_by_type,
    get_total_volume_bytes,
    get_uploads_last_24h,
)
from db.init import get_config_int

log = get_logger(__name__)

# Process start time for uptime calculation
_PROCESS_START = time.monotonic()


def _uptime_str() -> str:
    """Human-readable uptime string."""
    elapsed = int(time.monotonic() - _PROCESS_START)
    days    = elapsed // 86400
    hours   = (elapsed % 86400) // 3600
    minutes = (elapsed % 3600) // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _cooldown_display(last_polled: str | None, empty_count: int, ct: str) -> str:
    """Return 'Ready' or 'Cooling — Xh Xm remaining'."""
    if is_eligible(ct, last_polled, empty_count):
        return "Ready"
    if last_polled is None:
        return "Ready"

    from datetime import datetime, timezone, timedelta
    try:
        polled_dt = datetime.fromisoformat(last_polled.replace("Z", "+00:00"))
        cooldown_s = effective_cooldown(ct, empty_count)
        elapsed_s  = (datetime.now(timezone.utc) - polled_dt).total_seconds()
        remaining  = max(0, cooldown_s - elapsed_s)
        h = int(remaining // 3600)
        m = int((remaining % 3600) // 60)
        if h:
            return f"Cooling — {h}h {m}m remaining"
        return f"Cooling — {m}m remaining"
    except Exception:
        return "Cooling"


async def handle_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    args = context.args or []

    if args:
        username = args[0].lstrip("@").lower()
        await _handle_account_stats(update, username)
    else:
        await _handle_system_stats(update)


async def _handle_system_stats(update: Update) -> None:
    """Assemble and send the system-wide stats dashboard."""
    state       = get_state_sync()
    acct_counts = get_account_counts()
    media       = get_media_counts_by_type()
    vol_bytes   = get_total_volume_bytes()
    uploads_24h = get_uploads_last_24h()
    failures_24h = get_failures_last_24h()
    avg_lat     = get_avg_latency_ms()
    fail_rate   = get_failure_rate_24h()
    dlq_pending = get_dlq_count("pending")
    bootstrapping = get_bootstrapping_count()
    rotation_days = days_until_rotation()

    data = {
        "uptime":              _uptime_str(),
        "scheduler_state":     "Running" if state.scheduler_running else "Stopped",
        "bot_api_state":       "Reachable",   # Live check happens on /status
        "session_state":       "Healthy",     # Live check happens on /status

        "total_accounts":      acct_counts.get("total", 0),
        "active_accounts":     acct_counts.get("active", 0),
        "paused_accounts":     acct_counts.get("paused", 0),
        "unavailable_accounts": (
            acct_counts.get("unavailable", 0)
            + acct_counts.get("private", 0)
        ),
        "bootstrapping_accounts": bootstrapping,

        "total_archived":      media.get("total", 0),
        "total_photos":        media.get("photo", 0),
        "total_videos":        media.get("video", 0) + media.get("reel", 0),
        "total_highlights":    media.get("highlight", 0),
        "total_volume":        format_bytes(vol_bytes),

        "uploads_24h":         uploads_24h,
        "failures_24h":        failures_24h,
        "avg_latency_ms":      avg_lat,
        "failure_rate":        fail_rate,

        "dlq_pending":         dlq_pending,
        "dlq_last_retry":      "Not yet",

        "next_rotation":       f"in ~{rotation_days:.1f} days",
    }

    log.info("/stats system dashboard assembled")
    await update.message.reply_text(stats_system(data))


async def _handle_account_stats(update: Update, username: str) -> None:
    """Assemble and send per-account stats."""
    account = get_full_account(username)
    if account is None:
        await update.message.reply_text(
            f"Account Stats\n"
            f"────────────────────────────────────────\n"
            f"No records found for @{username}.\n\n"
            f"Use /list to see all tracked accounts."
        )
        return

    account_id = account.get("account_id")
    breakdown  = get_account_media_breakdown(account_id) if account_id else {}
    success_rate = get_account_success_rate(account_id) if account_id else 100.0
    dlq_count  = get_account_dlq_count(account_id) if account_id else 0

    # Cooldown display for each content type
    cooldowns = {
        "posts":      _cooldown_display(
            account.get("last_polled_posts_at"),
            account.get("consecutive_empty_posts", 0),
            "posts",
        ),
        "reels":      _cooldown_display(
            account.get("last_polled_reels_at"),
            account.get("consecutive_empty_reels", 0),
            "reels",
        ),
        "highlights": _cooldown_display(
            account.get("last_polled_highlights_at"),
            account.get("consecutive_empty_highlights", 0),
            "highlights",
        ),
        "stories":    _cooldown_display(
            account.get("last_polled_stories_at"),
            account.get("consecutive_empty_stories", 0),
            "stories",
        ),
        "pfp":        _cooldown_display(
            account.get("last_polled_pfp_at"),
            0,    # PFP has no empty counter
            "pfp",
        ),
    }

    empty_counters = {
        "posts":      account.get("consecutive_empty_posts", 0),
        "reels":      account.get("consecutive_empty_reels", 0),
        "highlights": account.get("consecutive_empty_highlights", 0),
        "stories":    account.get("consecutive_empty_stories", 0),
    }

    data = {
        "ig_username":      account["ig_username"],
        "status":           account.get("status", "unknown"),
        "channel_name":     account.get("telegram_channel_name", "n/a"),
        "channel_id":       account.get("telegram_channel_id", "n/a"),
        "bootstrap_complete": account.get("bootstrap_complete", 0),

        "total_archived":   account.get("total_archived", 0),
        "total_posts":      breakdown.get("photo", 0),
        "total_reels":      breakdown.get("reel", 0) + breakdown.get("video", 0),
        "total_highlights": breakdown.get("highlight", 0),
        "pfp_change_count": account.get("pfp_change_count", 0),

        "cooldowns":        cooldowns,
        "empty_counters":   empty_counters,

        "last_synced_at":   account.get("account_updated_at"),
        "success_rate":     success_rate,
        "dlq_items":        dlq_count,
    }

    log.info("/stats account assembled for @%s", username)
    await update.message.reply_text(stats_account(data))
