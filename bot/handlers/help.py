"""
bot/handlers/help.py

/help — Returns the full command reference.
No backend access needed. Pure formatter output.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import help_text
from core.logger import get_logger

log = get_logger(__name__)


async def handle_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.info("Command /help from chat_id=%s", update.effective_chat.id)
    await update.message.reply_text(help_text())
