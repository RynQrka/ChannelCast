"""
tests/test_phase7.py

Phase 7 exit criteria:
- Upload correctly uses file:// URIs against local API
- send_photo vs send_video correctly selected by media type
- 200 OK correctly verified before success signal
- Retry logic applies exponential backoff (up to 5 attempts)
- DLQ entry written correctly after 5 failures with all metadata
- media_ledger record written correctly on success
- Upload latency correctly recorded in metrics
- setChatPhoto correctly called for PFP uploads
- Cleanup signal fires immediately on success
- Shutdown flag respected — no new items started after signal
- Final dedup gate: is_media_archived checked before upload
- UQiD uniqueness verified before use
- Missing local file handled gracefully (skipped, not crashed)
- cleanup.signal_cleanup deletes file correctly
- cleanup.sweep_tmp_dir removes orphaned files
- cleanup.sweep_tmp_dir handles missing /tmp gracefully
- bot_api_client._file_uri produces correct file:// URI
- bot_api_client.send_photo returns UploadResult with ok + message_id
- bot_api_client handles HTTP 4xx correctly
- bot_api_client handles connection refused correctly
- retry._backoff_delay grows exponentially with jitter
- retry.retry_upload returns (result, count, None) on success
- retry.retry_upload returns (None, 5, error) on total failure
- retry.retry_upload stops early on shutdown
- media_ledger DB queries: insert, is_archived, is_uqid_taken, dlq insert
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_item(
    ig_media_id: str = "igmedia123",
    media_type: str = "photo",
    is_video: bool = False,
    local_path: str = "/tmp/CCTtestXXXXX.jpg",
    sha256: str = "abc123" * 10 + "ab12",
    shortcode: str = "short1",
    account_id: str = "acc1",
    highlight_id: str | None = None,
) -> Any:
    from core.media_types import MediaItem
    item = MediaItem(
        ig_media_id=ig_media_id,
        shortcode=shortcode,
        media_type=media_type,
        is_video=is_video,
        url="https://cdn.example.com/media.jpg",
        highlight_id=highlight_id,
        account_id=account_id,
    )
    item.local_path = local_path
    item.sha256 = sha256
    return item


def _make_account(
    account_id: str = "acc1",
    username: str = "testuser",
    channel_id: str = "-1001234567890",
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "ig_username": username,
        "telegram_channel_id": channel_id,
        "entity_id": "ent1",
        "bootstrap_complete": 1,
        "total_archived": 0,
        "last_synced_ig_media_id": None,
        "pfp_hash": None,
    }


@contextmanager
def in_memory_db():
    """Full in-memory DB matching Phase 7 schema requirements."""
    import sqlite3 as sq3
    conn = sq3.connect(":memory:")
    conn.row_factory = sq3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE media_ledger (
            uqid TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            ig_media_id TEXT NOT NULL,
            highlight_id TEXT,
            shortcode TEXT,
            media_type TEXT NOT NULL,
            telegram_message_id TEXT,
            telegram_channel_id TEXT,
            sha256_checksum TEXT NOT NULL,
            upload_latency_ms INTEGER,
            uploaded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            UNIQUE(ig_media_id, account_id)
        )
    """)
    conn.execute("""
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
        )
    """)
    conn.execute("""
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
        )
    """)
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def mock_get_db(conn):
    @contextmanager
    def _fake():
        yield conn
    return _fake


# ---------------------------------------------------------------------------
# core.bot_api_client
# ---------------------------------------------------------------------------

