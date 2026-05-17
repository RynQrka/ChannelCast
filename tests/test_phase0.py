"""
tests/test_phase0.py

Phase 0 exit criteria tests:
- DB initializes cleanly with correct schema
- Health check correctly detects unreachable Local Bot API
- Graceful shutdown handler sets flag cleanly
- Config defaults are seeded correctly
- get_config_value and get_config_int work correctly
- Tmp directory is created and writable
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_temp_db(tmp_path: Path) -> str:
    """Initialize a fresh DB in a temp directory and return its path."""
    db_file = str(tmp_path / "test_channelcast.db")

    with patch("core.config.DB_PATH", db_file):
        with patch("db.init.DB_PATH", db_file):
            from db.init import initialize_database
            initialize_database()

    return db_file


# ---------------------------------------------------------------------------
# Database schema tests
# ---------------------------------------------------------------------------

class TestDatabaseInit:

    def test_all_tables_created(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        conn = sqlite3.connect(db_file)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        conn.close()

        found = {r[0] for r in rows}
        expected = {
            "groups", "entities", "accounts", "media_ledger",
            "dlq", "metrics", "session_log", "config",
        }
        assert expected.issubset(found), f"Missing tables: {expected - found}"

    def test_config_defaults_seeded(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        conn = sqlite3.connect(db_file)
        rows = conn.execute("SELECT key, value FROM config").fetchall()
        conn.close()

        config = {r[0]: r[1] for r in rows}
        assert "dlq_alert_threshold" in config
        assert config["dlq_alert_threshold"] == "10"
        assert "upload_failure_rate_threshold" in config
        assert "success_sleep_min" in config
        assert "success_sleep_max" in config

    def test_idempotent_init(self, tmp_path):
        """Running initialize_database() twice must not raise or corrupt."""
        db_file = str(tmp_path / "test_channelcast.db")
        with patch("core.config.DB_PATH", db_file):
            with patch("db.init.DB_PATH", db_file):
                from db.init import initialize_database
                initialize_database()
                initialize_database()  # second call must be safe

        conn = sqlite3.connect(db_file)
        count = conn.execute("SELECT COUNT(*) FROM config").fetchone()[0]
        conn.close()
        assert count > 0

    def test_foreign_keys_enforced(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        conn = sqlite3.connect(db_file)
        conn.execute("PRAGMA foreign_keys = ON")

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO entities (entity_id, group_id, ig_username, ig_username_clean) "
                "VALUES ('eid1', 'nonexistent-group', 'testuser', 'testuser')"
            )
        conn.close()

    def test_entity_ig_username_unique(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        conn = sqlite3.connect(db_file)
        conn.execute("PRAGMA foreign_keys = ON")

        conn.execute(
            "INSERT INTO groups (group_id, account_count) VALUES ('gid1', 1)"
        )
        conn.execute(
            "INSERT INTO entities (entity_id, group_id, ig_username, ig_username_clean) "
            "VALUES ('eid1', 'gid1', 'cristiano', 'cristiano')"
        )
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO entities (entity_id, group_id, ig_username, ig_username_clean) "
                "VALUES ('eid2', 'gid1', 'cristiano', 'cristiano')"
            )
        conn.close()

    def test_media_ledger_dedup_constraint(self, tmp_path):
        """ig_media_id + account_id must be unique in media_ledger."""
        db_file = make_temp_db(tmp_path)
        conn = sqlite3.connect(db_file)
        conn.execute("PRAGMA foreign_keys = OFF")  # skip FK for this isolated test

        conn.execute(
            "INSERT INTO accounts (account_id, entity_id, ig_username) "
            "VALUES ('acc1', 'eid1', 'testuser')"
        )
        conn.execute(
            "INSERT INTO media_ledger "
            "(uqid, account_id, ig_media_id, media_type, sha256_checksum) "
            "VALUES ('CCTtestXXXXX', 'acc1', 'igmedia123', 'photo', 'abc123')"
        )
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO media_ledger "
                "(uqid, account_id, ig_media_id, media_type, sha256_checksum) "
                "VALUES ('CCTtestYYYYY', 'acc1', 'igmedia123', 'photo', 'abc123')"
            )
        conn.close()

    def test_dlq_status_constraint(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        conn = sqlite3.connect(db_file)
        conn.execute("PRAGMA foreign_keys = OFF")

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO dlq (dlq_id, account_id, ig_media_id, failure_reason, status) "
                "VALUES ('d1', 'acc1', 'igm1', 'timeout', 'invalid_status')"
            )
        conn.close()


# ---------------------------------------------------------------------------
# Config access tests
# ---------------------------------------------------------------------------

class TestConfigAccess:

    def test_get_config_value(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        with patch("db.init.DB_PATH", db_file):
            from db.init import get_config_value
            val = get_config_value("dlq_alert_threshold")
            assert val == "10"

    def test_get_config_value_missing_key(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        with patch("db.init.DB_PATH", db_file):
            from db.init import get_config_value
            val = get_config_value("nonexistent_key")
            assert val is None

    def test_get_config_int(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        with patch("db.init.DB_PATH", db_file):
            from db.init import get_config_int
            val = get_config_int("dlq_alert_threshold")
            assert val == 10

    def test_get_config_int_fallback(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        with patch("db.init.DB_PATH", db_file):
            from db.init import get_config_int
            val = get_config_int("nonexistent_key", fallback=99)
            assert val == 99


# ---------------------------------------------------------------------------
# Health check tests
# ---------------------------------------------------------------------------

class TestHealthChecks:

    def test_local_api_unreachable(self):
        """Health check must return ERROR when local Bot API is not running."""
        with patch("core.config.LOCAL_API_URL", "http://localhost:19999"):
            with patch("core.health.LOCAL_API_URL", "http://localhost:19999"):
                with patch("core.health.LOCAL_BOT_API_REQUIRED", True):
                    from core.health import check_local_bot_api, HealthStatus
                    result = check_local_bot_api()
                    assert result.status == HealthStatus.ERROR

    def test_local_api_unreachable_allowed_when_not_required(self):
        """Unreachable local API is WARNING when LOCAL_BOT_API_REQUIRED is false."""
        with patch("core.config.LOCAL_API_URL", "http://localhost:19999"):
            with patch("core.health.LOCAL_API_URL", "http://localhost:19999"):
                with patch("core.health.LOCAL_BOT_API_REQUIRED", False):
                    from core.health import check_local_bot_api, HealthStatus
                    result = check_local_bot_api()
                    assert result.status == HealthStatus.WARNING
                    assert "LOCAL_BOT_API_REQUIRED" in result.detail

    def test_database_missing(self, tmp_path):
        """Health check must return ERROR when DB file doesn't exist."""
        missing = str(tmp_path / "nonexistent.db")
        with patch("core.health.DB_PATH", missing):
            from core.health import check_database, HealthStatus
            result = check_database()
            assert result.status == HealthStatus.ERROR

    def test_database_ok(self, tmp_path):
        db_file = make_temp_db(tmp_path)
        with patch("core.health.DB_PATH", db_file):
            from core.health import check_database, HealthStatus
            result = check_database()
            assert result.status == HealthStatus.OK

    def test_tmp_directory_writable(self, tmp_path):
        test_tmp = str(tmp_path / "channelcast_tmp")
        with patch("core.health.check_tmp_directory.__module__", "core.health"):
            # Patch TMP_DIR inside the function scope
            import core.health as health_mod
            original = health_mod.check_tmp_directory

            def patched():
                from core.config import TMP_DIR as _orig
                with patch("core.config.TMP_DIR", test_tmp):
                    import core.config
                    core.config.TMP_DIR = test_tmp
                    result = original()
                    core.config.TMP_DIR = _orig
                    return result

            result = patched()
            from core.health import HealthStatus
            assert result.status == HealthStatus.OK

    def test_health_report_has_errors_flag(self):
        from core.health import HealthReport, HealthResult, HealthStatus
        report = HealthReport()
        report.add(HealthResult("A", HealthStatus.OK, "fine"))
        assert not report.has_errors

        report.add(HealthResult("B", HealthStatus.ERROR, "broken"))
        assert report.has_errors
        assert not report.all_ok

    def test_health_report_summary_lines(self):
        from core.health import HealthReport, HealthResult, HealthStatus
        report = HealthReport()
        report.add(HealthResult("Local Bot API Server", HealthStatus.OK, "Reachable"))
        report.add(HealthResult("SQLite Database", HealthStatus.ERROR, "Not found"))
        lines = report.summary_lines()
        assert len(lines) == 2
        assert "[  OK  ]" in lines[0]
        assert "[ FAIL ]" in lines[1]


