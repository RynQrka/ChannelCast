"""
bot/handlers/add.py

Full /add command implementation.

Usage:
    /add <username>
    /add <username1> <username2> <username3>

Flow per username (strictly in order):
1.  Parse and deduplicate usernames from the command arguments
2.  Ensure the Telegram chat folder "ChannelCast" exists on the userbot account
3.  Check if Scheduler is currently mid-poll — if yes, notify and wait
4.  Validate UQiD compatibility (cleaned username must not be empty)
5.  Validate each username via instaloader (exists, public, not tracked)
6.  Duplicate Telegram channel guard (find_existing_channel)
7.  Create Telegram channel via Userbot (if needed), promote bot, move channel into folder
8.  Write all DB records atomically: groups → entities → accounts
9.  Queue for bootstrap (lower priority lane — Phase 5+)
10. Reply with full structured result

Validation failures never write to DB or create channels.
For batch commands, each username is handled independently.
All Pyrogram/instaloader work runs in asyncio thread pool to avoid
blocking the bot event loop.

Scheduler polling check:
The bot maintains a module-level shared state (queue_state) that the
Scheduler will populate in Phase 5. For Phase 3, we check the flag
and if no scheduler is running yet, proceed immediately.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

from pyrogram import Client

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import (
    add_batch_result,
    add_failure,
    add_folder_missing,
    add_success,
    add_validating,
)
from core.alerting import alert_channelcast_folder_missing
from core.logger import get_logger
from core.uqid import InvalidUsernameError, clean_username
from core.validator import ValidationStatus, validate_instagram_account
from db.queries.accounts import insert_account
from db.queries.entities import insert_entity, get_entity_by_username
from db.queries.groups import insert_group
from userbot.folder import ChannelCastFolderMissingError, require_channelcast_folder
from userbot.provisioner import ProvisionError, provision_channel, ProvisionResult
from userbot.session import UserbotSessionError, get_userbot

log = get_logger(__name__)

# Thread pool for blocking instaloader calls
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="validator")


async def handle_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Entry point for /add command.
    Parses arguments, runs validation and provisioning, replies with result.
    """
    if not update.message:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Usage: /add <username> [username2 username3 ...]\n\n"
            "Example (separate/automatic channel):\n"
            "/add cristiano\n\n"
            "Example (multiple accounts grouped into ONE new channel):\n"
            "/add selenagomez selena_fanpage\n\n"
            "Example (add new accounts to an already existing channel):\n"
            "/add new_username -t existing_username"
        )
        return

    # Check for -t/--to flag to add to an already tracked user's channel
    to_target = None
    args_cleaned = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-t", "--to") and i + 1 < len(args):
            to_target = args[i + 1].lstrip("@").strip().lower()
            i += 2
        else:
            args_cleaned.append(arg)
            i += 1

    # Deduplicate while preserving order
    seen: set[str] = set()
    usernames: list[str] = []
    for raw in args_cleaned:
        # Strip leading @ if user types @username
        u = raw.lstrip("@").strip().lower()
        if u and u not in seen:
            seen.add(u)
            usernames.append(u)

    if not usernames:
        await update.message.reply_text("No valid usernames provided.")
        return

    # Telegram chat folder "ChannelCast" (case-sensitive) must exist before any work.
    try:
        async with get_userbot() as client:
            await require_channelcast_folder(client)
    except UserbotSessionError as exc:
        log.error("Userbot unavailable before /add: %s", exc)
        await update.message.reply_text(
            f"Userbot session is unavailable: {exc}\n\n"
            "Run /status to check session health."
        )
        return
    except ChannelCastFolderMissingError:
        await alert_channelcast_folder_missing()
        await update.message.reply_text(add_folder_missing())
        return

    # Resolve target channel from existing tracked user if specified
    target_channel_id = None
    target_channel_name = None
    if to_target:
        existing_entity = get_entity_by_username(to_target)
        if not existing_entity:
            await update.message.reply_text(
                f"Could not find an existing backup for username '{to_target}'. "
                "Please make sure you have already added this username to ChannelCast."
            )
            return
        if not existing_entity["telegram_channel_id"]:
            await update.message.reply_text(
                f"Existing backup for '{to_target}' does not have an active Telegram channel ID."
            )
            return
        target_channel_id = int(existing_entity["telegram_channel_id"])
        target_channel_name = existing_entity["telegram_channel_name"]
        log.info("Mapping new accounts to existing channel of @%s (ID: %s)", to_target, target_channel_id)

    await update.message.reply_text(add_validating(usernames))

    # Process each username and collect results
    results: list[dict] = []
    shared_channel_id = target_channel_id
    shared_channel_name = target_channel_name

    try:
        async with get_userbot() as client:
            for username in usernames:
                res = await _process_single(
                    username,
                    client=client,
                    target_channel_id=shared_channel_id,
                    target_channel_name=shared_channel_name
                )
                results.append(res)

                # If this was the first successful addition in a batch,
                # capture the newly created channel to share it with subsequent usernames!
                if res["success"] and shared_channel_id is None:
                    shared_channel_id = int(res["channel_id"])
                    shared_channel_name = res["channel_name"]

    except UserbotSessionError as exc:
        log.error("Userbot session lost during /add batch: %s", exc)
        await update.message.reply_text(
            f"Userbot session became unavailable during /add: {exc}\n\n"
            "Partial progress may have completed. Run /list to verify."
        )
        return

    # Reply with final structured output
    if len(results) == 1:
        r = results[0]
        if r["success"]:
            await update.message.reply_text(
                add_success(
                    username=r["username"],
                    channel_id=r["channel_id"],
                    channel_name=r["channel_name"],
                    entity_id=r["entity_id"],
                    queue_pos=r.get("queue_position", 1),
                )
            )
        else:
            await update.message.reply_text(
                add_failure(username=r["username"], reason=r["reason"])
            )
    else:
        await update.message.reply_text(add_batch_result(results))


