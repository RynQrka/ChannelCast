"""
tests/test_phase4.py

Phase 4 exit criteria:
- /remove marks account inactive, stops polling, preserves all records
- /pause and /resume correctly toggle state without data loss
- Cooldown timers survive pause/resume cycle unchanged
- /list shows correct status for all account states
- lifecycle queries: get_full_account, get_all_full_accounts, set_entity_status, count_by_status
- /remove on already-inactive account: correct response, no double-write
- /pause on already-paused: correct response, no change
- /resume on already-active: correct response, no change
- /resume on deleted/private/unavailable: refused with explanation
- /pause on inactive/deleted: refused with explanation
- Missing username in all commands: correct usage response
- Unknown username in all commands: not-found response
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Shared DB fixture
# ---------------------------------------------------------------------------

@contextmanager
def in_memory_db(with_data: bool = False):
    """
    Provide an in-memory SQLite connection that mirrors the real schema
    (entities + accounts tables only — enough for Phase 4 tests).
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")

    conn.execute("""
        CREATE TABLE entities (
            entity_id             TEXT PRIMARY KEY,
            group_id              TEXT NOT NULL,
            ig_username           TEXT NOT NULL UNIQUE,
            ig_username_clean     TEXT NOT NULL,
            telegram_channel_id   TEXT,
            telegram_channel_name TEXT,
            status                TEXT NOT NULL DEFAULT 'active',
            created_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)
    conn.execute("""
        CREATE TABLE accounts (
            account_id                TEXT PRIMARY KEY,
            entity_id                 TEXT NOT NULL UNIQUE,
            ig_username               TEXT NOT NULL,
            last_synced_ig_media_id   TEXT,
            pfp_hash                  TEXT,
            pfp_change_count          INTEGER NOT NULL DEFAULT 0,
            total_archived            INTEGER NOT NULL DEFAULT 0,
            bootstrap_complete        INTEGER NOT NULL DEFAULT 0,
            bootstrap_progress_count  INTEGER NOT NULL DEFAULT 0,
            last_polled_posts_at      TEXT,
            last_polled_reels_at      TEXT,
            last_polled_highlights_at TEXT,
            last_polled_stories_at    TEXT,
            last_polled_pfp_at        TEXT,
            consecutive_empty_posts   INTEGER NOT NULL DEFAULT 0,
            consecutive_empty_reels   INTEGER NOT NULL DEFAULT 0,
            consecutive_empty_highlights INTEGER NOT NULL DEFAULT 0,
            consecutive_empty_stories INTEGER NOT NULL DEFAULT 0,
            next_recovery_check_at    TEXT,
            created_at                TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated_at                TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)

    if with_data:
        _seed(conn)

    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def _seed(conn: sqlite3.Connection) -> None:
    """Insert a standard set of test accounts."""
    rows = [
        ("e-active",      "cristiano", "cristiano",  "active",      "-1001111", "CCT · cristiano", 150),
        ("e-paused",      "natgeo",    "natgeo",     "paused",      "-1002222", "CCT · natgeo",    80),
        ("e-inactive",    "nasa",      "nasa",       "inactive",    "-1003333", "CCT · nasa",      420),
        ("e-private",     "celeb",     "celeb",      "private",     "-1004444", "CCT · celeb",     10),
        ("e-unavailable", "olduser",   "olduser",    "unavailable", "-1005555", "CCT · olduser",   5),
        ("e-deleted",     "gonuser",   "gonuser",    "deleted",     "-1006666", "CCT · gonuser",   0),
    ]
    for entity_id, username, clean, status, chan_id, chan_name, archived in rows:
        conn.execute(
            """
            INSERT INTO entities
                (entity_id, group_id, ig_username, ig_username_clean,
                 telegram_channel_id, telegram_channel_name, status)
            VALUES (?, 'g1', ?, ?, ?, ?, ?)
            """,
            (entity_id, username, clean, chan_id, chan_name, status),
        )
        conn.execute(
            """
            INSERT INTO accounts
                (account_id, entity_id, ig_username, total_archived, bootstrap_complete)
            VALUES (?, ?, ?, ?, 1)
            """,
            (f"a-{entity_id}", entity_id, username, archived),
        )
    conn.commit()


def make_mock_db_patch(conn: sqlite3.Connection):
    """Return a context manager that patches get_db to yield conn."""
    @contextmanager
    def _fake_get_db():
        yield conn

    return patch("db.queries.lifecycle.get_db", _fake_get_db)


# ---------------------------------------------------------------------------
# lifecycle.get_full_account
# ---------------------------------------------------------------------------

class TestGetFullAccount:

    def test_returns_none_for_missing_username(self):
        with in_memory_db() as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_full_account
                result = get_full_account("nonexistent")
        assert result is None

    def test_returns_dict_for_existing_username(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_full_account
                result = get_full_account("cristiano")
        assert result is not None
        assert isinstance(result, dict)

    def test_contains_entity_fields(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_full_account
                result = get_full_account("cristiano")
        assert result["ig_username"] == "cristiano"
        assert result["status"] == "active"
        assert result["telegram_channel_id"] == "-1001111"
        assert result["telegram_channel_name"] == "CCT · cristiano"

    def test_contains_account_fields(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_full_account
                result = get_full_account("cristiano")
        assert result["total_archived"] == 150
        assert result["bootstrap_complete"] == 1

    def test_username_lookup_is_case_insensitive(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_full_account
                result = get_full_account("CRISTIANO")
        assert result is not None
        assert result["ig_username"] == "cristiano"

    def test_top_level_updated_at_present(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_full_account
                result = get_full_account("cristiano")
        assert "updated_at" in result
        assert result["updated_at"] is not None


# ---------------------------------------------------------------------------
# lifecycle.get_all_full_accounts
# ---------------------------------------------------------------------------

class TestGetAllFullAccounts:

    def test_returns_all_when_no_filter(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_all_full_accounts
                results = get_all_full_accounts()
        assert len(results) == 6

    def test_filters_by_status(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_all_full_accounts
                results = get_all_full_accounts(status="active")
        assert len(results) == 1
        assert results[0]["ig_username"] == "cristiano"

    def test_returns_empty_list_when_none(self):
        with in_memory_db() as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_all_full_accounts
                results = get_all_full_accounts()
        assert results == []

    def test_each_result_is_dict(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import get_all_full_accounts
                results = get_all_full_accounts()
        for r in results:
            assert isinstance(r, dict)
            assert "ig_username" in r
            assert "status" in r
            assert "total_archived" in r


# ---------------------------------------------------------------------------
# lifecycle.set_entity_status
# ---------------------------------------------------------------------------

class TestSetEntityStatus:

    def test_returns_true_on_success(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import set_entity_status
                result = set_entity_status("cristiano", "paused")
        assert result is True

    def test_returns_false_for_missing_username(self):
        with in_memory_db() as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import set_entity_status
                result = set_entity_status("nonexistent", "paused")
        assert result is False

    def test_status_actually_updated_in_db(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import set_entity_status, get_full_account
                set_entity_status("cristiano", "paused")
                result = get_full_account("cristiano")
        assert result["status"] == "paused"

    def test_case_insensitive_username(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import set_entity_status, get_full_account
                set_entity_status("NATGEO", "active")
                result = get_full_account("natgeo")
        assert result["status"] == "active"


# ---------------------------------------------------------------------------
# lifecycle.count_by_status
# ---------------------------------------------------------------------------

class TestCountByStatus:

    def test_counts_correct(self):
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import count_by_status
                counts = count_by_status()
        assert counts["active"] == 1
        assert counts["paused"] == 1
        assert counts["inactive"] == 1
        assert counts["private"] == 1
        assert counts["unavailable"] == 1
        assert counts["deleted"] == 1

    def test_empty_db_returns_empty_dict(self):
        with in_memory_db() as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import count_by_status
                counts = count_by_status()
        assert counts == {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_update() -> MagicMock:
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    update.effective_chat.id = 123456789
    return update


def _make_context(args: list[str]) -> MagicMock:
    ctx = MagicMock()
    ctx.args = args
    return ctx


def _full_account(username: str, status: str, total_archived: int = 100) -> dict:
    return {
        "ig_username": username,
        "status": status,
        "telegram_channel_id": "-1001234567890",
        "telegram_channel_name": f"CCT · {username}",
        "total_archived": total_archived,
        "bootstrap_complete": 1,
        "last_polled_posts_at": None,
        "last_polled_reels_at": None,
        "last_polled_highlights_at": None,
        "last_polled_stories_at": None,
        "last_polled_pfp_at": None,
        "updated_at": "2024-01-01T00:00:00.000Z",
        "created_at": "2024-01-01T00:00:00.000Z",
    }


# ---------------------------------------------------------------------------
# /remove handler
# ---------------------------------------------------------------------------

class TestRemoveHandler:

    @pytest.mark.asyncio
    async def test_no_args_sends_usage(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context([])
        await handle_remove(update, ctx)
        update.message.reply_text.assert_called_once()
        assert "Usage" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_unknown_username_sends_not_found(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context(["unknownuser"])
        with patch("bot.handlers.remove.get_full_account", return_value=None):
            await handle_remove(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "not found" in reply.lower() or "no records" in reply.lower()

    @pytest.mark.asyncio
    async def test_active_account_gets_deactivated(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context(["cristiano"])
        account = _full_account("cristiano", "active", total_archived=1847)
        with patch("bot.handlers.remove.get_full_account", return_value=account):
            with patch("bot.handlers.remove.set_entity_status", return_value=True) as mock_set:
                await handle_remove(update, ctx)
        mock_set.assert_called_once_with("cristiano", "inactive")

    @pytest.mark.asyncio
    async def test_active_account_response_contains_key_info(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context(["cristiano"])
        account = _full_account("cristiano", "active", total_archived=1847)
        with patch("bot.handlers.remove.get_full_account", return_value=account):
            with patch("bot.handlers.remove.set_entity_status", return_value=True):
                await handle_remove(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "cristiano" in reply
        assert "Inactive" in reply or "inactive" in reply.lower()
        assert "1,847" in reply or "1847" in reply

    @pytest.mark.asyncio
    async def test_already_inactive_no_status_change(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context(["nasa"])
        account = _full_account("nasa", "inactive", total_archived=420)
        with patch("bot.handlers.remove.get_full_account", return_value=account):
            with patch("bot.handlers.remove.set_entity_status") as mock_set:
                await handle_remove(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_already_inactive_response_mentions_resume(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context(["nasa"])
        account = _full_account("nasa", "inactive")
        with patch("bot.handlers.remove.get_full_account", return_value=account):
            with patch("bot.handlers.remove.set_entity_status"):
                await handle_remove(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "resume" in reply.lower()

    @pytest.mark.asyncio
    async def test_paused_account_can_be_removed(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context(["natgeo"])
        account = _full_account("natgeo", "paused")
        with patch("bot.handlers.remove.get_full_account", return_value=account):
            with patch("bot.handlers.remove.set_entity_status", return_value=True) as mock_set:
                await handle_remove(update, ctx)
        mock_set.assert_called_once_with("natgeo", "inactive")

    @pytest.mark.asyncio
    async def test_at_symbol_stripped(self):
        from bot.handlers.remove import handle_remove
        update = _make_update()
        ctx = _make_context(["@cristiano"])
        with patch("bot.handlers.remove.get_full_account", return_value=None) as mock_get:
            await handle_remove(update, ctx)
        mock_get.assert_called_once_with("cristiano")


# ---------------------------------------------------------------------------
# /pause handler
# ---------------------------------------------------------------------------

class TestPauseHandler:

    @pytest.mark.asyncio
    async def test_no_args_sends_usage(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context([])
        await handle_pause(update, ctx)
        assert "Usage" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_unknown_username_sends_not_found(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["nobody"])
        with patch("bot.handlers.pause.get_full_account", return_value=None):
            await handle_pause(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "not found" in reply.lower() or "no records" in reply.lower()

    @pytest.mark.asyncio
    async def test_active_account_gets_paused(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["cristiano"])
        account = _full_account("cristiano", "active")
        with patch("bot.handlers.pause.get_full_account", return_value=account):
            with patch("bot.handlers.pause.set_entity_status", return_value=True) as mock_set:
                await handle_pause(update, ctx)
        mock_set.assert_called_once_with("cristiano", "paused")

    @pytest.mark.asyncio
    async def test_pause_response_contains_username(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["cristiano"])
        account = _full_account("cristiano", "active")
        with patch("bot.handlers.pause.get_full_account", return_value=account):
            with patch("bot.handlers.pause.set_entity_status", return_value=True):
                await handle_pause(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "cristiano" in reply
        assert "Paused" in reply or "paused" in reply.lower()

    @pytest.mark.asyncio
    async def test_already_paused_no_status_change(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["natgeo"])
        account = _full_account("natgeo", "paused")
        with patch("bot.handlers.pause.get_full_account", return_value=account):
            with patch("bot.handlers.pause.set_entity_status") as mock_set:
                await handle_pause(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_already_paused_response(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["natgeo"])
        account = _full_account("natgeo", "paused")
        with patch("bot.handlers.pause.get_full_account", return_value=account):
            with patch("bot.handlers.pause.set_entity_status"):
                await handle_pause(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "paused" in reply.lower()
        assert "no change" in reply.lower()

    @pytest.mark.asyncio
    async def test_inactive_account_cannot_be_paused(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["nasa"])
        account = _full_account("nasa", "inactive")
        with patch("bot.handlers.pause.get_full_account", return_value=account):
            with patch("bot.handlers.pause.set_entity_status") as mock_set:
                await handle_pause(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_deleted_account_cannot_be_paused(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["gonuser"])
        account = _full_account("gonuser", "deleted")
        with patch("bot.handlers.pause.get_full_account", return_value=account):
            with patch("bot.handlers.pause.set_entity_status") as mock_set:
                await handle_pause(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_private_account_cannot_be_paused(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["celeb"])
        account = _full_account("celeb", "private")
        with patch("bot.handlers.pause.get_full_account", return_value=account):
            with patch("bot.handlers.pause.set_entity_status") as mock_set:
                await handle_pause(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_at_symbol_stripped(self):
        from bot.handlers.pause import handle_pause
        update = _make_update()
        ctx = _make_context(["@cristiano"])
        with patch("bot.handlers.pause.get_full_account", return_value=None) as mock_get:
            await handle_pause(update, ctx)
        mock_get.assert_called_once_with("cristiano")


# ---------------------------------------------------------------------------
# /resume handler
# ---------------------------------------------------------------------------

class TestResumeHandler:

    @pytest.mark.asyncio
    async def test_no_args_sends_usage(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context([])
        await handle_resume(update, ctx)
        assert "Usage" in update.message.reply_text.call_args[0][0]

    @pytest.mark.asyncio
    async def test_unknown_username_sends_not_found(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["nobody"])
        with patch("bot.handlers.resume.get_full_account", return_value=None):
            await handle_resume(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "not found" in reply.lower() or "no records" in reply.lower()

    @pytest.mark.asyncio
    async def test_paused_account_gets_resumed(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["natgeo"])
        account = _full_account("natgeo", "paused")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status", return_value=True) as mock_set:
                await handle_resume(update, ctx)
        mock_set.assert_called_once_with("natgeo", "active")

    @pytest.mark.asyncio
    async def test_inactive_account_can_be_resumed(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["nasa"])
        account = _full_account("nasa", "inactive")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status", return_value=True) as mock_set:
                await handle_resume(update, ctx)
        mock_set.assert_called_once_with("nasa", "active")

    @pytest.mark.asyncio
    async def test_already_active_no_status_change(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["cristiano"])
        account = _full_account("cristiano", "active")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status") as mock_set:
                await handle_resume(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_resume_response_contains_username_and_status(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["natgeo"])
        account = _full_account("natgeo", "paused")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status", return_value=True):
                await handle_resume(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "natgeo" in reply
        assert "Active" in reply or "active" in reply.lower()

    @pytest.mark.asyncio
    async def test_deleted_account_cannot_be_resumed(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["gonuser"])
        account = _full_account("gonuser", "deleted")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status") as mock_set:
                await handle_resume(update, ctx)
        mock_set.assert_not_called()
        reply = update.message.reply_text.call_args[0][0]
        assert "deleted" in reply.lower() or "cannot" in reply.lower()

    @pytest.mark.asyncio
    async def test_private_account_cannot_be_resumed(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["celeb"])
        account = _full_account("celeb", "private")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status") as mock_set:
                await handle_resume(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_unavailable_account_cannot_be_resumed(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["olduser"])
        account = _full_account("olduser", "unavailable")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status") as mock_set:
                await handle_resume(update, ctx)
        mock_set.assert_not_called()

    @pytest.mark.asyncio
    async def test_resume_reports_queue_position(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["natgeo"])
        account = _full_account("natgeo", "paused")
        with patch("bot.handlers.resume.get_full_account", return_value=account):
            with patch("bot.handlers.resume.set_entity_status", return_value=True):
                await handle_resume(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "#" in reply  # queue position present

    @pytest.mark.asyncio
    async def test_at_symbol_stripped(self):
        from bot.handlers.resume import handle_resume
        update = _make_update()
        ctx = _make_context(["@natgeo"])
        with patch("bot.handlers.resume.get_full_account", return_value=None) as mock_get:
            await handle_resume(update, ctx)
        mock_get.assert_called_once_with("natgeo")


# ---------------------------------------------------------------------------
# /list handler
# ---------------------------------------------------------------------------

class TestListHandler:

    @pytest.mark.asyncio
    async def test_empty_list_response(self):
        from bot.handlers.list_accounts import handle_list
        update = _make_update()
        ctx = _make_context([])
        with patch("bot.handlers.list_accounts.get_all_full_accounts", return_value=[]):
            await handle_list(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "no accounts" in reply.lower() or "not" in reply.lower()

    @pytest.mark.asyncio
    async def test_list_shows_all_accounts(self):
        from bot.handlers.list_accounts import handle_list
        update = _make_update()
        ctx = _make_context([])
        accounts = [
            _full_account("cristiano", "active"),
            _full_account("natgeo", "paused"),
            _full_account("celeb", "private"),
        ]
        with patch("bot.handlers.list_accounts.get_all_full_accounts", return_value=accounts):
            await handle_list(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "cristiano" in reply
        assert "natgeo" in reply
        assert "celeb" in reply

    @pytest.mark.asyncio
    async def test_list_shows_status_sections(self):
        from bot.handlers.list_accounts import handle_list
        update = _make_update()
        ctx = _make_context([])
        accounts = [
            _full_account("cristiano", "active"),
            _full_account("natgeo", "paused"),
        ]
        with patch("bot.handlers.list_accounts.get_all_full_accounts", return_value=accounts):
            await handle_list(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "Active" in reply
        assert "Paused" in reply

    @pytest.mark.asyncio
    async def test_list_response_under_4096_chars(self):
        from bot.handlers.list_accounts import handle_list
        update = _make_update()
        ctx = _make_context([])
        # Create many accounts to test truncation
        accounts = [_full_account(f"user{i}", "active") for i in range(50)]
        with patch("bot.handlers.list_accounts.get_all_full_accounts", return_value=accounts):
            await handle_list(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert len(reply) <= 4096

    @pytest.mark.asyncio
    async def test_list_calls_get_all_full_accounts(self):
        from bot.handlers.list_accounts import handle_list
        update = _make_update()
        ctx = _make_context([])
        with patch("bot.handlers.list_accounts.get_all_full_accounts", return_value=[]) as mock_get:
            await handle_list(update, ctx)
        mock_get.assert_called_once()


# ---------------------------------------------------------------------------
# Cooldown timer preservation through pause/resume cycle
# ---------------------------------------------------------------------------

class TestCooldownPreservation:

    def test_cooldown_timestamps_not_reset_on_pause(self):
        """
        Pausing an account only changes 'status'. Cooldown timestamps
        must be preserved in the DB — set_entity_status only touches 'status'.
        """
        with in_memory_db(with_data=True) as conn:
            # Set a cooldown timestamp on the active account
            conn.execute(
                "UPDATE accounts SET last_polled_posts_at = '2024-01-15T10:00:00.000Z' "
                "WHERE ig_username = 'cristiano'"
            )
            conn.commit()

            with make_mock_db_patch(conn):
                from db.queries.lifecycle import set_entity_status, get_full_account
                set_entity_status("cristiano", "paused")
                result = get_full_account("cristiano")

        # Status changed
        assert result["status"] == "paused"
        # Cooldown timestamp untouched
        assert result["last_polled_posts_at"] == "2024-01-15T10:00:00.000Z"

    def test_cooldown_timestamps_not_reset_on_resume(self):
        """
        Resuming an account only changes 'status'. Cooldowns remain.
        """
        with in_memory_db(with_data=True) as conn:
            conn.execute(
                "UPDATE accounts SET last_polled_reels_at = '2024-01-15T08:00:00.000Z' "
                "WHERE ig_username = 'natgeo'"
            )
            conn.commit()

            with make_mock_db_patch(conn):
                from db.queries.lifecycle import set_entity_status, get_full_account
                set_entity_status("natgeo", "active")
                result = get_full_account("natgeo")

        assert result["status"] == "active"
        assert result["last_polled_reels_at"] == "2024-01-15T08:00:00.000Z"

    def test_total_archived_not_reset_on_status_change(self):
        """total_archived must survive any status transition."""
        with in_memory_db(with_data=True) as conn:
            with make_mock_db_patch(conn):
                from db.queries.lifecycle import set_entity_status, get_full_account
                set_entity_status("cristiano", "inactive")
                result = get_full_account("cristiano")

        assert result["total_archived"] == 150
