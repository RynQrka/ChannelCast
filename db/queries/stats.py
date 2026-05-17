"""
db/queries/stats.py

Cross-table aggregation queries for /stats command and metrics alerting.

All queries run read-only against the DB — no writes here.
Functions are designed to be called from the stats module and the
alerting module without any coupling to bot handlers.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Any

from db.init import get_db


# ---------------------------------------------------------------------------
# System-level stats
# ---------------------------------------------------------------------------

def get_account_counts() -> dict[str, int]:
    """
    Return count of entities per status.
    Keys: active, paused, inactive, private, unavailable, deleted, total
    """
    with get_db() as db:
        rows = db.execute(
            "SELECT status, COUNT(*) AS cnt FROM entities GROUP BY status"
        ).fetchall()
    counts = {row["status"]: row["cnt"] for row in rows}
    counts["total"] = sum(counts.values())
    return counts


def get_media_counts_by_type() -> dict[str, int]:
    """
    Return total media items in the ledger, broken down by media_type.
    Keys: photo, video, reel, highlight, story, pfp, total
    """
    with get_db() as db:
        rows = db.execute(
            "SELECT media_type, COUNT(*) AS cnt FROM media_ledger GROUP BY media_type"
        ).fetchall()
    counts = {row["media_type"]: row["cnt"] for row in rows}
    counts["total"] = sum(counts.values())
    return counts


def get_total_volume_bytes() -> int:
    """
    Return total bytes of media uploaded.
    Reads from metrics.file_size_bytes on upload_success events.
    """
    with get_db() as db:
        row = db.execute(
            "SELECT COALESCE(SUM(file_size_bytes), 0) FROM metrics "
            "WHERE event_type = 'upload_success' AND file_size_bytes IS NOT NULL"
        ).fetchone()
    return row[0] if row else 0


def get_uploads_last_24h() -> int:
    """Count of successful uploads in the last 24 hours."""
    cutoff = _hours_ago(24)
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM media_ledger WHERE uploaded_at >= ?",
            (cutoff,),
        ).fetchone()
    return row[0] if row else 0


def get_failures_last_24h() -> int:
    """Count of upload failures (DLQ entries) in the last 24 hours."""
    cutoff = _hours_ago(24)
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM dlq WHERE queued_at >= ?",
            (cutoff,),
        ).fetchone()
    return row[0] if row else 0


def get_avg_latency_ms() -> int:
    """Average upload latency (ms) across all successful uploads."""
    with get_db() as db:
        row = db.execute(
            "SELECT COALESCE(AVG(upload_latency_ms), 0) FROM media_ledger "
            "WHERE upload_latency_ms IS NOT NULL"
        ).fetchone()
    return int(row[0]) if row else 0


def get_failure_rate_24h() -> float:
    """
    Upload failure rate as a percentage over the last 24 hours.
    failure_rate = failures / (successes + failures) * 100
    Returns 0.0 if no activity.
    """
    successes = get_uploads_last_24h()
    failures = get_failures_last_24h()
    total = successes + failures
    if total == 0:
        return 0.0
    return (failures / total) * 100.0


def get_bootstrapping_count() -> int:
    """Count of accounts currently in bootstrap mode (bootstrap_complete=0, active)."""
    with get_db() as db:
        row = db.execute(
            """
            SELECT COUNT(*) FROM accounts a
            JOIN entities e ON a.entity_id = e.entity_id
            WHERE a.bootstrap_complete = 0 AND e.status = 'active'
            """
        ).fetchone()
    return row[0] if row else 0


# ---------------------------------------------------------------------------
# Per-account stats
# ---------------------------------------------------------------------------

def get_account_media_breakdown(account_id: str) -> dict[str, int]:
    """
    Return count of each media_type for a specific account.
    """
    with get_db() as db:
        rows = db.execute(
            "SELECT media_type, COUNT(*) AS cnt FROM media_ledger "
            "WHERE account_id = ? GROUP BY media_type",
            (account_id,),
        ).fetchall()
    counts = {row["media_type"]: row["cnt"] for row in rows}
    return counts


def get_account_success_rate(account_id: str) -> float:
    """
    Upload success rate (%) for a specific account.
    success / (success + dlq) * 100
    """
    with get_db() as db:
        successes = db.execute(
            "SELECT COUNT(*) FROM media_ledger WHERE account_id = ?",
            (account_id,),
        ).fetchone()[0]
        failures = db.execute(
            "SELECT COUNT(*) FROM dlq WHERE account_id = ?",
            (account_id,),
        ).fetchone()[0]
    total = successes + failures
    if total == 0:
        return 100.0
    return (successes / total) * 100.0


def get_account_dlq_count(account_id: str) -> int:
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM dlq WHERE account_id = ? AND status = 'pending'",
            (account_id,),
        ).fetchone()
    return row[0] if row else 0


def get_last_poll_within_hours(account_id: str, hours: int) -> bool:
    """
    Return True if the account has had a successful upload within the
    given number of hours. Used for stale-account alerting.
    """
    cutoff = _hours_ago(hours)
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM media_ledger WHERE account_id = ? AND uploaded_at >= ?",
            (account_id, cutoff),
        ).fetchone()
    return (row[0] if row else 0) > 0


# ---------------------------------------------------------------------------
# Metric queries for alerting
# ---------------------------------------------------------------------------

def get_upload_failure_rate_last_hour() -> float:
    """
    Failure rate in the last 1 hour. Used by alerting threshold check.
    """
    cutoff = _hours_ago(1)
    with get_db() as db:
        successes = db.execute(
            "SELECT COUNT(*) FROM media_ledger WHERE uploaded_at >= ?",
            (cutoff,),
        ).fetchone()[0]
        failures = db.execute(
            "SELECT COUNT(*) FROM metrics "
            "WHERE event_type IN ('upload_failure', 'upload_dlq') AND recorded_at >= ?",
            (cutoff,),
        ).fetchone()[0]
    total = successes + failures
    if total == 0:
        return 0.0
    return (failures / total) * 100.0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _hours_ago(hours: int) -> str:
    """Return an ISO8601 UTC timestamp for N hours ago."""
    dt = datetime.now(timezone.utc) - timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def format_bytes(total_bytes: int) -> str:
    """Human-readable file size string."""
    if total_bytes >= 1024 ** 3:
        return f"{total_bytes / (1024 ** 3):.1f} GB"
    if total_bytes >= 1024 ** 2:
        return f"{total_bytes / (1024 ** 2):.1f} MB"
    if total_bytes >= 1024:
        return f"{total_bytes / 1024:.1f} KB"
    return f"{total_bytes} B"
