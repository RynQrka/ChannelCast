"""
core/health.py

Startup health checks. Every check must pass before ChannelCast starts any
worker or accepts any bot command.

Checks performed:
1. Local Telegram Bot API server reachable at LOCAL_API_URL (optional if
   LOCAL_BOT_API_REQUIRED=0 in .env — see core.config)
2. SQLite database accessible and schema intact
3. Instaloader importable and session file present
4. Pyrogram Userbot credentials present (connection tested in Phase 2)

Each check returns a HealthResult. The startup routine collects all results
and aborts if any are in ERROR state.
"""

from __future__ import annotations

import importlib
import sqlite3
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import httpx

from core.config import (
    DB_PATH,
    INSTALOADER_SESSION_FILE,
    LOCAL_API_URL,
    LOCAL_BOT_API_REQUIRED,
    PYROGRAM_API_HASH,
    PYROGRAM_API_ID,
)
from core.logger import get_logger

log = get_logger(__name__)


class HealthStatus(Enum):
    OK = "OK"
    WARNING = "WARNING"
    ERROR = "ERROR"


@dataclass
class HealthResult:
    component: str
    status: HealthStatus
    message: str
    detail: str = ""


@dataclass
class HealthReport:
    results: list[HealthResult] = field(default_factory=list)

    @property
    def all_ok(self) -> bool:
        return all(r.status != HealthStatus.ERROR for r in self.results)

    @property
    def has_errors(self) -> bool:
        return any(r.status == HealthStatus.ERROR for r in self.results)

    def add(self, result: HealthResult) -> None:
        self.results.append(result)

    def summary_lines(self) -> list[str]:
        lines = []
        for r in self.results:
            marker = {"OK": "[  OK  ]", "WARNING": "[ WARN ]", "ERROR": "[ FAIL ]"}[r.status.value]
            line = f"{marker} {r.component:<30} {r.message}"
            if r.detail:
                line += f" — {r.detail}"
            lines.append(line)
        return lines


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def check_local_bot_api() -> HealthResult:
    """
    Hit the local Bot API server's /getMe endpoint to verify it is running
    and responding. This is the most critical dependency — without it,
    no media can be uploaded.
    """
    component = "Local Bot API Server"
    url = f"{LOCAL_API_URL}/bot{_placeholder_token()}/getMe"

    try:
        resp = httpx.get(url, timeout=5.0, trust_env=False)
        # The server is up if we get any HTTP response, even 401 (bad token).
        # What we are checking is reachability, not authentication.
        if resp.status_code in (200, 401, 404):
            return HealthResult(
                component=component,
                status=HealthStatus.OK,
                message="Reachable",
                detail=f"HTTP {resp.status_code} at {LOCAL_API_URL}",
            )
        return HealthResult(
            component=component,
            status=HealthStatus.WARNING,
            message="Unexpected response",
            detail=f"HTTP {resp.status_code}",
        )
    except httpx.ConnectError:
        if not LOCAL_BOT_API_REQUIRED:
            return HealthResult(
                component=component,
                status=HealthStatus.WARNING,
                message="Unreachable (startup allowed)",
                detail=(
                    f"Cannot connect to {LOCAL_API_URL}. "
                    "LOCAL_BOT_API_REQUIRED=0 — continuing startup. "
                    "Large uploads need the local Bot API server; start it before archiving media."
                ),
            )
        return HealthResult(
            component=component,
            status=HealthStatus.ERROR,
            message="Unreachable",
            detail=(
                f"Cannot connect to {LOCAL_API_URL}. "
                "Ensure the local Telegram Bot API server is running with --local flag. "
                "For dev-only runs without it, set LOCAL_BOT_API_REQUIRED=0 in .env (uploads will fail until it is up)."
            ),
        )
    except Exception as exc:
        return HealthResult(
            component=component,
            status=HealthStatus.ERROR,
            message="Connection error",
            detail=str(exc),
        )


