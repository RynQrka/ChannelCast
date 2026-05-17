"""
tests/conftest.py

Sets required environment variables before any module is imported.
This must be the first thing pytest loads. All _require() calls in
config.py pass because the env vars are present before import.
"""

import os

# Prevent local environment proxy placeholders or disabled local API settings from leaking into tests
os.environ["HTTP_PROXY"] = ""
os.environ["HTTPS_PROXY"] = ""
os.environ["LOCAL_BOT_API_REQUIRED"] = "1"

os.environ.setdefault("BOT_TOKEN", "test_token_123456789")
os.environ.setdefault("OWNER_CHAT_ID", "123456789")
os.environ.setdefault("PYROGRAM_API_ID", "12345678")
os.environ.setdefault("PYROGRAM_API_HASH", "test_hash_abc123")
os.environ.setdefault("INSTALOADER_USERNAME", "test_ig_user")
os.environ.setdefault("LOCAL_API_URL", "http://localhost:8081")

