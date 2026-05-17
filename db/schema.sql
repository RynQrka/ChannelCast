-- ChannelCast SQLite Schema
-- All tables, constraints, and indexes
-- WAL mode and foreign keys enabled at connection time

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

-- ---------------------------------------------------------------------------
-- groups
-- Tracks each /add command invocation. Every username in a single /add shares
-- a group_id. Solo /add still gets its own group with account_count = 1.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS groups (
    group_id        TEXT PRIMARY KEY,
    account_count   INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- ---------------------------------------------------------------------------
-- entities
-- One row per Instagram username. Maps an IG account to its Telegram channel.
-- status: active | paused | inactive | private | unavailable | deleted
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS entities (
    entity_id               TEXT PRIMARY KEY,
    group_id                TEXT NOT NULL,
    ig_username             TEXT NOT NULL UNIQUE,
    ig_username_clean       TEXT NOT NULL,
    telegram_channel_id     TEXT,
    telegram_channel_name   TEXT,
    status                  TEXT NOT NULL DEFAULT 'active'
                                CHECK(status IN ('active','paused','inactive','private','unavailable','deleted')),
    created_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (group_id) REFERENCES groups(group_id)
);

CREATE INDEX IF NOT EXISTS idx_entities_status ON entities(status);
CREATE INDEX IF NOT EXISTS idx_entities_group ON entities(group_id);

-- ---------------------------------------------------------------------------
-- accounts
-- Per-account polling state. One row per entity (1:1).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS accounts (
    account_id                  TEXT PRIMARY KEY,
    entity_id                   TEXT NOT NULL UNIQUE,
    ig_username                 TEXT NOT NULL,
    last_synced_ig_media_id     TEXT,
    pfp_hash                    TEXT,
    pfp_change_count            INTEGER NOT NULL DEFAULT 0,
    total_archived              INTEGER NOT NULL DEFAULT 0,
    bootstrap_complete          INTEGER NOT NULL DEFAULT 0,
    bootstrap_progress_count    INTEGER NOT NULL DEFAULT 0,

    last_polled_posts_at        TEXT,
    last_polled_reels_at        TEXT,
    last_polled_highlights_at   TEXT,
    last_polled_stories_at      TEXT,
    last_polled_pfp_at          TEXT,

    consecutive_empty_posts         INTEGER NOT NULL DEFAULT 0,
    consecutive_empty_reels         INTEGER NOT NULL DEFAULT 0,
    consecutive_empty_highlights    INTEGER NOT NULL DEFAULT 0,
    consecutive_empty_stories       INTEGER NOT NULL DEFAULT 0,

    next_recovery_check_at      TEXT,

    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),

    FOREIGN KEY (entity_id) REFERENCES entities(entity_id)
);

CREATE INDEX IF NOT EXISTS idx_accounts_entity ON accounts(entity_id);
CREATE INDEX IF NOT EXISTS idx_accounts_username ON accounts(ig_username);

-- ---------------------------------------------------------------------------
-- media_ledger
-- Primary dedup registry. UQiD is PK. ig_media_id + account_id unique.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS media_ledger (
    uqid                TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL,
    ig_media_id         TEXT NOT NULL,
    highlight_id        TEXT,
    shortcode           TEXT,
    media_type          TEXT NOT NULL
                            CHECK(media_type IN ('photo','video','reel','highlight','story','pfp')),
    telegram_message_id TEXT,
    telegram_channel_id TEXT,
    sha256_checksum     TEXT NOT NULL,
    upload_latency_ms   INTEGER,
    uploaded_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),

    FOREIGN KEY (account_id) REFERENCES accounts(account_id),
    UNIQUE(ig_media_id, account_id)
);

CREATE INDEX IF NOT EXISTS idx_ledger_account ON media_ledger(account_id);
CREATE INDEX IF NOT EXISTS idx_ledger_ig_media ON media_ledger(ig_media_id);
CREATE INDEX IF NOT EXISTS idx_ledger_uploaded ON media_ledger(uploaded_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_ig_media_account ON media_ledger(ig_media_id, account_id);

-- ---------------------------------------------------------------------------
-- dlq
-- Dead Letter Queue. Failed items after 5 upload attempts.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dlq (
    dlq_id          TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL,
    ig_media_id     TEXT NOT NULL,
    shortcode       TEXT,
    uqid            TEXT,
    local_path      TEXT,
    failure_reason  TEXT NOT NULL,
    sha256_checksum TEXT,
    attempt_count   INTEGER NOT NULL DEFAULT 5,
    status          TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending','abandoned')),
    queued_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_retried_at TEXT,
    resolved_at     TEXT,

    FOREIGN KEY (account_id) REFERENCES accounts(account_id)
);

CREATE INDEX IF NOT EXISTS idx_dlq_status ON dlq(status);
CREATE INDEX IF NOT EXISTS idx_dlq_account ON dlq(account_id);

-- ---------------------------------------------------------------------------
-- metrics
-- Operational telemetry for /stats and alerting.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS metrics (
    metric_id           TEXT PRIMARY KEY,
    account_id          TEXT,
    event_type          TEXT NOT NULL,
    media_type          TEXT,
    upload_latency_ms   INTEGER,
    file_size_bytes     INTEGER,
    rate_limit_hit      INTEGER NOT NULL DEFAULT 0,
    detail              TEXT,
    recorded_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),

    FOREIGN KEY (account_id) REFERENCES accounts(account_id)
);

CREATE INDEX IF NOT EXISTS idx_metrics_event ON metrics(event_type);
CREATE INDEX IF NOT EXISTS idx_metrics_account ON metrics(account_id);
CREATE INDEX IF NOT EXISTS idx_metrics_recorded ON metrics(recorded_at);

-- ---------------------------------------------------------------------------
-- session_log
-- Instaloader session rotation history.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS session_log (
    session_id      TEXT PRIMARY KEY,
    rotated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    rotation_reason TEXT NOT NULL CHECK(rotation_reason IN ('scheduled','forced')),
    success         INTEGER NOT NULL DEFAULT 1
);

-- ---------------------------------------------------------------------------
-- config
-- System-wide configurable thresholds. Managed via /config command.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS config (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    description TEXT,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
