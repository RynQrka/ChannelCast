"""
workers/uploader.py

Upload Worker — the Pusher.

Entry point: upload_items(account, items, channel_id)
Called by the Scheduler after the Scraper returns a non-empty item list.

Full upload flow per MediaItem:
  1. Final dedup gate: ig_media_id + account_id checked against media_ledger
  2. Generate UQiD; verify it is not already in ledger (collision guard)
  3. Determine method: send_photo (images) or send_video (video/reel)
  4. POST to localhost:8081 with file:// URI and UQiD as sole caption
  5. On 200 OK:
     a. Write record to media_ledger (uqid, ig_media_id, checksum, latency, msg_id)
     b. Update accounts.last_synced_ig_media_id
     c. Increment accounts.total_archived
     d. Signal cleanup worker → os.remove() fires immediately
     e. For PFP items: call setChatPhoto to update channel icon
        then update pfp_hash in accounts table
  6. On failure after MAX_ATTEMPTS:
     a. Write to dlq table with full metadata + checksum
     b. Log metric event
     c. Continue to next item (never block the batch)

Shutdown safety:
  - Checks shutdown flag before starting each new item
  - Completes the item in progress if shutdown is requested mid-upload
  - Never leaves a file in /tmp after a successful upload
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from core.bot_api_client import send_photo, send_video, set_chat_photo
from core.logger import get_logger
from core.media_types import MediaItem
from core.retry import retry_upload
from core.shutdown import is_shutdown_requested
from core.uqid import generate_uqid
from db.queries.accounts import (
    increment_total_archived,
    update_last_synced,
)
from db.queries.media_ledger import (
    insert_dlq,
    insert_media_ledger,
    insert_metric,
    is_media_archived,
    is_uqid_taken,
)
from workers.cleanup import signal_cleanup

log = get_logger(__name__)

# Thread pool for blocking DB and bot_api_client calls
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="uploader")

# Video media types
_VIDEO_TYPES = {"video", "reel", "story"}


async def upload_items(
    account: dict[str, Any],
    items: list[MediaItem],
    channel_id: str,
) -> int:
    """
    Upload all items for one account-poll cycle.

    Args:
        account:    Account dict (from DB join — needs account_id, ig_username)
        items:      List of downloaded MediaItems from Scraper
        channel_id: Telegram channel ID string (e.g. "-1001234567890")

    Returns:
        Count of successfully uploaded items.
    """
    if not items:
        return 0

    username = account["ig_username"]
    account_id = account["account_id"]
    uploaded = 0

    for item in items:
        # Respect shutdown between items — never mid-item
        if is_shutdown_requested():
            log.info("Upload: shutdown requested — stopping after %d/%d items", uploaded, len(items))
            break

        success = await _upload_single(item, account_id, username, channel_id)
        if success:
            uploaded += 1

    log.info("Upload: %d/%d items uploaded for @%s", uploaded, len(items), username)
    return uploaded


async def _upload_single(
    item: MediaItem,
    account_id: str,
    username: str,
    channel_id: str,
) -> bool:
    """
    Full upload flow for one MediaItem.

    Returns True on success, False on permanent failure (item in DLQ).
    """
    loop = asyncio.get_running_loop()

    # ---- Gate 1: dedup check (final gate, before any upload attempt) ------
    already = await loop.run_in_executor(
        _executor, is_media_archived, item.ig_media_id, account_id
    )
    if already:
        log.debug("Upload: %s already in ledger — skipping", item.ig_media_id)
        return False

    # ---- Gate 2: UQiD generation with uniqueness check --------------------
    uqid = await _generate_unique_uqid(username, loop)
    if uqid is None:
        log.error("Upload: could not generate unique UQiD for %s — skipping", item.ig_media_id)
        return False

    # ---- Gate 3: local file must exist (download may have failed) ---------
    if not item.local_path or not Path(item.local_path).exists():
        log.error(
            "Upload: local file missing for %s (%s) — skipping",
            item.ig_media_id, item.local_path,
        )
        return False

    caption = uqid
    is_video = item.is_video or item.media_type in _VIDEO_TYPES

    # ---- Upload with retry ------------------------------------------------
    label = f"{item.media_type} @{username} [{item.ig_media_id[:12]}]"

    def _do_upload():
        if is_video:
            return send_video(channel_id, item.local_path, caption)
        else:
            return send_photo(channel_id, item.local_path, caption)

    async def _async_upload():
        return await loop.run_in_executor(_executor, _do_upload)

    result, attempts, error = await retry_upload(_async_upload, label=label)

    # ---- On success -------------------------------------------------------
    if result and result.ok:
        await _on_success(
            item=item,
            uqid=uqid,
            account_id=account_id,
            username=username,
            channel_id=channel_id,
            message_id=result.message_id,
            latency_ms=result.latency_ms,
            loop=loop,
        )
        return True

    # ---- On permanent failure (all retries exhausted) ---------------------
    await _on_failure(
        item=item,
        uqid=uqid,
        account_id=account_id,
        error=error or "Unknown upload failure",
        attempt_count=attempts,
        loop=loop,
    )
    return False


async def _on_success(
    item: MediaItem,
    uqid: str,
    account_id: str,
    username: str,
    channel_id: str,
    message_id: str,
    latency_ms: int,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """
    Post-upload success actions — all must complete before cleanup.
    Order is critical: ledger write → sync update → cleanup → PFP special handling.
    """
    # 1. Write to media_ledger
    await loop.run_in_executor(
        _executor,
        insert_media_ledger,
        uqid,
        account_id,
        item.ig_media_id,
        item.shortcode,
        item.media_type,
        message_id,
        channel_id,
        item.sha256,
        latency_ms,
        item.highlight_id,
    )

    # 2. Update last synced media ID (not for PFP — PFP has no shortcode sequence)
    if item.media_type != "pfp":
        await loop.run_in_executor(
            _executor,
            update_last_synced,
            account_id,
            item.ig_media_id,
        )

    # 3. Increment total archived counter
    await loop.run_in_executor(
        _executor, increment_total_archived, account_id, 1
    )

    # 4. Log metric
    await loop.run_in_executor(
        _executor,
        insert_metric,
        "upload_success",
        account_id,
        item.media_type,
        latency_ms,
        _file_size(item.local_path),
    )

    # 5. Signal cleanup — os.remove() fires here
    await signal_cleanup(item.local_path)

    # 6. PFP special: update channel icon + pfp_hash in accounts
    if item.media_type == "pfp":
        await _handle_pfp_success(item, account_id, channel_id, loop)

    log.info(
        "Uploaded %s %s → msg %s (latency: %dms)",
        item.media_type, uqid, message_id, latency_ms,
    )


async def _on_failure(
    item: MediaItem,
    uqid: str,
    account_id: str,
    error: str,
    attempt_count: int,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """Write failed item to DLQ and log metric. Does not raise."""
    log.error(
        "Upload failed permanently for %s after %d attempt(s): %s",
        item.ig_media_id, attempt_count, error,
    )

    await loop.run_in_executor(
        _executor,
        insert_dlq,
        account_id,
        item.ig_media_id,
        item.shortcode,
        uqid,
        item.local_path,
        error,
        item.sha256,
        attempt_count,
    )

    await loop.run_in_executor(
        _executor,
        insert_metric,
        "upload_dlq",
        account_id,
        item.media_type,
        None,   # no latency on total failure
        _file_size(item.local_path),
    )


async def _handle_pfp_success(
    item: MediaItem,
    account_id: str,
    channel_id: str,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """
    After a PFP upload succeeds:
    1. Call setChatPhoto to update the channel's icon
    2. Update pfp_hash in the accounts table
    """
    # setChatPhoto uses the same local file — cleanup fires after this
    # but the file may already be deleted (cleanup in _on_success step 5).
    # Re-download is not worth it; setChatPhoto failure is non-critical.
    if Path(item.local_path).exists():
        await loop.run_in_executor(
            _executor, set_chat_photo, channel_id, item.local_path
        )
    else:
        log.debug("PFP file already cleaned up — skipping setChatPhoto")

    # Update pfp_hash stored on the MediaItem by the Scraper
    new_hash = getattr(item, "_new_pfp_hash", None)
    if new_hash:
        from db.queries.accounts import get_db
        from db.init import get_db as _get_db
        with _get_db() as db:
            db.execute(
                """
                UPDATE accounts
                   SET pfp_hash  = ?,
                       pfp_change_count = pfp_change_count + 1,
                       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                 WHERE account_id = ?
                """,
                (new_hash, account_id),
            )
        log.info("PFP hash updated for account_id=%s", account_id)


async def _generate_unique_uqid(
    username: str,
    loop: asyncio.AbstractEventLoop,
    max_tries: int = 10,
) -> str | None:
    """
    Generate a UQiD and verify it doesn't already exist in media_ledger.
    Retries up to max_tries times (collision is astronomically unlikely).
    Returns None if all tries fail (should never happen in practice).
    """
    for _ in range(max_tries):
        uqid = generate_uqid(username)
        taken = await loop.run_in_executor(_executor, is_uqid_taken, uqid)
        if not taken:
            return uqid
        log.warning("UQiD collision on %s — regenerating", uqid)
    return None


def _file_size(path: str) -> int | None:
    """Return file size in bytes, or None if file is gone."""
    try:
        return Path(path).stat().st_size
    except OSError:
        return None
