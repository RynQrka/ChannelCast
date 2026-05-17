"""
bot/handlers/pause.py

/pause <username>

Temporarily halts polling for an account without touching any data,
cooldown timers, or DB records other than the status field.

Behaviour:
- Not found              → clear error
- Already paused         → inform, no change
- Inactive/deleted/etc   → refuse with explanation (can only pause active)
- Active                 → mark 'paused', confirm
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import pause_already, pause_success
from core.logger import get_logger
from db.queries.lifecycle import get_full_account, set_entity_status

log = get_logger(__name__)

# Statuses that cannot be paused
_UNPAUSEABLE = {"inactive", "deleted", "private", "unavailable"}


async def handle_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Usage: /pause <username>\n\nExample: /pause cristiano"
        )
        return

    username = args[0].lstrip("@").strip().lower()
    if not username:
        await update.message.reply_text("Please provide a username.")
        return

    account = get_full_account(username)

    if account is None:
        await update.message.reply_text(
            f"Account not found: @{username}\nNo records match this username."
        )
        return

    current_status = account["status"]

    if current_status == "paused":
        await update.message.reply_text(pause_already(username, "paused"))
        return

    if current_status in _UNPAUSEABLE:
        await update.message.reply_text(
            f"Cannot pause @{username} — current status is '{current_status}'.\n"
            f"Only active accounts can be paused."
        )
        return

    updated = set_entity_status(username, "paused")
    if not updated:
        log.error("/pause: status update failed for @%s", username)
        await update.message.reply_text(
            f"Failed to pause @{username}. Please try again."
        )
        return

    log.info("/pause: @%s paused (was: %s)", username, current_status)
    await update.message.reply_text(pause_success(username))