# ---------------------------------------------------------------------------
# Graceful shutdown tests
# ---------------------------------------------------------------------------

class TestShutdown:

    def setup_method(self):
        """Reset shutdown state before each test."""
        import core.shutdown as sd
        sd._shutdown_requested = False
        sd._cleanup_hooks.clear()

    def test_initial_state_not_shutdown(self):
        from core.shutdown import is_shutdown_requested
        assert not is_shutdown_requested()

    def test_request_shutdown_sets_flag(self):
        from core.shutdown import request_shutdown, is_shutdown_requested
        request_shutdown("test")
        assert is_shutdown_requested()

    def test_request_shutdown_idempotent(self):
        from core.shutdown import request_shutdown, is_shutdown_requested
        request_shutdown("first")
        request_shutdown("second")  # must not raise
        assert is_shutdown_requested()

    def test_cleanup_hooks_run_in_order(self):
        from core.shutdown import register_cleanup_hook, run_cleanup_hooks
        order = []
        register_cleanup_hook(lambda: order.append(1))
        register_cleanup_hook(lambda: order.append(2))
        register_cleanup_hook(lambda: order.append(3))
        run_cleanup_hooks()
        assert order == [1, 2, 3]

    def test_cleanup_hook_exception_does_not_abort_others(self):
        from core.shutdown import register_cleanup_hook, run_cleanup_hooks
        order = []

        def bad_hook():
            raise RuntimeError("intentional failure")

        register_cleanup_hook(bad_hook)
        register_cleanup_hook(lambda: order.append("ran"))
        run_cleanup_hooks()  # must not raise
        assert "ran" in order

    def test_install_asyncio_falls_back_when_add_signal_handler_unsupported(self):
        """Windows ProactorEventLoop: add_signal_handler raises — use signal.signal."""
        import asyncio
        from unittest.mock import MagicMock, patch

        from core.shutdown import install_asyncio_signal_handlers

        loop = MagicMock(spec=asyncio.AbstractEventLoop)
        loop.add_signal_handler = MagicMock(side_effect=NotImplementedError)

        with patch("core.shutdown.install_signal_handlers") as mock_install:
            install_asyncio_signal_handlers(loop)

        mock_install.assert_called_once()
        loop.add_signal_handler.assert_called()


# ---------------------------------------------------------------------------
# Logger tests
# ---------------------------------------------------------------------------

class TestLogger:

    def test_get_logger_returns_logger(self):
        from core.logger import get_logger
        import logging
        log = get_logger("test.module")
        assert isinstance(log, logging.Logger)
        assert log.name == "test.module"

    def test_log_context_prefix(self, capsys):
        from core.logger import get_logger, LogContext
        log = get_logger("test.context")
        with LogContext(log, account="@cristiano", phase="scrape") as ctx:
            ctx.info("Starting delta fetch")
        # Just verify no exception — output goes to stdout via the handler
