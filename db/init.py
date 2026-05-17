"""
db/init.py

Database initialization and connection management.

- Creates the SQLite database file if it doesn't exist
- Runs schema.sql to create all tables
- Seeds the config table with default values if empty
- Provides get_db() for acquiring a connection anywhere in the codebase

Connection settings:
- WAL mode (better concurrency, safe for our single-writer pattern)
- Foreign keys enforced
- Row factory set to sqlite3.Row (dict-like access)
- Timeout 30s (prevents instant failure on brief lock contention)
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from core.config import DB_PATH
from core.logger import get_logger

log = get_logger(__name__)

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# Default config values seeded on first run.
# All values are stored as strings; callers cast as needed.
_DEFAULT_CONFIG: dict[str, tuple[str, str]] = {
    "dlq_alert_threshold":          ("10",  "DLQ item count that triggers a bot alert"),
    "upload_failure_rate_threshold": ("5",   "Upload failure % in last hour that triggers alert"),
    "no_poll_alert_hours":           ("24",  "Hours without a successful poll before alerting"),
    "session_rotation_min_days":     ("7",   "Minimum days between instaloader session rotations"),
    "session_rotation_max_days":     ("14",  "Maximum days between instaloader session rotations"),
    "rate_limit_cooldown_min":       ("15",  "Minimum minutes to cool down after rate limit hit"),
    "rate_limit_cooldown_max":       ("45",  "Maximum minutes to cool down after rate limit hit"),
    "bootstrap_item_jitter_min":     ("8",   "Min seconds between individual items during bootstrap"),
    "bootstrap_item_jitter_max":     ("30",  "Max seconds between individual items during bootstrap"),
    "bootstrap_batch_jitter_min":    ("45",  "Min seconds between batches during bootstrap"),
    "bootstrap_batch_jitter_max":    ("120", "Max seconds between batches during bootstrap"),
    "success_sleep_min":             ("22",  "Min seconds to sleep after successful upload batch"),
    "success_sleep_max":             ("96",  "Max seconds to sleep after successful upload batch"),
    "startup_stagger_min":           ("30",  "Min seconds between accounts queued on startup"),
    "startup_stagger_max":           ("80",  "Max seconds between accounts queued on startup"),
    "recovery_check_min_days":       ("5",   "Min days between recovery checks for private accounts"),
    "recovery_check_max_days":       ("7",   "Max days between recovery checks for private accounts"),
    "dlq_auto_retry_interval_hours": ("24",  "Hours between automatic DLQ retry attempts"),
    "empty_poll_threshold":          ("10",  "Consecutive empty polls before doubling cooldown"),
    "cooldown_multiplier_cap":       ("4",   "Maximum multiplier applied to base cooldown"),
}


def _get_raw_connection(path: str) -> sqlite3.Connection:
    """Open a connection with all required pragmas applied."""
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def initialize_database() -> None:
    """
    Run schema.sql against the database and seed config defaults.
    Safe to call on every startup — all statements use IF NOT EXISTS.
    """
    db_path = Path(DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    log.info("Initializing database at %s", db_path.resolve())

    schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")

    conn = _get_raw_connection(str(db_path))
    try:
        # schema.sql contains PRAGMA statements followed by CREATE TABLE statements.
        # Execute statement by statement to avoid issues with executescript() and
        # its implicit COMMIT behaviour on some SQLite builds.
        for statement in schema_sql.split(";"):
            stmt = statement.strip()
            if stmt:
                conn.execute(stmt)
        conn.commit()
        log.info("Schema applied successfully")

        _seed_config(conn)
        conn.commit()
        log.info("Config defaults seeded")
    finally:
        conn.close()


def _seed_config(conn: sqlite3.Connection) -> None:
    """Insert default config values. Skips any key that already exists."""
    for key, (value, description) in _DEFAULT_CONFIG.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO config (key, value, description)
            VALUES (?, ?, ?)
            """,
            (key, value, description),
        )


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    """
    Context manager that yields a database connection and commits on clean
    exit, or rolls back on exception.

    Usage:
        from db.init import get_db

        with get_db() as db:
            row = db.execute("SELECT * FROM config WHERE key = ?", ("dlq_alert_threshold",)).fetchone()
    """
    conn = _get_raw_connection(DB_PATH)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_config_value(key: str) -> str | None:
    """
    Convenience function: fetch a single config value by key.
    Returns None if the key does not exist.
    """
    with get_db() as db:
        row = db.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def get_config_int(key: str, fallback: int = 0) -> int:
    """Fetch a config value as int, with a fallback if missing."""
    val = get_config_value(key)
    try:
        return int(val) if val is not None else fallback
    except ValueError:
        log.warning("Config key '%s' has non-integer value '%s', using fallback %d", key, val, fallback)
        return fallback
