"""
bot/handlers/dlq.py

/dlq command handler — Dead Letter Queue inspection and manual resolution.

Subcommands:
  /dlq                   — list all pending DLQ items with full detail
  /dlq retry <ref>       — manually retry one item by UQiD or dlq_id
  /dlq clear <ref>       — permanently abandon one item

All responses follow the clean plain-text format standard.
No emojis. Fully informative on every outcome.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import (
    dlq_list,
    dlq_retry_result,
    dlq_clear_result,
)
from core.logger import get_logger
from db.queries.media_ledger import get_pending_dlq, get_dlq_count
from workers.dlq_worker import retry_dlq_item, abandon_dlq_item

log = get_logger(__name__)


async def handle_dlq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Route /dlq subcommands.

    /dlq           → list
    /dlq retry X   → retry item X
    /dlq clear X   → abandon item X
    """
    if not update.message:
        return

    args = context.args or []

    if not args:
        await _handle_dlq_list(update)
        return

    sub = args[0].lower()

    if sub == "retry":
        if len(args) < 2:
            await update.message.reply_text(
                "Usage: /dlq retry <uqid_or_dlq_id>\n\n"
                "Use /dlq to list all pending items and their identifiers."
            )
            return
        ref = args[1]
        await _handle_dlq_retry(update, ref)

    elif sub == "clear":
        if len(args) < 2:
            await update.message.reply_text(
                "Usage: /dlq clear <uqid_or_dlq_id>\n\n"
                "Use /dlq to list all pending items and their identifiers."
            )
            return
        ref = args[1]
        await _handle_dlq_clear(update, ref)

    else:
        await update.message.reply_text(
            "Unknown /dlq subcommand.\n\n"
            "Valid subcommands: retry, clear\n\n"
            "Examples:\n"
            "  /dlq\n"
            "  /dlq retry CCTcristianoAb3Xp\n"
            "  /dlq clear CCTcristianoAb3Xp"
        )


async def _handle_dlq_list(update: Update) -> None:
    """Show all pending DLQ items."""
    items = get_pending_dlq()
    total_pending = get_dlq_count("pending")
    await update.message.reply_text(dlq_list(items, total_pending))


async def _handle_dlq_retry(update: Update, ref: str) -> None:
    """Manually retry a DLQ item."""
    log.info("/dlq retry %s", ref)
    result = await retry_dlq_item(ref)
    await update.message.reply_text(dlq_retry_result(ref, result))


async def _handle_dlq_clear(update: Update, ref: str) -> None:
    """Permanently abandon a DLQ item."""
    log.info("/dlq clear %s", ref)
    result = await abandon_dlq_item(ref)
    await update.message.reply_text(dlq_clear_result(ref, result))
