"""
workers/dlq_worker.py

DLQ Worker — auto-retry and manual resolution.

Auto-retry cycle:
  - Runs every 24 hours (configurable via dlq_auto_retry_interval_hours)
  - Fetches all pending DLQ items
  - For each item:
      1. Re-download media from original URL (not stored — item must be
         re-fetched via ig_media_id lookup)
      2. Compute SHA-256 of re-downloaded file
      3. Compare against stored DLQ sha256_checksum:
         - Match  → file confirmed corrupt on Instagram's side
                  → mark abandoned, alert owner
         - Differs → transient corruption, retry upload
      4. If upload succeeds → remove from DLQ, add to media_ledger, alert owner
      5. If upload fails again → update attempt_count, keep pending
         (5-attempt cap is cumulative — once at 5, no more retries)
  - Alert owner when DLQ count crosses configurable threshold

Manual resolution:
  - /dlq retry <uqid>  → immediate single-item retry (outside 24h cycle)
  - /dlq clear <uqid>  → mark abandoned permanently

The DLQ worker is not a loop — it exposes:
  - run_dlq_cycle()           called by Scheduler or APScheduler every 24h
  - retry_dlq_item(uqid)      called by /dlq retry handler
  - abandon_dlq_item(uqid)    called by /dlq clear handler
"""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from core.alerting import alert_dlq_cleared, alert_dlq_abandoned, alert_dlq_threshold
from core.bot_api_client import send_photo, send_video, UploadResult
from core.checksum import compute_file_checksum, verify_file_checksum
from core.config import TMP_DIR
from core.logger import get_logger
from core.retry import retry_upload, MAX_ATTEMPTS
from core.uqid import generate_uqid
from db.init import get_config_int, get_db
from db.queries.media_ledger import (
    get_dlq_count,
    get_dlq_entry,
    get_pending_dlq,
    insert_media_ledger,
    insert_metric,
    is_uqid_taken,
    update_dlq_status,
)
from db.queries.accounts import increment_total_archived, update_last_synced
from workers.cleanup import signal_cleanup

log = get_logger(__name__)

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dlq")

_VIDEO_TYPES = {"video", "reel", "story"}


# ---------------------------------------------------------------------------
# Auto-retry cycle (called every 24h by Scheduler / APScheduler)
# ---------------------------------------------------------------------------

async def run_dlq_cycle() -> dict[str, int]:
    """
    Run one full DLQ auto-retry cycle.

    Returns a summary dict:
      cleared:   items successfully uploaded and removed from DLQ
      abandoned: items confirmed corrupt and permanently abandoned
      failed:    items that failed again (kept pending)
      skipped:   items at attempt cap (no retry attempted)
    """
    pending = get_pending_dlq()
    if not pending:
        log.info("DLQ cycle: no pending items")
        return {"cleared": 0, "abandoned": 0, "failed": 0, "skipped": 0}

    log.info("DLQ cycle: processing %d pending item(s)", len(pending))

    summary = {"cleared": 0, "abandoned": 0, "failed": 0, "skipped": 0}

    for entry in pending:
        try:
            outcome = await _process_dlq_entry(entry)
            summary[outcome] += 1
        except Exception as exc:
            log.error(
                "DLQ cycle: unexpected error processing dlq_id=%s: %s",
                entry.get("dlq_id"), exc,
            )
            summary["failed"] += 1

    log.info(
        "DLQ cycle complete: cleared=%d abandoned=%d failed=%d skipped=%d",
        summary["cleared"], summary["abandoned"],
        summary["failed"], summary["skipped"],
    )

    # Check threshold alert
    await _check_dlq_threshold_alert()

    return summary


