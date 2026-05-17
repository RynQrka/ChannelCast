"""
userbot/session.py

Pyrogram Userbot session management.

Responsibilities:
- Build and persist the Pyrogram Client
- Provide a health check that confirms the session is live
- Expose a single shared client instance for the provisioner to use

The Pyrogram client is used exclusively for channel creation and admin setup.
It never sends media — that is the Bot API's job.

Session file is persisted at the path defined by PYROGRAM_SESSION_NAME in
config. Pyrogram appends ".session" automatically.

Usage (across the codebase):
    from userbot.session import get_userbot
    async with get_userbot() as client:
        ...
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from pyrogram import Client
from pyrogram.errors import AuthKeyUnregistered, UserDeactivated

from core.config import (
    PYROGRAM_API_HASH,
    PYROGRAM_API_ID,
    PYROGRAM_SESSION_NAME,
)
from core.logger import get_logger

log = get_logger(__name__)

# Session file location — Pyrogram appends ".session" to this path.
# Store inside the sessions/ directory so it's kept alongside the
# instaloader session file.
_SESSION_PATH = f"sessions/{PYROGRAM_SESSION_NAME}"


def _build_client() -> Client:
    """Build a Pyrogram Client with the configured credentials."""
    return Client(
        name=_SESSION_PATH,
        api_id=PYROGRAM_API_ID,
        api_hash=PYROGRAM_API_HASH,
    )


@asynccontextmanager
async def get_userbot() -> AsyncGenerator[Client, None]:
    """
    Async context manager that yields a connected Pyrogram client.

    Opens the connection on enter, closes it cleanly on exit.
    Raises UserbotSessionError if the session is invalid or expired.

    Usage:
        async with get_userbot() as client:
            me = await client.get_me()
    """
    client = _build_client()
    try:
        await client.start()
        log.debug("Pyrogram client connected")
        yield client
    except (AuthKeyUnregistered, UserDeactivated) as exc:
        raise UserbotSessionError(
            f"Pyrogram session is invalid or expired: {exc}. "
            "Delete the .session file and re-authenticate."
        ) from exc
    except Exception as exc:
        raise UserbotSessionError(f"Pyrogram connection failed: {exc}") from exc
    finally:
        try:
            await client.stop()
            log.debug("Pyrogram client disconnected")
        except Exception:
            pass  # already disconnected or never started


async def check_session_health() -> tuple[bool, str]:
    """
    Lightweight session health check. Attempts to connect and fetch the
    current user's identity.

    Returns:
        (True, "Connected as @username") on success
        (False, "error message") on failure

    Does NOT raise — always returns a tuple for safe use in health checks.
    """
    try:
        async with get_userbot() as client:
            me = await client.get_me()
            username = f"@{me.username}" if me.username else f"id:{me.id}"
            log.info("Userbot session healthy — connected as %s", username)
            return True, f"Connected as {username}"
    except UserbotSessionError as exc:
        log.error("Userbot session check failed: %s", exc)
        return False, str(exc)
    except Exception as exc:
        log.error("Userbot session check unexpected error: %s", exc)
        return False, f"Unexpected error: {exc}"


class UserbotSessionError(Exception):
    """Raised when the Pyrogram session is invalid, expired, or unreachable."""
