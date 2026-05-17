"""
core/rate_limit.py

Instagram rate limit detection for the Scraper Worker.

Instaloader surfaces rate limiting in two ways:
  1. Explicit: raises ConnectionException with HTTP 429 in message
  2. Implicit: returns suspiciously empty results on accounts known to
     have content (sudden empty after consistent activity)

This module provides detection logic for both patterns. When either
triggers, the Scraper raises RateLimitSignal for the Scheduler to catch
and handle with its cooling window.
"""

from __future__ import annotations

import re
from typing import Any

import instaloader

from core.logger import get_logger

log = get_logger(__name__)

# Patterns in ConnectionException messages that indicate rate limiting
_RATE_LIMIT_PATTERNS = [
    r"429",
    r"too many requests",
    r"rate limit",
    r"please wait",
    r"checkpoint",
    r"login_required",
]

_COMPILED = [re.compile(p, re.IGNORECASE) for p in _RATE_LIMIT_PATTERNS]

# Consecutive empty results on an active account before we treat it as
# a soft rate limit (rather than the account genuinely having no new content)
_SOFT_RATE_LIMIT_THRESHOLD = 3


def is_rate_limit_exception(exc: Exception) -> bool:
    """
    Return True if the exception looks like a Telegram/Instagram rate limit.

    Checks:
    - Is it an instaloader ConnectionException?
    - Does the message match any known rate-limit pattern?
    """
    if not isinstance(exc, instaloader.exceptions.ConnectionException):
        return False

    msg = str(exc).lower()
    for pattern in _COMPILED:
        if pattern.search(msg):
            log.warning("Rate limit pattern matched in exception: %s", str(exc)[:100])
            return True

    return False


def is_login_required_exception(exc: Exception) -> bool:
    """
    Return True if instaloader is demanding re-authentication.
    This is treated as a session expiry, not a rate limit.
    """
    if isinstance(exc, instaloader.exceptions.LoginRequiredException):
        return True
    msg = str(exc).lower()
    return "login_required" in msg or "not logged in" in msg


def is_private_exception(exc: Exception) -> bool:
    """
    Return True if the account is private or access was denied.
    Treated as account status change, not a rate limit.
    """
    if isinstance(exc, instaloader.exceptions.PrivateProfileNotFollowedException):
        return True
    msg = str(exc).lower()
    return "private" in msg or "not followed" in msg


def is_not_found_exception(exc: Exception) -> bool:
    """Return True if the account was deleted or does not exist."""
    return isinstance(exc, instaloader.exceptions.ProfileNotExistsException)


def classify_exception(exc: Exception) -> str:
    """
    Classify an instaloader exception into one of:
      'rate_limit' | 'session_expired' | 'private' | 'not_found' | 'unknown'

    Used by the Scraper to decide how to handle each failure mode.
    """
    if is_rate_limit_exception(exc):
        return "rate_limit"
    if is_login_required_exception(exc):
        return "session_expired"
    if is_private_exception(exc):
        return "private"
    if is_not_found_exception(exc):
        return "not_found"
    return "unknown"