async def _process_dlq_entry(entry: dict[str, Any]) -> str:
    """
    Process one DLQ entry through the full retry flow.

    Returns: 'cleared' | 'abandoned' | 'failed' | 'skipped'
    """
    dlq_id      = entry["dlq_id"]
    account_id  = entry["account_id"]
    ig_media_id = entry["ig_media_id"]
    stored_checksum = entry.get("sha256_checksum")
    attempt_count   = entry.get("attempt_count", MAX_ATTEMPTS)
    media_type  = _infer_media_type(entry)
    uqid_stored = entry.get("uqid")

    log.info(
        "DLQ: processing dlq_id=%s ig_media_id=%s attempt_count=%d",
        dlq_id, ig_media_id, attempt_count,
    )

    # Already at cap — skip
    if attempt_count >= MAX_ATTEMPTS:
        log.debug("DLQ: dlq_id=%s at attempt cap — skipping", dlq_id)
        return "skipped"

    # Re-download media to fresh temp file
    local_path = await _redownload_media(entry)
    if local_path is None:
        log.warning("DLQ: could not re-download dlq_id=%s — keeping pending", dlq_id)
        return "failed"

    # Checksum comparison
    new_checksum = await asyncio.get_running_loop().run_in_executor(
        _executor, compute_file_checksum, local_path
    )

    if stored_checksum and new_checksum == stored_checksum:
        # File content identical across two separate downloads → corrupt on IG side
        log.warning(
            "DLQ: checksum match on re-download for dlq_id=%s — "
            "file confirmed corrupt on Instagram. Abandoning.",
            dlq_id,
        )
        _cleanup_temp(local_path)
        update_dlq_status(dlq_id, "abandoned", last_retried=True)
        await _alert_dlq_abandoned(entry)
        return "abandoned"

    # Checksums differ → transient corruption, retry upload
    channel_id = await _get_channel_id(account_id)
    if channel_id is None:
        log.error("DLQ: cannot find channel_id for account_id=%s", account_id)
        _cleanup_temp(local_path)
        return "failed"

    uqid = await _generate_fresh_uqid(uqid_stored or "", account_id)
    if uqid is None:
        _cleanup_temp(local_path)
        return "failed"

    is_video = media_type in _VIDEO_TYPES

    def _do_upload() -> UploadResult:
        if is_video:
            return send_video(channel_id, local_path, uqid)
        return send_photo(channel_id, local_path, uqid)

    async def _async_upload():
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_executor, _do_upload)

    label = f"DLQ retry {dlq_id[:8]} @{ig_media_id[:12]}"
    result, attempts_used, error = await retry_upload(_async_upload, label=label)

    # Update attempt count in DLQ entry
    new_count = attempt_count + attempts_used
    update_dlq_status(dlq_id, "pending", last_retried=True)

    if result and result.ok:
        # Success — write to ledger, remove from DLQ, alert owner
        insert_media_ledger(
            uqid=uqid,
            account_id=account_id,
            ig_media_id=ig_media_id,
            shortcode=entry.get("shortcode"),
            media_type=media_type,
            telegram_message_id=result.message_id,
            telegram_channel_id=channel_id,
            sha256_checksum=new_checksum,
            upload_latency_ms=result.latency_ms,
        )
        increment_total_archived(account_id, 1)
        update_dlq_status(dlq_id, "abandoned", last_retried=True)  # "resolved" via abandoned+cleared
        await signal_cleanup(local_path)
        await _alert_dlq_cleared(entry, uqid)
        insert_metric(
            event_type="dlq_cleared",
            account_id=account_id,
            media_type=media_type,
            upload_latency_ms=result.latency_ms,
        )
        log.info("DLQ: cleared dlq_id=%s → uqid=%s", dlq_id, uqid)
        return "cleared"

    else:
        # Failed again — keep pending, update count
        _cleanup_temp(local_path)
        insert_metric(
            event_type="upload_failure",
            account_id=account_id,
            media_type=media_type,
            detail=f"DLQ retry failed: {error}",
        )
        log.warning(
            "DLQ: retry failed for dlq_id=%s after %d more attempt(s): %s",
            dlq_id, attempts_used, error,
        )
        return "failed"


# ---------------------------------------------------------------------------
# Manual resolution — /dlq retry and /dlq clear
# ---------------------------------------------------------------------------

