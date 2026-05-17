"""
core/bot_api_client.py

HTTP client for the Local Telegram Bot API Server.

All media is sent via the local server at localhost:8081 using
file:/// URIs — no cloud API involvement. This bypasses the 50MB
limit and prevents Telegram from recompressing media.

Rules enforced here:
  - ONLY send_photo and send_video are used. Never sendDocument.
  - Media is referenced by absolute local file path (file:///tmp/...)
  - 200 OK must be confirmed before signalling upload success
  - Every response is validated: ok=true, result.message_id present
  - Supports up to 2GB (local server limit)

setChatPhoto is called separately for PFP channel icon updates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from core.config import BOT_TOKEN, LOCAL_API_URL
from core.logger import get_logger

log = get_logger(__name__)

# HTTP client configured for large file transfers
_TIMEOUT = httpx.Timeout(
    connect=10.0,
    read=300.0,   # 5 min read timeout for large video uploads
    write=300.0,
    pool=10.0,
)
_MAX_FILE_SIZE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB


@dataclass
class UploadResult:
    """Result of a single media upload to the local Bot API."""
    ok: bool
    message_id: str | None
    latency_ms: int
    error: str | None = None


def _api_url(method: str) -> str:
    """Build the full local API endpoint URL for a method."""
    return f"{LOCAL_API_URL}/bot{BOT_TOKEN}/{method}"


def _file_uri(local_path: str) -> str:
    """
    Convert an absolute local path to a file:// URI accepted by the
    local Bot API server. The server must be started with --local flag.
    """
    abs_path = Path(local_path).resolve()
    return f"file://{abs_path}"


def send_photo(
    chat_id: str,
    local_path: str,
    caption: str,
) -> UploadResult:
    """
    Send a photo to a Telegram channel via the local Bot API.

    Args:
        chat_id:    Telegram channel ID (e.g. "-1001234567890")
        local_path: Absolute path to the image file on disk
        caption:    UQiD string — sole caption content

    Returns:
        UploadResult with ok=True and message_id on success.
    """
    return _send_media("sendPhoto", chat_id, local_path, caption, param="photo")


def send_video(
    chat_id: str,
    local_path: str,
    caption: str,
) -> UploadResult:
    """
    Send a video to a Telegram channel via the local Bot API.

    Args:
        chat_id:    Telegram channel ID
        local_path: Absolute path to the video file on disk
        caption:    UQiD string — sole caption content

    Returns:
        UploadResult with ok=True and message_id on success.
    """
    return _send_media("sendVideo", chat_id, local_path, caption, param="video")


def _send_media(
    method: str,
    chat_id: str,
    local_path: str,
    caption: str,
    param: str,
) -> UploadResult:
    """
    Core media send implementation.

    Uses the file:// URI scheme — the local Bot API server reads the file
    directly from disk, so the HTTP request carries only the path string,
    not the file bytes. This enables 2GB+ transfers without streaming.
    """
    file_uri = _file_uri(local_path)
    url = _api_url(method)

    payload = {
        param: file_uri,
        "chat_id": chat_id,
        "caption": caption,
    }

    log.debug(
        "%s → chat %s | file: %s | caption: %s",
        method, chat_id, Path(local_path).name, caption,
    )

    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=_TIMEOUT, trust_env=False) as client:
            response = client.post(url, json=payload)

        latency_ms = int((time.monotonic() - t0) * 1000)

        if response.status_code != 200:
            log.error(
                "%s failed: HTTP %d — %s",
                method, response.status_code, response.text[:200],
            )
            return UploadResult(
                ok=False,
                message_id=None,
                latency_ms=latency_ms,
                error=f"HTTP {response.status_code}: {response.text[:200]}",
            )

        data = response.json()
        if not data.get("ok"):
            desc = data.get("description", "unknown error")
            log.error("%s returned ok=false: %s", method, desc)
            return UploadResult(
                ok=False,
                message_id=None,
                latency_ms=latency_ms,
                error=f"API error: {desc}",
            )

        message_id = str(data["result"]["message_id"])
        log.debug("%s success — message_id: %s, latency: %dms", method, message_id, latency_ms)
        return UploadResult(
            ok=True,
            message_id=message_id,
            latency_ms=latency_ms,
        )

    except httpx.ConnectError as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        log.error("Cannot reach local Bot API at %s: %s", LOCAL_API_URL, exc)
        return UploadResult(
            ok=False,
            message_id=None,
            latency_ms=latency_ms,
            error=f"Connection refused: {exc}",
        )
    except httpx.TimeoutException as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        log.error("%s timed out after %dms: %s", method, latency_ms, exc)
        return UploadResult(
            ok=False,
            message_id=None,
            latency_ms=latency_ms,
            error=f"Timeout: {exc}",
        )
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        log.error("%s unexpected error: %s", method, exc)
        return UploadResult(
            ok=False,
            message_id=None,
            latency_ms=latency_ms,
            error=str(exc),
        )


def set_chat_photo(chat_id: str, local_path: str) -> bool:
    """
    Update a Telegram channel's icon using the local file.

    Called after a PFP upload succeeds. Uses the same file that was
    just sent as a message — already verified on disk.

    Returns True on success, False on failure.
    """
    file_uri = _file_uri(local_path)
    url = _api_url("setChatPhoto")
    payload = {
        "chat_id": chat_id,
        "photo": file_uri,
    }

    try:
        with httpx.Client(timeout=_TIMEOUT, trust_env=False) as client:
            response = client.post(url, json=payload)

        if response.status_code == 200 and response.json().get("ok"):
            log.info("setChatPhoto success for chat %s", chat_id)
            return True

        log.error(
            "setChatPhoto failed for chat %s: HTTP %d — %s",
            chat_id, response.status_code, response.text[:200],
        )
        return False

    except Exception as exc:
        log.error("setChatPhoto error for chat %s: %s", chat_id, exc)
        return False
