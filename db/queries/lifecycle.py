"""
db/queries/lifecycle.py

Cross-table queries that join entities + accounts together.
Used by /remove, /pause, /resume, /list handlers to get full account
state in a single call rather than two separate queries.

These queries treat ig_username as the user-facing key — the same way
commands refer to accounts.
"""

from __future__ import annotations

from typing import Any

from db.init import get_db


def get_full_account(username: str) -> dict[str, Any] | None:
    """
    Return a merged dict of entity + account fields for the given username.

    Joins entities and accounts on entity_id. Returns None if not found.

    Returned dict contains all columns from both tables. On key collision
    (both tables have 'ig_username', 'created_at', 'updated_at'), the
    accounts table value wins — it is more granular (sync state vs
    provisioning state).
    """
    with get_db() as db:
        row = db.execute(
            """
            SELECT
                e.entity_id,
                e.group_id,
                e.ig_username,
                e.ig_username_clean,
                e.telegram_channel_id,
                e.telegram_channel_name,
                e.status,
                e.created_at         AS entity_created_at,
                e.updated_at         AS entity_updated_at,

                a.account_id,
                a.last_synced_ig_media_id,
                a.pfp_hash,
                a.pfp_change_count,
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
                a.created_at         AS account_created_at,
                a.updated_at         AS account_updated_at
            FROM entities e
            LEFT JOIN accounts a ON a.entity_id = e.entity_id
            WHERE e.ig_username = ?
            """,
            (username.lower(),),
        ).fetchone()

    if row is None:
        return None

    result = dict(row)

    # Promote the most useful timestamps to top-level names for formatter
    result["updated_at"] = result.get("entity_updated_at")
    result["created_at"] = result.get("entity_created_at")

    return result


def get_all_full_accounts(status: str | None = None) -> list[dict[str, Any]]:
    """
    Return merged entity + account dicts for all accounts.
    Optionally filter by entity status.

    Ordered by entity creation time (oldest first).
    """
    with get_db() as db:
        if status:
            rows = db.execute(
                """
                SELECT
                    e.entity_id,
                    e.group_id,
                    e.ig_username,
                    e.ig_username_clean,
                    e.telegram_channel_id,
                    e.telegram_channel_name,
                    e.status,
                    e.created_at         AS entity_created_at,
                    e.updated_at         AS entity_updated_at,

                    a.account_id,
                    a.last_synced_ig_media_id,
                    a.pfp_hash,
                    a.pfp_change_count,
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
                    a.created_at         AS account_created_at,
                    a.updated_at         AS account_updated_at
                FROM entities e
                LEFT JOIN accounts a ON a.entity_id = e.entity_id
                WHERE e.status = ?
                ORDER BY e.created_at
                """,
                (status,),
            ).fetchall()
        else:
            rows = db.execute(
                """
                SELECT
                    e.entity_id,
                    e.group_id,
                    e.ig_username,
                    e.ig_username_clean,
                    e.telegram_channel_id,
                    e.telegram_channel_name,
                    e.status,
                    e.created_at         AS entity_created_at,
                    e.updated_at         AS entity_updated_at,

                    a.account_id,
                    a.last_synced_ig_media_id,
                    a.pfp_hash,
                    a.pfp_change_count,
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
                    a.created_at         AS account_created_at,
                    a.updated_at         AS account_updated_at
                FROM entities e
                LEFT JOIN accounts a ON a.entity_id = e.entity_id
                ORDER BY e.created_at
                """,
            ).fetchall()

    result = []
    for row in rows:
        d = dict(row)
        d["updated_at"] = d.get("entity_updated_at")
        d["created_at"] = d.get("entity_created_at")
        result.append(d)
    return result


def set_entity_status(username: str, new_status: str) -> bool:
    """
    Update the status of an entity by username.

    Returns True if a row was updated, False if the username was not found.

    Valid statuses: active | paused | inactive | private | unavailable | deleted
    """
    with get_db() as db:
        cursor = db.execute(
            """
            UPDATE entities
               SET status     = ?,
                   updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
             WHERE ig_username = ?
            """,
            (new_status, username.lower()),
        )
    return cursor.rowcount > 0


def count_by_status() -> dict[str, int]:
    """
    Return a dict of status → count for all entities.
    Used by /stats for the account breakdown panel.
    """
    with get_db() as db:
        rows = db.execute(
            """
            SELECT status, COUNT(*) AS cnt
              FROM entities
             GROUP BY status
            """
        ).fetchall()
    return {row["status"]: row["cnt"] for row in rows}
