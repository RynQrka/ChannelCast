"""
workers/scraper.py

Scraper Worker — the Extractor.

Entry point: scrape_account(account, eligible_types)
Called by the Scheduler as scrape_fn(account, eligible_types).
Returns {content_type: [MediaItem, ...]} — the Scheduler handles timing.

Responsibilities:
  1. Session health check before every scrape cycle
  2. Load the instaloader Profile for the target account
  3. For each eligible content type: fetch new items (delta or bootstrap)
  4. PFP hash check — detect and return PFP MediaItem if changed
  5. Download each MediaItem to /tmp/<uqid>.ext
  6. Compute SHA-256 checksum on downloaded file
  7. Return populated MediaItem list to caller (Scheduler → Upload Worker)

Human-like behaviour:
  - Jitter between item downloads during bootstrap (from bootstrap_lane)
  - No predictable intervals — all sleeps randomised
  - Rate limit signals bubble up as RateLimitSignal
  - Session expiry bubbles up as SessionExpiredSignal
  - Account gone private/deleted → entity status updated + SessionExpiredSignal NOT raised

The Scraper does NOT upload. It stops at: local file + checksum ready.
"""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import instaloader

from core.checksum import compute_file_checksum
from core.config import TMP_DIR
from core.instaloader_client import check_session_health, get_loader, SessionExpiredError
from core.logger import get_logger
from core.media_types import MediaItem, fetch_highlights, fetch_pfp, fetch_posts, fetch_reels
from core.rate_limit import classify_exception
from core.uqid import generate_uqid
from workers.scheduler import RateLimitSignal, SessionExpiredSignal
from core.alerting import alert_account_status_change
from db.queries.lifecycle import set_entity_status

log = get_logger(__name__)

# Thread pool for blocking instaloader I/O
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="scraper")


async def scrape_account(
    account: dict[str, Any],
    eligible_types: list[str],
) -> dict[str, list[MediaItem]]:
    """
    Main scrape entry point — called by Scheduler as scrape_fn.

    Args:
        account:        Account dict from DB (all fields from accounts + entities join)
        eligible_types: List of content types to scrape this cycle

    Returns:
        Dict mapping content_type → list of downloaded MediaItems.
        Each MediaItem has local_path and sha256 populated.

    Raises:
        RateLimitSignal:      On Instagram 429 or rate-limit pattern
        SessionExpiredSignal: On session expiry or re-auth required
    """
    username = account["ig_username"]
    loop = asyncio.get_running_loop()

    # 1. Session health check (blocking — run in thread pool)
    try:
        await loop.run_in_executor(_executor, check_session_health)
    except SessionExpiredError as exc:
        log.error("Session expired before scraping @%s: %s", username, exc)
        raise SessionExpiredSignal(str(exc)) from exc

    # 2. Load profile (blocking)
    try:
        profile = await loop.run_in_executor(
            _executor, _load_profile, username
        )
    except RateLimitSignal:
        raise
    except SessionExpiredSignal:
        raise
    except _AccountGoneError as exc:
        await _handle_account_gone(account, str(exc))
        return {ct: [] for ct in eligible_types}
    except Exception as exc:
        log.error("Failed to load profile for @%s: %s", username, exc)
        return {ct: [] for ct in eligible_types}

    # 3. Fetch per content type
    results: dict[str, list[MediaItem]] = {}
    last_synced = account.get("last_synced_ig_media_id")
    loader = get_loader()

    for ct in eligible_types:
        if ct == "posts":
            raw_items = await loop.run_in_executor(
                _executor, fetch_posts, profile, account, last_synced
            )
        elif ct == "reels":
            raw_items = await loop.run_in_executor(
                _executor, fetch_reels, profile, account, last_synced
            )
        elif ct == "highlights":
            raw_items = await loop.run_in_executor(
                _executor, fetch_highlights, profile, account, loader
            )
        elif ct == "pfp":
            pfp_item, new_hash = await loop.run_in_executor(
                _executor, fetch_pfp, profile, account
            )
            raw_items = [pfp_item] if pfp_item else []
            if pfp_item:
                # Store new hash — caller (Upload Worker) will update DB after upload
                pfp_item.account_id = account.get("account_id", "")
                pfp_item._new_pfp_hash = new_hash  # type: ignore[attr-defined]
        elif ct == "stories":
            # Stories via Highlights only — no separate story fetch
            raw_items = []
        else:
            raw_items = []

        # 4. Download each item
        downloaded: list[MediaItem] = []
        for item in raw_items:
            try:
                item = await _download_item(item, account["ig_username"], loop)
                downloaded.append(item)
            except Exception as exc:
                log.error(
                    "Download failed for %s (account @%s): %s",
                    item.ig_media_id, username, exc,
                )
                # Continue with other items — don't let one failure block the batch

        results[ct] = downloaded

    total = sum(len(v) for v in results.values())
    log.info(
        "Scrape complete for @%s: %d item(s) across %s",
        username, total, ", ".join(eligible_types),
    )
    return results


async def _download_item(
    item: MediaItem,
    username: str,
    loop: asyncio.AbstractEventLoop,
) -> MediaItem:
    """
    Download a single MediaItem to /tmp/channelcast/<uqid>.ext.
    Computes SHA-256 checksum after download.
    Populates item.local_path and item.sha256.
    """
    ext = "mp4" if item.is_video else "jpg"
    uqid = generate_uqid(username)
    local_path = Path(TMP_DIR) / f"{uqid}.{ext}"

    log.debug("Downloading %s → %s", item.ig_media_id, local_path.name)

    await loop.run_in_executor(
        _executor,
        _download_url,
        item.url,
        str(local_path),
    )

    checksum = await loop.run_in_executor(
        _executor,
        compute_file_checksum,
        str(local_path),
    )

    item.local_path = str(local_path)
    item.sha256 = checksum

    log.debug(
        "Downloaded %s → %s (%.1f KB, sha256: %s...)",
        item.ig_media_id,
        local_path.name,
        local_path.stat().st_size / 1024,
        checksum[:8],
    )
    return item


def _download_url(url: str, dest: str) -> None:
    """
    Download a URL to a local file path using httpx.
    Streaming download — never loads entire file into memory.
    """
    import httpx
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=65536):
                fh.write(chunk)


def _load_profile(username: str) -> instaloader.Profile:
    """
    Load an instaloader Profile. Raises typed exceptions on failure.
    All instaloader errors classified and re-raised appropriately.
    """
    loader = get_loader()
    try:
        return instaloader.Profile.from_username(loader.context, username)
    except Exception as exc:
        classification = classify_exception(exc)
        if classification == "rate_limit":
            raise RateLimitSignal(str(exc)) from exc
        if classification == "session_expired":
            raise SessionExpiredSignal(str(exc)) from exc
        if classification in ("private", "not_found"):
            raise _AccountGoneError(classification, str(exc)) from exc
        # Unknown — log and re-raise as generic
        log.error("Unknown instaloader error for @%s: %s", username, exc)
        raise


async def _handle_account_gone(account: dict[str, Any], detail: str) -> None:
    """
    Handle an account that has gone private, been deleted, or is unavailable.
    Updates entity status in DB and logs. Does NOT raise — Scheduler moves on.
    """
    username = account["ig_username"]
    new_status = "private" if "private" in detail else "unavailable"

    log.warning(
        "Account @%s is now %s — marking in DB. Detail: %s",
        username, new_status, detail,
    )

    set_entity_status(username, new_status)

    old_status = account.get("status", "active")
    await alert_account_status_change(username, old_status, new_status)


class _AccountGoneError(Exception):
    """Internal — account is private, deleted, or unavailable."""
    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")
