"""
core/uqid.py

UQiD generation and validation.

Format: CCT + <cleaned_username> + <5-char Base62>

Cleaning rules:
- Strip everything that is not a-z or A-Z (digits, dots, underscores removed)
- Preserve original casing — no forced upper or lowercase
- No truncation — full cleaned username used
- Empty result after cleaning → raises InvalidUsernameError

Base62 segment:
- Exactly 5 characters from charset a-z A-Z 0-9
- Generated with secrets.choice() — cryptographically secure
- Uniqueness verified against media_ledger before use (caller's responsibility)

Account code (for DB storage):
- Same as the cleaned username portion of the UQiD
- Stored once in accounts table, never changes
"""

from __future__ import annotations

import re
import secrets

_BASE62_CHARSET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_ALPHA_ONLY = re.compile(r"[^a-zA-Z]")
_PREFIX = "CCT"
_RANDOM_LEN = 5


class InvalidUsernameError(Exception):
    """Raised when a username contains no valid alphabetic characters."""


def clean_username(ig_username: str) -> str:
    """
    Strip all non-alpha characters from an Instagram username.
    Preserves original casing. No truncation.

    Raises InvalidUsernameError if the result is empty.

    Examples:
        "cristiano.ronaldo7" -> "cristianoronaldo"
        "mr.beast"           -> "mrbeast"
        "__user__123__"      -> "user"
        "___123___"          -> raises InvalidUsernameError
    """
    cleaned = _ALPHA_ONLY.sub("", ig_username)
    if not cleaned:
        raise InvalidUsernameError(
            f"Username '{ig_username}' contains no valid alphabetic characters. "
            "Cannot generate UQiD. Account cannot be added."
        )
    return cleaned


def _random_segment() -> str:
    """Generate a cryptographically secure 5-character Base62 string."""
    return "".join(secrets.choice(_BASE62_CHARSET) for _ in range(_RANDOM_LEN))


def generate_uqid(ig_username: str) -> str:
    """
    Generate a UQiD for a media item from the given Instagram username.

    Does NOT check uniqueness against the DB — the caller (Upload Worker)
    must verify the returned UQiD is not already in media_ledger.

    Args:
        ig_username: Raw Instagram username (e.g. "cristiano.ronaldo7")

    Returns:
        UQiD string e.g. "CCTcristianoronaldo7xQpR2"

    Raises:
        InvalidUsernameError: if username has no alphabetic characters
    """
    cleaned = clean_username(ig_username)
    return f"{_PREFIX}{cleaned}{_random_segment()}"


def parse_uqid(uqid: str) -> tuple[str, str, str]:
    """
    Parse a UQiD into its three components.

    Returns:
        (prefix, cleaned_username, random_segment)

    Raises:
        ValueError if the UQiD does not start with 'CCT' or is too short.

    Note: because the cleaned username is variable length, we cannot
    determine the split point from the UQiD string alone without knowing
    the username. This function is for inspection/debugging only.
    The random segment is always the last 5 characters.
    """
    if not uqid.startswith(_PREFIX):
        raise ValueError(f"UQiD '{uqid}' does not start with '{_PREFIX}'")
    if len(uqid) < len(_PREFIX) + _RANDOM_LEN + 1:
        raise ValueError(f"UQiD '{uqid}' is too short to be valid")
    prefix = _PREFIX
    random_segment = uqid[-_RANDOM_LEN:]
    cleaned_username = uqid[len(_PREFIX):-_RANDOM_LEN]
    return prefix, cleaned_username, random_segment


def is_valid_uqid(uqid: str) -> bool:
    """
    Quick structural validation. Does not check DB uniqueness.
    Returns True if the string looks like a valid ChannelCast UQiD.
    """
    if not uqid.startswith(_PREFIX):
        return False
    # Must have at least 1 char of cleaned username + 5 char random
    if len(uqid) < len(_PREFIX) + 1 + _RANDOM_LEN:
        return False
    # All characters after prefix must be alphanumeric
    body = uqid[len(_PREFIX):]
    return bool(re.match(r"^[a-zA-Z0-9]+$", body))
