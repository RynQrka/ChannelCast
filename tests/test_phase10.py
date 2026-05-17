"""
tests/test_phase10.py

Phase 10 exit criteria:
- Alerting: set_bot_app() injects bot, alert_owner() calls bot.send_message()
- Alerting: falls back to log+queue when bot not connected
- Alerting: dedup preserved after Phase 10 wiring
- Recovery: check_recovery_due() correct logic for private/unavailable/deleted
- Recovery: run_recovery_check() recovered → status=active + alert fired
- Recovery: run_recovery_check() still private → status unchanged + rescheduled
- Recovery: run_recovery_check() deleted → status=deleted + alert fired
- Recovery: run_recovery_cycle() only runs when is_idle=True
- Recovery: run_recovery_cycle() skips non-due accounts
- Monitor: _check_failure_rate() alerts when rate > threshold
- Monitor: _check_stale_accounts() alerts for accounts with no recent poll
- Monitor: _check_dlq_auto_retry() runs every 24h, not more frequently
- Monitor: _check_bot_api() alerts when local API unreachable
- scheduler: SessionExpiredSignal triggers alert_session_expired
- scheduler: rate limit triggers alert_rate_limit
- dlq_worker: _alert_dlq_cleared calls alert_dlq_cleared
- dlq_worker: _alert_dlq_abandoned calls alert_dlq_abandoned
- dlq_worker: _check_dlq_threshold_alert calls alert_dlq_threshold
- scraper: _handle_account_gone calls alert_account_status_change
- main.py: startup() returns (False, None) on health check failure
- main.py: set_bot_app() called during startup
- main.py: cleanup sweep registered during startup
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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
        "last_polled_posts_at": None,
        "last_polled_reels_at": None,
        "last_polled_highlights_at": None,
        "last_polled_stories_at": None,
        "last_polled_pfp_at": None,
        "pfp_change_count": 0,
        "consecutive_empty_posts": 0,
        "consecutive_empty_reels": 0,
        "consecutive_empty_highlights": 0,
        "consecutive_empty_stories": 0,
        "updated_at": "2024-01-01T00:00:00Z",
        "created_at": "2024-01-01T00:00:00Z",
    }


def _iso_ago(seconds: float) -> str:
    dt = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _iso_from_now(seconds: float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ---------------------------------------------------------------------------
# core.alerting — Phase 10 bot wiring
# ---------------------------------------------------------------------------

class TestAlertingBotWiring:

    def setup_method(self):
        import core.alerting as alerting
        alerting._bot_app = None
        alerting.clear_all_dedup()

    def teardown_method(self):
        import core.alerting as alerting
        alerting._bot_app = None
        alerting.clear_all_dedup()

    @pytest.mark.asyncio
    async def test_set_bot_app_injects_reference(self):
        import core.alerting as alerting
        mock_app = MagicMock()
        alerting.set_bot_app(mock_app)
        assert alerting._bot_app is mock_app

    @pytest.mark.asyncio
    async def test_alert_calls_send_message_when_bot_set(self):
        import core.alerting as alerting

        mock_bot = AsyncMock()
        mock_app = MagicMock()
        mock_app.bot = mock_bot
        mock_bot.send_message = AsyncMock()

        alerting.set_bot_app(mock_app)
        await alerting.alert_owner("test_type", "Test message")

        mock_bot.send_message.assert_called_once()
        call_kwargs = mock_bot.send_message.call_args
        assert call_kwargs.kwargs.get("chat_id") or call_kwargs.args

    @pytest.mark.asyncio
    async def test_alert_sends_to_owner_chat_id(self):
        import core.alerting as alerting
        from core.config import OWNER_CHAT_ID

        mock_bot = AsyncMock()
        mock_app = MagicMock()
        mock_app.bot = mock_bot
        mock_bot.send_message = AsyncMock()

        alerting.set_bot_app(mock_app)
        await alerting.alert_owner("test_owner", "Owner message")

        call_kwargs = mock_bot.send_message.call_args
        sent_chat_id = (
            call_kwargs.kwargs.get("chat_id")
            or (call_kwargs.args[0] if call_kwargs.args else None)
        )
        assert str(sent_chat_id) == str(OWNER_CHAT_ID)

    @pytest.mark.asyncio
    async def test_alert_falls_back_to_queue_when_no_bot(self):
        import core.alerting as alerting

        alerting._bot_app = None
        await alerting.alert_owner("fallback_test", "Fallback message")
        alerts = alerting.get_pending_alerts()
        assert any(a["type"] == "fallback_test" for a in alerts)

    @pytest.mark.asyncio
    async def test_alert_send_failure_does_not_raise(self):
        import core.alerting as alerting

        mock_bot = AsyncMock()
        mock_app = MagicMock()
        mock_app.bot = mock_bot
        mock_bot.send_message = AsyncMock(side_effect=Exception("network error"))

        alerting.set_bot_app(mock_app)
        # Must not raise
        await alerting.alert_owner("fail_test", "This will fail delivery")

    @pytest.mark.asyncio
    async def test_dedup_still_works_with_bot_set(self):
        import core.alerting as alerting

        mock_bot = AsyncMock()
        mock_app = MagicMock()
        mock_app.bot = mock_bot
        mock_bot.send_message = AsyncMock()

        alerting.set_bot_app(mock_app)
        await alerting.alert_owner("dedup_test", "First")
        await alerting.alert_owner("dedup_test", "Second — suppressed")

        assert mock_bot.send_message.call_count == 1

    @pytest.mark.asyncio
    async def test_alert_message_includes_channelcast_prefix(self):
        import core.alerting as alerting

        mock_bot = AsyncMock()
        mock_app = MagicMock()
        mock_app.bot = mock_bot
        mock_bot.send_message = AsyncMock()

        alerting.set_bot_app(mock_app)
        await alerting.alert_owner("prefix_test", "Body content here")

        sent_text = mock_bot.send_message.call_args.kwargs.get("text", "")
        assert "ChannelCast" in sent_text


# ---------------------------------------------------------------------------
# workers.recovery — check_recovery_due
# ---------------------------------------------------------------------------

class TestCheckRecoveryDue:

    def test_active_account_not_due(self):
        from workers.recovery import check_recovery_due
        account = _account(status="active")
        assert check_recovery_due(account) is False

    def test_deleted_account_not_due(self):
        from workers.recovery import check_recovery_due
        account = _account(status="deleted")
        assert check_recovery_due(account) is False

    def test_private_account_with_no_schedule_is_due(self):
        from workers.recovery import check_recovery_due
        account = _account(status="private", next_recovery=None)
        assert check_recovery_due(account) is True

    def test_unavailable_account_with_no_schedule_is_due(self):
        from workers.recovery import check_recovery_due
        account = _account(status="unavailable", next_recovery=None)
        assert check_recovery_due(account) is True

    def test_private_account_past_schedule_is_due(self):
        from workers.recovery import check_recovery_due
        past = _iso_ago(3600)  # 1 hour ago
        account = _account(status="private", next_recovery=past)
        assert check_recovery_due(account) is True

    def test_private_account_future_schedule_not_due(self):
        from workers.recovery import check_recovery_due
        future = _iso_from_now(3600)  # 1 hour from now
        account = _account(status="private", next_recovery=future)
        assert check_recovery_due(account) is False

    def test_inactive_account_not_due(self):
        from workers.recovery import check_recovery_due
        account = _account(status="inactive")
        assert check_recovery_due(account) is False


# ---------------------------------------------------------------------------
# workers.recovery — run_recovery_check
# ---------------------------------------------------------------------------

class TestRunRecoveryCheck:

    @pytest.mark.asyncio
    async def test_recovered_account_returns_recovered(self):
        """Public profile → 'recovered', status set to active."""
        from workers.recovery import run_recovery_check
        import instaloader

        account = _account(status="private")
        mock_profile = MagicMock()
        mock_profile.is_private = False

        with patch("workers.recovery.get_loader"):
            with patch("instaloader.Profile.from_username", return_value=mock_profile):
                with patch("workers.recovery._update_status") as mock_update:
                    with patch("workers.recovery.alert_account_status_change",
                               new=AsyncMock()):
                        with patch("workers.recovery._log_metric"):
                            result = await run_recovery_check(account)

        assert result == "recovered"
        mock_update.assert_called_with("testuser", "private", "active")

    @pytest.mark.asyncio
    async def test_still_private_returns_still_private(self):
        """Private profile → 'still_private', schedule updated."""
        from workers.recovery import run_recovery_check
        import instaloader

        account = _account(status="private")
        mock_profile = MagicMock()
        mock_profile.is_private = True

        with patch("workers.recovery.get_loader"):
            with patch("instaloader.Profile.from_username", return_value=mock_profile):
                with patch("workers.recovery._schedule_next_recovery") as mock_sched:
                    with patch("workers.recovery._log_metric"):
                        result = await run_recovery_check(account)

        assert result == "still_private"
        mock_sched.assert_called_with("testuser")

    @pytest.mark.asyncio
    async def test_deleted_account_returns_deleted(self):
        """ProfileNotExistsException → 'deleted', status set to deleted."""
        from workers.recovery import run_recovery_check
        import instaloader

        account = _account(status="unavailable")

        with patch("workers.recovery.get_loader"):
            with patch(
                "instaloader.Profile.from_username",
                side_effect=instaloader.exceptions.ProfileNotExistsException("gone"),
            ):
                with patch("workers.recovery._update_status") as mock_update:
                    with patch("workers.recovery.alert_account_status_change",
                               new=AsyncMock()):
                        with patch("workers.recovery._log_metric"):
                            result = await run_recovery_check(account)

        assert result == "deleted"
        mock_update.assert_called_with("testuser", "unavailable", "deleted")

    @pytest.mark.asyncio
    async def test_private_exception_returns_still_private(self):
        """PrivateProfileNotFollowedException → 'still_private'."""
        from workers.recovery import run_recovery_check
        import instaloader

        account = _account(status="private")

        with patch("workers.recovery.get_loader"):
            with patch(
                "instaloader.Profile.from_username",
                side_effect=instaloader.exceptions.PrivateProfileNotFollowedException("private"),
            ):
                with patch("workers.recovery._schedule_next_recovery"):
                    with patch("workers.recovery._log_metric"):
                        result = await run_recovery_check(account)

        assert result == "still_private"

    @pytest.mark.asyncio
    async def test_error_returns_error(self):
        """Unexpected exception → 'error', rescheduled."""
        from workers.recovery import run_recovery_check

        account = _account(status="private")

        with patch("workers.recovery.get_loader"):
            with patch(
                "instaloader.Profile.from_username",
                side_effect=Exception("network timeout"),
            ):
                with patch("workers.recovery._schedule_next_recovery"):
                    result = await run_recovery_check(account)

        assert result == "error"


# ---------------------------------------------------------------------------
# workers.recovery — run_recovery_cycle
# ---------------------------------------------------------------------------

class TestRunRecoveryCycle:

    @pytest.mark.asyncio
    async def test_skips_when_not_idle(self):
        from workers.recovery import run_recovery_cycle
        result = await run_recovery_cycle(is_idle=False)
        assert result["skipped"] == 1

    @pytest.mark.asyncio
    async def test_empty_when_no_due_accounts(self):
        from workers.recovery import run_recovery_cycle
        with patch("workers.recovery.get_all_full_accounts", return_value=[]):
            result = await run_recovery_cycle(is_idle=True)
        assert result == {"recovered": 0, "still_private": 0, "deleted": 0, "error": 0, "skipped": 0}

    @pytest.mark.asyncio
    async def test_processes_due_accounts(self):
        from workers.recovery import run_recovery_cycle

        accounts = [
            _account("user1", "acc1", status="private", next_recovery=None),
            _account("user2", "acc2", status="active"),   # not due
        ]

        with patch("workers.recovery.get_all_full_accounts", return_value=accounts):
            with patch("workers.recovery.run_recovery_check",
                       new=AsyncMock(return_value="recovered")) as mock_check:
                result = await run_recovery_cycle(is_idle=True)

        # Only the private (due) account should be checked
        mock_check.assert_called_once()
        assert result["recovered"] == 1

    @pytest.mark.asyncio
    async def test_summary_counts_correct(self):
        from workers.recovery import run_recovery_cycle

        accounts = [
            _account("u1", "a1", status="private", next_recovery=None),
            _account("u2", "a2", status="unavailable", next_recovery=None),
        ]

        outcomes = ["recovered", "still_private"]
        idx = 0

        async def fake_check(account):
            nonlocal idx
            result = outcomes[idx]
            idx += 1
            return result

        with patch("workers.recovery.get_all_full_accounts", return_value=accounts):
            with patch("workers.recovery.run_recovery_check", side_effect=fake_check):
                result = await run_recovery_cycle(is_idle=True)

        assert result["recovered"] == 1
        assert result["still_private"] == 1


# ---------------------------------------------------------------------------
# core.monitor — metric checks
# ---------------------------------------------------------------------------

class TestMonitorChecks:

    @pytest.mark.asyncio
    async def test_check_failure_rate_fires_alert_above_threshold(self):
        from core.monitor import _check_failure_rate

        with patch("core.monitor.get_config_int", return_value=5):
            with patch("core.monitor.get_upload_failure_rate_last_hour", return_value=12.0):
                with patch("core.monitor.alert_upload_failure_rate",
                           new=AsyncMock()) as mock_alert:
                    await _check_failure_rate()

        mock_alert.assert_called_once_with(12.0, 5.0)

    @pytest.mark.asyncio
    async def test_check_failure_rate_no_alert_below_threshold(self):
        from core.monitor import _check_failure_rate

        with patch("core.monitor.get_config_int", return_value=5):
            with patch("core.monitor.get_upload_failure_rate_last_hour", return_value=2.0):
                with patch("core.monitor.alert_upload_failure_rate",
                           new=AsyncMock()) as mock_alert:
                    await _check_failure_rate()

        mock_alert.assert_not_called()

    @pytest.mark.asyncio
    async def test_check_stale_accounts_fires_alert(self):
        from core.monitor import _check_stale_accounts

        accounts = [_account("staleuser", "acc1", status="active")]

        with patch("core.monitor.get_config_int", return_value=24):
            with patch("core.monitor.get_all_full_accounts", return_value=accounts):
                with patch("core.monitor.get_last_poll_within_hours", return_value=False):
                    with patch("core.monitor.alert_account_stale",
                               new=AsyncMock()) as mock_alert:
                        await _check_stale_accounts()

        mock_alert.assert_called_once_with("staleuser", 24)

    @pytest.mark.asyncio
    async def test_check_stale_accounts_no_alert_when_recent(self):
        from core.monitor import _check_stale_accounts

        accounts = [_account("freshuser", "acc1", status="active")]

        with patch("core.monitor.get_config_int", return_value=24):
            with patch("core.monitor.get_all_full_accounts", return_value=accounts):
                with patch("core.monitor.get_last_poll_within_hours", return_value=True):
                    with patch("core.monitor.alert_account_stale",
                               new=AsyncMock()) as mock_alert:
                        await _check_stale_accounts()

        mock_alert.assert_not_called()

    @pytest.mark.asyncio
    async def test_check_bot_api_alerts_on_unreachable(self):
        from core.monitor import _check_bot_api
        import httpx

        with patch("core.monitor.LOCAL_BOT_API_REQUIRED", True):
            with patch("core.monitor.alert_bot_api_unreachable", new=AsyncMock()) as mock_alert:
                with patch("core.monitor.httpx.AsyncClient") as mock_client_cls:
                    mock_client = AsyncMock()
                    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                    mock_client.__aexit__ = AsyncMock(return_value=False)
                    mock_client.get.side_effect = httpx.ConnectError("refused")
                    mock_client_cls.return_value = mock_client

                    await _check_bot_api()

        mock_alert.assert_called_once()

    @pytest.mark.asyncio
    async def test_check_dlq_retry_runs_after_24h(self):
        import core.monitor as monitor_mod
        monitor_mod._last_dlq_retry = None  # reset

        from core.monitor import _check_dlq_auto_retry

        with patch("core.monitor.get_config_int", return_value=24):
            with patch("core.monitor.run_dlq_cycle",
                       new=AsyncMock(return_value={"cleared": 0})) as mock_cycle:
                await _check_dlq_auto_retry()

        mock_cycle.assert_called_once()
        monitor_mod._last_dlq_retry = None  # cleanup

    @pytest.mark.asyncio
    async def test_check_dlq_retry_skips_if_recently_run(self):
        import core.monitor as monitor_mod
        from core.monitor import _check_dlq_auto_retry

        # Set last retry to 1 hour ago
        monitor_mod._last_dlq_retry = datetime.now(timezone.utc) - timedelta(hours=1)

        with patch("core.monitor.get_config_int", return_value=24):
            with patch("core.monitor.run_dlq_cycle",
                       new=AsyncMock()) as mock_cycle:
                await _check_dlq_auto_retry()

        mock_cycle.assert_not_called()
        monitor_mod._last_dlq_retry = None  # cleanup


# ---------------------------------------------------------------------------
# Worker alert wiring — integration verification
# ---------------------------------------------------------------------------

class TestWorkerAlertWiring:

    @pytest.mark.asyncio
    async def test_scheduler_rate_limit_calls_alert(self):
        """_handle_rate_limit must call alert_rate_limit."""
        from workers.scheduler import _handle_rate_limit

        with patch("workers.scheduler.get_config_int", return_value=15):
            with patch("workers.scheduler.alert_rate_limit", new=AsyncMock()) as mock_alert:
                with patch("workers.scheduler._interruptible_sleep", new=AsyncMock()):
                    with patch("workers.scheduler.update_state", new=AsyncMock()):
                        await _handle_rate_limit()

        mock_alert.assert_called_once()
        call_arg = mock_alert.call_args[0][0]
        assert isinstance(call_arg, float)

    @pytest.mark.asyncio
    async def test_dlq_worker_threshold_calls_alert(self):
        """_check_dlq_threshold_alert must call alert_dlq_threshold at threshold."""
        from workers.dlq_worker import _check_dlq_threshold_alert

        with patch("workers.dlq_worker.get_config_int", return_value=10):
            with patch("workers.dlq_worker.get_dlq_count", return_value=10):
                with patch("workers.dlq_worker.alert_dlq_threshold",
                           new=AsyncMock()) as mock_alert:
                    await _check_dlq_threshold_alert()

        mock_alert.assert_called_once_with(10, 10)

    @pytest.mark.asyncio
    async def test_dlq_worker_cleared_calls_alert(self):
        """_alert_dlq_cleared must call alert_dlq_cleared."""
        from workers.dlq_worker import _alert_dlq_cleared

        entry = {
            "dlq_id": "d1",
            "account_id": "acc1",
            "ig_media_id": "igm1",
            "uqid": "CCTtestXXXXX",
        }

        with patch("workers.dlq_worker.alert_dlq_cleared", new=AsyncMock()) as mock_alert:
            with patch("workers.dlq_worker._get_username", new=AsyncMock(return_value="testuser")):
                await _alert_dlq_cleared(entry, "CCTtestXXXXX")

        mock_alert.assert_called_once_with("CCTtestXXXXX", "testuser")

    @pytest.mark.asyncio
    async def test_dlq_worker_abandoned_calls_alert(self):
        """_alert_dlq_abandoned must call alert_dlq_abandoned."""
        from workers.dlq_worker import _alert_dlq_abandoned

        entry = {
            "dlq_id": "d1",
            "account_id": "acc1",
            "ig_media_id": "igm999",
            "uqid": "CCTtestABCDE",
        }

        with patch("workers.dlq_worker.alert_dlq_abandoned", new=AsyncMock()) as mock_alert:
            await _alert_dlq_abandoned(entry)

        mock_alert.assert_called_once_with(
            uqid="CCTtestABCDE",
            ig_media_id="igm999",
        )

    @pytest.mark.asyncio
    async def test_scraper_handle_account_gone_calls_alert(self):
        """_handle_account_gone must call alert_account_status_change."""
        from workers.scraper import _handle_account_gone

        account = {
            "ig_username": "privuser",
            "account_id": "acc1",
            "status": "active",
        }

        with patch("workers.scraper.set_entity_status"):
            with patch("workers.scraper.alert_account_status_change",
                       new=AsyncMock()) as mock_alert:
                await _handle_account_gone(account, "private: account went private")

        mock_alert.assert_called_once()
        call_args = mock_alert.call_args[0]
        assert call_args[0] == "privuser"


# ---------------------------------------------------------------------------
# main.py startup
# ---------------------------------------------------------------------------

class TestMainStartup:

    @pytest.mark.asyncio
    async def test_startup_returns_false_on_db_failure(self):
        from main import startup

        with patch("main.initialize_database",
                   side_effect=Exception("DB init failed")):
            ok, app = await startup()

        assert ok is False
        assert app is None

    @pytest.mark.asyncio
    async def test_startup_returns_false_on_health_error(self):
        from main import startup
        from core.health import HealthReport, HealthResult, HealthStatus

        bad_report = HealthReport()
        bad_report.add(HealthResult("Local Bot API", HealthStatus.ERROR, "Unreachable"))

        with patch("main.initialize_database"):
            with patch("main.run_health_checks", return_value=bad_report):
                ok, app = await startup()

        assert ok is False
        assert app is None

    @pytest.mark.asyncio
    async def test_startup_wires_alerting(self):
        """set_bot_app must be called during startup."""
        from main import startup
        from core.health import HealthReport, HealthResult, HealthStatus

        ok_report = HealthReport()
        ok_report.add(HealthResult("All", HealthStatus.OK, "fine"))

        mock_app = MagicMock()

        with patch("main.initialize_database"):
            with patch("main.run_health_checks", return_value=ok_report):
                with patch("main.build_application", return_value=mock_app):
                    with patch("main.set_bot_app") as mock_set:
                        with patch("main.register_shutdown_sweep"):
                            with patch("main.sweep_tmp_dir", return_value=0):
                                ok, app = await startup()

        assert ok is True
        mock_set.assert_called_once_with(mock_app)

    @pytest.mark.asyncio
    async def test_startup_registers_cleanup_sweep(self):
        from main import startup
        from core.health import HealthReport, HealthResult, HealthStatus

        ok_report = HealthReport()
        ok_report.add(HealthResult("All", HealthStatus.OK, "fine"))

        with patch("main.initialize_database"):
            with patch("main.run_health_checks", return_value=ok_report):
                with patch("main.build_application", return_value=MagicMock()):
                    with patch("main.set_bot_app"):
                        with patch("main.register_shutdown_sweep") as mock_reg:
                            with patch("main.sweep_tmp_dir", return_value=0):
                                await startup()

        mock_reg.assert_called_once()
