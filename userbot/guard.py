"""
userbot/guard.py

Duplicate channel guard.

Before creating any new Telegram channel, ChannelCast checks whether a
channel with the intended name already exists in the bot's admin channel
list. This prevents ghost channels from accumulating if the database is
wiped but Telegram channels still exist.

How it works:
- The Userbot iterates through all dialogs (conversations) it is a member of
- For each channel/supergroup, it checks whether our bot token is an admin
- If a matching channel name is found, its ID is returned instead of creating
  a new one

Channel naming convention: "CCT · <ig_username>"
"""

from __future__ import annotations

import re

from pyrogram import Client
from pyrogram.enums import ChatType
from pyrogram.errors import ChatAdminRequired, FloodWait

from core.logger import get_logger

log = get_logger(__name__)


def channel_name_for(ig_username: str) -> str:
    """
    Return the canonical Telegram channel name for an Instagram username.
    This is the single source of truth for channel naming across the system.
    """
    return f"CCT · {ig_username}"


async def find_existing_channel(
    client: Client,
    ig_username: str,
) -> int | None:
    """
    Search the userbot's dialogs for a channel that:
    1. Has the canonical name for the given IG username
    2. Is a channel or supergroup (not a group or DM)

    Returns the channel ID (negative integer) if found, None otherwise.

    This is intentionally broad — we match by name only, not by exact ID,
    because we may be recovering from a wiped database.
    """
    target_name = channel_name_for(ig_username)
    log.debug("Guard: searching for existing channel '%s'", target_name)

    try:
        async for dialog in client.get_dialogs():
            chat = dialog.chat
            if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP):
                continue
            if chat.title == target_name:
                log.info(
                    "Guard: found existing channel '%s' with ID %s",
                    target_name,
                    chat.id,
                )
                return chat.id
    except FloodWait as exc:
        log.warning("Guard: FloodWait during dialog scan — sleeping %ds", exc.value)
        import asyncio
        await asyncio.sleep(exc.value)
        return None
    except Exception as exc:
        log.error("Guard: dialog scan failed: %s", exc)
        return None

    log.debug("Guard: no existing channel found for '%s'", target_name)
    return None


async def verify_bot_is_admin(
    client: Client,
    channel_id: int,
    bot_username: str,
) -> bool:
    """
    Confirm the bot is an admin on the given channel.

    Returns True if confirmed, False if not found or lacks admin rights.
    Used after channel creation to verify the provisioning succeeded.
    """
    try:
        member = await client.get_chat_member(channel_id, bot_username)
        from pyrogram.enums import ChatMemberStatus
        is_admin = member.status in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        )
        log.debug(
            "Guard: bot @%s admin status on %s: %s",
            bot_username,
            channel_id,
            is_admin,
        )
        return is_admin
    except ChatAdminRequired:
        log.warning("Guard: cannot check admin status — insufficient rights")
        return False
    except Exception as exc:
        log.error("Guard: admin verification failed: %s", exc)
        return False
