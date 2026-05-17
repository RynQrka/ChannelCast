"""
userbot/folder.py

Telegram chat folder (dialog filter) helpers for ChannelCast.

The user must create a folder titled exactly \"ChannelCast\" (case-sensitive)
in Telegram. New archive channels are added to that folder's include list via
messages.UpdateDialogFilter.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pyrogram import Client, utils
from pyrogram.errors import FloodWait, RPCError
from pyrogram.raw import functions, types

from core.logger import get_logger

log = get_logger(__name__)

# Must match Telegram folder title exactly (case-sensitive).
CHANNELCAST_FOLDER_TITLE = "ChannelCast"


class ChannelCastFolderMissingError(Exception):
    """No dialog filter titled exactly ``ChannelCast`` on the userbot account."""


def _normalize_get_dialog_filters_result(result: Any) -> list[Any]:
    if result is None:
        return []
    if isinstance(result, list):
        return list(result)
    dfs = getattr(result, "dialog_filters", None)
    if dfs is not None:
        return list(dfs)
    return []


async def get_channelcast_dialog_filter(client: Client) -> types.DialogFilter | None:
    """
    Return the DialogFilter whose title is exactly ``ChannelCast`` (case-sensitive).

    Only ``types.DialogFilter`` is considered — not ``DialogFilterChatlist`` or
    suggested filters — so a normal user-created folder is required.
    """
    try:
        raw_result = await client.invoke(functions.messages.GetDialogFilters())
    except Exception as exc:
        log.error("GetDialogFilters failed: %s", exc)
        return None

    items = _normalize_get_dialog_filters_result(raw_result)
    for item in items:
        if isinstance(item, types.DialogFilter) and item.title == CHANNELCAST_FOLDER_TITLE:
            return item
    return None


async def require_channelcast_folder(client: Client) -> types.DialogFilter:
    """Raise ChannelCastFolderMissingError if the ChannelCast folder does not exist."""
    df = await get_channelcast_dialog_filter(client)
    if df is None:
        raise ChannelCastFolderMissingError(
            f'No Telegram chat folder titled exactly "{CHANNELCAST_FOLDER_TITLE}" '
            "(case-sensitive) was found on the userbot account. "
            "Create that folder in Telegram, then try /add again."
        )
    return df


def _channel_inner_id(channel_id: int) -> int:
    return utils.get_channel_id(channel_id)


def _folder_contains_channel(folder: types.DialogFilter, channel_id: int) -> bool:
    inner = _channel_inner_id(channel_id)
    for peer in list(folder.include_peers) + list(folder.pinned_peers):
        if isinstance(peer, types.InputPeerChannel) and peer.channel_id == inner:
            return True
    return False


def _clone_dialog_filter_with_include(
    src: types.DialogFilter,
    include_peers: list[types.InputPeer],
) -> types.DialogFilter:
    return types.DialogFilter(
        id=src.id,
        title=src.title,
        pinned_peers=list(src.pinned_peers),
        include_peers=include_peers,
        exclude_peers=list(src.exclude_peers),
        contacts=src.contacts,
        non_contacts=src.non_contacts,
        groups=src.groups,
        broadcasts=src.broadcasts,
        bots=src.bots,
        exclude_muted=src.exclude_muted,
        exclude_read=src.exclude_read,
        exclude_archived=src.exclude_archived,
        emoticon=src.emoticon,
    )


async def _update_dialog_filter(
    client: Client,
    folder_id: int,
    new_filter: types.DialogFilter,
) -> None:
    try:
        await client.invoke(
            functions.messages.UpdateDialogFilter(
                id=folder_id,
                filter=new_filter,
            )
        )
    except FloodWait as exc:
        log.warning("FloodWait on UpdateDialogFilter — sleeping %ds", exc.value)
        await asyncio.sleep(exc.value + 1)
        await _update_dialog_filter(client, folder_id, new_filter)
    except (RPCError, Exception) as exc:
        from userbot.provisioner import ProvisionError

        raise ProvisionError(
            f"Could not move channel into folder \"{CHANNELCAST_FOLDER_TITLE}\": {exc}"
        ) from exc


async def move_archive_channel_into_channelcast_folder(
    client: Client,
    channel_id: int,
) -> None:
    """
    Ensure ``channel_id`` appears in the include list of the ChannelCast folder.

    Refetches folder state from Telegram so concurrent updates stay consistent.
    """
    from userbot.provisioner import ProvisionError

    folder = await get_channelcast_dialog_filter(client)
    if folder is None:
        raise ChannelCastFolderMissingError(
            f'Telegram folder "{CHANNELCAST_FOLDER_TITLE}" is no longer present. '
            "Recreate it, then try /add again."
        )

    if _folder_contains_channel(folder, channel_id):
        log.debug("Channel %s already in %s folder", channel_id, CHANNELCAST_FOLDER_TITLE)
        return

    new_peer = await client.resolve_peer(channel_id)
    if not isinstance(new_peer, types.InputPeerChannel):
        raise ProvisionError(
            f"Resolved peer for channel {channel_id} is not InputPeerChannel; cannot add to folder."
        )

    new_include = list(folder.include_peers)
    new_include.append(new_peer)
    updated = _clone_dialog_filter_with_include(folder, new_include)
    await _update_dialog_filter(client, folder.id, updated)
    log.info(
        "Moved channel %s into \"%s\" folder (filter id=%s)",
        channel_id,
        CHANNELCAST_FOLDER_TITLE,
        folder.id,
    )
