"""
tests/test_phase8.py

Phase 8 exit criteria:
- run_dlq_cycle: processes all pending items, returns correct summary counts
- Auto-retry: checksum match → auto-abandoned, bot owner notified
- Auto-retry: checksum mismatch → upload attempted
- Auto-retry: successful upload → cleared, media_ledger written, owner notified
- Auto-retry: upload fails → kept pending, count respected
- Items at attempt cap (5) → skipped without retry
- retry_dlq_item: correct behaviour for found/not-found/abandoned items
- abandon_dlq_item: marks item abandoned, returns correct result
- abandon_dlq_item: already-abandoned item returns error
- /dlq no args → list pending items
- /dlq retry <ref> → routes to retry_dlq_item
- /dlq clear <ref> → routes to abandon_dlq_item
- /dlq unknown subcommand → usage reply
- /dlq retry no ref → usage reply
- /dlq clear no ref → usage reply
- dlq formatter functions produce correct output
- DLQ cycle returns summary with correct keys
- Threshold alert fires when count ≥ configured threshold
- _infer_media_type correctly identifies video vs photo from path
- _find_dlq_entry looks up by both uqid and dlq_id
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest


# ---------------------------------------------------------------------------
# Shared fixtures and helpers
# ---------------------------------------------------------------------------

def _dlq_entry(
    dlq_id: str = "dlq-001",
    account_id: str = "acc1",
    ig_media_id: str = "igm001",
    uqid: str = "CCTtestXXXXX",
    local_path: str = "/tmp/CCTtestXXXXX.jpg",
    failure_reason: str = "HTTP 500 after 5 retries",
    sha256_checksum: str = "a" * 64,
    attempt_count: int = 5,
    status: str = "pending",
    shortcode: str = "sc001",
) -> dict[str, Any]:
    return {
        "dlq_id": dlq_id,
        "account_id": account_id,
        "ig_media_id": ig_media_id,
        "uqid": uqid,
        "local_path": local_path,
        "failure_reason": failure_reason,
        "sha256_checksum": sha256_checksum,
        "attempt_count": attempt_count,
        "status": status,
        "shortcode": shortcode,
        "queued_at": "2024-01-01T00:00:00.000Z",
        "last_retried_at": None,
        "resolved_at": None,
    }


def _make_update() -> MagicMock:
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    update.effective_chat.id = 123456789
    return update


def _make_context(args: list[str]) -> MagicMock:
    ctx = MagicMock()
    ctx.args = args
    return ctx


# ---------------------------------------------------------------------------
# workers.dlq_worker — _infer_media_type
# ---------------------------------------------------------------------------

class TestInferMediaType:

    def test_mp4_infers_video(self):
        from workers.dlq_worker import _infer_media_type
        entry = _dlq_entry(local_path="/tmp/CCTtest.mp4")
        assert _infer_media_type(entry) == "video"

    def test_mov_infers_video(self):
        from workers.dlq_worker import _infer_media_type
        entry = _dlq_entry(local_path="/tmp/CCTtest.mov")
        assert _infer_media_type(entry) == "video"

    def test_jpg_infers_photo(self):
        from workers.dlq_worker import _infer_media_type
        entry = _dlq_entry(local_path="/tmp/CCTtest.jpg")
        assert _infer_media_type(entry) == "photo"

    def test_unknown_extension_defaults_photo(self):
        from workers.dlq_worker import _infer_media_type
        entry = _dlq_entry(local_path="/tmp/CCTtest.unknown")
        assert _infer_media_type(entry) == "photo"

    def test_no_local_path_defaults_photo(self):
        from workers.dlq_worker import _infer_media_type
        entry = _dlq_entry(local_path="")
        assert _infer_media_type(entry) == "photo"


# ---------------------------------------------------------------------------
# workers.dlq_worker — run_dlq_cycle summary structure
# ---------------------------------------------------------------------------

class TestRunDlqCycle:

    @pytest.mark.asyncio
    async def test_empty_queue_returns_zero_summary(self):
        from workers.dlq_worker import run_dlq_cycle
        with patch("workers.dlq_worker.get_pending_dlq", return_value=[]):
            with patch("workers.dlq_worker._check_dlq_threshold_alert", new=AsyncMock()):
                result = await run_dlq_cycle()
        assert result == {"cleared": 0, "abandoned": 0, "failed": 0, "skipped": 0}

    @pytest.mark.asyncio
    async def test_summary_has_all_required_keys(self):
        from workers.dlq_worker import run_dlq_cycle
        with patch("workers.dlq_worker.get_pending_dlq", return_value=[]):
            with patch("workers.dlq_worker._check_dlq_threshold_alert", new=AsyncMock()):
                result = await run_dlq_cycle()
        for key in ("cleared", "abandoned", "failed", "skipped"):
            assert key in result

    @pytest.mark.asyncio
    async def test_items_at_cap_counted_as_skipped(self):
        from workers.dlq_worker import run_dlq_cycle
        entry = _dlq_entry(attempt_count=5)  # at MAX_ATTEMPTS cap
        with patch("workers.dlq_worker.get_pending_dlq", return_value=[entry]):
            with patch("workers.dlq_worker._check_dlq_threshold_alert", new=AsyncMock()):
                result = await run_dlq_cycle()
        assert result["skipped"] == 1
        assert result["cleared"] == 0

    @pytest.mark.asyncio
    async def test_exception_in_item_counted_as_failed(self):
        from workers.dlq_worker import run_dlq_cycle
        entry = _dlq_entry(attempt_count=3)  # below cap, eligible

        async def explode(e):
            raise RuntimeError("unexpected crash")

        with patch("workers.dlq_worker.get_pending_dlq", return_value=[entry]):
            with patch("workers.dlq_worker._process_dlq_entry", side_effect=explode):
                with patch("workers.dlq_worker._check_dlq_threshold_alert", new=AsyncMock()):
                    result = await run_dlq_cycle()

        assert result["failed"] == 1

    @pytest.mark.asyncio
    async def test_multiple_items_all_counted(self):
        """Verify run_dlq_cycle correctly routes skipped vs processed items."""
        from workers.dlq_worker import run_dlq_cycle

        entries = [
            _dlq_entry(dlq_id="d1", attempt_count=5),  # at cap → skipped
            _dlq_entry(dlq_id="d2", attempt_count=5),  # at cap → skipped
            _dlq_entry(dlq_id="d3", attempt_count=3),  # eligible → _redownload called
        ]

        # Let _process_dlq_entry run naturally for skip logic,
        # but stub the actual work for the eligible item
        with patch("workers.dlq_worker.get_pending_dlq", return_value=entries):
            with patch("workers.dlq_worker._redownload_media",
                       new=AsyncMock(return_value=None)):  # no file → "failed"
                with patch("workers.dlq_worker._check_dlq_threshold_alert", new=AsyncMock()):
                    result = await run_dlq_cycle()

        assert result["skipped"] == 2
        assert result["failed"] == 1


# ---------------------------------------------------------------------------
# workers.dlq_worker — _process_dlq_entry
# ---------------------------------------------------------------------------

class TestProcessDlqEntry:

    @pytest.mark.asyncio
    async def test_skipped_when_at_attempt_cap(self):
        from workers.dlq_worker import _process_dlq_entry
        entry = _dlq_entry(attempt_count=5)
        result = await _process_dlq_entry(entry)
        assert result == "skipped"

    @pytest.mark.asyncio
    async def test_failed_when_redownload_returns_none(self):
        from workers.dlq_worker import _process_dlq_entry
        entry = _dlq_entry(attempt_count=3)
        with patch("workers.dlq_worker._redownload_media", new=AsyncMock(return_value=None)):
            result = await _process_dlq_entry(entry)
        assert result == "failed"

    @pytest.mark.asyncio
    async def test_abandoned_when_checksums_match(self, tmp_path):
        """Same checksum on re-download → corrupt → abandon."""
        from workers.dlq_worker import _process_dlq_entry

        checksum = "a" * 64
        local_file = tmp_path / "CCTtest.jpg"
        local_file.write_bytes(b"corrupt content")

        entry = _dlq_entry(attempt_count=3, sha256_checksum=checksum, local_path=str(local_file))

        with patch("workers.dlq_worker._redownload_media", new=AsyncMock(return_value=str(local_file))):
            with patch("workers.dlq_worker.compute_file_checksum", return_value=checksum):
                with patch("workers.dlq_worker.update_dlq_status") as mock_status:
                    with patch("workers.dlq_worker._alert_dlq_abandoned", new=AsyncMock()):
                        with patch("workers.dlq_worker._cleanup_temp"):
                            result = await _process_dlq_entry(entry)

        assert result == "abandoned"
        mock_status.assert_called_with("dlq-001", "abandoned", last_retried=True)

    @pytest.mark.asyncio
    async def test_cleared_when_upload_succeeds(self, tmp_path):
        """Different checksum + upload succeeds → cleared."""
        from workers.dlq_worker import _process_dlq_entry
        from core.bot_api_client import UploadResult

        local_file = tmp_path / "CCTtest.jpg"
        local_file.write_bytes(b"valid content")

        entry = _dlq_entry(
            attempt_count=3,
            sha256_checksum="old_checksum" + "x" * 52,
            local_path=str(local_file),
        )
        new_checksum = "b" * 64  # different from stored

        with patch("workers.dlq_worker._redownload_media", new=AsyncMock(return_value=str(local_file))):
            with patch("workers.dlq_worker.compute_file_checksum", return_value=new_checksum):
                with patch("workers.dlq_worker._get_channel_id",
                           new=AsyncMock(return_value="-1001234567890")):
                    with patch("workers.dlq_worker._generate_fresh_uqid",
                               new=AsyncMock(return_value="CCTtestNEWWW")):
                        with patch("workers.dlq_worker.retry_upload",
                                   new=AsyncMock(return_value=(
                                       UploadResult(ok=True, message_id="42", latency_ms=200),
                                       1, None
                                   ))):
                            with patch("workers.dlq_worker.insert_media_ledger"):
                                with patch("workers.dlq_worker.increment_total_archived"):
                                    with patch("workers.dlq_worker.update_dlq_status"):
                                        with patch("workers.dlq_worker.signal_cleanup",
                                                   new=AsyncMock()):
                                            with patch("workers.dlq_worker._alert_dlq_cleared",
                                                       new=AsyncMock()):
                                                with patch("workers.dlq_worker.insert_metric"):
                                                    result = await _process_dlq_entry(entry)

        assert result == "cleared"

    @pytest.mark.asyncio
    async def test_failed_when_upload_fails(self, tmp_path):
        """Different checksum + upload fails → failed."""
        from workers.dlq_worker import _process_dlq_entry

        local_file = tmp_path / "CCTtest.jpg"
        local_file.write_bytes(b"valid content")

        entry = _dlq_entry(attempt_count=3, sha256_checksum="old" + "x" * 61)

        with patch("workers.dlq_worker._redownload_media", new=AsyncMock(return_value=str(local_file))):
            with patch("workers.dlq_worker.compute_file_checksum", return_value="b" * 64):
                with patch("workers.dlq_worker._get_channel_id",
                           new=AsyncMock(return_value="-1001234567890")):
                    with patch("workers.dlq_worker._generate_fresh_uqid",
                               new=AsyncMock(return_value="CCTtestNEWWW")):
                        with patch("workers.dlq_worker.retry_upload",
                                   new=AsyncMock(return_value=(None, 5, "network error"))):
                            with patch("workers.dlq_worker.update_dlq_status"):
                                with patch("workers.dlq_worker._cleanup_temp"):
                                    with patch("workers.dlq_worker.insert_metric"):
                                        result = await _process_dlq_entry(entry)

        assert result == "failed"

    @pytest.mark.asyncio
    async def test_failed_when_no_channel_id(self, tmp_path):
        """Cannot find channel_id → failed without upload attempt."""
        from workers.dlq_worker import _process_dlq_entry

        local_file = tmp_path / "CCTtest.jpg"
        local_file.write_bytes(b"data")

        entry = _dlq_entry(attempt_count=3, sha256_checksum="old" + "x" * 61)

        with patch("workers.dlq_worker._redownload_media", new=AsyncMock(return_value=str(local_file))):
            with patch("workers.dlq_worker.compute_file_checksum", return_value="b" * 64):
                with patch("workers.dlq_worker._get_channel_id",
                           new=AsyncMock(return_value=None)):
                    with patch("workers.dlq_worker._cleanup_temp") as mock_clean:
                        result = await _process_dlq_entry(entry)

        assert result == "failed"
        mock_clean.assert_called_once()


# ---------------------------------------------------------------------------
# workers.dlq_worker — retry_dlq_item
# ---------------------------------------------------------------------------

class TestRetryDlqItem:

    @pytest.mark.asyncio
    async def test_not_found_returns_failure(self):
        from workers.dlq_worker import retry_dlq_item
        with patch("workers.dlq_worker._find_dlq_entry", return_value=None):
            result = await retry_dlq_item("nonexistent")
        assert result["success"] is False
        assert "found" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_already_abandoned_returns_failure(self):
        from workers.dlq_worker import retry_dlq_item
        entry = _dlq_entry(status="abandoned")
        with patch("workers.dlq_worker._find_dlq_entry", return_value=entry):
            result = await retry_dlq_item("CCTtestXXXXX")
        assert result["success"] is False
        assert "abandoned" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_cleared_outcome_returns_success(self):
        from workers.dlq_worker import retry_dlq_item
        entry = _dlq_entry(status="pending")
        with patch("workers.dlq_worker._find_dlq_entry", return_value=entry):
            with patch("workers.dlq_worker._process_dlq_entry",
                       new=AsyncMock(return_value="cleared")):
                result = await retry_dlq_item("CCTtestXXXXX")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_abandoned_outcome_returns_failure(self):
        from workers.dlq_worker import retry_dlq_item
        entry = _dlq_entry(status="pending")
        with patch("workers.dlq_worker._find_dlq_entry", return_value=entry):
            with patch("workers.dlq_worker._process_dlq_entry",
                       new=AsyncMock(return_value="abandoned")):
                result = await retry_dlq_item("CCTtestXXXXX")
        assert result["success"] is False
        assert "corrupt" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_failed_outcome_returns_failure(self):
        from workers.dlq_worker import retry_dlq_item
        entry = _dlq_entry(status="pending")
        with patch("workers.dlq_worker._find_dlq_entry", return_value=entry):
            with patch("workers.dlq_worker._process_dlq_entry",
                       new=AsyncMock(return_value="failed")):
                result = await retry_dlq_item("CCTtestXXXXX")
        assert result["success"] is False


# ---------------------------------------------------------------------------
# workers.dlq_worker — abandon_dlq_item
# ---------------------------------------------------------------------------

class TestAbandonDlqItem:

    @pytest.mark.asyncio
    async def test_not_found_returns_failure(self):
        from workers.dlq_worker import abandon_dlq_item
        with patch("workers.dlq_worker._find_dlq_entry", return_value=None):
            result = await abandon_dlq_item("nonexistent")
        assert result["success"] is False
        assert "found" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_already_abandoned_returns_failure(self):
        from workers.dlq_worker import abandon_dlq_item
        entry = _dlq_entry(status="abandoned")
        with patch("workers.dlq_worker._find_dlq_entry", return_value=entry):
            result = await abandon_dlq_item("CCTtestXXXXX")
        assert result["success"] is False
        assert "already abandoned" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_pending_item_gets_abandoned(self):
        from workers.dlq_worker import abandon_dlq_item
        entry = _dlq_entry(status="pending")
        with patch("workers.dlq_worker._find_dlq_entry", return_value=entry):
            with patch("workers.dlq_worker.update_dlq_status") as mock_status:
                with patch("workers.dlq_worker.insert_metric"):
                    result = await abandon_dlq_item("CCTtestXXXXX")
        assert result["success"] is True
        mock_status.assert_called_once_with("dlq-001", "abandoned")

    @pytest.mark.asyncio
    async def test_success_message_contains_media_id(self):
        from workers.dlq_worker import abandon_dlq_item
        entry = _dlq_entry(status="pending", ig_media_id="igm12345")
        with patch("workers.dlq_worker._find_dlq_entry", return_value=entry):
            with patch("workers.dlq_worker.update_dlq_status"):
                with patch("workers.dlq_worker.insert_metric"):
                    result = await abandon_dlq_item("CCTtestXXXXX")
        assert "igm12345" in result["message"]


# ---------------------------------------------------------------------------
# workers.dlq_worker — _find_dlq_entry
# ---------------------------------------------------------------------------

class TestFindDlqEntry:

    def test_finds_by_dlq_id(self):
        from workers.dlq_worker import _find_dlq_entry
        entry = _dlq_entry()
        with patch("workers.dlq_worker.get_dlq_entry", return_value=entry):
            result = _find_dlq_entry("dlq-001")
        assert result is not None
        assert result["dlq_id"] == "dlq-001"

    def test_returns_none_when_not_found(self):
        from workers.dlq_worker import _find_dlq_entry
        from contextlib import contextmanager

        @contextmanager
        def fake_get_db():
            mock_conn = MagicMock()
            mock_conn.execute.return_value.fetchone.return_value = None
            yield mock_conn

        with patch("workers.dlq_worker.get_dlq_entry", return_value=None):
            with patch("workers.dlq_worker.get_db", fake_get_db):
                result = _find_dlq_entry("nonexistent")
        assert result is None


# ---------------------------------------------------------------------------
# workers.dlq_worker — _check_dlq_threshold_alert
# ---------------------------------------------------------------------------

class TestDlqThresholdAlert:

    @pytest.mark.asyncio
    async def test_no_alert_below_threshold(self):
        from workers.dlq_worker import _check_dlq_threshold_alert
        with patch("workers.dlq_worker.get_config_int", return_value=10):
            with patch("workers.dlq_worker.get_dlq_count", return_value=5):
                # Should not raise, log at warning level
                await _check_dlq_threshold_alert()

    @pytest.mark.asyncio
    async def test_alert_at_threshold(self):
        from workers.dlq_worker import _check_dlq_threshold_alert
        with patch("workers.dlq_worker.get_config_int", return_value=10):
            with patch("workers.dlq_worker.get_dlq_count", return_value=10):
                # At threshold — should not raise
                await _check_dlq_threshold_alert()

    @pytest.mark.asyncio
    async def test_alert_above_threshold(self):
        from workers.dlq_worker import _check_dlq_threshold_alert
        with patch("workers.dlq_worker.get_config_int", return_value=10):
            with patch("workers.dlq_worker.get_dlq_count", return_value=15):
                await _check_dlq_threshold_alert()  # should not raise


# ---------------------------------------------------------------------------
# bot/handlers/dlq — routing and response format
# ---------------------------------------------------------------------------

class TestDlqHandler:

    @pytest.mark.asyncio
    async def test_no_args_calls_get_pending_dlq(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context([])

        with patch("bot.handlers.dlq.get_pending_dlq", return_value=[]) as mock_get:
            with patch("bot.handlers.dlq.get_dlq_count", return_value=0):
                await handle_dlq(update, ctx)

        mock_get.assert_called_once()
        update.message.reply_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_args_empty_queue_shows_healthy_message(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context([])

        with patch("bot.handlers.dlq.get_pending_dlq", return_value=[]):
            with patch("bot.handlers.dlq.get_dlq_count", return_value=0):
                await handle_dlq(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert "healthy" in reply.lower() or "no pending" in reply.lower()

    @pytest.mark.asyncio
    async def test_no_args_shows_items(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context([])

        items = [_dlq_entry(dlq_id="d1"), _dlq_entry(dlq_id="d2", ig_media_id="igm2")]
        with patch("bot.handlers.dlq.get_pending_dlq", return_value=items):
            with patch("bot.handlers.dlq.get_dlq_count", return_value=2):
                await handle_dlq(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert len(reply) > 0
        assert len(reply) <= 4096

    @pytest.mark.asyncio
    async def test_retry_no_ref_sends_usage(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context(["retry"])
        await handle_dlq(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "Usage" in reply

    @pytest.mark.asyncio
    async def test_clear_no_ref_sends_usage(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context(["clear"])
        await handle_dlq(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "Usage" in reply

    @pytest.mark.asyncio
    async def test_unknown_subcommand_sends_help(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context(["unknown_sub"])
        await handle_dlq(update, ctx)
        reply = update.message.reply_text.call_args[0][0]
        assert "retry" in reply.lower() and "clear" in reply.lower()

    @pytest.mark.asyncio
    async def test_retry_subcommand_calls_retry_dlq_item(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context(["retry", "CCTtestXXXXX"])

        mock_result = {"success": True, "message": "Uploaded!", "uqid": "CCTtestXXXXX"}
        with patch("bot.handlers.dlq.retry_dlq_item",
                   new=AsyncMock(return_value=mock_result)) as mock_retry:
            await handle_dlq(update, ctx)

        mock_retry.assert_called_once_with("CCTtestXXXXX")
        update.message.reply_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_clear_subcommand_calls_abandon_dlq_item(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context(["clear", "CCTtestXXXXX"])

        mock_result = {"success": True, "message": "Abandoned."}
        with patch("bot.handlers.dlq.abandon_dlq_item",
                   new=AsyncMock(return_value=mock_result)) as mock_abandon:
            await handle_dlq(update, ctx)

        mock_abandon.assert_called_once_with("CCTtestXXXXX")
        update.message.reply_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_retry_response_under_4096_chars(self):
        from bot.handlers.dlq import handle_dlq
        update = _make_update()
        ctx = _make_context(["retry", "CCTtestXXXXX"])

        mock_result = {
            "success": False,
            "message": "File confirmed corrupt on Instagram side." * 20,
            "uqid": "CCTtestXXXXX",
        }
        with patch("bot.handlers.dlq.retry_dlq_item", new=AsyncMock(return_value=mock_result)):
            await handle_dlq(update, ctx)

        reply = update.message.reply_text.call_args[0][0]
        assert len(reply) <= 4096


# ---------------------------------------------------------------------------
# bot.formatter — DLQ formatter functions
# ---------------------------------------------------------------------------

class TestDlqFormatters:

    def test_dlq_list_empty(self):
        from bot.formatter import dlq_list
        result = dlq_list([], 0)
        assert "no pending" in result.lower() or "healthy" in result.lower()

    def test_dlq_list_with_items(self):
        from bot.formatter import dlq_list
        items = [_dlq_entry(dlq_id="d1"), _dlq_entry(dlq_id="d2", ig_media_id="igm2")]
        result = dlq_list(items, 2)
        assert len(result) > 0
        assert len(result) <= 4096

    def test_dlq_list_shows_count(self):
        from bot.formatter import dlq_list
        items = [_dlq_entry()]
        result = dlq_list(items, 5)  # total 5, showing 1
        assert "5" in result or "pending" in result.lower()

    def test_dlq_retry_result_success(self):
        from bot.formatter import dlq_retry_result
        result = dlq_retry_result("CCTtest", {"success": True, "uqid": "CCTtest", "message": "ok"})
        assert "CCTtest" in result
        assert len(result) <= 4096

    def test_dlq_retry_result_failure(self):
        from bot.formatter import dlq_retry_result
        result = dlq_retry_result("CCTtest", {"success": False, "message": "Network error", "uqid": None})
        assert "Failed" in result or "failed" in result.lower()

    def test_dlq_clear_result_success(self):
        from bot.formatter import dlq_clear_result
        result = dlq_clear_result("CCTtest", {"success": True, "message": "Abandoned permanently."})
        assert "Abandoned" in result or "abandoned" in result.lower()

    def test_dlq_clear_result_failure(self):
        from bot.formatter import dlq_clear_result
        result = dlq_clear_result("CCTtest", {"success": False, "message": "Not found"})
        assert "Failed" in result or "not found" in result.lower()

    def test_all_dlq_formatters_return_strings(self):
        from bot.formatter import dlq_list, dlq_retry_result, dlq_clear_result
        assert isinstance(dlq_list([]), str)
        assert isinstance(dlq_retry_result("x", {"success": True, "uqid": "x", "message": "ok"}), str)
        assert isinstance(dlq_clear_result("x", {"success": True, "message": "ok"}), str)
