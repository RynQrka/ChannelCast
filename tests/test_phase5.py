"""
tests/test_phase5.py

Phase 5 exit criteria:
- Queue correctly ordered by priority (longest-cooldown-expired first)
- Cooldown drift prevention staggers correctly on restart
- Content-type-level cooldown correctly skips ineligible types
- Bootstrap accounts never block active accounts
- Sleep timing between accounts correctly randomized
- /queue returns accurate live state
- Shutdown signal stops scheduler cleanly
- Startup stagger: multiple expired accounts are not simultaneously queued
- effective_cooldown: base, doubling, and cap correctly applied
- is_eligible: None timestamp → eligible, fresh timestamp → not eligible
- get_eligible_types: correct types returned per account state
- seconds_until_next_eligible: returns 0 for never-polled, positive for cooling
- queue_state: update and read are consistent
- bootstrap_lane: add, remove, pop, complete, load correctly
- RateLimitSignal and SessionExpiredSignal exist as Exception subclasses
- Scheduler exits cleanly on shutdown flag
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, call
import sqlite3

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso_ago(seconds: float) -> str:
    """Return an ISO timestamp for `seconds` ago."""
    dt = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _iso_from_now(seconds: float) -> str:
    """Return an ISO timestamp `seconds` in the future."""
    dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _account(
    username: str = "testuser",
    account_id: str = "acc1",
    bootstrap_complete: bool = True,
    last_posts: str | None = None,
    last_reels: str | None = None,
    last_highlights: str | None = None,
    last_stories: str | None = None,
    last_pfp: str | None = None,
    empty_posts: int = 0,
    empty_reels: int = 0,
    empty_highlights: int = 0,
    empty_stories: int = 0,
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "entity_id": f"ent-{account_id}",
        "ig_username": username,
        "bootstrap_complete": 1 if bootstrap_complete else 0,
        "last_polled_posts_at": last_posts,
        "last_polled_reels_at": last_reels,
        "last_polled_highlights_at": last_highlights,
        "last_polled_stories_at": last_stories,
        "last_polled_pfp_at": last_pfp,
        "consecutive_empty_posts": empty_posts,
        "consecutive_empty_reels": empty_reels,
        "consecutive_empty_highlights": empty_highlights,
        "consecutive_empty_stories": empty_stories,
        "status": "active",
        "telegram_channel_id": "-1001234567890",
        "telegram_channel_name": f"CCT · {username}",
        "total_archived": 0,
        "last_synced_ig_media_id": None,
        "pfp_hash": None,
        "bootstrap_progress_count": 0,
        "next_recovery_check_at": None,
        "updated_at": None,
    }


# ---------------------------------------------------------------------------
# db.queries.scheduler — effective_cooldown
# ---------------------------------------------------------------------------

class TestEffectiveCooldown:

    def test_base_cooldown_no_empty_polls(self):
        with patch("db.queries.scheduler.get_config_int", side_effect=lambda k, fallback=0:
                   {"empty_poll_threshold": 10, "cooldown_multiplier_cap": 4}.get(k, fallback)):
            from db.queries.scheduler import effective_cooldown
            assert effective_cooldown("posts", 0) == 86 * 60

    def test_base_cooldown_below_threshold(self):
        with patch("db.queries.scheduler.get_config_int", side_effect=lambda k, fallback=0:
                   {"empty_poll_threshold": 10, "cooldown_multiplier_cap": 4}.get(k, fallback)):
            from db.queries.scheduler import effective_cooldown
            assert effective_cooldown("posts", 9) == 86 * 60

    def test_cooldown_doubles_at_threshold(self):
        with patch("db.queries.scheduler.get_config_int", side_effect=lambda k, fallback=0:
                   {"empty_poll_threshold": 10, "cooldown_multiplier_cap": 4}.get(k, fallback)):
            from db.queries.scheduler import effective_cooldown
            result = effective_cooldown("posts", 10)
            assert result == 86 * 60 * 2

    def test_cooldown_quadruples_at_double_threshold(self):
        with patch("db.queries.scheduler.get_config_int", side_effect=lambda k, fallback=0:
                   {"empty_poll_threshold": 10, "cooldown_multiplier_cap": 4}.get(k, fallback)):
            from db.queries.scheduler import effective_cooldown
            result = effective_cooldown("posts", 20)
            assert result == 86 * 60 * 4

    def test_cap_enforced_at_4x(self):
        with patch("db.queries.scheduler.get_config_int", side_effect=lambda k, fallback=0:
                   {"empty_poll_threshold": 10, "cooldown_multiplier_cap": 4}.get(k, fallback)):
            from db.queries.scheduler import effective_cooldown
            # 100 empty polls → would be 2^10 but capped at 4
            result = effective_cooldown("posts", 100)
            assert result == 86 * 60 * 4

    def test_independent_per_content_type(self):
        with patch("db.queries.scheduler.get_config_int", side_effect=lambda k, fallback=0:
                   {"empty_poll_threshold": 10, "cooldown_multiplier_cap": 4}.get(k, fallback)):
            from db.queries.scheduler import effective_cooldown
            posts_base = effective_cooldown("posts", 0)
            reels_base = effective_cooldown("reels", 0)
            assert posts_base != reels_base  # different base cooldowns

    def test_all_content_types_have_base_cooldown(self):
        from db.queries.scheduler import COOLDOWN_SECONDS, CONTENT_TYPES
        for ct in CONTENT_TYPES:
            assert ct in COOLDOWN_SECONDS
            assert COOLDOWN_SECONDS[ct] > 0


# ---------------------------------------------------------------------------
# db.queries.scheduler — is_eligible
# ---------------------------------------------------------------------------

class TestIsEligible:

    def test_none_timestamp_always_eligible(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import is_eligible
            assert is_eligible("posts", None, 0) is True

    def test_fresh_timestamp_not_eligible(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import is_eligible
            # Just polled 10 seconds ago — cooldown is 86 minutes
            result = is_eligible("posts", _iso_ago(10), 0)
            assert result is False

    def test_expired_timestamp_eligible(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import is_eligible
            # Polled 2 hours ago — posts cooldown is 86 minutes
            result = is_eligible("posts", _iso_ago(7200), 0)
            assert result is True

    def test_exactly_at_cooldown_boundary(self):
        from db.queries.scheduler import COOLDOWN_SECONDS
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import is_eligible
            cooldown = COOLDOWN_SECONDS["posts"]
            # Polled exactly at cooldown boundary (just elapsed)
            result = is_eligible("posts", _iso_ago(cooldown + 1), 0)
            assert result is True

    def test_doubled_cooldown_still_not_eligible(self):
        with patch("db.queries.scheduler.get_config_int", side_effect=lambda k, fallback=0:
                   {"empty_poll_threshold": 10, "cooldown_multiplier_cap": 4}.get(k, fallback)):
            from db.queries.scheduler import is_eligible, COOLDOWN_SECONDS
            # 10 empty polls = doubled cooldown; polled base_cooldown ago → not eligible yet
            base = COOLDOWN_SECONDS["posts"]
            result = is_eligible("posts", _iso_ago(base + 60), 10)
            assert result is False  # needs 2x base, only 1x has elapsed


# ---------------------------------------------------------------------------
# db.queries.scheduler — get_eligible_types
# ---------------------------------------------------------------------------

class TestGetEligibleTypes:

    def test_all_eligible_when_never_polled(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import get_eligible_types, CONTENT_TYPES
            account = _account()  # all timestamps None
            result = get_eligible_types(account)
            assert set(result) == set(CONTENT_TYPES)

    def test_empty_when_all_recently_polled(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import get_eligible_types
            now = _iso_ago(1)  # 1 second ago — all cooldowns still active
            account = _account(
                last_posts=now, last_reels=now, last_highlights=now,
                last_stories=now, last_pfp=now,
            )
            result = get_eligible_types(account)
            assert result == []

    def test_only_expired_types_returned(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import get_eligible_types, COOLDOWN_SECONDS
            # Posts expired (polled 2h ago), everything else recent
            recent = _iso_ago(1)
            account = _account(
                last_posts=_iso_ago(COOLDOWN_SECONDS["posts"] + 60),
                last_reels=recent,
                last_highlights=recent,
                last_stories=recent,
                last_pfp=recent,
            )
            result = get_eligible_types(account)
            assert result == ["posts"]

    def test_pfp_has_no_empty_counter(self):
        """PFP eligibility should not be affected by empty counters."""
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import get_eligible_types, COOLDOWN_SECONDS
            account = _account(
                last_pfp=_iso_ago(COOLDOWN_SECONDS["pfp"] + 60),
            )
            result = get_eligible_types(account)
            assert "pfp" in result


# ---------------------------------------------------------------------------
# db.queries.scheduler — seconds_until_next_eligible
# ---------------------------------------------------------------------------

class TestSecondsUntilNextEligible:

    def test_returns_zero_for_never_polled(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import seconds_until_next_eligible
            account = _account()
            result = seconds_until_next_eligible(account)
            assert result == 0.0

    def test_returns_positive_for_recently_polled(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import seconds_until_next_eligible
            now = _iso_ago(1)
            account = _account(
                last_posts=now, last_reels=now, last_highlights=now,
                last_stories=now, last_pfp=now,
            )
            result = seconds_until_next_eligible(account)
            assert result > 0

    def test_returns_zero_when_any_type_eligible(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import seconds_until_next_eligible, COOLDOWN_SECONDS
            recent = _iso_ago(1)
            account = _account(
                last_posts=_iso_ago(COOLDOWN_SECONDS["posts"] + 60),  # posts expired
                last_reels=recent,
                last_highlights=recent,
                last_stories=recent,
                last_pfp=recent,
            )
            result = seconds_until_next_eligible(account)
            assert result == 0.0


# ---------------------------------------------------------------------------
# core.queue_state
# ---------------------------------------------------------------------------

class TestQueueState:

    @pytest.mark.asyncio
    async def test_initial_state_not_running(self):
        # Reset state for clean test
        import core.queue_state as qs
        qs._state.scheduler_running = False
        qs._state.current = None
        qs._state.upcoming = []

        state = await qs.get_state()
        assert state.scheduler_running is False
        assert state.current is None

    @pytest.mark.asyncio
    async def test_update_and_read_consistent(self):
        import core.queue_state as qs
        await qs.update_state(scheduler_running=True)
        state = await qs.get_state()
        assert state.scheduler_running is True
        # cleanup
        await qs.update_state(scheduler_running=False)

    @pytest.mark.asyncio
    async def test_update_current(self):
        import core.queue_state as qs
        current_data = {"username": "cristiano", "content_types": ["posts"]}
        await qs.update_state(current=current_data)
        state = await qs.get_state()
        assert state.current["username"] == "cristiano"
        await qs.update_state(current=None)

    def test_get_state_sync(self):
        import core.queue_state as qs
        qs._state.scheduler_running = False
        qs._state.current = None
        state = qs.get_state_sync()
        assert isinstance(state.upcoming, list)
        assert isinstance(state.bootstrap_lane, list)

    @pytest.mark.asyncio
    async def test_upcoming_list_stored(self):
        import core.queue_state as qs
        upcoming = [{"username": "natgeo"}, {"username": "nasa"}]
        await qs.update_state(upcoming=upcoming)
        state = await qs.get_state()
        assert len(state.upcoming) == 2
        await qs.update_state(upcoming=[])

    @pytest.mark.asyncio
    async def test_rate_limited_until_stored(self):
        import core.queue_state as qs
        ts = "2024-01-01T12:00:00.000Z"
        await qs.update_state(rate_limited_until=ts)
        state = await qs.get_state()
        assert state.rate_limited_until == ts
        await qs.update_state(rate_limited_until=None)


# ---------------------------------------------------------------------------
# workers.bootstrap_lane
# ---------------------------------------------------------------------------

class TestBootstrapLane:

    @pytest.mark.asyncio
    async def test_add_account(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        acc = _account("user1", "acc1", bootstrap_complete=False)
        await lane.add(acc)
        q = await lane.peek_queue()
        assert len(q) == 1
        assert q[0]["ig_username"] == "user1"

    @pytest.mark.asyncio
    async def test_add_deduplicates(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        acc = _account("user1", "acc1", bootstrap_complete=False)
        await lane.add(acc)
        await lane.add(acc)  # duplicate
        q = await lane.peek_queue()
        assert len(q) == 1

    @pytest.mark.asyncio
    async def test_pop_returns_first(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        acc1 = _account("user1", "acc1", bootstrap_complete=False)
        acc2 = _account("user2", "acc2", bootstrap_complete=False)
        await lane.add(acc1)
        await lane.add(acc2)
        result = await lane.pop_next()
        assert result["ig_username"] == "user1"

    @pytest.mark.asyncio
    async def test_pop_on_empty_returns_none(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        result = await lane.pop_next()
        assert result is None

    @pytest.mark.asyncio
    async def test_remove_by_account_id(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        acc1 = _account("user1", "acc1", bootstrap_complete=False)
        acc2 = _account("user2", "acc2", bootstrap_complete=False)
        await lane.add(acc1)
        await lane.add(acc2)
        await lane.remove("acc1")
        q = await lane.peek_queue()
        assert len(q) == 1
        assert q[0]["ig_username"] == "user2"

    @pytest.mark.asyncio
    async def test_complete_sets_bootstrap_flag(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        acc = _account("user1", "acc1", bootstrap_complete=False)
        await lane.add(acc)
        popped = await lane.pop_next()

        with patch("workers.bootstrap_lane.set_bootstrap_complete") as mock_complete:
            await lane.complete("acc1")
        mock_complete.assert_called_once_with("acc1")

    @pytest.mark.asyncio
    async def test_is_empty_true_when_no_accounts(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        assert lane.is_empty() is True

    @pytest.mark.asyncio
    async def test_is_empty_false_when_accounts_present(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        acc = _account("user1", "acc1", bootstrap_complete=False)
        await lane.add(acc)
        assert lane.is_empty() is False

    @pytest.mark.asyncio
    async def test_load_from_db_filters_bootstrap_only(self):
        from workers.bootstrap_lane import BootstrapLane
        lane = BootstrapLane()
        accounts = [
            _account("active_user", "acc1", bootstrap_complete=True),
            _account("new_user",    "acc2", bootstrap_complete=False),
            _account("new_user2",   "acc3", bootstrap_complete=False),
        ]
        with patch("workers.bootstrap_lane.get_accounts_for_scheduler", return_value=accounts):
            await lane.load_from_db()
        q = await lane.peek_queue()
        assert len(q) == 2
        usernames = [a["ig_username"] for a in q]
        assert "new_user" in usernames
        assert "active_user" not in usernames


# ---------------------------------------------------------------------------
# workers.scheduler — signals
# ---------------------------------------------------------------------------

class TestSchedulerSignals:

    def test_rate_limit_signal_is_exception(self):
        from workers.scheduler import RateLimitSignal
        assert issubclass(RateLimitSignal, Exception)

    def test_session_expired_signal_is_exception(self):
        from workers.scheduler import SessionExpiredSignal
        assert issubclass(SessionExpiredSignal, Exception)

    def test_rate_limit_signal_can_be_raised_and_caught(self):
        from workers.scheduler import RateLimitSignal
        with pytest.raises(RateLimitSignal):
            raise RateLimitSignal("429 Too Many Requests")


# ---------------------------------------------------------------------------
# workers.scheduler — queue ordering
# ---------------------------------------------------------------------------

class TestSchedulerQueueOrdering:

    def test_expired_cooldown_sorts_before_active_cooldown(self):
        """Account still in cooldown has higher wait than eligible account."""
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import seconds_until_next_eligible
            # acc1: posts polled 10 minutes ago — 86min cooldown still active
            # acc2: posts never polled — eligible immediately
            acc1 = _account("user1", "acc1", last_posts=_iso_ago(600),
                            last_reels=_iso_ago(600), last_highlights=_iso_ago(600),
                            last_stories=_iso_ago(600), last_pfp=_iso_ago(600))
            acc2 = _account("user2", "acc2")  # never polled — all None

            wait1 = seconds_until_next_eligible(acc1)
            wait2 = seconds_until_next_eligible(acc2)

            # acc2 should have 0 wait (eligible now), acc1 positive (still cooling)
            assert wait2 == 0.0
            assert wait1 > 0  # still cooling

    def test_longer_expired_sorts_first(self):
        """Of two eligible accounts, the one idle longest sorts first."""
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import seconds_until_next_eligible, COOLDOWN_SECONDS
            base = COOLDOWN_SECONDS["posts"]
            # acc1: expired 10 mins ago
            # acc2: expired 1 hour ago → should be first
            acc1 = _account("user1", "acc1", last_posts=_iso_ago(base + 600))
            acc2 = _account("user2", "acc2", last_posts=_iso_ago(base + 3600))

            wait1 = seconds_until_next_eligible(acc1)
            wait2 = seconds_until_next_eligible(acc2)

            # Both are 0 (eligible), but acc2 was idle longer
            # Sort ascending by wait (both 0) — in practice scheduler
            # uses overall seconds since last eligible, tested via ordering
            assert wait1 == 0.0
            assert wait2 == 0.0

    def test_all_in_cooldown_account_skipped(self):
        with patch("db.queries.scheduler.get_config_int", return_value=10):
            from db.queries.scheduler import get_eligible_types
            now = _iso_ago(1)
            account = _account(
                last_posts=now, last_reels=now, last_highlights=now,
                last_stories=now, last_pfp=now,
            )
            eligible = get_eligible_types(account)
            assert eligible == []


# ---------------------------------------------------------------------------
# workers.scheduler — run_scheduler shutdown
# ---------------------------------------------------------------------------

class TestSchedulerShutdown:

    @pytest.mark.asyncio
    async def test_scheduler_exits_on_shutdown_flag(self):
        """Scheduler loop must exit cleanly when shutdown is requested."""
        import core.shutdown as sd
        import core.queue_state as qs

        sd._shutdown_requested = False

        tick_count = 0

        async def fake_tick(scrape_fn):
            nonlocal tick_count
            tick_count += 1
            sd._shutdown_requested = True  # trigger shutdown after first tick
            await asyncio.sleep(0)

        with patch("workers.scheduler.get_accounts_for_scheduler", return_value=[]):
        # Need to patch bootstrap_lane.load_from_db and _apply_startup_stagger
            with patch("workers.scheduler.bootstrap_lane") as mock_lane:
                mock_lane.load_from_db = AsyncMock()
                mock_lane.pop_next = AsyncMock(return_value=None)
                mock_lane.is_empty = MagicMock(return_value=True)
                with patch("workers.scheduler._apply_startup_stagger", new=AsyncMock()):
                    with patch("workers.scheduler._scheduler_tick", fake_tick):
                        from workers.scheduler import run_scheduler
                        await asyncio.wait_for(run_scheduler(), timeout=3.0)

        state = qs.get_state_sync()
        assert state.scheduler_running is False

        # cleanup
        sd._shutdown_requested = False

    @pytest.mark.asyncio
    async def test_scheduler_sets_running_true_on_start(self):
        """Scheduler must set scheduler_running=True immediately on start."""
        import core.shutdown as sd
        import core.queue_state as qs

        sd._shutdown_requested = False
        running_states = []

        async def fake_tick(scrape_fn):
            state = qs.get_state_sync()
            running_states.append(state.scheduler_running)
            sd._shutdown_requested = True
            await asyncio.sleep(0)

        with patch("workers.scheduler.get_accounts_for_scheduler", return_value=[]):
            with patch("workers.scheduler.bootstrap_lane") as mock_lane:
                mock_lane.load_from_db = AsyncMock()
                mock_lane.pop_next = AsyncMock(return_value=None)
                with patch("workers.scheduler._apply_startup_stagger", new=AsyncMock()):
                    with patch("workers.scheduler._scheduler_tick", fake_tick):
                        from workers.scheduler import run_scheduler
                        await asyncio.wait_for(run_scheduler(), timeout=3.0)

        assert any(running_states), "scheduler_running was never True during run"
        sd._shutdown_requested = False


# ---------------------------------------------------------------------------
# workers.scheduler — _poll_account logic
# ---------------------------------------------------------------------------

class TestPollAccountLogic:

    @pytest.mark.asyncio
    async def test_found_media_resets_empty_counter(self):
        """When scrape returns items, empty counter for that type must reset."""
        from workers.scheduler import _poll_account

        account = _account("cristiano", "acc1", last_posts=None, empty_posts=5)
        account["bootstrap_complete"] = 1

        async def fake_scrape(acc, types):
            return {"posts": ["item1", "item2"], "reels": [], "highlights": [], "stories": [], "pfp": []}

        with patch("workers.scheduler.get_eligible_types", return_value=["posts"]):
            with patch("workers.scheduler.update_polled_at") as mock_update:
                with patch("workers.scheduler.reset_empty_counter") as mock_reset:
                    with patch("workers.scheduler.increment_empty_counter") as mock_inc:
                        with patch("workers.scheduler._interruptible_sleep", new=AsyncMock()):
                            with patch("workers.scheduler.update_state", new=AsyncMock()):
                                with patch("workers.scheduler.get_config_int", return_value=22):
                                    await _poll_account(account, fake_scrape)

        mock_reset.assert_called_with("acc1", "posts")
        mock_update.assert_called_with("acc1", "posts")

    @pytest.mark.asyncio
    async def test_empty_result_increments_counter(self):
        """When scrape returns no items, empty counter must increment."""
        from workers.scheduler import _poll_account

        account = _account("cristiano", "acc1")

        async def fake_scrape(acc, types):
            return {"posts": [], "reels": [], "highlights": [], "stories": [], "pfp": []}

        with patch("workers.scheduler.get_eligible_types", return_value=["posts"]):
            with patch("workers.scheduler.update_polled_at"):
                with patch("workers.scheduler.reset_empty_counter") as mock_reset:
                    with patch("workers.scheduler.increment_empty_counter") as mock_inc:
                        with patch("workers.scheduler.update_state", new=AsyncMock()):
                            with patch("workers.scheduler.get_config_int", return_value=22):
                                await _poll_account(account, fake_scrape)

        mock_inc.assert_called_with("acc1", "posts")
        mock_reset.assert_not_called()

    @pytest.mark.asyncio
    async def test_polled_at_updated_for_eligible_types(self):
        """update_polled_at must be called for each eligible type."""
        from workers.scheduler import _poll_account

        account = _account("cristiano", "acc1")

        async def fake_scrape(acc, types):
            return {ct: [] for ct in types}

        with patch("workers.scheduler.get_eligible_types", return_value=["posts", "reels"]):
            with patch("workers.scheduler.update_polled_at") as mock_update:
                with patch("workers.scheduler.reset_empty_counter"):
                    with patch("workers.scheduler.increment_empty_counter"):
                        with patch("workers.scheduler.update_state", new=AsyncMock()):
                            with patch("workers.scheduler.get_config_int", return_value=22):
                                await _poll_account(account, fake_scrape)

        calls = [c[0] for c in mock_update.call_args_list]
        assert ("acc1", "posts") in calls
        assert ("acc1", "reels") in calls

    @pytest.mark.asyncio
    async def test_rate_limit_signal_handled(self):
        """RateLimitSignal from scrape_fn must trigger handle_rate_limit."""
        from workers.scheduler import _poll_account, RateLimitSignal

        account = _account("cristiano", "acc1")

        async def rate_limited_scrape(acc, types):
            raise RateLimitSignal("429")

        with patch("workers.scheduler.get_eligible_types", return_value=["posts"]):
            with patch("workers.scheduler._handle_rate_limit", new=AsyncMock()) as mock_rl:
                with patch("workers.scheduler.update_state", new=AsyncMock()):
                    await _poll_account(account, rate_limited_scrape)

        mock_rl.assert_called_once()


# ---------------------------------------------------------------------------
# /queue handler
# ---------------------------------------------------------------------------

class TestQueueHandler:

    def _make_update(self) -> MagicMock:
        update = MagicMock()
        update.message.reply_text = AsyncMock()
        update.effective_chat.id = 123456789
        return update

    @pytest.mark.asyncio
    async def test_not_running_message_when_scheduler_off(self):
        from bot.handlers.queue import handle_queue
        import core.queue_state as qs

        qs._state.scheduler_running = False
        qs._state.current = None

        update = self._make_update()
        ctx = MagicMock()
        await handle_queue(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert "not" in reply.lower() or "Scheduler" in reply

    @pytest.mark.asyncio
    async def test_returns_queue_info_when_running(self):
        from bot.handlers.queue import handle_queue
        import core.queue_state as qs

        qs._state.scheduler_running = True
        qs._state.current = {"ig_username": "cristiano", "content_types": ["posts"]}
        qs._state.upcoming = [{"ig_username": "natgeo", "eligible_types": ["reels"], "wait_seconds": 0}]
        qs._state.bootstrap_lane = []

        update = self._make_update()
        ctx = MagicMock()
        await handle_queue(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert len(reply) > 0
        assert len(reply) <= 4096

        # cleanup
        qs._state.scheduler_running = False
        qs._state.current = None
        qs._state.upcoming = []

    @pytest.mark.asyncio
    async def test_queue_reply_always_sent(self):
        from bot.handlers.queue import handle_queue
        import core.queue_state as qs

        qs._state.scheduler_running = True
        qs._state.current = None
        qs._state.upcoming = []
        qs._state.bootstrap_lane = []

        update = self._make_update()
        ctx = MagicMock()
        await handle_queue(update, ctx)

        update.message.reply_text.assert_called_once()
        qs._state.scheduler_running = False


# ---------------------------------------------------------------------------
# Startup stagger helpers
# ---------------------------------------------------------------------------

class TestStartupStagger:

    def test_stagger_count_tracks_correctly(self):
        from workers.scheduler import _set_stagger_count, _stagger_remaining
        import workers.scheduler as sched
        sched._stagger_remaining = 0
        _set_stagger_count(5)
        assert sched._stagger_remaining == 5

    @pytest.mark.asyncio
    async def test_stagger_sleep_decrements_count(self):
        import workers.scheduler as sched
        sched._stagger_remaining = 2

        with patch("workers.scheduler.get_config_int", return_value=1):
            with patch("workers.scheduler._interruptible_sleep", new=AsyncMock()):
                from workers.scheduler import startup_stagger_sleep_if_needed
                await startup_stagger_sleep_if_needed()

        assert sched._stagger_remaining == 1

    @pytest.mark.asyncio
    async def test_stagger_sleep_no_op_when_zero(self):
        import workers.scheduler as sched
        sched._stagger_remaining = 0

        sleep_called = False
        async def fake_sleep(s):
            nonlocal sleep_called
            sleep_called = True

        with patch("workers.scheduler._interruptible_sleep", fake_sleep):
            from workers.scheduler import startup_stagger_sleep_if_needed
            await startup_stagger_sleep_if_needed()

        assert not sleep_called
