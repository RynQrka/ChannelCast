"""
userbot/provisioner.py

Channel provisioning via Pyrogram Userbot.

Full lifecycle for a single Instagram account → Telegram channel:
1. Guard check — return existing channel ID if one already exists
2. Create a new private Telegram channel with the canonical name (if needed)
3. Promote the bot token account as admin with post/edit/delete permissions
4. Move the channel into the Telegram chat folder titled exactly "ChannelCast"
5. Retrieve and return the final channel ID

This module is the only place in the codebase that creates Telegram channels.
No other module should call Pyrogram for channel management.

All provisioner calls are made from the /add handler (Phase 3). This module
has zero knowledge of SQLite — it only deals with Telegram. The caller is
responsible for writing results to the DB.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from pyrogram import Client
from pyrogram.errors import (
    ChannelsTooMuch,
    FloodWait,
    PeerIdInvalid,
)
from pyrogram.raw import functions, types

from core.config import BOT_TOKEN
from core.logger import get_logger
from userbot.folder import move_archive_channel_into_channelcast_folder
from userbot.guard import channel_name_for, find_existing_channel, verify_bot_is_admin

log = get_logger(__name__)

# Permissions granted to the bot when added as admin.
# Can post messages, edit messages, delete messages, invite users.
# Cannot change channel info or add other admins (not needed).
_BOT_ADMIN_RIGHTS = types.ChatAdminRights(
    change_info=False,
    post_messages=True,
    edit_messages=True,
    delete_messages=True,
    ban_users=False,
    invite_users=True,
    pin_messages=False,
    add_admins=False,
    anonymous=False,
    manage_call=False,
    other=False,
)


@dataclass
class ProvisionResult:
    """Result of a channel provisioning attempt."""
    ig_username: str
    channel_id: int               # Telegram channel ID (negative integer)
    channel_name: str             # Canonical channel title
    was_existing: bool            # True if recovered from existing channel
    bot_is_admin: bool            # True if bot admin confirmed


class ProvisionError(Exception):
    """Raised when channel provisioning fails unrecoverably."""


def _extract_bot_username(bot_token: str) -> str:
    """
    Extract a usable identifier from the bot token for Pyrogram's
    promote_chat_member call. We use the numeric bot ID (before the colon).
    """
    return bot_token.split(":")[0]


async def provision_channel(
    client: Client,
    ig_username: str,
) -> ProvisionResult:
    """
    Full provisioning flow for one Instagram account.

    1. Guard check — if a channel with the canonical name already exists
       in the userbot's dialogs, return it instead of creating a new one.
    2. Create a private Telegram channel.
    3. Promote the bot as admin.
    4. Add the channel to the "ChannelCast" Telegram chat folder (dialog filter).
    5. Return the ProvisionResult.

    Args:
        client:       Active Pyrogram Client (from get_userbot())
        ig_username:  Instagram username (e.g. "cristiano")

    Raises:
        ProvisionError: if channel creation or admin promotion fails
    """
    channel_name = channel_name_for(ig_username)
    log.info("Provisioning channel for @%s — '%s'", ig_username, channel_name)

    # ---- Step 1: Guard check ------------------------------------------------
    existing_id = await find_existing_channel(client, ig_username)
    if existing_id is not None:
        log.info(
            "Recovered existing channel '%s' (ID: %s) for @%s",
            channel_name, existing_id, ig_username,
        )
        bot_id = _extract_bot_username(BOT_TOKEN)
        is_admin = await verify_bot_is_admin(client, existing_id, bot_id)
        if not is_admin:
            # Try to promote again in case a previous run failed mid-way
            log.warning(
                "Bot is not admin on recovered channel %s — re-promoting",
                existing_id,
            )
            await _promote_bot(client, existing_id)
            is_admin = True

        await move_archive_channel_into_channelcast_folder(client, existing_id)

        return ProvisionResult(
            ig_username=ig_username,
            channel_id=existing_id,
            channel_name=channel_name,
            was_existing=True,
            bot_is_admin=is_admin,
        )

    # ---- Step 2: Create channel ---------------------------------------------
    channel_id = await _create_channel(client, channel_name)
    log.info("Channel created: '%s' (ID: %s)", channel_name, channel_id)

    # Brief pause — Telegram sometimes needs a moment before admin operations
    # work on a freshly created channel.
    await asyncio.sleep(2)

    # ---- Step 3: Promote bot ------------------------------------------------
    await _promote_bot(client, channel_id)
    log.info("Bot promoted as admin on channel %s", channel_id)

    await move_archive_channel_into_channelcast_folder(client, channel_id)

    return ProvisionResult(
        ig_username=ig_username,
        channel_id=channel_id,
        channel_name=channel_name,
        was_existing=False,
        bot_is_admin=True,
    )


async def _create_channel(client: Client, title: str) -> int:
    """
    Create a private Telegram channel with the given title.
    Returns the channel ID as a negative integer.

    Raises ProvisionError on failure.
    """
    try:
        result = await client.create_channel(
            title=title,
            description="ChannelCast archive channel. Managed automatically.",
        )
        # Pyrogram returns a Chat object; we need the ID.
        channel_id = result.id
        # Telegram channel IDs from Pyrogram are positive; the Bot API
        # expects them prefixed with -100. Normalise here.
        if channel_id > 0:
            channel_id = int(f"-100{channel_id}")
        return channel_id

    except ChannelsTooMuch as exc:
        raise ProvisionError(
            "Cannot create channel — the Telegram account has too many channels. "
            "Delete some channels from the userbot account and try again."
        ) from exc
    except FloodWait as exc:
        log.warning("FloodWait on channel creation — sleeping %ds", exc.value)
        await asyncio.sleep(exc.value + 1)
        # Retry once after the wait
        return await _create_channel(client, title)
    except Exception as exc:
        raise ProvisionError(f"Channel creation failed: {exc}") from exc


async def _promote_bot(client: Client, channel_id: int) -> None:
    """
    Promote the bot as admin on the given channel.

    Uses the raw Telegram API (EditChatAdmin) so we can specify exact
    permissions via ChatAdminRights. The Pyrogram high-level
    promote_chat_member method works fine for this but the raw call gives
    us full control over each permission bit.

    Raises ProvisionError on unrecoverable failure.
    """
    bot_numeric_id = int(_extract_bot_username(BOT_TOKEN))

    try:
        # Resolve the bot's InputUser from its numeric ID
        input_user = await client.resolve_peer(bot_numeric_id)

        # Resolve the channel's InputChannel
        input_channel = await client.resolve_peer(channel_id)

        await client.invoke(
            functions.channels.EditAdmin(
                channel=input_channel,
                user_id=input_user,
                admin_rights=_BOT_ADMIN_RIGHTS,
                rank="ChannelCast Bot",
            )
        )
        log.debug("Bot admin rights set on channel %s", channel_id)

    except PeerIdInvalid as exc:
        raise ProvisionError(
            f"Cannot resolve bot or channel peer (ID: {channel_id}). "
            "Make sure the bot has started at least once (sent /start)."
        ) from exc
    except FloodWait as exc:
        log.warning("FloodWait on admin promotion — sleeping %ds", exc.value)
        await asyncio.sleep(exc.value + 1)
        await _promote_bot(client, channel_id)
    except Exception as exc:
        raise ProvisionError(f"Bot admin promotion failed: {exc}") from exc


async def provision_multiple(
    client: Client,
    ig_usernames: list[str],
) -> list[tuple[str, ProvisionResult | Exception]]:
    """
    Provision channels for multiple Instagram usernames sequentially.
    Never parallel — one at a time to avoid Telegram rate limits.

    Returns a list of (username, result_or_exception) tuples.
    Callers must check whether the second element is a ProvisionResult
    or an Exception.
    """
    results = []
    for username in ig_usernames:
        try:
            result = await provision_channel(client, username)
            results.append((username, result))
            # Small jitter between provisions to be gentle on the API
            if len(ig_usernames) > 1:
                await asyncio.sleep(2)
        except (ProvisionError, Exception) as exc:
            log.error("Provisioning failed for @%s: %s", username, exc)
            results.append((username, exc))
    return results
