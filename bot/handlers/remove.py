"""
bot/handlers/remove.py

/remove <username>

Deactivates an account — marks it 'inactive' in the DB, stops polling,
preserves the Telegram channel and all archived media intact.

Behaviour:
- Account not found          → clear error, no changes
- Account already inactive   → inform, no changes
- Account found and active/paused → mark inactive, confirm with archive count

The Telegram channel is NEVER deleted. The archive stays intact.
To reactivate, the user must run /resume @username.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import remove_not_found, remove_success
from core.logger import get_logger
from db.queries.lifecycle import get_full_account, set_entity_status

log = get_logger(__name__)


async def handle_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Usage: /remove <username>\n\nExample: /remove cristiano"
        )
        return

    username = args[0].lstrip("@").strip().lower()
    if not username:
        await update.message.reply_text("Please provide a username.")
        return

    account = get_full_account(username)

    if account is None:
        log.info("/remove: @%s not found", username)
        await update.message.reply_text(remove_not_found(username))
        return

    current_status = account["status"]

    if current_status == "inactive":
        await update.message.reply_text(
            f"@{username} is already inactive.\n"
            f"Channel preserved: {account['telegram_channel_name']} "
            f"({account['telegram_channel_id']})\n"
            f"Archive: {account['total_archived']:,} items retained.\n\n"
            f"To reactivate, use /resume @{username}"
        )
        return

    updated = set_entity_status(username, "inactive")
    if not updated:
        log.error("/remove: status update failed for @%s", username)
        await update.message.reply_text(
            f"Failed to update status for @{username}. Please try again."
        )
        return

    log.info(
        "/remove: @%s deactivated (was: %s, archived: %d items)",
        username, current_status, account["total_archived"],
    )

    await update.message.reply_text(
        remove_success(
            username=username,
            channel_name=account["telegram_channel_name"] or "unknown",
            channel_id=account["telegram_channel_id"] or "unknown",
            total_archived=account["total_archived"],
        )
    )