class TestBotApiClient:

    def test_file_uri_absolute_path(self, tmp_path):
        f = tmp_path / "test.jpg"
        f.write_bytes(b"data")
        from core.bot_api_client import _file_uri
        uri = _file_uri(str(f))
        assert uri.startswith("file://")
        assert str(f.resolve()) in uri

    def test_send_photo_success(self):
        from core.bot_api_client import send_photo, UploadResult

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "ok": True,
            "result": {"message_id": 42}
        }

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.post.return_value = mock_response
            mock_client_cls.return_value = mock_client

            result = send_photo("-1001234567890", "/tmp/test.jpg", "CCTtestABCDE")

        assert result.ok is True
        assert result.message_id == "42"
        assert result.latency_ms >= 0

    def test_send_video_success(self):
        from core.bot_api_client import send_video

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True, "result": {"message_id": 99}}

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.post.return_value = mock_response
            mock_client_cls.return_value = mock_client

            result = send_video("-1001234567890", "/tmp/test.mp4", "CCTtestXXXXX")

        assert result.ok is True
        assert result.message_id == "99"

    def test_send_photo_http_error(self):
        from core.bot_api_client import send_photo

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.text = "Bad Request"

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.post.return_value = mock_response
            mock_client_cls.return_value = mock_client

            result = send_photo("-1001234567890", "/tmp/test.jpg", "CCTtestXXXXX")

        assert result.ok is False
        assert result.error is not None
        assert "400" in result.error

    def test_send_photo_api_ok_false(self):
        from core.bot_api_client import send_photo

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "ok": False,
            "description": "Chat not found"
        }

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.post.return_value = mock_response
            mock_client_cls.return_value = mock_client

            result = send_photo("-1001234567890", "/tmp/test.jpg", "CCTtestXXXXX")

        assert result.ok is False
        assert "Chat not found" in result.error

    def test_send_photo_connection_refused(self):
        import httpx
        from core.bot_api_client import send_photo

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.post.side_effect = httpx.ConnectError("Connection refused")
            mock_client_cls.return_value = mock_client

            result = send_photo("-1001234567890", "/tmp/test.jpg", "CCTtestXXXXX")

        assert result.ok is False
        assert result.error is not None

    def test_send_photo_uses_file_uri(self):
        """Verify the payload uses file:// URI not a raw path."""
        from core.bot_api_client import send_photo

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True, "result": {"message_id": 1}}

        captured_payload = {}

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            def capture_post(url, json=None, **kwargs):
                captured_payload.update(json or {})
                return mock_response
            mock_client.post.side_effect = capture_post
            mock_client_cls.return_value = mock_client

            send_photo("-1001234567890", "/tmp/channelcast/CCTtest12345.jpg", "CCTtestXXXXX")

        assert "photo" in captured_payload
        assert captured_payload["photo"].startswith("file://")

    def test_send_video_uses_video_param_not_photo(self):
        from core.bot_api_client import send_video

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True, "result": {"message_id": 2}}

        captured_payload = {}

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            def capture_post(url, json=None, **kwargs):
                captured_payload.update(json or {})
                return mock_response
            mock_client.post.side_effect = capture_post
            mock_client_cls.return_value = mock_client

            send_video("-1001234567890", "/tmp/test.mp4", "CCTtestXXXXX")

        assert "video" in captured_payload
        assert "photo" not in captured_payload

    def test_set_chat_photo_success(self):
        from core.bot_api_client import set_chat_photo

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True, "result": True}

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.post.return_value = mock_response
            mock_client_cls.return_value = mock_client

            result = set_chat_photo("-1001234567890", "/tmp/pfp.jpg")

        assert result is True

    def test_set_chat_photo_failure_returns_false(self):
        from core.bot_api_client import set_chat_photo

        with patch("core.bot_api_client.httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_client.post.side_effect = Exception("network error")
            mock_client_cls.return_value = mock_client

            result = set_chat_photo("-1001234567890", "/tmp/pfp.jpg")

        assert result is False


# ---------------------------------------------------------------------------
# core.retry
# ---------------------------------------------------------------------------

class TestRetry:

    def test_backoff_delay_grows_exponentially(self):
        from core.retry import _backoff_delay
        d0 = _backoff_delay(0)
        d1 = _backoff_delay(1)
        d2 = _backoff_delay(2)
        # With jitter the exact values vary; verify rough growth
        assert d0 < d1 < d2

    def test_backoff_delay_always_positive(self):
        from core.retry import _backoff_delay
        for i in range(5):
            assert _backoff_delay(i) > 0

    @pytest.mark.asyncio
    async def test_retry_returns_result_on_first_success(self):
        from core.retry import retry_upload
        from core.bot_api_client import UploadResult

        call_count = 0
        async def succeed():
            nonlocal call_count
            call_count += 1
            return UploadResult(ok=True, message_id="100", latency_ms=50)

        result, count, error = await retry_upload(succeed, label="test")

        assert result.ok is True
        assert count == 1
        assert error is None
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_retry_retries_on_failure(self):
        from core.retry import retry_upload
        from core.bot_api_client import UploadResult

        call_count = 0
        async def fail_twice_then_succeed():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                return UploadResult(ok=False, message_id=None, latency_ms=10, error="timeout")
            return UploadResult(ok=True, message_id="200", latency_ms=100)

        with patch("core.retry.asyncio.sleep", new=AsyncMock()):
            result, count, error = await retry_upload(fail_twice_then_succeed, label="test")

        assert result.ok is True
        assert count == 3
        assert error is None

    @pytest.mark.asyncio
    async def test_retry_exhausted_returns_none(self):
        from core.retry import retry_upload
        from core.bot_api_client import UploadResult

        async def always_fail():
            return UploadResult(ok=False, message_id=None, latency_ms=10, error="bad request")

        with patch("core.retry.asyncio.sleep", new=AsyncMock()):
            result, count, error = await retry_upload(always_fail, label="test")

        assert result is None
        assert count == 5
        assert error is not None

    @pytest.mark.asyncio
    async def test_retry_stops_on_shutdown(self):
        import core.shutdown as sd
        from core.retry import retry_upload
        from core.bot_api_client import UploadResult

        sd._shutdown_requested = True
        call_count = 0

        async def would_fail():
            nonlocal call_count
            call_count += 1
            return UploadResult(ok=False, message_id=None, latency_ms=10, error="x")

        result, count, error = await retry_upload(would_fail, label="test")

        # Should stop immediately due to shutdown flag
        assert result is None
        assert call_count == 0
        sd._shutdown_requested = False

    @pytest.mark.asyncio
    async def test_retry_handles_exception_in_fn(self):
        from core.retry import retry_upload

        async def raises():
            raise ConnectionError("network down")

        with patch("core.retry.asyncio.sleep", new=AsyncMock()):
            result, count, error = await retry_upload(raises, label="test")

        assert result is None
        assert count == 5
        assert "network down" in error


# ---------------------------------------------------------------------------
# workers.cleanup
# ---------------------------------------------------------------------------

class TestCleanup:

    @pytest.mark.asyncio
    async def test_signal_cleanup_deletes_file(self, tmp_path):
        f = tmp_path / "CCTtestXXXXX.jpg"
        f.write_bytes(b"media data")
        assert f.exists()

        from workers.cleanup import signal_cleanup
        await signal_cleanup(str(f))

        assert not f.exists()

    @pytest.mark.asyncio
    async def test_signal_cleanup_handles_missing_file(self, tmp_path):
        from workers.cleanup import signal_cleanup
        # Must not raise on missing file
        await signal_cleanup(str(tmp_path / "nonexistent.jpg"))

    def test_sweep_tmp_dir_removes_media_files(self, tmp_path):
        (tmp_path / "CCTtest1.jpg").write_bytes(b"img")
        (tmp_path / "CCTtest2.mp4").write_bytes(b"vid")
        (tmp_path / "CCTtest3.jpg").write_bytes(b"img2")

        with patch("workers.cleanup.TMP_DIR", str(tmp_path)):
            from workers.cleanup import sweep_tmp_dir
            count = sweep_tmp_dir()

        assert count == 3
        assert not any(tmp_path.iterdir())

    def test_sweep_tmp_dir_ignores_non_media_files(self, tmp_path):
        (tmp_path / "important.txt").write_bytes(b"keep me")
        (tmp_path / "CCTtest.jpg").write_bytes(b"delete me")

        with patch("workers.cleanup.TMP_DIR", str(tmp_path)):
            from workers.cleanup import sweep_tmp_dir
            count = sweep_tmp_dir()

        assert count == 1
        assert (tmp_path / "important.txt").exists()

    def test_sweep_tmp_dir_handles_missing_directory(self, tmp_path):
        missing = str(tmp_path / "nonexistent_tmp")
        with patch("workers.cleanup.TMP_DIR", missing):
            from workers.cleanup import sweep_tmp_dir
            count = sweep_tmp_dir()
        assert count == 0

    def test_sweep_tmp_dir_empty_directory(self, tmp_path):
        with patch("workers.cleanup.TMP_DIR", str(tmp_path)):
            from workers.cleanup import sweep_tmp_dir
            count = sweep_tmp_dir()
        assert count == 0


# ---------------------------------------------------------------------------
# db.queries.media_ledger
# ---------------------------------------------------------------------------

class TestMediaLedgerQueries:

    def test_is_media_archived_false_when_empty(self):
        with in_memory_db() as conn:
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import is_media_archived
                result = is_media_archived("igmedia123", "acc1")
        assert result is False

    def test_is_media_archived_true_after_insert(self):
        with in_memory_db() as conn:
            conn.execute(
                "INSERT INTO media_ledger (uqid, account_id, ig_media_id, media_type, sha256_checksum) "
                "VALUES ('CCTtestXXXXX', 'acc1', 'igmedia123', 'photo', 'abc123')"
            )
            conn.commit()
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import is_media_archived
                result = is_media_archived("igmedia123", "acc1")
        assert result is True

    def test_is_uqid_taken_false_when_empty(self):
        with in_memory_db() as conn:
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import is_uqid_taken
                result = is_uqid_taken("CCTtestNEWWW")
        assert result is False

    def test_is_uqid_taken_true_after_insert(self):
        with in_memory_db() as conn:
            conn.execute(
                "INSERT INTO media_ledger (uqid, account_id, ig_media_id, media_type, sha256_checksum) "
                "VALUES ('CCTtestXXXXX', 'acc1', 'igmedia456', 'photo', 'def456')"
            )
            conn.commit()
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import is_uqid_taken
                result = is_uqid_taken("CCTtestXXXXX")
        assert result is True

    def test_insert_media_ledger_writes_record(self):
        with in_memory_db() as conn:
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import insert_media_ledger, get_ledger_entry
                insert_media_ledger(
                    uqid="CCTtestABCDE",
                    account_id="acc1",
                    ig_media_id="igmedia789",
                    shortcode="sc1",
                    media_type="photo",
                    telegram_message_id="101",
                    telegram_channel_id="-1001234567890",
                    sha256_checksum="sha256abc",
                    upload_latency_ms=450,
                    highlight_id=None,
                )
                entry = get_ledger_entry("CCTtestABCDE")

        assert entry is not None
        assert entry["uqid"] == "CCTtestABCDE"
        assert entry["ig_media_id"] == "igmedia789"
        assert entry["upload_latency_ms"] == 450

    def test_insert_dlq_writes_record(self):
        with in_memory_db() as conn:
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import insert_dlq, get_dlq_entry
                dlq_id = insert_dlq(
                    account_id="acc1",
                    ig_media_id="igmedia999",
                    shortcode="sc1",
                    uqid="CCTtestFAILL",
                    local_path="/tmp/CCTtestFAILL.jpg",
                    failure_reason="HTTP 500 after 5 retries",
                    sha256_checksum="sha256xyz",
                    attempt_count=5,
                )
                entry = get_dlq_entry(dlq_id)

        assert entry is not None
        assert entry["ig_media_id"] == "igmedia999"
        assert entry["failure_reason"] == "HTTP 500 after 5 retries"
        assert entry["attempt_count"] == 5
        assert entry["status"] == "pending"

    def test_get_pending_dlq(self):
        with in_memory_db() as conn:
            conn.execute(
                "INSERT INTO dlq (dlq_id, account_id, ig_media_id, failure_reason, status) "
                "VALUES ('d1', 'acc1', 'igm1', 'err', 'pending')"
            )
            conn.execute(
                "INSERT INTO dlq (dlq_id, account_id, ig_media_id, failure_reason, status) "
                "VALUES ('d2', 'acc1', 'igm2', 'err', 'abandoned')"
            )
            conn.commit()
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import get_pending_dlq
                pending = get_pending_dlq()

        assert len(pending) == 1
        assert pending[0]["dlq_id"] == "d1"

    def test_get_dlq_count(self):
        with in_memory_db() as conn:
            for i in range(3):
                conn.execute(
                    f"INSERT INTO dlq (dlq_id, account_id, ig_media_id, failure_reason, status) "
                    f"VALUES ('d{i}', 'acc1', 'igm{i}', 'err', 'pending')"
                )
            conn.commit()
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import get_dlq_count
                count = get_dlq_count("pending")

        assert count == 3

    def test_insert_metric_writes_record(self):
        with in_memory_db() as conn:
            with patch("db.queries.media_ledger.get_db", mock_get_db(conn)):
                from db.queries.media_ledger import insert_metric
                insert_metric(
                    event_type="upload_success",
                    account_id="acc1",
                    media_type="photo",
                    upload_latency_ms=500,
                    file_size_bytes=204800,
                )
            row = conn.execute("SELECT * FROM metrics").fetchone()

        assert row is not None
        assert row["event_type"] == "upload_success"
        assert row["upload_latency_ms"] == 500


# ---------------------------------------------------------------------------
# workers.uploader — upload_items (integration-style with mocks)
# ---------------------------------------------------------------------------

class TestUploadItems:

    @pytest.mark.asyncio
    async def test_returns_zero_for_empty_items(self):
        from workers.uploader import upload_items
        result = await upload_items(_make_account(), [], "-1001234567890")
        assert result == 0

    @pytest.mark.asyncio
    async def test_successful_upload_increments_count(self, tmp_path):
        local_file = tmp_path / "CCTtestXXXXX.jpg"
        local_file.write_bytes(b"image data")

        item = _make_item(local_path=str(local_file))
        account = _make_account()

        from core.bot_api_client import UploadResult

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid", return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_photo",
                               return_value=UploadResult(ok=True, message_id="42", latency_ms=100)):
                        with patch("workers.uploader.insert_media_ledger"):
                            with patch("workers.uploader.update_last_synced"):
                                with patch("workers.uploader.increment_total_archived"):
                                    with patch("workers.uploader.insert_metric"):
                                        with patch("workers.uploader.signal_cleanup",
                                                   new=AsyncMock()):
                                            from workers.uploader import upload_items
                                            count = await upload_items(
                                                account, [item], "-1001234567890"
                                            )

        assert count == 1

    @pytest.mark.asyncio
    async def test_skips_already_archived_item(self):
        item = _make_item()
        account = _make_account()

        with patch("workers.uploader.is_media_archived", return_value=True):
            with patch("workers.uploader.send_photo") as mock_send:
                from workers.uploader import upload_items
                count = await upload_items(account, [item], "-1001234567890")

        mock_send.assert_not_called()
        assert count == 0

    @pytest.mark.asyncio
    async def test_uses_send_video_for_video_type(self, tmp_path):
        local_file = tmp_path / "CCTtestXXXXX.mp4"
        local_file.write_bytes(b"video data")

        item = _make_item(media_type="reel", is_video=True, local_path=str(local_file))
        account = _make_account()

        from core.bot_api_client import UploadResult

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid", return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_video",
                               return_value=UploadResult(ok=True, message_id="99", latency_ms=200)) as mock_video:
                        with patch("workers.uploader.send_photo") as mock_photo:
                            with patch("workers.uploader.insert_media_ledger"):
                                with patch("workers.uploader.update_last_synced"):
                                    with patch("workers.uploader.increment_total_archived"):
                                        with patch("workers.uploader.insert_metric"):
                                            with patch("workers.uploader.signal_cleanup",
                                                       new=AsyncMock()):
                                                from workers.uploader import upload_items
                                                await upload_items(
                                                    account, [item], "-1001234567890"
                                                )

        mock_video.assert_called_once()
        mock_photo.assert_not_called()

    @pytest.mark.asyncio
    async def test_uses_send_photo_for_photo_type(self, tmp_path):
        local_file = tmp_path / "CCTtestXXXXX.jpg"
        local_file.write_bytes(b"image data")

        item = _make_item(media_type="photo", is_video=False, local_path=str(local_file))
        account = _make_account()

        from core.bot_api_client import UploadResult

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid", return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_photo",
                               return_value=UploadResult(ok=True, message_id="1", latency_ms=50)) as mock_photo:
                        with patch("workers.uploader.send_video") as mock_video:
                            with patch("workers.uploader.insert_media_ledger"):
                                with patch("workers.uploader.update_last_synced"):
                                    with patch("workers.uploader.increment_total_archived"):
                                        with patch("workers.uploader.insert_metric"):
                                            with patch("workers.uploader.signal_cleanup",
                                                       new=AsyncMock()):
                                                from workers.uploader import upload_items
                                                await upload_items(
                                                    account, [item], "-1001234567890"
                                                )

        mock_photo.assert_called_once()
        mock_video.assert_not_called()

    @pytest.mark.asyncio
    async def test_cleanup_called_on_success(self, tmp_path):
        local_file = tmp_path / "CCTtestXXXXX.jpg"
        local_file.write_bytes(b"data")

        item = _make_item(local_path=str(local_file))
        account = _make_account()

        from core.bot_api_client import UploadResult

        cleanup_calls = []
        async def fake_cleanup(path):
            cleanup_calls.append(path)

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid", return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_photo",
                               return_value=UploadResult(ok=True, message_id="1", latency_ms=50)):
                        with patch("workers.uploader.insert_media_ledger"):
                            with patch("workers.uploader.update_last_synced"):
                                with patch("workers.uploader.increment_total_archived"):
                                    with patch("workers.uploader.insert_metric"):
                                        with patch("workers.uploader.signal_cleanup",
                                                   side_effect=fake_cleanup):
                                            from workers.uploader import upload_items
                                            await upload_items(account, [item], "-1001234567890")

        assert len(cleanup_calls) == 1
        assert cleanup_calls[0] == str(local_file)

    @pytest.mark.asyncio
    async def test_failed_item_goes_to_dlq(self, tmp_path):
        local_file = tmp_path / "CCTtestXXXXX.jpg"
        local_file.write_bytes(b"data")

        item = _make_item(local_path=str(local_file))
        account = _make_account()

        from core.bot_api_client import UploadResult

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid", return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_photo",
                               return_value=UploadResult(ok=False, message_id=None,
                                                         latency_ms=100, error="500 Server Error")):
                        with patch("workers.uploader.insert_dlq") as mock_dlq:
                            with patch("workers.uploader.insert_metric"):
                                with patch("workers.uploader.signal_cleanup", new=AsyncMock()):
                                    with patch("core.retry.asyncio.sleep", new=AsyncMock()):
                                        from workers.uploader import upload_items
                                        count = await upload_items(
                                            account, [item], "-1001234567890"
                                        )

        assert count == 0
        mock_dlq.assert_called_once()
        dlq_call_kwargs = mock_dlq.call_args
        assert "500 Server Error" in str(dlq_call_kwargs)

    @pytest.mark.asyncio
    async def test_missing_local_file_skipped(self):
        item = _make_item(local_path="/tmp/nonexistent_CCTtest.jpg")
        account = _make_account()

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid", return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_photo") as mock_send:
                        from workers.uploader import upload_items
                        count = await upload_items(account, [item], "-1001234567890")

        mock_send.assert_not_called()
        assert count == 0

    @pytest.mark.asyncio
    async def test_shutdown_stops_between_items(self, tmp_path):
        """Once shutdown is requested, no new items are started."""
        import core.shutdown as sd

        f1 = tmp_path / "CCTtest1.jpg"
        f2 = tmp_path / "CCTtest2.jpg"
        f1.write_bytes(b"data")
        f2.write_bytes(b"data")

        items = [
            _make_item(ig_media_id="igm1", local_path=str(f1)),
            _make_item(ig_media_id="igm2", local_path=str(f2)),
        ]
        account = _make_account()

        sd._shutdown_requested = True

        with patch("workers.uploader.is_media_archived", return_value=False):
            from workers.uploader import upload_items
            count = await upload_items(account, items, "-1001234567890")

        sd._shutdown_requested = False
        assert count == 0  # Nothing uploaded — shutdown was set before any item

    @pytest.mark.asyncio
    async def test_uqid_is_sole_caption(self, tmp_path):
        """The caption sent must be exactly the UQiD — nothing else."""
        local_file = tmp_path / "CCTtestXXXXX.jpg"
        local_file.write_bytes(b"data")

        item = _make_item(local_path=str(local_file))
        account = _make_account()

        from core.bot_api_client import UploadResult

        captured_caption = []

        def capture_send_photo(chat_id, local_path, caption):
            captured_caption.append(caption)
            return UploadResult(ok=True, message_id="1", latency_ms=50)

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid",
                           return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_photo",
                               side_effect=capture_send_photo):
                        with patch("workers.uploader.insert_media_ledger"):
                            with patch("workers.uploader.update_last_synced"):
                                with patch("workers.uploader.increment_total_archived"):
                                    with patch("workers.uploader.insert_metric"):
                                        with patch("workers.uploader.signal_cleanup",
                                                   new=AsyncMock()):
                                            from workers.uploader import upload_items
                                            await upload_items(
                                                account, [item], "-1001234567890"
                                            )

        assert len(captured_caption) == 1
        assert captured_caption[0] == "CCTtestXXXXX"

    @pytest.mark.asyncio
    async def test_pfp_triggers_set_chat_photo(self, tmp_path):
        """PFP upload must call _handle_pfp_success after successful send."""
        local_file = tmp_path / "CCTtestXXXXX.jpg"
        local_file.write_bytes(b"pfp data")

        item = _make_item(
            ig_media_id="pfp_12345",
            media_type="pfp",
            is_video=False,
            local_path=str(local_file),
        )
        item._new_pfp_hash = "newhash123"  # type: ignore[attr-defined]
        account = _make_account()

        from core.bot_api_client import UploadResult

        pfp_calls = []
        async def fake_pfp_success(item, account_id, channel_id, loop):
            pfp_calls.append((account_id, channel_id))

        with patch("workers.uploader.is_media_archived", return_value=False):
            with patch("workers.uploader.is_uqid_taken", return_value=False):
                with patch("workers.uploader.generate_uqid", return_value="CCTtestXXXXX"):
                    with patch("workers.uploader.send_photo",
                               return_value=UploadResult(ok=True, message_id="1", latency_ms=50)):
                        with patch("workers.uploader.insert_media_ledger"):
                            with patch("workers.uploader.update_last_synced"):
                                with patch("workers.uploader.increment_total_archived"):
                                    with patch("workers.uploader.insert_metric"):
                                        with patch("workers.uploader.signal_cleanup",
                                                   new=AsyncMock()):
                                            with patch("workers.uploader._handle_pfp_success",
                                                       side_effect=fake_pfp_success):
                                                from workers.uploader import upload_items
                                                count = await upload_items(
                                                    account, [item], "-1001234567890"
                                                )

        assert count == 1
        assert len(pfp_calls) == 1
