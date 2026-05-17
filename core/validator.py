"""
core/validator.py

Instagram username validation for the /add command.

Performs three checks in order:
1. Username exists on Instagram (public profile reachable via instaloader)
2. Account is not private
3. Account is not already tracked in the DB

These checks are done BEFORE any channel is created or DB record written.
All checks are synchronous — instaloader's profile fetch is blocking but
runs in a thread pool executor when called from async context (handled by
the /add handler).

Rate limit and network errors are treated as transient — the caller gets
a clear error response and can retry.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import instaloader

from core.logger import get_logger
from db.init import get_db

log = get_logger(__name__)


class ValidationStatus(Enum):
    OK = "ok"
    NOT_FOUND = "not_found"
    PRIVATE = "private"
    ALREADY_TRACKED = "already_tracked"
    NETWORK_ERROR = "network_error"
    INVALID_USERNAME = "invalid_username"


@dataclass
class ValidationResult:
    username: str
    status: ValidationStatus
    message: str


def validate_username_format(username: str) -> bool:
    """
    Quick local check: Instagram usernames may only contain letters, digits,
    dots, and underscores, and must be 1–30 characters.
    Does not make any network call.
    """
    import re
    return bool(re.match(r"^[a-zA-Z0-9._]{1,30}$", username))


def check_already_tracked(username: str) -> bool:
    """
    Check if the username already exists in the entities table.
    Returns True if already tracked (any status, including inactive).
    """
    with get_db() as db:
        row = db.execute(
            "SELECT entity_id FROM entities WHERE ig_username = ?",
            (username.lower(),),
        ).fetchone()
    return row is not None


def validate_instagram_account(
    username: str,
    loader: instaloader.Instaloader | None = None,
) -> ValidationResult:
    """
    Validate that an Instagram account exists, is public, and is not
    already tracked in the DB.

    Performs checks in this order:
    1. Local format check
    2. Already-tracked DB check
    3. Instagram profile fetch (network)
    4. Private check

    Args:
        username: Instagram username to validate (without @)
        loader:   Optional pre-configured Instaloader instance.
                  If None, a minimal anonymous instance is created.

    Returns:
        ValidationResult with status and human-readable message.
    """
    # 1. Format check
    if not validate_username_format(username):
        return ValidationResult(
            username=username,
            status=ValidationStatus.INVALID_USERNAME,
            message=(
                f"'{username}' is not a valid Instagram username. "
                "Only letters, digits, dots, and underscores are allowed (max 30 chars)."
            ),
        )

    # 2. Already tracked
    if check_already_tracked(username):
        return ValidationResult(
            username=username,
            status=ValidationStatus.ALREADY_TRACKED,
            message=f"@{username} is already being tracked. No changes made.",
        )

    # 3. Instagram profile fetch
    if loader is None:
        loader = _make_anonymous_loader()

    try:
        profile = instaloader.Profile.from_username(loader.context, username)
    except instaloader.exceptions.ProfileNotExistsException:
        log.info("Validation: @%s does not exist on Instagram", username)
        return ValidationResult(
            username=username,
            status=ValidationStatus.NOT_FOUND,
            message=f"@{username} does not exist on Instagram. No changes made.",
        )
    except instaloader.exceptions.ConnectionException as exc:
        log.warning("Validation: network error checking @%s: %s", username, exc)
        return ValidationResult(
            username=username,
            status=ValidationStatus.NETWORK_ERROR,
            message=(
                f"Could not reach Instagram to validate @{username}. "
                f"Check network connectivity and try again. ({exc})"
            ),
        )
    except Exception as exc:
        log.error("Validation: unexpected error checking @%s: %s", username, exc)
        return ValidationResult(
            username=username,
            status=ValidationStatus.NETWORK_ERROR,
            message=f"Unexpected error validating @{username}: {exc}",
        )

    # 4. Private check
    if profile.is_private:
        log.info("Validation: @%s is private", username)
        return ValidationResult(
            username=username,
            status=ValidationStatus.PRIVATE,
            message=f"@{username} is private and cannot be tracked. No changes made.",
        )

    log.info("Validation: @%s is valid and public", username)
    return ValidationResult(
        username=username,
        status=ValidationStatus.OK,
        message=f"@{username} validated successfully.",
    )


def validate_batch(
    usernames: list[str],
    loader: instaloader.Instaloader | None = None,
) -> list[ValidationResult]:
    """
    Validate a list of usernames sequentially.
    Each username is validated independently — failure of one does not
    stop others.

    Returns a list of ValidationResult in the same order as input.
    """
    if loader is None:
        loader = _make_anonymous_loader()

    results = []
    for username in usernames:
        result = validate_instagram_account(username, loader=loader)
        results.append(result)
    return results


def _make_anonymous_loader() -> instaloader.Instaloader:
    """
    Create a minimal Instaloader instance for profile validation.
    Does not download any media — used only for Profile.from_username().
    Quiet mode: no progress bars or stdout output.
    """
    return instaloader.Instaloader(
        quiet=True,
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
    )