def check_database() -> HealthResult:
    """
    Verify the SQLite database file exists, is accessible, and contains
    the expected core tables.
    """
    component = "SQLite Database"
    db_path = Path(DB_PATH)

    if not db_path.exists():
        return HealthResult(
            component=component,
            status=HealthStatus.ERROR,
            message="Database file not found",
            detail=f"Expected at {db_path.resolve()}. Run db.init.initialize_database() first.",
        )

    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        conn.execute("PRAGMA foreign_keys = ON")

        expected_tables = {
            "groups", "entities", "accounts", "media_ledger",
            "dlq", "metrics", "session_log", "config",
        }
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        found_tables = {row[0] for row in rows}
        conn.close()

        missing = expected_tables - found_tables
        if missing:
            return HealthResult(
                component=component,
                status=HealthStatus.ERROR,
                message="Schema incomplete",
                detail=f"Missing tables: {', '.join(sorted(missing))}",
            )

        size_mb = db_path.stat().st_size / (1024 * 1024)
        return HealthResult(
            component=component,
            status=HealthStatus.OK,
            message="Accessible",
            detail=f"{db_path.resolve()} ({size_mb:.1f} MB)",
        )

    except sqlite3.Error as exc:
        return HealthResult(
            component=component,
            status=HealthStatus.ERROR,
            message="Database error",
            detail=str(exc),
        )


def check_instaloader() -> HealthResult:
    """
    Verify instaloader is importable and the session file exists.
    Does NOT make any Instagram network request.
    """
    component = "Instaloader"

    try:
        importlib.import_module("instaloader")
    except ImportError:
        return HealthResult(
            component=component,
            status=HealthStatus.ERROR,
            message="Not installed",
            detail="Run: uv add instaloader",
        )

    session_path = Path(INSTALOADER_SESSION_FILE)
    if not session_path.exists():
        return HealthResult(
            component=component,
            status=HealthStatus.WARNING,
            message="Session file not found",
            detail=(
                f"Expected at {session_path.resolve()}. "
                "A new session will be created on first scrape. "
                "Log in manually first to avoid 2FA prompts during runtime."
            ),
        )

    return HealthResult(
        component=component,
        status=HealthStatus.OK,
        message="Ready",
        detail=f"Session file found at {session_path.resolve()}",
    )


def check_pyrogram_credentials() -> HealthResult:
    """
    Verify Pyrogram credentials are present. Does not attempt a connection
    (that is done in Phase 2's userbot module).
    """
    component = "Pyrogram Userbot Credentials"

    if not PYROGRAM_API_ID or not PYROGRAM_API_HASH:
        return HealthResult(
            component=component,
            status=HealthStatus.ERROR,
            message="Missing credentials",
            detail="PYROGRAM_API_ID and PYROGRAM_API_HASH must be set in .env",
        )

    return HealthResult(
        component=component,
        status=HealthStatus.OK,
        message="Credentials present",
        detail=f"API ID: {PYROGRAM_API_ID}",
    )


def check_tmp_directory() -> HealthResult:
    """Verify the /tmp/channelcast working directory is writable."""
    from core.config import TMP_DIR

    component = "Temp Directory"
    tmp = Path(TMP_DIR)

    try:
        tmp.mkdir(parents=True, exist_ok=True)
        probe = tmp / ".write_probe"
        probe.write_text("ok")
        probe.unlink()
        return HealthResult(
            component=component,
            status=HealthStatus.OK,
            message="Writable",
            detail=str(tmp.resolve()),
        )
    except OSError as exc:
        return HealthResult(
            component=component,
            status=HealthStatus.ERROR,
            message="Not writable",
            detail=str(exc),
        )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run_health_checks() -> HealthReport:
    """
    Run all startup health checks and return a HealthReport.
    Logs each result as it completes.
    """
    report = HealthReport()

    checks = [
        check_local_bot_api,
        check_database,
        check_instaloader,
        check_pyrogram_credentials,
        check_tmp_directory,
    ]

    log.info("Running startup health checks...")
    for check_fn in checks:
        result = check_fn()
        report.add(result)

        level = {
            HealthStatus.OK:      log.info,
            HealthStatus.WARNING: log.warning,
            HealthStatus.ERROR:   log.error,
        }[result.status]

        level(
            "%-30s %s%s",
            result.component,
            result.message,
            f" — {result.detail}" if result.detail else "",
        )

    return report


def _placeholder_token() -> str:
    """
    Return the bot token from config for use in health check URL.
    Avoids importing config at module level (circular import risk).
    """
    from core.config import BOT_TOKEN
    return BOT_TOKEN
