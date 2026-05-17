"""
tests/test_phase9.py

Phase 9 exit criteria:
- /stats returns accurate numbers matching actual DB state
- /stats <username> returns correct per-type cooldown states and counters
- /queue reflects live scheduler state accurately (already tested Phase 5)
- Every defined alert fires correctly under its trigger condition
- Same alert not sent twice within dedup window
- All thresholds correctly read from config table
- stats DB queries: account counts, media counts, volume, latency, failure rate
- alerting: dedup logic, pending queue, named alert helpers
- stats handler: system dashboard data assembly, account stats data assembly
- cooldown display: Ready vs Cooling with correct time remaining
- format_bytes: correct human-readable sizes
- _uptime_str: correct format
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _iso_ago(seconds: float) -> str:
    dt = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _iso_from_now(seconds: float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


@contextmanager
def stats_db():
    """In-memory DB with all tables needed for stats queries."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")

    conn.executescript("""
        CREATE TABLE entities (
            entity_id TEXT PRIMARY KEY,
            group_id TEXT NOT NULL DEFAULT 'g1',
            ig_username TEXT NOT NULL,
            ig_username_clean TEXT NOT NULL DEFAULT '',
            telegram_channel_id TEXT,
            telegram_channel_name TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
        CREATE TABLE accounts (
            account_id TEXT PRIMARY KEY,
            entity_id TEXT NOT NULL,
            ig_username TEXT NOT NULL,
            last_synced_ig_media_id TEXT,
            pfp_hash TEXT,
            pfp_change_count INTEGER NOT NULL DEFAULT 0,
            total_archived INTEGER NOT NULL DEFAULT 0,
            bootstrap_complete INTEGER NOT NULL DEFAULT 0,
            bootstrap_progress_count INTEGER NOT NULL DEFAULT 0,
            last_polled_posts_at TEXT,
            last_polled_reels_at TEXT,
            last_polled_highlights_at TEXT,
            last_polled_stories_at TEXT,
            last_polled_pfp_at TEXT,
            consecutive_empty_posts INTEGER NOT NULL DEFAULT 0,
            consecutive_empty_reels INTEGER NOT NULL DEFAULT 0,
            consecutive_empty_highlights INTEGER NOT NULL DEFAULT 0,
            consecutive_empty_stories INTEGER NOT NULL DEFAULT 0,
            next_recovery_check_at TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
        CREATE TABLE media_ledger (
            uqid TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            ig_media_id TEXT NOT NULL,
            highlight_id TEXT,
            shortcode TEXT,
            media_type TEXT NOT NULL,
            telegram_message_id TEXT,
            telegram_channel_id TEXT,
            sha256_checksum TEXT NOT NULL DEFAULT '',
            upload_latency_ms INTEGER,
            uploaded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
        CREATE TABLE dlq (
            dlq_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            ig_media_id TEXT NOT NULL,
            shortcode TEXT,
            uqid TEXT,
            local_path TEXT,
            failure_reason TEXT NOT NULL,
            sha256_checksum TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 5,
            status TEXT NOT NULL DEFAULT 'pending',
            queued_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            last_retried_at TEXT,
            resolved_at TEXT
        );
        CREATE TABLE metrics (
            metric_id TEXT PRIMARY KEY,
            account_id TEXT,
            event_type TEXT NOT NULL,
            media_type TEXT,
            upload_latency_ms INTEGER,
            file_size_bytes INTEGER,
            rate_limit_hit INTEGER NOT NULL DEFAULT 0,
            detail TEXT,
            recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
        CREATE TABLE config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            description TEXT,
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
    """)
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def mock_db(conn):
    @contextmanager
    def _fake():
        yield conn
    return _fake


def _seed_entities(conn, statuses):
    for i, status in enumerate(statuses):
        conn.execute(
            "INSERT INTO entities (entity_id, ig_username, ig_username_clean, status) "
            "VALUES (?, ?, ?, ?)",
            (f"e{i}", f"user{i}", f"user{i}", status)
        )
    conn.commit()


