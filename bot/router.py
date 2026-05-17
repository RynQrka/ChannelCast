"""
bot/router.py

Command routing. Registers all handlers on the Application.

Owner-only middleware is applied here — every handler is wrapped so that
only the configured OWNER_CHAT_ID can invoke commands. Any other sender
gets a clean access-denied response and nothing else.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from bot.formatter import access_denied, unknown_command
from bot.handlers.config import handle_config
from bot.handlers.help import handle_help
from bot.handlers.add import handle_add
from bot.handlers.remove import handle_remove
from bot.handlers.pause import handle_pause
from bot.handlers.resume import handle_resume
from bot.handlers.list_accounts import handle_list
from bot.handlers.queue import handle_queue
from bot.handlers.dlq import handle_dlq
from bot.handlers.stats import handle_stats
from bot.handlers.status import handle_status
from core.config import OWNER_CHAT_ID
from core.logger import get_logger

log = get_logger(__name__)

Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]


def _owner_only(handler: Handler) -> Handler:
    """
    Decorator that blocks non-owner messages before they reach any handler.
    Logs the attempt and replies with access_denied().
    """
    async def guarded(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat:
            return
        if update.effective_chat.id != OWNER_CHAT_ID:
            log.warning(
                "Rejected command from unauthorized chat_id=%s",
                update.effective_chat.id,
            )
            if update.message:
                await update.message.reply_text(access_denied())
            return
        await handler(update, context)

    guarded.__name__ = f"guarded_{handler.__name__}"
    return guarded


async def _handle_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch-all for messages that aren't recognized commands."""
    if not update.effective_chat or update.effective_chat.id != OWNER_CHAT_ID:
        return
    if update.message and update.message.text:
        text = update.message.text.strip()
        cmd = text.split()[0] if text.startswith("/") else text
        await update.message.reply_text(unknown_command(cmd))


def register_handlers(app: Application) -> None:
    """
    Register all command handlers on the Application instance.
    Call once during bot startup.
    """

    # Commands with full implementations (Phase 1)
    app.add_handler(CommandHandler("help",   _owner_only(handle_help)))
    app.add_handler(CommandHandler("status", _owner_only(handle_status)))
    app.add_handler(CommandHandler("config", _owner_only(handle_config)))

    # Commands with placeholder implementations (replaced in later phases)
    app.add_handler(CommandHandler("add",    _owner_only(handle_add)))
    app.add_handler(CommandHandler("remove", _owner_only(handle_remove)))
    app.add_handler(CommandHandler("pause",  _owner_only(handle_pause)))
    app.add_handler(CommandHandler("resume", _owner_only(handle_resume)))
    app.add_handler(CommandHandler("list",   _owner_only(handle_list)))
    app.add_handler(CommandHandler("stats",  _owner_only(handle_stats)))
    app.add_handler(CommandHandler("queue",  _owner_only(handle_queue)))
    app.add_handler(CommandHandler("dlq",    _owner_only(handle_dlq)))

    # Catch-all: unknown commands and plain messages from owner
    app.add_handler(
        MessageHandler(filters.COMMAND & ~filters.UpdateType.EDITED_MESSAGE, _handle_unknown)
    )

    log.info("All command handlers registered")