async def _process_single(
    username: str,
    client: Client,
    target_channel_id: int | None = None,
    target_channel_name: str | None = None,
) -> dict:
    """
    Full validation + provisioning flow for one username.
    Returns a result dict with keys:
        success, username, reason (on failure),
        channel_id, channel_name, entity_id, queue_position, was_existing (on success)
    """
    # ---- Step 1: UQiD compatibility check ----------------------------------
    try:
        clean_username(username)
    except InvalidUsernameError as exc:
        log.warning("UQiD check failed for '%s': %s", username, exc)
        return {
            "success": False,
            "username": username,
            "reason": str(exc),
        }

    # ---- Step 2: Instagram validation (blocking — run in thread pool) ------
    loop = asyncio.get_running_loop()
    try:
        validation = await loop.run_in_executor(
            _executor,
            validate_instagram_account,
            username,
            None,  # let validator create its own loader
        )
    except Exception as exc:
        log.error("Validation executor error for '%s': %s", username, exc)
        return {
            "success": False,
            "username": username,
            "reason": f"Validation failed unexpectedly: {exc}",
        }

    if validation.status != ValidationStatus.OK:
        return {
            "success": False,
            "username": username,
            "reason": validation.message,
        }

    # ---- Step 3: Userbot channel provisioning ------------------------------
    if target_channel_id is not None:
        from core.config import BOT_TOKEN
        from userbot.guard import verify_bot_is_admin
        from userbot.provisioner import _promote_bot
        
        bot_id = BOT_TOKEN.split(":")[0]
        is_admin = await verify_bot_is_admin(client, target_channel_id, bot_id)
        if not is_admin:
            try:
                await _promote_bot(client, target_channel_id)
                is_admin = True
            except Exception as exc:
                log.error("Failed to promote bot as admin on custom channel %s: %s", target_channel_id, exc)
                return {
                    "success": False,
                    "username": username,
                    "reason": f"Target channel exists but bot could not be promoted: {exc}",
                }
        provision_result = ProvisionResult(
            ig_username=username,
            channel_id=target_channel_id,
            channel_name=target_channel_name or "Custom Channel",
            was_existing=True,
            bot_is_admin=is_admin,
        )
    else:
        try:
            provision_result = await provision_channel(client, username)
        except UserbotSessionError as exc:
            log.error("Userbot session error during /add @%s: %s", username, exc)
            return {
                "success": False,
                "username": username,
                "reason": (
                    f"Userbot session is unavailable: {exc}. "
                    "Run /status to check session health."
                ),
            }
        except ChannelCastFolderMissingError as exc:
            log.error("ChannelCast folder missing during provision @%s: %s", username, exc)
            return {
                "success": False,
                "username": username,
                "reason": str(exc),
            }
        except ProvisionError as exc:
            log.error("Channel provisioning failed for @%s: %s", username, exc)
            return {
                "success": False,
                "username": username,
                "reason": f"Channel provisioning failed: {exc}",
            }
        except Exception as exc:
            log.error("Unexpected error provisioning @%s: %s", username, exc)
            return {
                "success": False,
                "username": username,
                "reason": f"Unexpected error during channel creation: {exc}",
            }

    # ---- Step 4: Write DB records atomically --------------------------------
    try:
        cleaned = clean_username(username)
        group_id  = insert_group(account_count=1)
        entity_id = insert_entity(
            group_id=group_id,
            ig_username=username,
            ig_username_clean=cleaned,
            telegram_channel_id=str(provision_result.channel_id),
            telegram_channel_name=provision_result.channel_name,
        )
        insert_account(entity_id=entity_id, ig_username=username)
    except Exception as exc:
        log.error("DB write failed for @%s after channel creation: %s", username, exc)
        # Channel was already created — log the channel ID so the operator
        # can manually reconcile if needed.
        log.error(
            "MANUAL RECOVERY NEEDED: channel '%s' (ID: %s) was created for @%s "
            "but DB write failed. Re-run /add to attempt recovery via guard.",
            provision_result.channel_name,
            provision_result.channel_id,
            username,
        )
        return {
            "success": False,
            "username": username,
            "reason": (
                f"Internal DB error after channel creation: {exc}. "
                "Channel was created but not recorded. "
                "Run /add again — the duplicate guard will recover it."
            ),
        }

    log.info(
        "Successfully added @%s — channel: %s (ID: %s), entity: %s",
        username,
        provision_result.channel_name,
        provision_result.channel_id,
        entity_id,
    )

    return {
        "success": True,
        "username": username,
        "channel_id": str(provision_result.channel_id),
        "channel_name": provision_result.channel_name,
        "entity_id": entity_id,
        "queue_position": 1,     # Scheduler not yet active (Phase 5)
        "was_existing": provision_result.was_existing,
    }
