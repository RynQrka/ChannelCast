# 🚀 ChannelCast

[![Tests](https://img.shields.io/badge/tests-559%20passed-brightgreen)](https://github.com/RynQrka/ChannelCast)
[![Python](https://img.shields.io/badge/python-3.12-blue)](https://github.com/RynQrka/ChannelCast)
[![License](https://img.shields.io/badge/license-MIT-purple)](LICENSE)

> A high-fidelity, production-grade Instagram to Telegram media archival pipeline.

ChannelCast periodically checks public Instagram creators for new content, downloads media (posts, reels, stories, highlights) locally, computes deduplication checksums, and posts them directly to automatically provisioned private Telegram channels.

---

## 🌟 Core Superpowers

*   **⚡ Zero-Input Grouping**: Users never deal with numeric channel IDs. Creating a private Telegram channel, assigning bot admin rights, and grouping multiple Instagram profiles together is managed entirely by the backend.
*   **🛡️ Instagram Rate-Limit Shield**: Leverages proactive Instaloader session rotations and dynamic exponential backoff multipliers (up to `4x` cooldown) to completely insulate your IP from blocks.
*   **🩹 Self-Healing Dead Letter Queue (DLQ)**: Failed downloads are held in the DLQ and automatically recovered by downloading fresh media streams directly from the CDN using Instaloader.
*   **📈 Proactive Userbot Monitoring**: A background checker verifies your Pyrogram session hourly and alerts the owner immediately on Telegram if credentials expire.
*   **🔒 Docker-Hardened Execution**: Uses an optimized multi-stage build running under a non-root unprivileged `channelcast` system user.

---

## 🏗️ Architectural Flow

```mermaid
graph TD
    A[Instagram Scraper] -->|Downloads to /tmp| B[Deduplication Checksum]
    B -->|Bypasses Proxies via Loopback| C[Local Bot API Server]
    C -->|Sends High-Res Media| D[Telegram Cloud Server]
    A -->|Respects Residential Proxy| E[Residential Proxy Server]
```

---

## 🚀 Quickstart

### 1. Project Sync
Clone the repository and install the locked dependencies using `uv`:
```bash
uv sync
```

### 2. Configure Environment (`.env`)
Create a `.env` file in the root directory:
```ini
BOT_TOKEN=your_telegram_bot_token
OWNER_CHAT_ID=your_telegram_id
PYROGRAM_API_ID=your_api_id
PYROGRAM_API_HASH=your_api_hash
INSTALOADER_USERNAME=your_instagram_user
```

### 3. Generate Sessions (Telegram & Instagram)
Authenticate both services via our interactive command line tool:
```bash
uv run python make_sessions.py
```
*(Select Option 3 to generate both sessions)*

### 4. Run ChannelCast
**Option A: Locally**
```bash
uv run python main.py
```

**Option B: Docker Compose (Production)**
```bash
docker compose up -d --build
```

---

## 📋 Telegram Command Reference

| Command | Action |
| :--- | :--- |
| `/add <username>` | Auto-creates a channel (`CCT · username`) and starts tracking. |
| `/add <u1> <u2>` | Groups multiple Instagram accounts to a single shared Telegram channel. |
| `/add <new> -t <existing>` | Links a new account to an already tracked user's existing channel. |
| `/remove <username>` | Stops backing up and removes the creator from tracking. |
| `/pause` / `/resume` | Temporarily suspends or resumes checking for a specific creator. |
| `/list` | Lists all active tracked profiles, statuses, and channel names. |
| `/status` | Performs real-time health-checks (Database, Proxy, Session health). |
| `/stats [username]` | Returns detailed archive telemetry and download size statistics. |
| `/queue` | Peeks at the scheduling queue and remaining cooldown timers. |
| `/dlq` | Manually review, retry, or clear failed media items in the Problem Box. |
| `/config` | Updates system parameters, thresholds, and sleep durations on the fly. |
