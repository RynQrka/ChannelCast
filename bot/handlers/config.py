"""
bot/handlers/config.py

/config               — List all config keys and current values
/config <key> <val>   — Update a config key

All values stored in the SQLite config table.
All thresholds validated before write (must be positive integers).
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from bot.formatter import config_invalid, config_list, config_updated
from core.logger import get_logger
from db.init import get_db, get_config_value

log = get_logger(__name__)

# Keys that must be positive integers. All current config keys are integers.
_INTEGER_KEYS: set[str] = {
    "dlq_alert_threshold",
    "upload_failure_rate_threshold",
    "no_poll_alert_hours",
    "session_rotation_min_days",
    "session_rotation_max_days",
    "rate_limit_cooldown_min",
    "rate_limit_cooldown_max",
    "bootstrap_item_jitter_min",
    "bootstrap_item_jitter_max",
    "bootstrap_batch_jitter_min",
    "bootstrap_batch_jitter_max",
    "success_sleep_min",
    "success_sleep_max",
    "startup_stagger_min",
    "startup_stagger_max",
    "recovery_check_min_days",
    "recovery_check_max_days",
    "dlq_auto_retry_interval_hours",
    "empty_poll_threshold",
    "cooldown_multiplier_cap",
}

# Logical constraints: min key must be <= max key
_MIN_MAX_PAIRS: list[tuple[str, str]] = [
    ("session_rotation_min_days",  "session_rotation_max_days"),
    ("rate_limit_cooldown_min",    "rate_limit_cooldown_max"),
    ("bootstrap_item_jitter_min",  "bootstrap_item_jitter_max"),
    ("bootstrap_batch_jitter_min", "bootstrap_batch_jitter_max"),
    ("success_sleep_min",          "success_sleep_max"),
    ("startup_stagger_min",        "startup_stagger_max"),
    ("recovery_check_min_days",    "recovery_check_max_days"),
]


def _validate(key: str, raw_value: str) -> str | None:
    """
    Validate a key/value pair. Returns an error message string if invalid,
    or None if valid.
    """
    if key not in _INTEGER_KEYS:
        known = ", ".join(sorted(_INTEGER_KEYS))
        return f"Unknown config key '{key}'.\nKnown keys: {known}"

    try:
        new_int = int(raw_value)
    except ValueError:
        return f"Value must be a positive integer. Got: '{raw_value}'"

    if new_int <= 0:
        return f"Value must be a positive integer. Got: {new_int}"

    # Check min/max pair constraints
    for min_key, max_key in _MIN_MAX_PAIRS:
        if key == min_key:
            current_max = get_config_value(max_key)
            if current_max and new_int > int(current_max):
                return (
                    f"{min_key} ({new_int}) cannot exceed "
                    f"{max_key} (currently {current_max})"
                )
        if key == max_key:
            current_min = get_config_value(min_key)
            if current_min and new_int < int(current_min):
                return (
                    f"{max_key} ({new_int}) cannot be less than "
                    f"{min_key} (currently {current_min})"
                )

    return None


async def handle_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []

    # /config with no args → list all
    if not args:
        await _list_config(update)
        return

    # /config <key> <value>
    if len(args) == 2:
        await _update_config(update, args[0].strip(), args[1].strip())
        return

    await update.message.reply_text(
        "Usage:\n"
        "  /config                     List all settings\n"
        "  /config <key> <value>       Update a setting"
    )


async def _list_config(update: Update) -> None:
    with get_db() as db:
        rows = db.execute(
            "SELECT key, value, description FROM config ORDER BY key"
        ).fetchall()

    items = [{"key": r["key"], "value": r["value"], "description": r["description"]} for r in rows]
    await update.message.reply_text(config_list(items))


async def _update_config(update: Update, key: str, raw_value: str) -> None:
    error = _validate(key, raw_value)
    if error:
        await update.message.reply_text(config_invalid(key, error))
        return

    old_value = get_config_value(key) or "not set"

    with get_db() as db:
        db.execute(
            """
            UPDATE config
            SET value = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE key = ?
            """,
            (raw_value, key),
        )

    log.info("Config updated: %s = %s (was %s)", key, raw_value, old_value)
    await update.message.reply_text(config_updated(key, old_value, raw_value))