async def retry_dlq_item(uqid_or_dlq_id: str) -> dict[str, Any]:
    """
    Manually retry a single DLQ item by uqid or dlq_id.
    Returns a result dict for the bot handler to format.

    Result keys: success (bool), message (str), uqid (str | None)
    """
    # Look up by uqid first, then dlq_id
    entry = _find_dlq_entry(uqid_or_dlq_id)
    if entry is None:
        return {
            "success": False,
            "message": f"No pending DLQ item found for '{uqid_or_dlq_id}'.",
            "uqid": None,
        }

    if entry.get("status") == "abandoned":
        return {
            "success": False,
            "message": (
                f"DLQ item {uqid_or_dlq_id} is already abandoned. "
                "Use /dlq to view active pending items."
            ),
            "uqid": entry.get("uqid"),
        }

    log.info("DLQ manual retry: %s", entry["dlq_id"])
    outcome = await _process_dlq_entry(entry)

    if outcome == "cleared":
        return {
            "success": True,
            "message": f"Successfully retried and uploaded. UQiD: {entry.get('uqid', 'N/A')}",
            "uqid": entry.get("uqid"),
        }
    elif outcome == "abandoned":
        return {
            "success": False,
            "message": "File confirmed corrupt on Instagram's side. Item abandoned.",
            "uqid": entry.get("uqid"),
        }
    else:
        return {
            "success": False,
            "message": f"Retry failed. Item remains in DLQ for next auto-retry cycle. Reason: {outcome}",
            "uqid": entry.get("uqid"),
        }


async def abandon_dlq_item(uqid_or_dlq_id: str) -> dict[str, Any]:
    """
    Permanently abandon a DLQ item. Marks it as 'abandoned' in DB.
    The item is never retried again.

    Returns a result dict for the bot handler to format.
    """
    entry = _find_dlq_entry(uqid_or_dlq_id)
    if entry is None:
        return {
            "success": False,
            "message": f"No DLQ item found for '{uqid_or_dlq_id}'.",
        }

    if entry.get("status") == "abandoned":
        return {
            "success": False,
            "message": f"Item '{uqid_or_dlq_id}' is already abandoned.",
        }

    update_dlq_status(entry["dlq_id"], "abandoned")
    insert_metric(
        event_type="dlq_abandoned",
        account_id=entry.get("account_id"),
        detail=f"Manually abandoned: {uqid_or_dlq_id}",
    )
    log.info("DLQ: manually abandoned dlq_id=%s", entry["dlq_id"])

    return {
        "success": True,
        "message": (
            f"DLQ item abandoned permanently.\n"
            f"UQiD    : {entry.get('uqid', 'N/A')}\n"
            f"Media ID: {entry.get('ig_media_id', 'N/A')}"
        ),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _find_dlq_entry(ref: str) -> dict[str, Any] | None:
    """
    Look up a DLQ entry by either its uqid or dlq_id.
    Returns None if not found.
    """
    # Try dlq_id first (UUID format)
    entry = get_dlq_entry(ref)
    if entry:
        return entry
    # Try uqid
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM dlq WHERE uqid = ?", (ref,)
        ).fetchone()
    return dict(row) if row else None


async def _redownload_media(entry: dict[str, Any]) -> str | None:
    """
    Attempt to re-download the media for a DLQ entry.
    Returns the local temp file path on success, None on failure.

    We first check if the original local_path still exists. If not,
    we re-fetch the public post content via Instaloader using the media ID,
    retrieve the CDN URL, and download it cleanly to a fresh temp file.
    """
    local_path = entry.get("local_path")
    if local_path and Path(local_path).exists():
        log.debug("DLQ re-download: original file still present at %s", local_path)
        return local_path

    ig_media_id = entry.get("ig_media_id")
    if not ig_media_id:
        log.error("DLQ: No ig_media_id for dlq_id=%s — cannot re-download", entry.get("dlq_id"))
        return None

    log.info("DLQ: original file not available. Fetching fresh CDN URL from Instagram for media_id=%s", ig_media_id)
    try:
        from core.instaloader_client import get_loader
        import instaloader
        from workers.scraper import _download_url
        
        loader = get_loader()
        
        # Load post using Instaloader context and the numeric media ID
        post = await asyncio.get_running_loop().run_in_executor(
            _executor,
            instaloader.Post.from_mediaid,
            loader.context,
            int(ig_media_id),
        )
        
        # Retrieve the best URL available
        url = post.video_url if post.is_video else post.url
        if not url:
            log.error("DLQ: Retrieved post but found no media URL for media_id=%s", ig_media_id)
            return None
            
        ext = "mp4" if post.is_video else "jpg"
        uqid = entry.get("uqid") or "dlq_retry"
        new_path = Path(TMP_DIR) / f"{uqid}.{ext}"
        
        # Ensure TMP_DIR exists
        new_path.parent.mkdir(parents=True, exist_ok=True)
        
        log.debug("DLQ: Downloading fresh media to %s", new_path)
        
        await asyncio.get_running_loop().run_in_executor(
            _executor,
            _download_url,
            url,
            str(new_path),
        )
        
        log.info("DLQ: Successfully re-downloaded media %s to %s", ig_media_id, new_path)
        return str(new_path)
    except Exception as exc:
        log.error("DLQ: Failed to re-fetch and download media %s: %s", ig_media_id, exc)
        return None


