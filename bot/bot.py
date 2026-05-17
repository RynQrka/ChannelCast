"""
bot/bot.py

ChannelCast Bot application setup.

Builds the python-telegram-bot Application pointed at the local Bot API
server (localhost:8081). The local server must be running before this
is called — validated by health checks in Phase 0.

The Application is built but NOT started here. main.py owns the lifecycle.
"""

from __future__ import annotations

from telegram.ext import Application

from bot.router import register_handlers
from core.config import BOT_TOKEN, LOCAL_API_URL
from core.logger import get_logger

log = get_logger(__name__)


def build_application() -> Application:
    """
    Build and configure the PTB Application.

    - Points to the local Bot API server via base_url
    - local=True tells PTB to use file:// paths for media (used in Phase 7)
    - All handlers registered via router
    """
    log.info("Building bot application — local API: %s", LOCAL_API_URL)

    # base_url must include /bot — PTB appends the token automatically
    base_url = f"{LOCAL_API_URL}/bot"
    base_file_url = LOCAL_API_URL.rstrip("/")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .base_url(base_url)
        .base_file_url(base_file_url)
        .local_mode(True)
        .build()
    )

    register_handlers(app)
    log.info("Bot application built successfully")
    return app
