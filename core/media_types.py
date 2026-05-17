"""
core/media_types.py

Per-content-type fetch logic for the Scraper Worker.

Each function takes a loaded instaloader Profile and returns a list of
MediaItem dataclasses representing individual media files to be downloaded.

Carousel/album decomposition happens here — each sidecar node becomes its
own MediaItem with its own download path and media_type.

Dedup check (ig_media_id in media_ledger) is performed here before any
download is attempted — we never download what we already have.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import instaloader

from core.logger import get_logger

log = get_logger(__name__)


@dataclass
class MediaItem:
    """
    Represents a single downloadable media item extracted from Instagram.

    One MediaItem = one Telegram message = one media_ledger record.
    Carousels are decomposed into multiple MediaItems before this stage.
    """
    ig_media_id: str               # Instagram's stable media ID (dedup key)
    shortcode: str                 # Post shortcode (may be empty for stories)
    media_type: str                # photo | video | reel | highlight | story | pfp
    is_video: bool
    url: str                       # Direct URL to download from
    highlight_id: str | None = None  # Only set for highlight items
    account_id: str = ""           # Filled by caller before DB write
    local_path: str = ""           # Filled after download
    sha256: str = ""               # Filled after download


def _is_already_archived(ig_media_id: str, account_id: str) -> bool:
    """
    Check the media_ledger for this ig_media_id + account_id pair.
    Returns True if already uploaded — skip download entirely.
    """
    from db.init import get_db
    with get_db() as db:
        row = db.execute(
            "SELECT uqid FROM media_ledger WHERE ig_media_id = ? AND account_id = ?",
            (ig_media_id, account_id),
        ).fetchone()
    return row is not None


def fetch_posts(
    profile: instaloader.Profile,
    account: dict[str, Any],
    last_synced_id: str | None,
) -> list[MediaItem]:
    """
    Fetch new posts (photos and non-reel videos) since last_synced_id.

    Delta mode: stops iteration when it hits an already-seen media_id.
    Bootstrap mode (last_synced_id=None): fetches all posts.

    Carousels are decomposed here — each sidecar node becomes a separate MediaItem.
    Reels are excluded (handled by fetch_reels).
    """
    account_id = account.get("account_id", "")
    items: list[MediaItem] = []

    try:
        for post in profile.get_posts():
            media_id = str(post.mediaid)

            # Delta stop: we've reached already-seen content
            if last_synced_id and media_id == last_synced_id:
                log.debug("Posts: reached last synced ID %s for @%s", media_id, profile.username)
                break

            # Skip reels (typename GraphVideo with is_video=True but part of reel flow)
            if post.typename == "GraphVideo" and _looks_like_reel(post):
                continue

            # Carousel decomposition
            if post.typename == "GraphSidecar":
                nodes = list(post.get_sidecar_nodes())
                for node in nodes:
                    node_id = str(node.mediaid) if hasattr(node, "mediaid") else f"{media_id}_node"
                    if _is_already_archived(node_id, account_id):
                        continue
                    url = node.video_url if node.is_video else node.display_url
                    items.append(MediaItem(
                        ig_media_id=node_id,
                        shortcode=post.shortcode,
                        media_type="video" if node.is_video else "photo",
                        is_video=node.is_video,
                        url=url,
                        account_id=account_id,
                    ))
            else:
                if _is_already_archived(media_id, account_id):
                    continue
                url = post.video_url if post.is_video else post.url
                items.append(MediaItem(
                    ig_media_id=media_id,
                    shortcode=post.shortcode,
                    media_type="video" if post.is_video else "photo",
                    is_video=post.is_video,
                    url=url,
                    account_id=account_id,
                ))

    except instaloader.exceptions.ConnectionException as exc:
        from core.rate_limit import is_rate_limit_exception
        if is_rate_limit_exception(exc):
            from workers.scheduler import RateLimitSignal
            raise RateLimitSignal(str(exc)) from exc
        log.error("Connection error fetching posts for @%s: %s", profile.username, exc)

    log.info("Posts: found %d new item(s) for @%s", len(items), profile.username)
    return items


def fetch_reels(
    profile: instaloader.Profile,
    account: dict[str, Any],
    last_synced_id: str | None,
) -> list[MediaItem]:
    """
    Fetch new Reels for the account.
    Uses profile.get_reels() which instaloader exposes separately.
    """
    account_id = account.get("account_id", "")
    items: list[MediaItem] = []

    try:
        for post in profile.get_reels():
            media_id = str(post.mediaid)
            if last_synced_id and media_id == last_synced_id:
                break
            if _is_already_archived(media_id, account_id):
                continue
            if not post.is_video or not post.video_url:
                continue
            items.append(MediaItem(
                ig_media_id=media_id,
                shortcode=post.shortcode,
                media_type="reel",
                is_video=True,
                url=post.video_url,
                account_id=account_id,
            ))
    except instaloader.exceptions.ConnectionException as exc:
        from core.rate_limit import is_rate_limit_exception
        if is_rate_limit_exception(exc):
            from workers.scheduler import RateLimitSignal
            raise RateLimitSignal(str(exc)) from exc
        log.error("Connection error fetching reels for @%s: %s", profile.username, exc)

    log.info("Reels: found %d new item(s) for @%s", len(items), profile.username)
    return items


def fetch_highlights(
    profile: instaloader.Profile,
    account: dict[str, Any],
    loader: instaloader.Instaloader,
) -> list[MediaItem]:
    """
    Incremental highlight sync: only fetch Story nodes not already in media_ledger.

    Tracks at the individual Story node level (highlight_id + ig_media_id).
    Never re-fetches the entire highlight collection — only new nodes.
    """
    account_id = account.get("account_id", "")
    items: list[MediaItem] = []

    try:
        for highlight in loader.get_highlights(profile):
            highlight_id = str(highlight.unique_id)
            try:
                for item in highlight.get_items():
                    media_id = str(item.mediaid)
                    if _is_already_archived(media_id, account_id):
                        continue
                    url = item.video_url if item.is_video else item.url
                    items.append(MediaItem(
                        ig_media_id=media_id,
                        shortcode=item.shortcode if hasattr(item, "shortcode") else "",
                        media_type="highlight",
                        is_video=item.is_video,
                        url=url,
                        highlight_id=highlight_id,
                        account_id=account_id,
                    ))
            except Exception as exc:
                log.warning(
                    "Error fetching items for highlight %s of @%s: %s",
                    highlight_id, profile.username, exc,
                )
                continue

    except instaloader.exceptions.ConnectionException as exc:
        from core.rate_limit import is_rate_limit_exception
        if is_rate_limit_exception(exc):
            from workers.scheduler import RateLimitSignal
            raise RateLimitSignal(str(exc)) from exc
        log.error("Connection error fetching highlights for @%s: %s", profile.username, exc)
    except Exception as exc:
        log.error("Unexpected error fetching highlights for @%s: %s", profile.username, exc)

    log.info("Highlights: found %d new item(s) for @%s", len(items), profile.username)
    return items


def fetch_pfp(
    profile: instaloader.Profile,
    account: dict[str, Any],
) -> tuple[MediaItem | None, str]:
    """
    Check if the profile picture has changed. Return (MediaItem, new_hash) if changed,
    (None, current_hash) if unchanged.

    Uses SHA-256 hash of the PFP URL as a lightweight change detector
    (not the actual image content — URL changes when Instagram rotates CDN).
    """
    import hashlib
    account_id = account.get("account_id", "")
    stored_hash = account.get("pfp_hash")

    pfp_url = profile.profile_pic_url
    url_hash = hashlib.sha256(pfp_url.encode()).hexdigest()

    if stored_hash and stored_hash == url_hash:
        log.debug("PFP unchanged for @%s", profile.username)
        return None, url_hash

    log.info("PFP changed for @%s", profile.username)

    # Use profile ID as stable media_id for PFP entries
    media_id = f"pfp_{profile.userid}"

    item = MediaItem(
        ig_media_id=media_id,
        shortcode="",
        media_type="pfp",
        is_video=False,
        url=pfp_url,
        account_id=account_id,
    )
    return item, url_hash


def _looks_like_reel(post: instaloader.Post) -> bool:
    """
    Heuristic: a video post is a Reel if it has a product_type of 'clips'
    or if the shortcode starts with certain patterns. Instaloader does not
    expose a direct is_reel flag on older API versions.
    """
    try:
        # Newer instaloader versions expose product_type
        return getattr(post, "product_type", "") == "clips"
    except Exception:
        return False
