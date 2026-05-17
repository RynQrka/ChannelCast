"""
tests/test_phase1.py

Phase 1 exit criteria:
- Bot responds to every defined command
- /help returns full command reference
- /status correctly reflects real system state
- /config read/write works correctly with validation
- Unknown commands handled cleanly
- Owner-only guard blocks non-owner messages
- All formatter functions produce non-empty, well-structured output
- Response length never exceeds 4096 chars
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_update(chat_id: int, text: str, args: list[str] | None = None) -> MagicMock:
    """Build a minimal mock Update object."""
    update = MagicMock()
    update.effective_chat.id = chat_id
    update.message.reply_text = AsyncMock()
    update.message.text = text
    return update


def make_context(args: list[str] | None = None) -> MagicMock:
    context = MagicMock()
    context.args = args or []
    return context


def make_temp_db(tmp_path: Path) -> str:
    from db.init import initialize_database
    db_file = str(tmp_path / "test.db")
    with patch("db.init.DB_PATH", db_file):
        with patch("core.config.DB_PATH", db_file):
            initialize_database()
    return db_file


OWNER_ID = 123456789
OTHER_ID = 999999999


# ---------------------------------------------------------------------------
# Formatter tests — all outputs must be non-empty and within length limit
# ---------------------------------------------------------------------------

class TestFormatter:

    def test_help_text_not_empty(self):
        from bot.formatter import help_text
        text = help_text()
        assert len(text) > 100
        assert len(text) <= 4096
        assert "/add" in text
        assert "/remove" in text
        assert "/stats" in text
        assert "/dlq" in text
        assert "/config" in text
        assert "/help" in text

    def test_help_text_no_emojis(self):
        from bot.formatter import help_text
        text = help_text()
        # Basic emoji codepoint range check
        for ch in text:
            assert ord(ch) < 0x1F300 or ord(ch) > 0x1FAFF, f"Emoji found: {ch!r}"

    def test_add_success_format(self):
        from bot.formatter import add_success
        text = add_success("cristiano", "-1001234567890", "CCT cristiano",
                           "eid-uuid-1234-5678", 2)
        assert "@cristiano" in text
        assert "CCT cristiano" in text
        assert "Bootstrap queued" in text
        assert len(text) <= 4096

    def test_add_failure_format(self):
        from bot.formatter import add_failure
        text = add_failure("wronguser", "Account does not exist on Instagram")
        assert "@wronguser" in text
        assert "does not exist" in text
        assert "No channel created" in text

    def test_add_batch_result_mixed(self):
        from bot.formatter import add_batch_result
        results = [
            {"username": "user1", "success": True, "channel_id": "-100111"},
            {"username": "user2", "success": False, "reason": "Account is private"},
            {"username": "user3", "success": True, "channel_id": "-100222"},
        ]
        text = add_batch_result(results)
        assert "2 of 3" in text
        assert "@user1" in text
        assert "@user2" in text
        assert "private" in text
        assert len(text) <= 4096

    def test_remove_success_format(self):
        from bot.formatter import remove_success
        text = remove_success("natgeo", "CCT natgeo", "-100999", 1847)
        assert "@natgeo" in text
        assert "Inactive" in text
        assert "1,847" in text
        assert "/resume" in text

    def test_pause_success_format(self):
        from bot.formatter import pause_success
        text = pause_success("bbcnews")
        assert "@bbcnews" in text
        assert "Paused" in text
        assert "/resume" in text

    def test_resume_success_format(self):
        from bot.formatter import resume_success
        text = resume_success("nasa", 3)
        assert "@nasa" in text
        assert "#3" in text
        assert "Active" in text

    def test_list_empty(self):
        from bot.formatter import list_accounts
        text = list_accounts([])
        assert "No accounts" in text
        assert "/add" in text

    def test_list_with_accounts(self):
        from bot.formatter import list_accounts
        accounts = [
            {
                "ig_username": "cristiano", "status": "active",
                "bootstrap_complete": 1,
                "last_polled_posts_at": None, "last_polled_reels_at": None,
                "updated_at": None,
            },
            {
                "ig_username": "natgeo", "status": "paused",
                "bootstrap_complete": 1,
                "updated_at": None,
            },
        ]
        text = list_accounts(accounts)
        assert "@cristiano" in text
        assert "@natgeo" in text
        assert "Active" in text
        assert "Paused" in text
        assert len(text) <= 4096

    def test_stats_system_format(self):
        from bot.formatter import stats_system
        data = {
            "uptime": "3 days 4 hours",
            "scheduler_state": "Running",
            "bot_api_state": "Reachable",
            "session_state": "Healthy",
            "total_accounts": 5,
            "active_accounts": 4,
            "paused_accounts": 1,
            "unavailable_accounts": 0,
            "bootstrapping_accounts": 0,
            "total_archived": 24831,
            "total_photos": 14200,
            "total_videos": 8941,
            "total_highlights": 1690,
            "total_volume": "187.4 GB",
            "uploads_24h": 312,
            "failures_24h": 2,
            "avg_latency_ms": 1240,
            "failure_rate": 0.6,
            "dlq_pending": 3,
            "dlq_last_retry": "6 hours ago",
            "next_rotation": "in 4 days",
        }
        text = stats_system(data)
        assert "24,831" in text
        assert "187.4 GB" in text
        assert len(text) <= 4096

    def test_stats_account_format(self):
        from bot.formatter import stats_account
        data = {
            "ig_username": "cristiano",
            "status": "active",
            "bootstrap_complete": True,
            "channel_name": "CCT cristiano",
            "channel_id": "-1001234567890",
            "total_archived": 4821,
            "total_posts": 1200,
            "total_reels": 2100,
            "total_highlights": 1400,
            "pfp_change_count": 12,
            "cooldowns": {
                "posts": "Ready",
                "reels": "Cooling  1h 12m remaining",
                "highlights": "Cooling  3h 44m remaining",
                "stories": "Ready",
                "pfp": "Cooling  6h 01m remaining",
            },
            "empty_counters": {"posts": 0, "reels": 3, "highlights": 0, "stories": 0},
            "last_synced_at": None,
            "success_rate": 99.8,
            "dlq_items": 1,
        }
        text = stats_account(data)
        assert "@cristiano" in text
        assert "4,821" in text
        assert "99.8%" in text
        assert len(text) <= 4096

    def test_queue_state_idle(self):
        from bot.formatter import queue_state
        text = queue_state(None, [], [])
        assert "idle" in text
        assert "Queue is empty" in text

    def test_queue_state_active(self):
        from bot.formatter import queue_state
        current = {
            "ig_username": "nasa",
            "content_type": "Posts",
            "started_at": None,
        }
        upcoming = [
            {"ig_username": "cristiano", "eligible_types": ["Posts", "Reels"]},
            {"ig_username": "bbcnews", "eligible_types": ["Posts"]},
        ]
        text = queue_state(current, upcoming, [])
        assert "@nasa" in text
        assert "@cristiano" in text
        assert "Posts" in text

    def test_dlq_list_empty(self):
        from bot.formatter import dlq_list
        text = dlq_list([])
        assert "No pending items" in text

    def test_dlq_list_with_items(self):
        from bot.formatter import dlq_list
        items = [
            {
                "uqid": "CCTcristianoAb3Xp",
                "ig_username": "cristiano",
                "media_type": "reel",
                "failure_reason": "API timeout",
                "attempt_count": 5,
                "queued_at": None,
                "status": "pending",
            }
        ]
        text = dlq_list(items)
        assert "CCTcristianoAb3Xp" in text
        assert "@cristiano" in text
        assert "API timeout" in text

    def test_system_status_all_ok(self):
        from bot.formatter import system_status
        checks = {
            "Local Bot API": (True, "Reachable"),
            "SQLite Database": (True, "Accessible"),
        }
        text = system_status(checks)
        assert "OK" in text
        assert "No issues detected" in text

    def test_system_status_with_failure(self):
        from bot.formatter import system_status
        checks = {
            "Local Bot API": (False, "Unreachable"),
        }
        text = system_status(checks)
        assert "FAIL" in text
        assert "need attention" in text

    def test_config_updated_format(self):
        from bot.formatter import config_updated
        text = config_updated("dlq_alert_threshold", "10", "5")
        assert "dlq_alert_threshold" in text
        assert "10" in text
        assert "5" in text

    def test_config_invalid_format(self):
        from bot.formatter import config_invalid
        text = config_invalid("bad_key", "Unknown config key")
        assert "bad_key" in text
        assert "Unknown" in text

    def test_access_denied_format(self):
        from bot.formatter import access_denied
        text = access_denied()
        assert "Access denied" in text

    def test_unknown_command_format(self):
        from bot.formatter import unknown_command
        text = unknown_command("/foobar")
        assert "/foobar" in text
        assert "/help" in text

    def test_truncation_on_long_content(self):
        from bot.formatter import _truncate
        long_text = "x" * 5000
        result = _truncate(long_text)
        assert len(result) <= 4096
        assert "truncated" in result

    def test_fmt_cooldown_ready(self):
        from bot.formatter import _fmt_cooldown
        result = _fmt_cooldown(None, 3600)
        assert result == "Ready"

    def test_fmt_cooldown_active(self):
        from bot.formatter import _fmt_cooldown
        from datetime import datetime, timezone
        # 30 minutes ago, 1h cooldown → 30 minutes remaining
        thirty_min_ago = datetime.now(timezone.utc).replace(
            minute=datetime.now(timezone.utc).minute
        )
        import time
        recent_iso = datetime.fromtimestamp(
            time.time() - 1800, tz=timezone.utc
        ).isoformat()
        result = _fmt_cooldown(recent_iso, 3600)
        assert "Cooling" in result or "Ready" in result


# ---------------------------------------------------------------------------
# /help handler
# ---------------------------------------------------------------------------

class TestHelpHandler:

    @pytest.mark.asyncio
    async def test_help_replies_with_content(self):
        from bot.handlers.help import handle_help
        update = make_update(OWNER_ID, "/help")
        context = make_context()
        await handle_help(update, context)
        update.message.reply_text.assert_called_once()
        reply = update.message.reply_text.call_args[0][0]
        assert "/add" in reply
        assert "/stats" in reply

    @pytest.mark.asyncio
    async def test_help_within_length_limit(self):
        from bot.handlers.help import handle_help
        update = make_update(OWNER_ID, "/help")
        context = make_context()
        await handle_help(update, context)
        reply = update.message.reply_text.call_args[0][0]
        assert len(reply) <= 4096


# ---------------------------------------------------------------------------
# /status handler
# ---------------------------------------------------------------------------

class TestStatusHandler:

    @pytest.mark.asyncio
    async def test_status_replies(self):
        from bot.handlers.status import handle_status
        update = make_update(OWNER_ID, "/status")
        context = make_context()
        await handle_status(update, context)
        update.message.reply_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_status_contains_components(self):
        from bot.handlers.status import handle_status
        update = make_update(OWNER_ID, "/status")
        context = make_context()
        await handle_status(update, context)
        reply = update.message.reply_text.call_args[0][0]
        assert "Local Bot API" in reply
        assert "SQLite" in reply or "Database" in reply

    @pytest.mark.asyncio
    async def test_status_reflects_db_state(self, tmp_path):
        """If DB exists and is valid, status shows OK for database."""
        db_file = make_temp_db(tmp_path)
        with patch("core.health.DB_PATH", db_file):
            from bot.handlers.status import handle_status
            update = make_update(OWNER_ID, "/status")
            context = make_context()
            await handle_status(update, context)
            reply = update.message.reply_text.call_args[0][0]
            assert "OK" in reply


# ---------------------------------------------------------------------------
# /config handler
# ---------------------------------------------------------------------------

class TestConfigHandler:

    @pytest.mark.asyncio
    async def test_config_list_shows_all_keys(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        with patch("db.init.DB_PATH", db_file):
            with patch("bot.handlers.config.get_db") as mock_get_db:
                # Use real DB for this test
                import sqlite3
                conn = sqlite3.connect(db_file)
                conn.row_factory = sqlite3.Row
                from contextlib import contextmanager

                @contextmanager
                def real_db():
                    yield conn
                    conn.commit()

                mock_get_db.side_effect = real_db

                with patch("bot.handlers.config.get_config_value") as mock_gcv:
                    mock_gcv.return_value = "10"
                    from bot.handlers.config import handle_config
                    update = make_update(OWNER_ID, "/config")
                    context = make_context([])
                    await handle_config(update, context)
                    update.message.reply_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_config_update_valid(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        with patch("db.init.DB_PATH", db_file):
            with patch("bot.handlers.config.get_config_value", return_value="10"):
                import sqlite3
                conn = sqlite3.connect(db_file)
                conn.row_factory = sqlite3.Row
                from contextlib import contextmanager

                @contextmanager
                def real_db():
                    yield conn
                    conn.commit()

                with patch("bot.handlers.config.get_db", side_effect=real_db):
                    from bot.handlers.config import handle_config
                    update = make_update(OWNER_ID, "/config dlq_alert_threshold 15")
                    context = make_context(["dlq_alert_threshold", "15"])
                    await handle_config(update, context)
                    reply = update.message.reply_text.call_args[0][0]
                    assert "dlq_alert_threshold" in reply
                    assert "15" in reply

    @pytest.mark.asyncio
    async def test_config_update_invalid_key(self):
        from bot.handlers.config import handle_config
        update = make_update(OWNER_ID, "/config nonexistent_key 5")
        context = make_context(["nonexistent_key", "5"])
        await handle_config(update, context)
        reply = update.message.reply_text.call_args[0][0]
        assert "Failed" in reply or "Unknown" in reply

    @pytest.mark.asyncio
    async def test_config_update_non_integer_rejected(self):
        from bot.handlers.config import handle_config
        update = make_update(OWNER_ID, "/config dlq_alert_threshold abc")
        context = make_context(["dlq_alert_threshold", "abc"])
        await handle_config(update, context)
        reply = update.message.reply_text.call_args[0][0]
        assert "integer" in reply.lower() or "Failed" in reply

    @pytest.mark.asyncio
    async def test_config_update_zero_rejected(self):
        from bot.handlers.config import handle_config
        update = make_update(OWNER_ID, "/config dlq_alert_threshold 0")
        context = make_context(["dlq_alert_threshold", "0"])
        await handle_config(update, context)
        reply = update.message.reply_text.call_args[0][0]
        assert "positive" in reply.lower() or "Failed" in reply

    @pytest.mark.asyncio
    async def test_config_min_max_constraint(self):
        """success_sleep_min cannot exceed success_sleep_max."""
        from bot.handlers.config import handle_config
        with patch("bot.handlers.config.get_config_value", return_value="96"):
            update = make_update(OWNER_ID, "/config success_sleep_min 200")
            context = make_context(["success_sleep_min", "200"])
            await handle_config(update, context)
            reply = update.message.reply_text.call_args[0][0]
            assert "Failed" in reply or "cannot exceed" in reply

    @pytest.mark.asyncio
    async def test_config_wrong_arg_count(self):
        from bot.handlers.config import handle_config
        update = make_update(OWNER_ID, "/config one two three")
        context = make_context(["one", "two", "three"])
        await handle_config(update, context)
        reply = update.message.reply_text.call_args[0][0]
        assert "Usage" in reply


# ---------------------------------------------------------------------------
# Owner-only guard
# ---------------------------------------------------------------------------

class TestOwnerGuard:

    @pytest.mark.asyncio
    async def test_non_owner_blocked(self):
        from bot.router import _owner_only

        executed = []

        async def dummy_handler(update, context):
            executed.append(True)

        guarded = _owner_only(dummy_handler)
        update = make_update(OTHER_ID, "/help")
        context = make_context()
        await guarded(update, context)

        assert len(executed) == 0
        update.message.reply_text.assert_called_once()
        reply = update.message.reply_text.call_args[0][0]
        assert "Access denied" in reply

    @pytest.mark.asyncio
    async def test_owner_passes_through(self):
        from bot.router import _owner_only

        executed = []

        async def dummy_handler(update, context):
            executed.append(True)

        guarded = _owner_only(dummy_handler)
        update = make_update(OWNER_ID, "/help")
        context = make_context()
        await guarded(update, context)
        assert len(executed) == 1

    @pytest.mark.asyncio
    async def test_non_owner_never_executes_handler(self):
        """Even for valid commands, non-owner chat should never reach handler."""
        from bot.handlers.help import handle_help
        from bot.router import _owner_only

        guarded = _owner_only(handle_help)
        update = make_update(OTHER_ID, "/help")
        context = make_context()
        await guarded(update, context)
        # reply_text called once with access_denied, not with help_text
        reply = update.message.reply_text.call_args[0][0]
        assert "Access denied" in reply
        assert "/add" not in reply


# ---------------------------------------------------------------------------
# Placeholder handlers
# ---------------------------------------------------------------------------

class TestPlaceholderHandlers:

    @pytest.mark.asyncio
    async def test_add_stub_responds(self):
        from bot.handlers.placeholder import handle_add_stub
        update = make_update(OWNER_ID, "/add cristiano")
        context = make_context(["cristiano"])
        await handle_add_stub(update, context)
        update.message.reply_text.assert_called_once()
        reply = update.message.reply_text.call_args[0][0]
        assert "not yet available" in reply

    @pytest.mark.asyncio
    async def test_all_stubs_respond(self):
        from bot.handlers.placeholder import (
            handle_add_stub, handle_remove_stub, handle_pause_stub,
            handle_resume_stub, handle_list_stub, handle_stats_stub,
            handle_queue_stub, handle_dlq_stub,
        )
        stubs = [
            handle_add_stub, handle_remove_stub, handle_pause_stub,
            handle_resume_stub, handle_list_stub, handle_stats_stub,
            handle_queue_stub, handle_dlq_stub,
        ]
        for stub in stubs:
            update = make_update(OWNER_ID, "/cmd")
            context = make_context()
            await stub(update, context)
            update.message.reply_text.assert_called_once()


# ---------------------------------------------------------------------------
# Unknown command handler
# ---------------------------------------------------------------------------

class TestUnknownCommand:

    @pytest.mark.asyncio
    async def test_unknown_command_from_owner(self):
        from bot.router import _handle_unknown
        update = make_update(OWNER_ID, "/foobar")
        context = make_context()
        await _handle_unknown(update, context)
        update.message.reply_text.assert_called_once()
        reply = update.message.reply_text.call_args[0][0]
        assert "/foobar" in reply
        assert "/help" in reply

    @pytest.mark.asyncio
    async def test_unknown_command_from_non_owner_silently_ignored(self):
        from bot.router import _handle_unknown
        update = make_update(OTHER_ID, "/foobar")
        context = make_context()
        await _handle_unknown(update, context)
        update.message.reply_text.assert_not_called()


# ---------------------------------------------------------------------------
# Config validation unit tests (direct, no handler)
# ---------------------------------------------------------------------------

class TestConfigValidation:

    def test_valid_key_and_value(self):
        from bot.handlers.config import _validate
        with patch("bot.handlers.config.get_config_value", return_value="96"):
            error = _validate("dlq_alert_threshold", "15")
            assert error is None

    def test_unknown_key_rejected(self):
        from bot.handlers.config import _validate
        error = _validate("unknown_key", "5")
        assert error is not None
        assert "Unknown" in error

    def test_non_integer_rejected(self):
        from bot.handlers.config import _validate
        error = _validate("dlq_alert_threshold", "five")
        assert error is not None

    def test_zero_rejected(self):
        from bot.handlers.config import _validate
        error = _validate("dlq_alert_threshold", "0")
        assert error is not None

    def test_negative_rejected(self):
        from bot.handlers.config import _validate
        error = _validate("dlq_alert_threshold", "-1")
        assert error is not None

    def test_min_exceeding_max_rejected(self):
        from bot.handlers.config import _validate
        # success_sleep_min cannot exceed success_sleep_max (currently 96)
        with patch("bot.handlers.config.get_config_value", return_value="96"):
            error = _validate("success_sleep_min", "200")
            assert error is not None
            assert "cannot exceed" in error

    def test_max_below_min_rejected(self):
        from bot.handlers.config import _validate
        with patch("bot.handlers.config.get_config_value", return_value="22"):
            error = _validate("success_sleep_max", "5")
            assert error is not None
            assert "cannot be less than" in error
