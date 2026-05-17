"""
core/retry.py

Exponential backoff retry logic for upload failures.

Rules:
  - Maximum 5 attempts total (not 5 retries — the first call counts)
  - Base delay 2s, doubles each attempt: 2, 4, 8, 16 seconds
  - Jitter: ±20% of computed delay to prevent thundering herd
  - After 5 failures: caller writes to DLQ — never raised here
  - Shutdown flag checked between each attempt — exits cleanly
"""

from __future__ import annotations

import asyncio
import random
from typing import Any, Callable, Coroutine, TypeVar

from core.logger import get_logger
from core.shutdown import is_shutdown_requested

log = get_logger(__name__)

T = TypeVar("T")

MAX_ATTEMPTS = 5
BASE_DELAY_SECONDS = 2.0
JITTER_FACTOR = 0.20


def _backoff_delay(attempt: int) -> float:
    """
    Compute the backoff delay for a given attempt number (0-indexed).
    attempt=0 → 2s, attempt=1 → 4s, attempt=2 → 8s, attempt=3 → 16s

    Jitter of ±20% is applied to prevent synchronised retries.
    """
    base = BASE_DELAY_SECONDS * (2 ** attempt)
    jitter = base * JITTER_FACTOR * (2 * random.random() - 1)
    return max(0.5, base + jitter)


async def retry_upload(
    fn: Callable[[], Coroutine[Any, Any, T]],
    label: str = "upload",
) -> tuple[T | None, int, str | None]:
    """
    Retry an async callable up to MAX_ATTEMPTS times with exponential backoff.

    Args:
        fn:    Zero-argument async callable. Must return a result with .ok attribute.
        label: Human-readable name for log messages (e.g. "send_video @cristiano").

    Returns:
        (result, attempt_count, last_error)
        - result is the return value of fn on success, None on total failure
        - attempt_count is how many attempts were made (1–5)
        - last_error is the error string on total failure, None on success
    """
    last_error: str | None = None

    for attempt in range(MAX_ATTEMPTS):
        if is_shutdown_requested():
            log.info("retry_upload: shutdown requested, stopping at attempt %d", attempt + 1)
            return None, attempt + 1, "Shutdown requested"

        try:
            result = await fn()

            # Check .ok on the result if it has that attribute (UploadResult)
            if hasattr(result, "ok") and not result.ok:
                last_error = getattr(result, "error", "Upload returned ok=False")
                log.warning(
                    "%s attempt %d/%d failed: %s",
                    label, attempt + 1, MAX_ATTEMPTS, last_error,
                )
            else:
                log.debug("%s succeeded on attempt %d", label, attempt + 1)
                return result, attempt + 1, None

        except Exception as exc:
            last_error = str(exc)
            log.warning(
                "%s attempt %d/%d raised: %s",
                label, attempt + 1, MAX_ATTEMPTS, last_error,
            )

        # Don't sleep after the last attempt
        if attempt < MAX_ATTEMPTS - 1:
            delay = _backoff_delay(attempt)
            log.debug("%s backing off %.1fs before attempt %d", label, delay, attempt + 2)
            await asyncio.sleep(delay)

    log.error("%s failed after %d attempts. Last error: %s", label, MAX_ATTEMPTS, last_error)
    return None, MAX_ATTEMPTS, last_error