async def _get_channel_id(account_id: str) -> str | None:
    """Look up the Telegram channel ID for an account."""
    with get_db() as db:
        row = db.execute(
            """
            SELECT e.telegram_channel_id
              FROM entities e
              JOIN accounts a ON a.entity_id = e.entity_id
             WHERE a.account_id = ?
            """,
            (account_id,),
        ).fetchone()
    return row["telegram_channel_id"] if row else None


async def _generate_fresh_uqid(original_uqid: str, account_id: str) -> str | None:
    """
    Generate a new UQiD for the retry. Attempts up to 10 times.
    Extracts username from account_id via DB lookup.
    """
    with get_db() as db:
        row = db.execute(
            "SELECT ig_username FROM accounts WHERE account_id = ?",
            (account_id,),
        ).fetchone()
    if not row:
        return None

    username = row["ig_username"]
    for _ in range(10):
        uqid = generate_uqid(username)
        if not is_uqid_taken(uqid):
            return uqid
    return None


def _infer_media_type(entry: dict[str, Any]) -> str:
    """
    Infer media_type from DLQ entry. Falls back to 'photo' if unknown.
    The DLQ doesn't store media_type directly (stored in media_ledger).
    We check local_path extension as a heuristic.
    """
    local_path = entry.get("local_path") or entry.get("uqid") or ""
    if local_path.endswith(".mp4") or local_path.endswith(".mov"):
        return "video"
    return "photo"


def _cleanup_temp(local_path: str) -> None:
    """Remove a temp file, ignoring errors."""
    try:
        if local_path and Path(local_path).exists():
            os.remove(local_path)
    except OSError:
        pass


async def _check_dlq_threshold_alert() -> None:
    """Send Telegram alert if DLQ count exceeds configured threshold."""
    threshold = get_config_int("dlq_alert_threshold", fallback=10)
    count = get_dlq_count("pending")
    if count >= threshold:
        log.warning(
            "DLQ threshold alert: %d pending items (threshold: %d)",
            count, threshold,
        )
        await alert_dlq_threshold(count, threshold)


async def _alert_dlq_cleared(entry: dict[str, Any], uqid: str) -> None:
    """Notify owner when a DLQ item is resolved."""
    log.info(
        "DLQ cleared: dlq_id=%s uqid=%s ig_media_id=%s",
        entry.get("dlq_id"), uqid, entry.get("ig_media_id"),
    )
    username = await _get_username(entry.get("account_id"))
    await alert_dlq_cleared(uqid, username)


async def _alert_dlq_abandoned(entry: dict[str, Any]) -> None:
    """Notify owner when a DLQ item is auto-abandoned (corrupt file)."""
    log.warning(
        "DLQ abandoned (corrupt): dlq_id=%s ig_media_id=%s",
        entry.get("dlq_id"), entry.get("ig_media_id"),
    )
    await alert_dlq_abandoned(
        uqid=entry.get("uqid", "unknown"),
        ig_media_id=entry.get("ig_media_id", "unknown"),
    )


async def _get_username(account_id: str | None) -> str:
    """Look up ig_username for an account_id."""
    if not account_id:
        return "unknown"
    with get_db() as db:
        row = db.execute(
            "SELECT ig_username FROM accounts WHERE account_id = ?",
            (account_id,),
        ).fetchone()
    return row["ig_username"] if row else "unknown"
