"""
bot/handlers/queue.py

/queue command handler.

Reads live queue state from core.queue_state (written by the Scheduler)
and formats it for display. Always reflects real-time state — if the
Scheduler isn't running yet, a clear "not running" message is shown.

No arguments accepted.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import queue_state as fmt_queue
from core.logger import get_logger
from core.queue_state import get_state_sync

log = get_logger(__name__)


async def handle_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    state = get_state_sync()

    if not state.scheduler_running:
        await update.message.reply_text(
            "Scheduler Queue\n"
            "────────────────────────────────────────\n"
            "Scheduler is not currently running.\n\n"
            "Start ChannelCast to activate the polling queue.\n"
            "Use /status to check system health."
        )
        return

    log.info("/queue requested — current: %s, upcoming: %d, bootstrap: %d",
             state.current.get("username") if state.current else "none",
             len(state.upcoming),
             len(state.bootstrap_lane))

    await update.message.reply_text(
        fmt_queue(
            current=state.current,
            upcoming=state.upcoming,
            bootstrap_lane=state.bootstrap_lane,
        )
    )
