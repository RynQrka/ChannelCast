"""
tests/test_phase11.py

Phase 11 exit criteria:
- Recovery check fires only in idle windows (is_idle=True required)
- Public-again detection correctly resets status to 'active' and re-queues account
- Deleted account correctly stays permanently flagged, never auto-recovered
- Recovery events correctly logged (metrics) and alerted (bot owner)
- _schedule_next_recovery writes correct timestamp range to DB (5–7 days)
- _update_status: active recovery clears next_recovery_check_at
- _update_status: still-private reschedules next check
- check_recovery_due: all status/timestamp combinations
- Scheduler idle window calls run_recovery_cycle with is_idle=True
- Scheduler idle window calls rotate_if_due with idle=True
- get_db used at module level in recovery.py (patchable)
- run_recovery_cycle summary keys: recovered, still_private, deleted, error, skipped
- Recovery check for account with future schedule is skipped
- Recovery check for account with malformed timestamp treated as due
- Multiple accounts: each processed independently, errors don't stop others
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso_ago(seconds: float) -> str:
    dt = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _iso_from_now(seconds: float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _account(
    username: str = "testuser",
    account_id: str = "acc1",
    status: str = "private",
    next_recovery: str | None = None,
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "ig_username": username,
        "status": status,
        "next_recovery_check_at": next_recovery,
        "entity_id": "ent1",
        "telegram_channel_id": "-1001234",
        "total_archived": 0,
        "bootstrap_complete": 1,
        "pfp_change_count": 0,
        "consecutive_empty_posts": 0,
        "consecutive_empty_reels": 0,
        "consecutive_empty_highlights": 0,
        "consecutive_empty_stories": 0,
        "last_polled_posts_at": None,
        "last_polled_reels_at": None,
        "last_polled_highlights_at": None,
        "last_polled_stories_at": None,
        "last_polled_pfp_at": None,
        "updated_at": "2024-01-01T00:00:00Z",
        "created_at": "2024-01-01T00:00:00Z",
    }


@contextmanager
def recovery_db():
    """In-memory DB with accounts + entities tables for recovery tests."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript("""
        CREATE TABLE entities (
            entity_id TEXT PRIMARY KEY,
            group_id TEXT NOT NULL DEFAULT 'g1',
            ig_username TEXT NOT NULL UNIQUE,
            ig_username_clean TEXT NOT NULL DEFAULT '',
            telegram_channel_id TEXT,
            telegram_channel_name TEXT,
            status TEXT NOT NULL DEFAULT 'private',
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
        CREATE TABLE accounts (
            account_id TEXT PRIMARY KEY,
            entity_id TEXT NOT NULL UNIQUE,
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
    """)
    conn.commit()
    yield conn
    conn.close()


def mock_db(conn):
    @contextmanager
    def _fake():
        yield conn
    return _fake


# ---------------------------------------------------------------------------
# workers.recovery — check_recovery_due (comprehensive)
# ---------------------------------------------------------------------------

class TestCheckRecoveryDueComprehensive:

    def test_private_no_schedule_is_due(self):
        from workers.recovery import check_recovery_due
        assert check_recovery_due(_account("u", "a", "private", None)) is True

    def test_unavailable_no_schedule_is_due(self):
        from workers.recovery import check_recovery_due
        assert check_recovery_due(_account("u", "a", "unavailable", None)) is True

    def test_active_never_due(self):
        from workers.recovery import check_recovery_due
        assert check_recovery_due(_account("u", "a", "active", None)) is False

    def test_deleted_never_due(self):
        from workers.recovery import check_recovery_due
        assert check_recovery_due(_account("u", "a", "deleted", None)) is False

    def test_inactive_never_due(self):
        from workers.recovery import check_recovery_due
        assert check_recovery_due(_account("u", "a", "inactive", None)) is False

    def test_past_schedule_is_due(self):
        from workers.recovery import check_recovery_due
        past = _iso_ago(86400)  # 1 day ago
        assert check_recovery_due(_account("u", "a", "private", past)) is True

    def test_future_schedule_not_due(self):
        from workers.recovery import check_recovery_due
        future = _iso_from_now(86400)  # 1 day from now
        assert check_recovery_due(_account("u", "a", "private", future)) is False

    def test_malformed_timestamp_treated_as_due(self):
        from workers.recovery import check_recovery_due
        account = _account("u", "a", "private", "not-a-valid-timestamp")
        assert check_recovery_due(account) is True

    def test_exactly_now_is_due(self):
        from workers.recovery import check_recovery_due
        # Timestamp 1 second ago — should be due
        just_past = _iso_ago(1)
        assert check_recovery_due(_account("u", "a", "unavailable", just_past)) is True


# ---------------------------------------------------------------------------
# workers.recovery — _update_status with real DB
# ---------------------------------------------------------------------------

class TestUpdateStatus:

    def test_recovery_clears_next_check_at(self):
        """When status set to active, next_recovery_check_at must be NULL."""
        with recovery_db() as conn:
            conn.execute(
                "INSERT INTO entities (entity_id, ig_username, ig_username_clean, status) "
                "VALUES ('e1', 'testuser', 'testuser', 'private')"
            )
            conn.execute(
                "INSERT INTO accounts (account_id, entity_id, ig_username, "
                "next_recovery_check_at) VALUES ('a1', 'e1', 'testuser', '2024-01-01T00:00:00Z')"
            )
            conn.commit()

            with patch("workers.recovery.get_db", mock_db(conn)):
                with patch("workers.recovery.set_entity_status"):
                    from workers.recovery import _update_status
                    _update_status("testuser", "private", "active")

            row = conn.execute(
                "SELECT next_recovery_check_at FROM accounts WHERE ig_username = 'testuser'"
            ).fetchone()

        assert row["next_recovery_check_at"] is None

    def test_still_private_schedules_next_check(self):
        """When status stays private, next check must be scheduled."""
        with recovery_db() as conn:
            conn.execute(
                "INSERT INTO entities (entity_id, ig_username, ig_username_clean, status) "
                "VALUES ('e1', 'testuser', 'testuser', 'private')"
            )
            conn.execute(
                "INSERT INTO accounts (account_id, entity_id, ig_username) "
                "VALUES ('a1', 'e1', 'testuser')"
            )
            conn.commit()

            with patch("workers.recovery.get_db", mock_db(conn)):
                with patch("workers.recovery.set_entity_status"):
                    with patch("workers.recovery.get_config_int", return_value=5):
                        from workers.recovery import _update_status
                        _update_status("testuser", "active", "private")

            row = conn.execute(
                "SELECT next_recovery_check_at FROM accounts WHERE ig_username = 'testuser'"
            ).fetchone()

        # Should have a future timestamp
        assert row["next_recovery_check_at"] is not None


# ---------------------------------------------------------------------------
# workers.recovery — _schedule_next_recovery with real DB
# ---------------------------------------------------------------------------

class TestScheduleNextRecovery:

    def test_writes_future_timestamp(self):
        """Next recovery must be in the future (5–7 days)."""
        with recovery_db() as conn:
            conn.execute(
                "INSERT INTO accounts (account_id, entity_id, ig_username) "
                "VALUES ('a1', 'e1', 'testuser')"
            )
            conn.commit()

            with patch("workers.recovery.get_db", mock_db(conn)):
                with patch("workers.recovery.get_config_int", return_value=5):
                    from workers.recovery import _schedule_next_recovery
                    _schedule_next_recovery("testuser")

            row = conn.execute(
                "SELECT next_recovery_check_at FROM accounts WHERE ig_username = 'testuser'"
            ).fetchone()

        assert row["next_recovery_check_at"] is not None
        # Parse and verify it's in the future
        ts = datetime.fromisoformat(
            row["next_recovery_check_at"].replace("Z", "+00:00")
        )
        assert ts > datetime.now(timezone.utc)

    def test_timestamp_within_config_range(self):
        """Timestamp should be within 5–7 days from now."""
        with recovery_db() as conn:
            conn.execute(
                "INSERT INTO accounts (account_id, entity_id, ig_username) "
                "VALUES ('a1', 'e1', 'testuser')"
            )
            conn.commit()

            with patch("workers.recovery.get_db", mock_db(conn)):
                with patch("workers.recovery.get_config_int", side_effect=lambda k, fallback=5:
                           {"recovery_check_min_days": 5, "recovery_check_max_days": 7}.get(k, fallback)):
                    from workers.recovery import _schedule_next_recovery
                    _schedule_next_recovery("testuser")

            row = conn.execute(
                "SELECT next_recovery_check_at FROM accounts WHERE ig_username = 'testuser'"
            ).fetchone()

        ts = datetime.fromisoformat(row["next_recovery_check_at"].replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        delta_days = (ts - now).total_seconds() / 86400
        assert 4.9 <= delta_days <= 7.1  # slight tolerance for execution time


# ---------------------------------------------------------------------------
# workers.recovery — run_recovery_check end-to-end scenarios
# ---------------------------------------------------------------------------

class TestRunRecoveryCheckEndToEnd:

    @pytest.mark.asyncio
    async def test_recovered_sets_active_and_logs_metric(self):
        """Full recovery: profile public → active status + metric logged."""
        import instaloader

        account = _account("pubuser", "acc1", "private")
        mock_profile = MagicMock()
        mock_profile.is_private = False

        with patch("workers.recovery.get_loader"):
            with patch("instaloader.Profile.from_username", return_value=mock_profile):
                with patch("workers.recovery.set_entity_status") as mock_set:
                    with patch("workers.recovery.alert_account_status_change",
                               new=AsyncMock()):
                        with patch("workers.recovery._log_metric") as mock_log:
                            with patch("workers.recovery.get_db") as mock_gdb:
                                mock_conn = MagicMock()
                                mock_conn.__enter__ = MagicMock(return_value=mock_conn)
                                mock_conn.__exit__ = MagicMock(return_value=False)
                                mock_gdb.return_value = mock_conn
                                from workers.recovery import run_recovery_check
                                result = await run_recovery_check(account)

        assert result == "recovered"
        mock_set.assert_called_with("pubuser", "active")
        mock_log.assert_called_with("acc1", "account_status_change", detail="recovered")

    @pytest.mark.asyncio
    async def test_recovered_fires_status_change_alert(self):
        """Recovery must send account_status_change alert."""
        import instaloader

        account = _account("pubuser", "acc1", "unavailable")
        mock_profile = MagicMock()
        mock_profile.is_private = False

        with patch("workers.recovery.get_loader"):
            with patch("instaloader.Profile.from_username", return_value=mock_profile):
                with patch("workers.recovery.set_entity_status"):
                    with patch("workers.recovery.alert_account_status_change",
                               new=AsyncMock()) as mock_alert:
                        with patch("workers.recovery._log_metric"):
                            with patch("workers.recovery.get_db") as mock_gdb:
                                mock_conn = MagicMock()
                                mock_conn.__enter__ = MagicMock(return_value=mock_conn)
                                mock_conn.__exit__ = MagicMock(return_value=False)
                                mock_gdb.return_value = mock_conn
                                from workers.recovery import run_recovery_check
                                await run_recovery_check(account)

        mock_alert.assert_called_once_with("pubuser", "unavailable", "active")

    @pytest.mark.asyncio
    async def test_deleted_sets_deleted_status_permanently(self):
        """Deleted account must be set to 'deleted' — never recoverable."""
        import instaloader

        account = _account("gonuser", "acc1", "unavailable")

        with patch("workers.recovery.get_loader"):
            with patch(
                "instaloader.Profile.from_username",
                side_effect=instaloader.exceptions.ProfileNotExistsException("gone"),
            ):
                with patch("workers.recovery.set_entity_status") as mock_set:
                    with patch("workers.recovery.alert_account_status_change",
                               new=AsyncMock()):
                        with patch("workers.recovery._log_metric"):
                            from workers.recovery import run_recovery_check
                            result = await run_recovery_check(account)

        assert result == "deleted"
        mock_set.assert_called_with("gonuser", "deleted")

    @pytest.mark.asyncio
    async def test_deleted_does_not_reschedule(self):
        """Deleted accounts must never have next_recovery_check_at set."""
        import instaloader

        account = _account("gonuser", "acc1", "unavailable")

        with patch("workers.recovery.get_loader"):
            with patch(
                "instaloader.Profile.from_username",
                side_effect=instaloader.exceptions.ProfileNotExistsException("gone"),
            ):
                with patch("workers.recovery.set_entity_status"):
                    with patch("workers.recovery.alert_account_status_change",
                               new=AsyncMock()):
                        with patch("workers.recovery._log_metric"):
                            with patch("workers.recovery._schedule_next_recovery") as mock_sched:
                                from workers.recovery import run_recovery_check
                                await run_recovery_check(account)

        mock_sched.assert_not_called()

    @pytest.mark.asyncio
    async def test_still_private_reschedules_only(self):
        """Still private → rescheduled, status NOT changed, no alert."""
        import instaloader

        account = _account("privuser", "acc1", "private")
        mock_profile = MagicMock()
        mock_profile.is_private = True

        with patch("workers.recovery.get_loader"):
            with patch("instaloader.Profile.from_username", return_value=mock_profile):
                with patch("workers.recovery.set_entity_status") as mock_set:
                    with patch("workers.recovery.alert_account_status_change",
                               new=AsyncMock()) as mock_alert:
                        with patch("workers.recovery._schedule_next_recovery") as mock_sched:
                            with patch("workers.recovery._log_metric"):
                                from workers.recovery import run_recovery_check
                                result = await run_recovery_check(account)

        assert result == "still_private"
        mock_set.assert_not_called()      # status must NOT change
        mock_alert.assert_not_called()    # no status change alert
        mock_sched.assert_called_with("privuser")

    @pytest.mark.asyncio
    async def test_error_reschedules_without_status_change(self):
        """Unexpected error → rescheduled, status unchanged, result='error'."""
        account = _account("erruser", "acc1", "unavailable")

        with patch("workers.recovery.get_loader"):
            with patch(
                "instaloader.Profile.from_username",
                side_effect=Exception("timeout"),
            ):
                with patch("workers.recovery.set_entity_status") as mock_set:
                    with patch("workers.recovery._schedule_next_recovery") as mock_sched:
                        from workers.recovery import run_recovery_check
                        result = await run_recovery_check(account)

        assert result == "error"
        mock_set.assert_not_called()
        mock_sched.assert_called_with("erruser")


# ---------------------------------------------------------------------------
# workers.recovery — run_recovery_cycle integration
# ---------------------------------------------------------------------------

class TestRunRecoveryCycleIntegration:

    @pytest.mark.asyncio
    async def test_not_idle_returns_skipped(self):
        from workers.recovery import run_recovery_cycle
        result = await run_recovery_cycle(is_idle=False)
        assert result["skipped"] == 1
        assert result["recovered"] == 0

    @pytest.mark.asyncio
    async def test_only_due_accounts_processed(self):
        """Active and future-scheduled accounts must not be checked."""
        from workers.recovery import run_recovery_cycle

        accounts = [
            _account("user1", "a1", "active", None),         # not due: active
            _account("user2", "a2", "deleted", None),         # not due: deleted
            _account("user3", "a3", "private", _iso_from_now(86400)),  # not due: future
            _account("user4", "a4", "private", None),         # due
            _account("user5", "a5", "unavailable", _iso_ago(3600)),    # due
        ]

        with patch("workers.recovery.get_all_full_accounts", return_value=accounts):
            with patch("workers.recovery.run_recovery_check",
                       new=AsyncMock(return_value="still_private")) as mock_check:
                result = await run_recovery_cycle(is_idle=True)

        assert mock_check.call_count == 2  # only user4 and user5
        assert result["still_private"] == 2

    @pytest.mark.asyncio
    async def test_error_in_one_does_not_stop_others(self):
        """Exception in one account check must not stop remaining accounts."""
        from workers.recovery import run_recovery_cycle

        accounts = [
            _account("user1", "a1", "private", None),
            _account("user2", "a2", "private", None),
            _account("user3", "a3", "private", None),
        ]

        outcomes = ["recovered", "error", "still_private"]
        idx = 0

        async def fake_check(account):
            nonlocal idx
            result = outcomes[idx]
            idx += 1
            if result == "error":
                raise Exception("network failure")
            return result

        with patch("workers.recovery.get_all_full_accounts", return_value=accounts):
            with patch("workers.recovery.run_recovery_check", side_effect=fake_check):
                result = await run_recovery_cycle(is_idle=True)

        # Despite error in account 2, all 3 processed
        assert result["recovered"] == 1
        assert result["error"] == 1
        assert result["still_private"] == 1

    @pytest.mark.asyncio
    async def test_summary_has_all_keys(self):
        from workers.recovery import run_recovery_cycle
        with patch("workers.recovery.get_all_full_accounts", return_value=[]):
            result = await run_recovery_cycle(is_idle=True)
        for key in ("recovered", "still_private", "deleted", "error", "skipped"):
            assert key in result

    @pytest.mark.asyncio
    async def test_zero_due_returns_all_zeros(self):
        """No due accounts → all summary values 0."""
        from workers.recovery import run_recovery_cycle

        accounts = [
            _account("u1", "a1", "active"),  # not due
            _account("u2", "a2", "deleted"), # not due
        ]

        with patch("workers.recovery.get_all_full_accounts", return_value=accounts):
            with patch("workers.recovery.run_recovery_check",
                       new=AsyncMock()) as mock_check:
                result = await run_recovery_cycle(is_idle=True)

        mock_check.assert_not_called()
        assert all(v == 0 for v in result.values())


# ---------------------------------------------------------------------------
# workers.scheduler — idle window integration
# ---------------------------------------------------------------------------

class TestSchedulerIdleIntegration:

    @pytest.mark.asyncio
    async def test_idle_tasks_calls_recovery_cycle(self):
        """_run_idle_tasks must call run_recovery_cycle with is_idle=True."""
        from workers.scheduler import _run_idle_tasks

        with patch("workers.scheduler.run_recovery_cycle",
                   new=AsyncMock(return_value={
                       "recovered": 0, "still_private": 0,
                       "deleted": 0, "error": 0, "skipped": 0
                   })) as mock_recovery:
            with patch("workers.scheduler.rotate_if_due", return_value=False):
                await _run_idle_tasks()

        mock_recovery.assert_called_once_with(is_idle=True)

    @pytest.mark.asyncio
    async def test_idle_tasks_calls_rotate_if_due(self):
        """_run_idle_tasks must call rotate_if_due with idle=True."""
        from workers.scheduler import _run_idle_tasks

        with patch("workers.scheduler.run_recovery_cycle",
                   new=AsyncMock(return_value={
                       "recovered": 0, "still_private": 0,
                       "deleted": 0, "error": 0, "skipped": 0
                   })):
            with patch("workers.scheduler.rotate_if_due",
                       return_value=False) as mock_rotate:
                await _run_idle_tasks()

        mock_rotate.assert_called_once_with(idle=True)

    @pytest.mark.asyncio
    async def test_idle_tasks_alerts_on_rotation(self):
        """When session rotated, an alert must be queued for the owner."""
        from workers.scheduler import _run_idle_tasks
        from core.alerting import clear_all_dedup, get_pending_alerts
        clear_all_dedup()

        with patch("workers.scheduler.run_recovery_cycle",
                   new=AsyncMock(return_value={
                       "recovered": 0, "still_private": 0,
                       "deleted": 0, "error": 0, "skipped": 0
                   })):
            with patch("workers.scheduler.rotate_if_due", return_value=True):
                await _run_idle_tasks()

        # alert_session_rotated queues an alert when bot is not connected
        alerts = get_pending_alerts()
        assert any("session_rotated" in a.get("type", "") for a in alerts),             f"Expected session_rotated alert, got: {[a['type'] for a in alerts]}"

    @pytest.mark.asyncio
    async def test_idle_tasks_recovery_error_does_not_crash(self):
        """Recovery error in idle tasks must not propagate."""
        from workers.scheduler import _run_idle_tasks

        with patch("workers.scheduler.run_recovery_cycle",
                   new=AsyncMock(side_effect=Exception("recovery crashed"))):
            with patch("workers.scheduler.rotate_if_due", return_value=False):
                # Must not raise
                await _run_idle_tasks()

    @pytest.mark.asyncio
    async def test_idle_tasks_rotation_error_does_not_crash(self):
        """Rotation error in idle tasks must not propagate."""
        from workers.scheduler import _run_idle_tasks

        with patch("workers.scheduler.run_recovery_cycle",
                   new=AsyncMock(return_value={
                       "recovered": 0, "still_private": 0,
                       "deleted": 0, "error": 0, "skipped": 0
                   })):
            with patch("workers.scheduler.rotate_if_due",
                       side_effect=Exception("rotation crashed")):
                # Must not raise
                await _run_idle_tasks()

    @pytest.mark.asyncio
    async def test_scheduler_tick_calls_idle_tasks_when_nothing_ready(self):
        """When all accounts are in cooldown, _run_idle_tasks must be called."""
        from workers.scheduler import _scheduler_tick

        async def noop_scrape(account, types):
            return {}

        with patch("workers.scheduler.get_accounts_for_scheduler", return_value=[]):
            with patch("workers.scheduler.bootstrap_lane") as mock_lane:
                mock_lane.pop_next = AsyncMock(return_value=None)
                with patch("workers.scheduler._run_idle_tasks",
                           new=AsyncMock()) as mock_idle:
                    with patch("workers.scheduler._interruptible_sleep",
                               new=AsyncMock()):
                        with patch("workers.scheduler.update_state",
                                   new=AsyncMock()):
                            await _scheduler_tick(noop_scrape)

        mock_idle.assert_called_once()


# ---------------------------------------------------------------------------
# workers.recovery — get_db at module level
# ---------------------------------------------------------------------------

class TestRecoveryModuleLevelImports:

    def test_get_db_importable_from_recovery(self):
        """get_db must be a module-level attribute for test patching."""
        import workers.recovery as rec
        assert hasattr(rec, "get_db"), \
            "get_db must be imported at module level in workers/recovery.py"

    def test_set_entity_status_importable_from_recovery(self):
        import workers.recovery as rec
        assert hasattr(rec, "set_entity_status")

    def test_get_config_int_importable_from_recovery(self):
        import workers.recovery as rec
        assert hasattr(rec, "get_config_int")

    def test_alert_account_status_change_importable_from_recovery(self):
        import workers.recovery as rec
        assert hasattr(rec, "alert_account_status_change")

    def test_run_recovery_cycle_importable_from_scheduler(self):
        """Scheduler must import run_recovery_cycle at module level."""
        import workers.scheduler as sched
        assert hasattr(sched, "run_recovery_cycle")

    def test_rotate_if_due_importable_from_scheduler(self):
        """Scheduler must be able to call rotate_if_due (via idle tasks)."""
        from workers.scheduler import _run_idle_tasks
        # Just verify it imports without error
        assert callable(_run_idle_tasks)


# ---------------------------------------------------------------------------
# Recovery alert content verification
# ---------------------------------------------------------------------------

class TestRecoveryAlertContent:

    @pytest.mark.asyncio
    async def test_recovered_alert_contains_username(self):
        """Status change alert message must contain the username."""
        import instaloader
        from core.alerting import clear_all_dedup, get_pending_alerts

        clear_all_dedup()
        account = _account("cristiano", "acc1", "private")
        mock_profile = MagicMock()
        mock_profile.is_private = False

        # Use real alerting (no bot — will queue)
        with patch("workers.recovery.get_loader"):
            with patch("instaloader.Profile.from_username", return_value=mock_profile):
                with patch("workers.recovery.set_entity_status"):
                    with patch("workers.recovery._log_metric"):
                        with patch("workers.recovery.get_db") as mock_gdb:
                            mock_conn = MagicMock()
                            mock_conn.__enter__ = MagicMock(return_value=mock_conn)
                            mock_conn.__exit__ = MagicMock(return_value=False)
                            mock_gdb.return_value = mock_conn
                            from workers.recovery import run_recovery_check
                            await run_recovery_check(account)

        alerts = get_pending_alerts()
        assert any("cristiano" in a["message"] for a in alerts)

    @pytest.mark.asyncio
    async def test_deleted_alert_contains_username_and_status(self):
        """Deleted alert must mention username and 'deleted' in message."""
        import instaloader
        from core.alerting import clear_all_dedup, get_pending_alerts

        clear_all_dedup()
        account = _account("deleteduser", "acc1", "unavailable")

        with patch("workers.recovery.get_loader"):
            with patch(
                "instaloader.Profile.from_username",
                side_effect=instaloader.exceptions.ProfileNotExistsException("gone"),
            ):
                with patch("workers.recovery.set_entity_status"):
                    with patch("workers.recovery._log_metric"):
                        from workers.recovery import run_recovery_check
                        await run_recovery_check(account)

        alerts = get_pending_alerts()
        assert any("deleteduser" in a["message"] for a in alerts)
        assert any("deleted" in a["message"] for a in alerts)
