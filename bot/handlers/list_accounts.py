"""
bot/handlers/list_accounts.py

/list

Displays all tracked accounts with their current status and cooldown state.
Reads from entities + accounts (via lifecycle query) and passes structured
data to the formatter.

No arguments accepted. Shows everything.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import list_accounts
from core.logger import get_logger
from db.queries.lifecycle import get_all_full_accounts

log = get_logger(__name__)


async def handle_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    accounts = get_all_full_accounts()
    log.info("/list: returning %d accounts", len(accounts))
    await update.message.reply_text(list_accounts(accounts))
