"""
bot/handlers/resume.py

/resume <username>

Re-activates a paused or inactive account, returning it to the polling
queue. All existing data, cooldown timers, and ledger records are
untouched — the account picks up exactly where it left off.

Behaviour:
- Not found                  → clear error
- Already active             → inform, no change
- Deleted/private/unavailable → refuse with explanation
- Paused or inactive         → mark 'active', confirm with queue position

Queue position is always reported as 1 until the Scheduler (Phase 5)
is running and can provide a real position. The formatter handles this
gracefully.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import resume_not_paused, resume_success
from core.logger import get_logger
from db.queries.lifecycle import get_full_account, set_entity_status

log = get_logger(__name__)

# Statuses that cannot be resumed
_UNRESUMABLE = {"deleted", "private", "unavailable"}

# Statuses that are valid to resume from
_RESUMABLE = {"paused", "inactive"}


async def handle_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Usage: /resume <username>\n\nExample: /resume cristiano"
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

    if current_status == "active":
        await update.message.reply_text(
            resume_not_paused(username, "active")
        )
        return

    if current_status in _UNRESUMABLE:
        await update.message.reply_text(
            f"Cannot resume @{username} — current status is '{current_status}'.\n"
            f"Accounts marked as {current_status} cannot be manually resumed.\n"
            f"Use /list to see all account statuses."
        )
        return

    if current_status not in _RESUMABLE:
        await update.message.reply_text(
            f"Cannot resume @{username} — unknown status '{current_status}'.\n"
            "Contact support or check /status."
        )
        return

    updated = set_entity_status(username, "active")
    if not updated:
        log.error("/resume: status update failed for @%s", username)
        await update.message.reply_text(
            f"Failed to resume @{username}. Please try again."
        )
        return

    log.info("/resume: @%s resumed (was: %s)", username, current_status)

    # Queue position: 1 until Scheduler (Phase 5) provides a real value
    await update.message.reply_text(resume_success(username, queue_pos=1))
