"""
bot/handlers/placeholder.py

Placeholder handlers for commands not yet implemented (Phases 3–10).
Each returns a clear "not yet available" message rather than silently
ignoring the command.

These are replaced phase by phase with real implementations.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from core.logger import get_logger

log = get_logger(__name__)


def _stub(command: str, phase: int):
    """Factory that returns a placeholder handler coroutine."""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.info("Command %s invoked (placeholder) from chat_id=%s",
                 command, update.effective_chat.id)
        await update.message.reply_text(
            f"/{command} is not yet available.\n"
            f"This command will be active after Phase {phase} is implemented."
        )
    handler.__name__ = f"handle_{command}_stub"
    return handler


handle_add_stub     = _stub("add",    phase=3)
handle_remove_stub  = _stub("remove", phase=4)
handle_pause_stub   = _stub("pause",  phase=4)
handle_resume_stub  = _stub("resume", phase=4)
handle_list_stub    = _stub("list",   phase=4)
handle_stats_stub   = _stub("stats",  phase=10)
handle_queue_stub   = _stub("queue",  phase=10)
handle_dlq_stub     = _stub("dlq",    phase=9)
