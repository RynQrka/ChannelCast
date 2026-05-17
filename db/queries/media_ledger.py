"""
db/queries/media_ledger.py

All SQL operations for the media_ledger and dlq tables.

media_ledger: primary dedup registry — every successfully uploaded item.
dlq: dead letter queue — items that failed all 5 upload attempts.
"""

from __future__ import annotations

import uuid
from typing import Any

from db.init import get_db


# ---------------------------------------------------------------------------
# media_ledger
# ---------------------------------------------------------------------------

def is_media_archived(ig_media_id: str, account_id: str) -> bool:
    """
    Primary dedup gate. Check if ig_media_id already exists for this account.
    Returns True if already in ledger — caller must skip this item.
    """
    with get_db() as db:
        row = db.execute(
            "SELECT uqid FROM media_ledger WHERE ig_media_id = ? AND account_id = ?",
            (ig_media_id, account_id),
        ).fetchone()
    return row is not None


def is_uqid_taken(uqid: str) -> bool:
    """Secondary uniqueness check — UQiD must not already exist in ledger."""
    with get_db() as db:
        row = db.execute(
            "SELECT uqid FROM media_ledger WHERE uqid = ?", (uqid,)
        ).fetchone()
    return row is not None


def insert_media_ledger(
    uqid: str,
    account_id: str,
    ig_media_id: str,
    shortcode: str | None,
    media_type: str,
    telegram_message_id: str,
    telegram_channel_id: str,
    sha256_checksum: str,
    upload_latency_ms: int,
    highlight_id: str | None = None,
) -> None:
    """
    Record a successfully uploaded media item in the ledger.
    Called only after confirmed 200 OK from local Bot API.
    """
    with get_db() as db:
        db.execute(
            """
            INSERT INTO media_ledger
                (uqid, account_id, ig_media_id, highlight_id, shortcode,
                 media_type, telegram_message_id, telegram_channel_id,
                 sha256_checksum, upload_latency_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uqid,
                account_id,
                ig_media_id,
                highlight_id,
                shortcode or "",
                media_type,
                telegram_message_id,
                telegram_channel_id,
                sha256_checksum,
                upload_latency_ms,
            ),
        )


def get_ledger_entry(uqid: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM media_ledger WHERE uqid = ?", (uqid,)
        ).fetchone()
    return dict(row) if row else None


def get_account_ledger_count(account_id: str) -> int:
    """Total uploaded items for an account."""
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM media_ledger WHERE account_id = ?",
            (account_id,),
        ).fetchone()
    return row[0] if row else 0


def get_total_ledger_count() -> int:
    """System-wide total uploaded items."""
    with get_db() as db:
        row = db.execute("SELECT COUNT(*) FROM media_ledger").fetchone()
    return row[0] if row else 0


# ---------------------------------------------------------------------------
# dlq
# ---------------------------------------------------------------------------

def insert_dlq(
    account_id: str,
    ig_media_id: str,
    shortcode: str | None,
    uqid: str | None,
    local_path: str | None,
    failure_reason: str,
    sha256_checksum: str | None,
    attempt_count: int = 5,
) -> str:
    """
    Insert a failed media item into the DLQ.
    Returns the dlq_id (UUID4) of the new entry.
    """
    dlq_id = str(uuid.uuid4())
    with get_db() as db:
        db.execute(
            """
            INSERT INTO dlq
                (dlq_id, account_id, ig_media_id, shortcode, uqid,
                 local_path, failure_reason, sha256_checksum, attempt_count, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                dlq_id,
                account_id,
                ig_media_id,
                shortcode or "",
                uqid,
                local_path,
                failure_reason,
                sha256_checksum,
                attempt_count,
            ),
        )
    return dlq_id


def get_dlq_entry(dlq_id: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM dlq WHERE dlq_id = ?", (dlq_id,)
        ).fetchone()
    return dict(row) if row else None


def get_pending_dlq() -> list[dict[str, Any]]:
    """All pending DLQ items, ordered by queue time."""
    with get_db() as db:
        rows = db.execute(
            "SELECT * FROM dlq WHERE status = 'pending' ORDER BY queued_at"
        ).fetchall()
    return [dict(r) for r in rows]


def get_dlq_for_account(account_id: str) -> list[dict[str, Any]]:
    with get_db() as db:
        rows = db.execute(
            "SELECT * FROM dlq WHERE account_id = ? ORDER BY queued_at",
            (account_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def update_dlq_status(
    dlq_id: str,
    status: str,
    last_retried: bool = False,
) -> None:
    """Update DLQ item status. status: 'pending' | 'abandoned'."""
    with get_db() as db:
        if last_retried:
            db.execute(
                """
                UPDATE dlq
                   SET status = ?,
                       last_retried_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                 WHERE dlq_id = ?
                """,
                (status, dlq_id),
            )
        else:
            db.execute(
                "UPDATE dlq SET status = ? WHERE dlq_id = ?",
                (status, dlq_id),
            )


def get_dlq_count(status: str = "pending") -> int:
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM dlq WHERE status = ?", (status,)
        ).fetchone()
    return row[0] if row else 0


# ---------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------

def insert_metric(
    event_type: str,
    account_id: str | None = None,
    media_type: str | None = None,
    upload_latency_ms: int | None = None,
    file_size_bytes: int | None = None,
    rate_limit_hit: bool = False,
    detail: str | None = None,
) -> None:
    """Log an operational event to the metrics table."""
    metric_id = str(uuid.uuid4())
    with get_db() as db:
        db.execute(
            """
            INSERT INTO metrics
                (metric_id, account_id, event_type, media_type,
                 upload_latency_ms, file_size_bytes, rate_limit_hit, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                metric_id,
                account_id,
                event_type,
                media_type,
                upload_latency_ms,
                file_size_bytes,
                1 if rate_limit_hit else 0,
                detail,
            ),
        )