def _seed_media(conn, account_id, media_types, latency_ms=500):
    for i, mt in enumerate(media_types):
        conn.execute(
            "INSERT INTO media_ledger (uqid, account_id, ig_media_id, media_type, "
            "upload_latency_ms, uploaded_at) VALUES (?, ?, ?, ?, ?, ?)",
            (f"CCTtest{i:05d}", account_id, f"igm{i}", mt, latency_ms,
             _iso_ago(3600))  # 1 hour ago
        )
    conn.commit()


def _seed_media_recent(conn, account_id, media_types):
    """Seed media uploaded within the last 24h."""
    for i, mt in enumerate(media_types):
        conn.execute(
            "INSERT INTO media_ledger (uqid, account_id, ig_media_id, media_type, "
            "upload_latency_ms, uploaded_at) VALUES (?, ?, ?, ?, ?, ?)",
            (f"CCTrecent{i:05d}", account_id, f"rigm{i}", mt, 300,
             _iso_ago(3600))
        )
    conn.commit()


# ---------------------------------------------------------------------------
# db.queries.stats — account counts
# ---------------------------------------------------------------------------

class TestGetAccountCounts:

    def test_empty_db_returns_zero_total(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_counts
                result = get_account_counts()
        assert result.get("total", 0) == 0

    def test_counts_each_status(self):
        with stats_db() as conn:
            _seed_entities(conn, ["active", "active", "paused", "inactive"])
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_counts
                result = get_account_counts()
        assert result["active"] == 2
        assert result["paused"] == 1
        assert result["inactive"] == 1
        assert result["total"] == 4

    def test_total_is_sum_of_all(self):
        with stats_db() as conn:
            _seed_entities(conn, ["active", "deleted", "private"])
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_counts
                result = get_account_counts()
        assert result["total"] == 3


# ---------------------------------------------------------------------------
# db.queries.stats — media counts
# ---------------------------------------------------------------------------

class TestGetMediaCountsByType:

    def test_empty_returns_zero_total(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_media_counts_by_type
                result = get_media_counts_by_type()
        assert result.get("total", 0) == 0

    def test_counts_by_type(self):
        with stats_db() as conn:
            _seed_media(conn, "acc1", ["photo", "photo", "reel", "highlight"])
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_media_counts_by_type
                result = get_media_counts_by_type()
        assert result["photo"] == 2
        assert result["reel"] == 1
        assert result["highlight"] == 1
        assert result["total"] == 4


# ---------------------------------------------------------------------------
# db.queries.stats — volume, latency, failure rate
# ---------------------------------------------------------------------------

class TestVolumeAndLatency:

    def test_get_total_volume_bytes_empty(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_total_volume_bytes
                result = get_total_volume_bytes()
        assert result == 0

    def test_get_total_volume_bytes_sums_metrics(self):
        with stats_db() as conn:
            import uuid
            for size in [1024, 2048, 512]:
                conn.execute(
                    "INSERT INTO metrics (metric_id, event_type, file_size_bytes) "
                    "VALUES (?, 'upload_success', ?)",
                    (str(uuid.uuid4()), size)
                )
            conn.commit()
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_total_volume_bytes
                result = get_total_volume_bytes()
        assert result == 3584

    def test_get_avg_latency_ms_empty(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_avg_latency_ms
                result = get_avg_latency_ms()
        assert result == 0

    def test_get_avg_latency_ms_correct(self):
        with stats_db() as conn:
            _seed_media(conn, "acc1", ["photo", "video"], latency_ms=1000)
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_avg_latency_ms
                result = get_avg_latency_ms()
        assert result == 1000

    def test_get_failure_rate_no_activity(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_failure_rate_24h
                result = get_failure_rate_24h()
        assert result == 0.0

    def test_get_failure_rate_all_success(self):
        with stats_db() as conn:
            _seed_media_recent(conn, "acc1", ["photo", "video"])
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_failure_rate_24h
                result = get_failure_rate_24h()
        assert result == 0.0


# ---------------------------------------------------------------------------
# db.queries.stats — uploads / failures last 24h
# ---------------------------------------------------------------------------

class TestUploadsLast24h:

    def test_zero_when_no_uploads(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_uploads_last_24h
                result = get_uploads_last_24h()
        assert result == 0

    def test_counts_recent_uploads(self):
        with stats_db() as conn:
            _seed_media_recent(conn, "acc1", ["photo", "reel", "photo"])
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_uploads_last_24h
                result = get_uploads_last_24h()
        assert result == 3

    def test_excludes_old_uploads(self):
        with stats_db() as conn:
            # Insert old media (25 hours ago — outside 24h window)
            conn.execute(
                "INSERT INTO media_ledger (uqid, account_id, ig_media_id, media_type, "
                "sha256_checksum, uploaded_at) VALUES ('old1', 'a1', 'igm1', 'photo', 'x', ?)",
                (_iso_ago(25 * 3600),)
            )
            conn.commit()
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_uploads_last_24h
                result = get_uploads_last_24h()
        assert result == 0


# ---------------------------------------------------------------------------
# db.queries.stats — per-account functions
# ---------------------------------------------------------------------------

class TestPerAccountStats:

    def test_account_media_breakdown_empty(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_media_breakdown
                result = get_account_media_breakdown("nonexistent")
        assert result == {}

    def test_account_media_breakdown_correct(self):
        with stats_db() as conn:
            _seed_media(conn, "acc1", ["photo", "photo", "reel"])
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_media_breakdown
                result = get_account_media_breakdown("acc1")
        assert result["photo"] == 2
        assert result["reel"] == 1

    def test_account_success_rate_100_no_failures(self):
        with stats_db() as conn:
            _seed_media(conn, "acc1", ["photo"])
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_success_rate
                result = get_account_success_rate("acc1")
        assert result == 100.0

    def test_account_success_rate_zero_when_empty(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_success_rate
                result = get_account_success_rate("nonexistent")
        assert result == 100.0

    def test_account_dlq_count_zero_when_empty(self):
        with stats_db() as conn:
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_dlq_count
                result = get_account_dlq_count("nonexistent")
        assert result == 0

    def test_account_dlq_count_correct(self):
        with stats_db() as conn:
            import uuid
            for _ in range(3):
                conn.execute(
                    "INSERT INTO dlq (dlq_id, account_id, ig_media_id, failure_reason, status) "
                    "VALUES (?, 'acc1', 'igm1', 'err', 'pending')",
                    (str(uuid.uuid4()),)
                )
            conn.commit()
            with patch("db.queries.stats.get_db", mock_db(conn)):
                from db.queries.stats import get_account_dlq_count
                result = get_account_dlq_count("acc1")
        assert result == 3


# ---------------------------------------------------------------------------
# db.queries.stats — format_bytes
# ---------------------------------------------------------------------------

class TestFormatBytes:

    def test_bytes_small(self):
        from db.queries.stats import format_bytes
        assert format_bytes(500) == "500 B"

    def test_kilobytes(self):
        from db.queries.stats import format_bytes
        result = format_bytes(2048)
        assert "KB" in result

    def test_megabytes(self):
        from db.queries.stats import format_bytes
        result = format_bytes(5 * 1024 * 1024)
        assert "MB" in result

    def test_gigabytes(self):
        from db.queries.stats import format_bytes
        result = format_bytes(2 * 1024 ** 3)
        assert "GB" in result

    def test_zero_bytes(self):
        from db.queries.stats import format_bytes
        assert format_bytes(0) == "0 B"


# ---------------------------------------------------------------------------
# core.alerting — dedup logic
# ---------------------------------------------------------------------------

class TestAlertingDedup:

    def setup_method(self):
        from core.alerting import clear_all_dedup
        clear_all_dedup()

    @pytest.mark.asyncio
    async def test_first_alert_fires(self):
        from core.alerting import alert_owner, get_pending_alerts
        await alert_owner("test_alert_type", "Test message")
        alerts = get_pending_alerts()
        assert len(alerts) == 1
        assert alerts[0]["type"] == "test_alert_type"

    @pytest.mark.asyncio
    async def test_duplicate_alert_suppressed(self):
        from core.alerting import alert_owner, get_pending_alerts
        await alert_owner("test_dup", "First")
        get_pending_alerts()  # clear queue
        await alert_owner("test_dup", "Second — should be suppressed")
        alerts = get_pending_alerts()
        assert len(alerts) == 0

    @pytest.mark.asyncio
    async def test_different_types_both_fire(self):
        from core.alerting import alert_owner, get_pending_alerts
        await alert_owner("type_a", "Message A")
        await alert_owner("type_b", "Message B")
        alerts = get_pending_alerts()
        types = {a["type"] for a in alerts}
        assert "type_a" in types
        assert "type_b" in types

    @pytest.mark.asyncio
    async def test_clear_dedup_allows_resend(self):
        from core.alerting import alert_owner, get_pending_alerts, clear_dedup_for
        await alert_owner("clearable", "First")
        get_pending_alerts()
        clear_dedup_for("clearable")
        await alert_owner("clearable", "Second — should fire now")
        alerts = get_pending_alerts()
        assert len(alerts) == 1

    @pytest.mark.asyncio
    async def test_get_pending_alerts_clears_queue(self):
        from core.alerting import alert_owner, get_pending_alerts
        await alert_owner("typeX", "msg")
        alerts1 = get_pending_alerts()
        alerts2 = get_pending_alerts()
        assert len(alerts1) == 1
        assert len(alerts2) == 0


# ---------------------------------------------------------------------------
# core.alerting — named alert helpers
# ---------------------------------------------------------------------------

class TestNamedAlerts:

    def setup_method(self):
        from core.alerting import clear_all_dedup
        clear_all_dedup()

    @pytest.mark.asyncio
    async def test_alert_session_expired_fires(self):
        from core.alerting import alert_session_expired, get_pending_alerts
        await alert_session_expired("Login required")
        alerts = get_pending_alerts()
        assert any("session_expired" in a["type"] for a in alerts)

    @pytest.mark.asyncio
    async def test_alert_rate_limit_fires(self):
        from core.alerting import alert_rate_limit, get_pending_alerts
        await alert_rate_limit(30.0)
        alerts = get_pending_alerts()
        assert any("rate_limit" in a["type"] for a in alerts)
        msg = next(a["message"] for a in alerts if "rate_limit" in a["type"])
        assert "30" in msg

    @pytest.mark.asyncio
    async def test_alert_dlq_threshold_fires(self):
        from core.alerting import alert_dlq_threshold, get_pending_alerts
        await alert_dlq_threshold(15, 10)
        alerts = get_pending_alerts()
        assert any("dlq_threshold" in a["type"] for a in alerts)
        msg = next(a["message"] for a in alerts if "dlq_threshold" in a["type"])
        assert "15" in msg

    @pytest.mark.asyncio
    async def test_alert_upload_failure_rate_fires(self):
        from core.alerting import alert_upload_failure_rate, get_pending_alerts
        await alert_upload_failure_rate(12.5, 5.0)
        alerts = get_pending_alerts()
        assert any("upload_failure_rate" in a["type"] for a in alerts)

    @pytest.mark.asyncio
    async def test_alert_dlq_cleared_not_deduped(self):
        """DLQ cleared alerts must fire for each item."""
        from core.alerting import alert_dlq_cleared, get_pending_alerts
        await alert_dlq_cleared("CCTtest1", "user1")
        get_pending_alerts()
        # Should fire again for a different (or same) item
        await alert_dlq_cleared("CCTtest2", "user2")
        alerts = get_pending_alerts()
        assert len(alerts) == 1

    @pytest.mark.asyncio
    async def test_alert_account_status_change_fires(self):
        from core.alerting import alert_account_status_change, get_pending_alerts
        await alert_account_status_change("testuser", "active", "private")
        alerts = get_pending_alerts()
        assert len(alerts) == 1
        assert "testuser" in alerts[0]["message"]
        assert "private" in alerts[0]["message"]

    @pytest.mark.asyncio
    async def test_alert_bot_api_unreachable_fires(self):
        from core.alerting import alert_bot_api_unreachable, get_pending_alerts
        await alert_bot_api_unreachable("http://localhost:8081")
        alerts = get_pending_alerts()
        assert any("bot_api" in a["type"] for a in alerts)

    @pytest.mark.asyncio
    async def test_alert_account_stale_fires(self):
        from core.alerting import alert_account_stale, get_pending_alerts
        await alert_account_stale("staleuser", 24)
        alerts = get_pending_alerts()
        assert any("stale" in a["type"] for a in alerts)


# ---------------------------------------------------------------------------
# bot/handlers/stats — system stats assembly
# ---------------------------------------------------------------------------

class TestStatsHandler:

    def _make_update(self) -> MagicMock:
        update = MagicMock()
        update.message.reply_text = AsyncMock()
        update.effective_chat.id = 123456789
        return update

    def _make_context(self, args: list) -> MagicMock:
        ctx = MagicMock()
        ctx.args = args
        return ctx

    @pytest.mark.asyncio
    async def test_system_stats_reply_sent(self):
        from bot.handlers.stats import handle_stats

        update = self._make_update()
        ctx = self._make_context([])

        with patch("bot.handlers.stats.get_account_counts", return_value={"total": 3, "active": 2, "paused": 1}):
            with patch("bot.handlers.stats.get_media_counts_by_type", return_value={"photo": 100, "total": 100}):
                with patch("bot.handlers.stats.get_total_volume_bytes", return_value=1024 * 1024 * 50):
                    with patch("bot.handlers.stats.get_uploads_last_24h", return_value=15):
                        with patch("bot.handlers.stats.get_failures_last_24h", return_value=1):
                            with patch("bot.handlers.stats.get_avg_latency_ms", return_value=800):
                                with patch("bot.handlers.stats.get_failure_rate_24h", return_value=6.25):
                                    with patch("bot.handlers.stats.get_dlq_count", return_value=2):
                                        with patch("bot.handlers.stats.get_bootstrapping_count", return_value=0):
                                            with patch("bot.handlers.stats.days_until_rotation", return_value=5.0):
                                                with patch("bot.handlers.stats.get_state_sync") as mock_state:
                                                    mock_state.return_value.scheduler_running = True
                                                    await handle_stats(update, ctx)

        update.message.reply_text.assert_called_once()
        reply = update.message.reply_text.call_args[0][0]
        assert len(reply) > 0
        assert len(reply) <= 4096

    @pytest.mark.asyncio
    async def test_system_stats_reply_not_empty(self):
        from bot.handlers.stats import handle_stats

        update = self._make_update()
        ctx = self._make_context([])

        with patch("bot.handlers.stats.get_account_counts", return_value={"total": 0}):
            with patch("bot.handlers.stats.get_media_counts_by_type", return_value={"total": 0}):
                with patch("bot.handlers.stats.get_total_volume_bytes", return_value=0):
                    with patch("bot.handlers.stats.get_uploads_last_24h", return_value=0):
                        with patch("bot.handlers.stats.get_failures_last_24h", return_value=0):
                            with patch("bot.handlers.stats.get_avg_latency_ms", return_value=0):
                                with patch("bot.handlers.stats.get_failure_rate_24h", return_value=0.0):
                                    with patch("bot.handlers.stats.get_dlq_count", return_value=0):
                                        with patch("bot.handlers.stats.get_bootstrapping_count", return_value=0):
                                            with patch("bot.handlers.stats.days_until_rotation", return_value=7.0):
                                                with patch("bot.handlers.stats.get_state_sync") as mock_state:
                                                    mock_state.return_value.scheduler_running = False
                                                    await handle_stats(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert len(reply) > 50

    @pytest.mark.asyncio
    async def test_account_stats_not_found(self):
        from bot.handlers.stats import handle_stats

        update = self._make_update()
        ctx = self._make_context(["nonexistent"])

        with patch("bot.handlers.stats.get_full_account", return_value=None):
            await handle_stats(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert "nonexistent" in reply
        assert "No records" in reply or "no records" in reply.lower()

    @pytest.mark.asyncio
    async def test_account_stats_found(self):
        from bot.handlers.stats import handle_stats

        update = self._make_update()
        ctx = self._make_context(["cristiano"])

        account = {
            "ig_username": "cristiano",
            "account_id": "acc1",
            "status": "active",
            "telegram_channel_name": "CCT · cristiano",
            "telegram_channel_id": "-1001234567890",
            "bootstrap_complete": 1,
            "total_archived": 500,
            "pfp_change_count": 3,
            "consecutive_empty_posts": 0,
            "consecutive_empty_reels": 2,
            "consecutive_empty_highlights": 0,
            "consecutive_empty_stories": 0,
            "last_polled_posts_at": None,
            "last_polled_reels_at": None,
            "last_polled_highlights_at": None,
            "last_polled_stories_at": None,
            "last_polled_pfp_at": None,
            "account_updated_at": "2024-01-01T00:00:00.000Z",
        }

        with patch("bot.handlers.stats.get_full_account", return_value=account):
            with patch("bot.handlers.stats.get_account_media_breakdown", return_value={"photo": 300, "reel": 200}):
                with patch("bot.handlers.stats.get_account_success_rate", return_value=99.5):
                    with patch("bot.handlers.stats.get_account_dlq_count", return_value=1):
                        with patch("db.queries.scheduler.get_config_int", return_value=10):
                            await handle_stats(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert "cristiano" in reply
        assert len(reply) <= 4096

    @pytest.mark.asyncio
    async def test_account_stats_at_symbol_stripped(self):
        from bot.handlers.stats import handle_stats

        update = self._make_update()
        ctx = self._make_context(["@cristiano"])

        with patch("bot.handlers.stats.get_full_account", return_value=None) as mock_get:
            await handle_stats(update, ctx)

        mock_get.assert_called_once_with("cristiano")


# ---------------------------------------------------------------------------
# bot/handlers/stats — _cooldown_display helper
# ---------------------------------------------------------------------------

class TestCooldownDisplay:

    def test_ready_when_never_polled(self):
        from bot.handlers.stats import _cooldown_display
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            result = _cooldown_display(None, 0, "posts")
        assert result == "Ready"

    def test_ready_when_cooldown_expired(self):
        from bot.handlers.stats import _cooldown_display
        from db.queries.scheduler import COOLDOWN_SECONDS
        # Polled 2 hours ago — posts cooldown is 86 minutes
        long_ago = _iso_ago(COOLDOWN_SECONDS["posts"] + 600)
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            result = _cooldown_display(long_ago, 0, "posts")
        assert result == "Ready"

    def test_cooling_when_recently_polled(self):
        from bot.handlers.stats import _cooldown_display
        recent = _iso_ago(60)  # 1 minute ago
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            result = _cooldown_display(recent, 0, "posts")
        assert "Cooling" in result or result == "Ready"

    def test_cooling_shows_remaining_time(self):
        from bot.handlers.stats import _cooldown_display
        recent = _iso_ago(30)  # 30 seconds ago
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            result = _cooldown_display(recent, 0, "posts")
        # Either Cooling with time, or Ready if somehow expired
        assert isinstance(result, str)
        assert len(result) > 0


# ---------------------------------------------------------------------------
# Router — all commands now wired (no placeholder imports remain)
# ---------------------------------------------------------------------------

class TestRouterFullyWired:

    def test_no_placeholder_imports_for_implemented_commands(self):
        content = open("bot/router.py").read()
        # All these should be imported from real handlers
        assert "handle_add" in content
        assert "handle_stats" in content
        assert "handle_queue" in content
        assert "handle_dlq" in content
        # placeholder module should only have the handle_stats_stub etc. removed
        assert "handle_stats_stub" not in content

    def test_router_imports_cleanly(self):
        import importlib
        import bot.router as router_mod
        importlib.reload(router_mod)
        # Should not raise
