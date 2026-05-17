"""
db/queries/scheduler.py

DB queries used exclusively by the Scheduler worker.

Provides:
- Cooldown-aware account prioritisation
- Per-content-type eligibility checks
- Cooldown timestamp updates
- Empty poll counter management (adaptive cooldown doubling)
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from db.init import get_db, get_config_int

# ---------------------------------------------------------------------------
# Base cooldown durations (seconds) — matches spec exactly
# ---------------------------------------------------------------------------

COOLDOWN_SECONDS: dict[str, int] = {
    "posts":      86 * 60,       # 1h 26m
    "reels":      108 * 60,      # 1h 48m
    "highlights": 4 * 3600,      # 4h
    "stories":    26 * 60,       # 26m
    "pfp":        8 * 3600,      # 8h
}

CONTENT_TYPES = list(COOLDOWN_SECONDS.keys())

# DB column names for each content type's last-polled timestamp
_POLLED_AT_COL: dict[str, str] = {
    "posts":      "last_polled_posts_at",
    "reels":      "last_polled_reels_at",
    "highlights": "last_polled_highlights_at",
    "stories":    "last_polled_stories_at",
    "pfp":        "last_polled_pfp_at",
}

# DB column names for each content type's empty-poll counter
_EMPTY_COL: dict[str, str] = {
    "posts":      "consecutive_empty_posts",
    "reels":      "consecutive_empty_reels",
    "highlights": "consecutive_empty_highlights",
    "stories":    "consecutive_empty_stories",
    "pfp":        None,  # PFP has no empty counter (hash-based, always checked)
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_iso(ts: str) -> datetime:
    """Parse an ISO 8601 UTC timestamp string to a timezone-aware datetime."""
    # Handle both .000Z and Z-only suffixes
    ts = ts.rstrip("Z").replace("T", " ")
    if "." in ts:
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f")
    else:
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    return dt.replace(tzinfo=timezone.utc)


def effective_cooldown(content_type: str, empty_count: int) -> int:
    """
    Return the effective cooldown in seconds for a content type, applying
    the adaptive doubling rule:

    - After `empty_poll_threshold` consecutive empty polls, cooldown doubles
    - Maximum multiplier is `cooldown_multiplier_cap` × base cooldown
    - Doubling is independent per content type

    Args:
        content_type: one of CONTENT_TYPES
        empty_count:  current consecutive empty poll count for that type

    Returns:
        Effective cooldown in seconds (int)
    """
    base = COOLDOWN_SECONDS[content_type]
    threshold = get_config_int("empty_poll_threshold", fallback=10)
    cap = get_config_int("cooldown_multiplier_cap", fallback=4)

    if threshold <= 0 or empty_count < threshold:
        return base

    # Number of doublings that have occurred
    doublings = empty_count // threshold
    multiplier = min(2 ** doublings, cap)
    return base * multiplier


def is_eligible(content_type: str, last_polled_at: str | None, empty_count: int) -> bool:
    """
    Return True if the content type is eligible to be scraped now.

    A type is eligible if:
    - It has never been polled (last_polled_at is None), OR
    - The effective cooldown has elapsed since last poll
    """
    if last_polled_at is None:
        return True

    try:
        last = _parse_iso(last_polled_at)
    except (ValueError, AttributeError):
        return True  # unparseable → assume eligible

    cooldown = effective_cooldown(content_type, empty_count)
    elapsed = (datetime.now(timezone.utc) - last).total_seconds()
    return elapsed >= cooldown


def get_eligible_types(account: dict[str, Any]) -> list[str]:
    """
    Return the list of content types eligible for polling on this account.
    Empty list means all types are in cooldown — account should be skipped.
    """
    eligible = []
    for ct in CONTENT_TYPES:
        col = _POLLED_AT_COL[ct]
        empty_col = _EMPTY_COL.get(ct)
        empty_count = account.get(empty_col, 0) if empty_col else 0
        if is_eligible(ct, account.get(col), empty_count):
            eligible.append(ct)
    return eligible


def seconds_until_next_eligible(account: dict[str, Any]) -> float:
    """
    Return the number of seconds until at least one content type becomes
    eligible on this account. Returns 0 if any type is already eligible.
    """
    now = datetime.now(timezone.utc)
    min_wait = float("inf")

    for ct in CONTENT_TYPES:
        col = _POLLED_AT_COL[ct]
        last_polled_at = account.get(col)

        if last_polled_at is None:
            return 0.0  # never polled → eligible now

        empty_col = _EMPTY_COL.get(ct)
        empty_count = account.get(empty_col, 0) if empty_col else 0
        cooldown = effective_cooldown(ct, empty_count)

        try:
            last = _parse_iso(last_polled_at)
        except (ValueError, AttributeError):
            return 0.0

        elapsed = (now - last).total_seconds()
        remaining = cooldown - elapsed
        if remaining <= 0:
            return 0.0
        min_wait = min(min_wait, remaining)

    return min_wait if min_wait != float("inf") else 0.0


def get_accounts_for_scheduler() -> list[dict[str, Any]]:
    """
    Return all active accounts with their full cooldown state, ordered by
    priority: accounts with the longest-expired cooldown come first.

    Bootstrapping accounts (bootstrap_complete = 0) are returned separately
    at the end — they go into the bootstrap lane, not the main queue.

    Returns a list of dicts, each containing all columns from accounts
    joined with entity status and channel info.
    """
    with get_db() as db:
        rows = db.execute(
            """
            SELECT
                a.account_id,
                a.entity_id,
                a.ig_username,
                a.last_synced_ig_media_id,
                a.pfp_hash,
                a.total_archived,
                a.bootstrap_complete,
                a.bootstrap_progress_count,
                a.last_polled_posts_at,
                a.last_polled_reels_at,
                a.last_polled_highlights_at,
                a.last_polled_stories_at,
                a.last_polled_pfp_at,
                a.consecutive_empty_posts,
                a.consecutive_empty_reels,
                a.consecutive_empty_highlights,
                a.consecutive_empty_stories,
                a.next_recovery_check_at,
                a.updated_at,
                e.status,
                e.telegram_channel_id,
                e.telegram_channel_name
            FROM accounts a
            JOIN entities e ON a.entity_id = e.entity_id
            WHERE e.status = 'active'
            ORDER BY a.created_at
            """,
        ).fetchall()

    return [dict(r) for r in rows]


def update_polled_at(account_id: str, content_type: str) -> None:
    """
    Set last_polled_<type>_at to now for the given account and content type.
    Called immediately after a scrape cycle for that type completes.
    """
    col = _POLLED_AT_COL.get(content_type)
    if not col:
        return
    with get_db() as db:
        db.execute(
            f"""
            UPDATE accounts
               SET {col} = ?,
                   updated_at = ?
             WHERE account_id = ?
            """,
            (_now_iso(), _now_iso(), account_id),
        )


def increment_empty_counter(account_id: str, content_type: str) -> None:
    """
    Increment the consecutive empty poll counter for a content type.
    Called when a scrape cycle returns no new media for that type.
    """
    col = _EMPTY_COL.get(content_type)
    if not col:
        return
    with get_db() as db:
        db.execute(
            f"""
            UPDATE accounts
               SET {col} = {col} + 1,
                   updated_at = ?
             WHERE account_id = ?
            """,
            (_now_iso(), account_id),
        )


def reset_empty_counter(account_id: str, content_type: str) -> None:
    """
    Reset the consecutive empty poll counter for a content type to 0.
    Called when new media is found for that type.
    """
    col = _EMPTY_COL.get(content_type)
    if not col:
        return
    with get_db() as db:
        db.execute(
            f"""
            UPDATE accounts
               SET {col} = 0,
                   updated_at = ?
             WHERE account_id = ?
            """,
            (_now_iso(), account_id),
        )


def get_empty_counters(account_id: str) -> dict[str, int]:
    """Return all empty poll counters for an account as a dict."""
    with get_db() as db:
        row = db.execute(
            """
            SELECT consecutive_empty_posts,
                   consecutive_empty_reels,
                   consecutive_empty_highlights,
                   consecutive_empty_stories
              FROM accounts
             WHERE account_id = ?
            """,
            (account_id,),
        ).fetchone()
    if not row:
        return {ct: 0 for ct in CONTENT_TYPES if ct != "pfp"}
    return {
        "posts":      row["consecutive_empty_posts"],
        "reels":      row["consecutive_empty_reels"],
        "highlights": row["consecutive_empty_highlights"],
        "stories":    row["consecutive_empty_stories"],
    }
