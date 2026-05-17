"""
core/config.py

Loads environment variables from .env and exposes them as typed constants.
All other modules import from here — never from os.environ directly.
Raises on startup if any required variable is missing.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env relative to project root (two levels up from this file)
_env_path = Path(__file__).parent.parent / ".env"
load_dotenv(_env_path)

# Sanitize proxy placeholder configurations to prevent global client crashes
for _k in ("HTTP_PROXY", "HTTPS_PROXY"):
    _v = os.getenv(_k)
    if _v and ("proxy-host" in _v or "username:password" in _v):
        os.environ.pop(_k, None)


def _require(key: str) -> str:
    val = os.getenv(key)
    if not val or val.startswith("your_"):
        raise EnvironmentError(
            f"Required environment variable '{key}' is not set or still has its placeholder value. "
            f"Edit .env and set a real value."
        )
    return val


def _optional(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def _env_bool(key: str, *, default: bool) -> bool:
    """Parse truthy/falsey env strings; empty or unset uses ``default``."""
    raw = os.getenv(key)
    if raw is None or str(raw).strip() == "":
        return default
    v = str(raw).strip().lower()
    if v in ("0", "false", "no", "off"):
        return False
    if v in ("1", "true", "yes", "on"):
        return True
    return default


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
BOT_TOKEN: str = _require("BOT_TOKEN")
OWNER_CHAT_ID: int = int(_require("OWNER_CHAT_ID"))
LOCAL_API_URL: str = _optional("LOCAL_API_URL", "http://localhost:8081")
LOCAL_API_FILES_URL: str = _optional("LOCAL_API_FILES_URL", "http://localhost:8082")
# When True (default), startup fails if LOCAL_API_URL is unreachable. Set to 0/false
# only for local dev without the tdlib local server — uploads will still need it.
LOCAL_BOT_API_REQUIRED: bool = _env_bool("LOCAL_BOT_API_REQUIRED", default=True)

# ---------------------------------------------------------------------------
# Pyrogram Userbot
# ---------------------------------------------------------------------------
PYROGRAM_API_ID: int = int(_require("PYROGRAM_API_ID"))
PYROGRAM_API_HASH: str = _require("PYROGRAM_API_HASH")
PYROGRAM_SESSION_NAME: str = _optional("PYROGRAM_SESSION_NAME", "channelcast_userbot")

# ---------------------------------------------------------------------------
# Instaloader
# ---------------------------------------------------------------------------
INSTALOADER_SESSION_FILE: str = _optional(
    "INSTALOADER_SESSION_FILE", "sessions/instaloader.session"
)
INSTALOADER_USERNAME: str = _require("INSTALOADER_USERNAME")

# ---------------------------------------------------------------------------
# Storage paths
# ---------------------------------------------------------------------------
DB_PATH: str = _optional("DB_PATH", "data/channelcast.db")
TMP_DIR: str = _optional("TMP_DIR", "/tmp/channelcast")

# ---------------------------------------------------------------------------
# Ensure runtime directories exist
# ---------------------------------------------------------------------------
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
Path(TMP_DIR).mkdir(parents=True, exist_ok=True)
Path(INSTALOADER_SESSION_FILE).parent.mkdir(parents=True, exist_ok=True)
