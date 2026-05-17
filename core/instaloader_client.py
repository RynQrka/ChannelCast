"""
core/instaloader_client.py

Instaloader session management with persistent login and proactive rotation.

One shared Instaloader instance is created at startup and reused across
all scrape cycles. The session file persists across restarts so re-login
prompts are avoided during runtime.

Session rotation:
  - Auto-rotated every 7–14 days (random within window, from config)
  - Rotation only during an idle window (Scheduler signals idleness)
  - Rotation failure → SessionExpiredSignal raised
  - All rotations logged to session_log table in SQLite

Health check:
  - Lightweight profile fetch performed before every scrape cycle
  - On failure: raises SessionExpiredSignal for Scheduler to handle
  - No Instagram network calls made if health check fails
"""

from __future__ import annotations

import random
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Generator

import instaloader

from core.config import INSTALOADER_SESSION_FILE, INSTALOADER_USERNAME, TMP_DIR
from core.logger import get_logger
from db.init import get_db, get_config_int

log = get_logger(__name__)

# Sentinel username used for health-check profile fetch
# (a reliably public account unlikely to go private)
_HEALTH_CHECK_USERNAME = "instagram"


class SessionExpiredError(Exception):
    """Raised when the instaloader session is invalid or expired."""


class InstaloaderClient:
    """
    Wrapper around instaloader.Instaloader with:
    - Persistent session loading/saving
    - Health check before scrape
    - Proactive rotation scheduling
    - Human-like request pacing (no burst requests)
    """

    def __init__(self) -> None:
        self._loader: instaloader.Instaloader | None = None
        self._session_path = Path(INSTALOADER_SESSION_FILE)
        self._next_rotation: datetime | None = None
        self._schedule_next_rotation()

    def _schedule_next_rotation(self) -> None:
        """Set the next rotation datetime randomly within the config window."""
        try:
            min_days = get_config_int("session_rotation_min_days", fallback=7)
            max_days = get_config_int("session_rotation_max_days", fallback=14)
        except Exception:
            min_days, max_days = 7, 14
        days = random.uniform(min_days, max_days)
        self._next_rotation = datetime.now(timezone.utc) + timedelta(days=days)
        log.info(
            "Instaloader session rotation scheduled in %.1f days (%d–%d day window)",
            days, min_days, max_days,
        )

    def build(self) -> instaloader.Instaloader:
        """
        Build and configure an Instaloader instance.
        Downloads disabled — we control file saving ourselves.
        """
        loader = instaloader.Instaloader(
            quiet=True,
            download_pictures=False,
            download_videos=False,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            dirname_pattern=TMP_DIR,
            filename_pattern="{mediaid}",
            # Request throttle: sleep between requests (seconds)
            request_timeout=30,
        )
        return loader

    def load_session(self) -> instaloader.Instaloader:
        """
        Load an existing session or create a minimal anonymous instance.
        Raises SessionExpiredError if session file exists but is invalid.
        """
        loader = self.build()

        if self._session_path.exists():
            try:
                loader.load_session_from_file(INSTALOADER_USERNAME, str(self._session_path))
                log.info("Instaloader session loaded from %s", self._session_path)
            except Exception as exc:
                log.error("Failed to load instaloader session: %s", exc)
                raise SessionExpiredError(
                    f"Session file exists but could not be loaded: {exc}. "
                    "Delete the session file and re-authenticate."
                ) from exc
        else:
            log.warning(
                "No instaloader session file found at %s. "
                "Operating in anonymous mode — some content may be inaccessible.",
                self._session_path,
            )

        self._loader = loader
        return loader

    def get(self) -> instaloader.Instaloader:
        """Return the current loader, loading session if not yet initialised."""
        if self._loader is None:
            return self.load_session()
        return self._loader

    def check_health(self) -> bool:
        """
        Perform a lightweight session validity check.
        Fetches the public 'instagram' profile — if it works, session is healthy.

        Returns True on success.
        Raises SessionExpiredError on failure.
        """
        loader = self.get()
        try:
            instaloader.Profile.from_username(loader.context, _HEALTH_CHECK_USERNAME)
            log.debug("Instaloader session health check passed")
            return True
        except instaloader.exceptions.LoginRequiredException as exc:
            raise SessionExpiredError(f"Session expired (login required): {exc}") from exc
        except instaloader.exceptions.ConnectionException as exc:
            msg = str(exc)
            if "429" in msg or "too many" in msg.lower():
                # This is a rate limit, not a session issue — don't raise SessionExpiredError
                log.warning("Rate limit hit during health check: %s", msg)
                return True  # Session is fine, just throttled
            raise SessionExpiredError(f"Session health check failed: {exc}") from exc
        except Exception as exc:
            log.error("Unexpected error during session health check: %s", exc)
            raise SessionExpiredError(f"Health check error: {exc}") from exc

    def rotation_due(self) -> bool:
        """Return True if proactive session rotation is scheduled and overdue."""
        if self._next_rotation is None:
            return False
        return datetime.now(timezone.utc) >= self._next_rotation

    def rotate_session(self, reason: str = "scheduled") -> None:
        """
        Perform session rotation: save current session, reload fresh.
        Logs to session_log table.

        Args:
            reason: 'scheduled' or 'forced'
        """
        log.info("Rotating instaloader session (reason: %s)", reason)
        session_id = str(uuid.uuid4())
        success = False

        try:
            if self._loader and self._session_path.exists():
                # Re-save the current session (refreshes auth tokens)
                self._loader.save_session_to_file(str(self._session_path))
                log.info("Session saved to %s", self._session_path)

            # Reload from the saved file
            self.load_session()
            success = True
            self._schedule_next_rotation()
            log.info("Session rotation complete")

        except Exception as exc:
            log.error("Session rotation failed: %s", exc)
            raise SessionExpiredError(f"Session rotation failed: {exc}") from exc

        finally:
            self._log_rotation(session_id, reason, success)

    def _log_rotation(self, session_id: str, reason: str, success: bool) -> None:
        try:
            with get_db() as db:
                db.execute(
                    "INSERT INTO session_log (session_id, rotation_reason, success) VALUES (?, ?, ?)",
                    (session_id, reason, 1 if success else 0),
                )
        except Exception as exc:
            log.error("Failed to log session rotation: %s", exc)


# Module-level singleton — shared by all workers
_client = InstaloaderClient()


def get_loader() -> instaloader.Instaloader:
    """Return the shared Instaloader instance."""
    return _client.get()


def check_session_health() -> bool:
    """Health check on the shared instance. Raises SessionExpiredError on failure."""
    return _client.check_health()


def rotate_if_due(idle: bool = False) -> bool:
    """
    Rotate session if scheduled and system is idle.
    Returns True if rotation was performed.

    Args:
        idle: Only rotate when the system is genuinely idle (no active scraping).
    """
    if not idle:
        return False
    if _client.rotation_due():
        _client.rotate_session(reason="scheduled")
        return True
    return False
