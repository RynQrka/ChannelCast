"""
bot/handlers/status.py

/status — Quick health check of all system components.
Reads from the health check module built in Phase 0 and also checks
live worker state from the shared queue_state module (stubbed until Phase 5).
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import system_status
from core.health import (
    check_database,
    check_instaloader,
    check_local_bot_api,
    check_tmp_directory,
    HealthStatus,
)
from core.logger import get_logger

log = get_logger(__name__)


async def handle_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.info("Command /status from chat_id=%s", update.effective_chat.id)

    checks: dict[str, tuple[bool, str]] = {}

    result = check_local_bot_api()
    checks["Local Bot API Server"] = (
        result.status == HealthStatus.OK,
        result.message + (f" — {result.detail}" if result.detail else ""),
    )

    result = check_database()
    checks["SQLite Database"] = (
        result.status == HealthStatus.OK,
        result.message + (f" — {result.detail}" if result.detail else ""),
    )

    result = check_instaloader()
    checks["Instaloader Session"] = (
        result.status != HealthStatus.ERROR,
        result.message + (f" — {result.detail}" if result.detail else ""),
    )

    result = check_tmp_directory()
    checks["Temp Directory"] = (
        result.status == HealthStatus.OK,
        result.message + (f" — {result.detail}" if result.detail else ""),
    )

    # Scheduler / worker states are stubbed until Phase 5.
    # They read from a shared in-memory state object once workers are live.
    checks["Scheduler"] = (True, "Not yet started (Phase 5)")
    checks["Upload Worker"] = (True, "Not yet started (Phase 7)")
    checks["Cleanup Worker"] = (True, "Not yet started (Phase 8)")

    await update.message.reply_text(system_status(checks))
