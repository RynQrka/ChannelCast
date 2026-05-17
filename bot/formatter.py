"""
bot/formatter.py

All bot response formatting lives here. Every handler uses these functions
to build its reply. No emojis. No filler. Clean, informative plain text.

Rules enforced across all responses:
- No emojis
- No markdown formatting (no *, _, `)
- Every response states: what happened, current state, what happens next
- Consistent field alignment using fixed-width labels
- Telegram message length limit: 4096 chars — long responses truncated cleanly
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

MAX_MSG_LEN = 4096
_SEP = "─" * 40


def _field(label: str, value: Any, width: int = 20) -> str:
    return f"{label:<{width}}: {value}"


def _section(title: str) -> str:
    return f"\n{title}\n{_SEP}"


def _truncate(text: str) -> str:
    if len(text) <= MAX_MSG_LEN:
        return text
    suffix = "\n\n[Response truncated — use /stats <username> for detail]"
    cutoff = MAX_MSG_LEN - len(suffix)
    return text[:cutoff] + suffix


def _fmt_dt(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        diff = now - dt
        secs = int(diff.total_seconds())
        if secs < 60:
            return f"{secs}s ago"
        if secs < 3600:
            return f"{secs // 60}m ago"
        if secs < 86400:
            return f"{secs // 3600}h {(secs % 3600) // 60}m ago"
        return f"{secs // 86400}d ago"
    except Exception:
        return iso


def _fmt_cooldown(iso: str | None, base_seconds: int) -> str:
    """Return 'Ready' or 'Xh Xm remaining'."""
    if not iso:
        return "Ready"
    try:
        last = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        elapsed = (now - last).total_seconds()
        remaining = base_seconds - elapsed
        if remaining <= 0:
            return "Ready"
        h = int(remaining // 3600)
        m = int((remaining % 3600) // 60)
        s = int(remaining % 60)
        if h > 0:
            return f"Cooling  {h}h {m}m remaining"
        if m > 0:
            return f"Cooling  {m}m {s}s remaining"
        return f"Cooling  {s}s remaining"
    except Exception:
        return "Ready"


# ---------------------------------------------------------------------------
# /add responses
# ---------------------------------------------------------------------------

def add_validating(usernames: list[str]) -> str:
    names = ", ".join(f"@{u}" for u in usernames)
    return f"Validating {names} against Instagram. Please wait..."


def add_folder_missing() -> str:
    """Shown when /add cannot proceed because the ChannelCast chat folder is absent."""
    lines = [
        "Chat Folder Required",
        _SEP,
        _field("Missing folder", 'Telegram chat folder named exactly: ChannelCast'),
        _field("Case", "Sensitive — must match character-for-character"),
        _field("Action", "Create the folder on the userbot account, then retry /add"),
        "",
        "Telegram: Settings → Chat Folders → Create New Folder → title: ChannelCast",
        "",
        "You should also receive a separate alert from the bot with the same instructions.",
    ]
    return "\n".join(lines)


def add_polling_wait(active_username: str, content_type: str, queued: list[str]) -> str:
    names = ", ".join(f"@{u}" for u in queued)
    lines = [
        "Add Request Queued",
        _SEP,
        _field("Blocked by poll", f"@{active_username} [{content_type}]"),
        _field("Queued usernames", names),
        "",
        "Validation will begin automatically once the current poll completes.",
    ]
    return "\n".join(lines)


def add_success(username: str, channel_id: str, channel_name: str,
                entity_id: str, queue_pos: int) -> str:
    lines = [
        "Account Added",
        _SEP,
        _field("Username", f"@{username}"),
        _field("Channel", channel_name),
        _field("Channel ID", channel_id),
        _field("Entity ID", entity_id[:8] + "..."),
        _field("Status", "Bootstrap queued"),
        _field("Queue position", f"#{queue_pos} in bootstrap lane"),
        "",
        "Full history fetch will begin after active accounts complete their current poll cycle.",
    ]
    return _truncate("\n".join(lines))


def add_failure(username: str, reason: str) -> str:
    lines = [
        "Validation Failed",
        _SEP,
        _field("Username", f"@{username}"),
        _field("Reason", reason),
        _field("Action", "No channel created. No records written."),
    ]
    return "\n".join(lines)


def add_batch_result(results: list[dict]) -> str:
    """
    results: list of dicts with keys:
        username, success (bool), channel_id (opt), reason (opt)
    """
    ok = [r for r in results if r["success"]]
    fail = [r for r in results if not r["success"]]

    lines = ["Batch Add Result", _SEP]
    for r in ok:
        lines.append(f"@{r['username']:<20} Added    Channel: {r.get('channel_id', 'n/a')}")
    for r in fail:
        lines.append(f"@{r['username']:<20} Failed   {r.get('reason', 'Unknown error')}")

    lines.append("")
    lines.append(f"{len(ok)} of {len(results)} accounts added successfully.")
    if fail:
        lines.append("Failed entries have no DB records written.")

    return _truncate("\n".join(lines))


# ---------------------------------------------------------------------------
# /remove, /pause, /resume
# ---------------------------------------------------------------------------

def remove_success(username: str, channel_name: str, channel_id: str,
                   total_archived: int) -> str:
    lines = [
        "Account Deactivated",
        _SEP,
        _field("Username", f"@{username}"),
        _field("Status", "Inactive"),
        _field("Channel", f"{channel_name} ({channel_id})"),
        _field("Archive", f"Intact  {total_archived:,} media items retained"),
        _field("Polling", "Stopped immediately"),
        _field("DB Records", "Preserved"),
        "",
        f"To reactivate, use /resume @{username}",
    ]
    return "\n".join(lines)


def remove_not_found(username: str) -> str:
    return f"Account not found: @{username}\nNo records match this username."


def pause_success(username: str) -> str:
    lines = [
        "Account Paused",
        _SEP,
        _field("Username", f"@{username}"),
        _field("Previous State", "Active"),
        _field("Current State", "Paused"),
        _field("Effect", "Removed from polling queue immediately"),
        "",
        f"All data and cooldown timers preserved. Resume with /resume @{username}",
    ]
    return "\n".join(lines)


def pause_already(username: str, state: str) -> str:
    return f"@{username} is already {state}. No change made."


def resume_success(username: str, queue_pos: int) -> str:
    lines = [
        "Account Resumed",
        _SEP,
        _field("Username", f"@{username}"),
        _field("Previous State", "Paused"),
        _field("Current State", "Active"),
        _field("Queue Position", f"#{queue_pos} (ordered by cooldown expiry)"),
        "",
        "Polling will begin when account reaches the front of the queue.",
    ]
    return "\n".join(lines)


def resume_not_paused(username: str, state: str) -> str:
    return f"@{username} is not paused (current state: {state}). No change made."


# ---------------------------------------------------------------------------
# /list
# ---------------------------------------------------------------------------

# Cooldown base seconds per content type
_COOLDOWNS = {
    "posts":      86 * 60,        # 1h 26m
    "reels":      108 * 60,       # 1h 48m
    "highlights": 4 * 3600,       # 4h
    "stories":    26 * 60,        # 26m
    "pfp":        8 * 3600,       # 8h
}


def list_accounts(accounts: list[dict]) -> str:
    if not accounts:
        return "No accounts are currently tracked.\nUse /add <username> to add one."

    active = [a for a in accounts if a["status"] == "active"]
    paused = [a for a in accounts if a["status"] == "paused"]
    bootstrap = [a for a in accounts if a["status"] == "active" and not a.get("bootstrap_complete")]
    unavailable = [a for a in accounts if a["status"] in ("private", "unavailable", "deleted")]

    lines = [f"Tracked Accounts ({len(accounts)})", _SEP]

    if active:
        lines.append(f"\nActive ({len(active)})")
        for a in active:
            posts_cd = _fmt_cooldown(a.get("last_polled_posts_at"), _COOLDOWNS["posts"])
            reels_cd = _fmt_cooldown(a.get("last_polled_reels_at"), _COOLDOWNS["reels"])
            lines.append(f"  @{a['ig_username']}")
            lines.append(f"    Posts: {posts_cd}   Reels: {reels_cd}")

    if paused:
        lines.append(f"\nPaused ({len(paused)})")
        for a in paused:
            lines.append(f"  @{a['ig_username']}   Paused {_fmt_dt(a.get('updated_at'))}")

    if unavailable:
        lines.append(f"\nUnavailable ({len(unavailable)})")
        for a in unavailable:
            lines.append(
                f"  @{a['ig_username']}   {a['status'].capitalize()}   "
                f"Since {_fmt_dt(a.get('updated_at'))}"
            )

    return _truncate("\n".join(lines))


# ---------------------------------------------------------------------------
# /stats (system)
# ---------------------------------------------------------------------------

def stats_system(data: dict) -> str:
    lines = [
        "ChannelCast System Stats",
        _SEP,
        _field("Uptime", data.get("uptime", "unknown")),
        _field("Scheduler", data.get("scheduler_state", "unknown")),
        _field("Local Bot API", data.get("bot_api_state", "unknown")),
        _field("IG Session", data.get("session_state", "unknown")),
        _section("Accounts"),
        _field("Total Tracked", data.get("total_accounts", 0)),
        _field("Active", data.get("active_accounts", 0)),
        _field("Paused", data.get("paused_accounts", 0)),
        _field("Unavailable", data.get("unavailable_accounts", 0)),
        _field("Bootstrapping", data.get("bootstrapping_accounts", 0)),
        _section("Media (All Time)"),
        _field("Total Archived", f"{data.get('total_archived', 0):,} items"),
        _field("Photos", f"{data.get('total_photos', 0):,}"),
        _field("Videos / Reels", f"{data.get('total_videos', 0):,}"),
        _field("Highlights", f"{data.get('total_highlights', 0):,}"),
        _field("Total Volume", data.get("total_volume", "0 MB")),
        _section("Last 24 Hours"),
        _field("Uploaded", f"{data.get('uploads_24h', 0):,} items"),
        _field("Failed", f"{data.get('failures_24h', 0):,} items"),
        _field("Avg Upload Latency", f"{data.get('avg_latency_ms', 0):,} ms"),
        _field("Failure Rate", f"{data.get('failure_rate', 0):.1f}%"),
        _section("DLQ"),
        _field("Pending Items", data.get("dlq_pending", 0)),
        _field("Last Auto-Retry", data.get("dlq_last_retry", "never")),
        "",
        _field("Next Session Rotation", data.get("next_rotation", "unknown")),
    ]
    return _truncate("\n".join(lines))


# ---------------------------------------------------------------------------
# /stats <username>
# ---------------------------------------------------------------------------

def stats_account(data: dict) -> str:
    cd = data.get("cooldowns", {})
    emp = data.get("empty_counters", {})

    lines = [
        f"Account Stats  @{data.get('ig_username', 'unknown')}",
        _SEP,
        _field("Status", data.get("status", "unknown").capitalize()),
        _field("Channel", f"{data.get('channel_name', 'n/a')} ({data.get('channel_id', 'n/a')})"),
        _field("Bootstrap", "Complete" if data.get("bootstrap_complete") else "In progress"),
        _section("Media Archived"),
        _field("Total", f"{data.get('total_archived', 0):,} items"),
        _field("Posts", f"{data.get('total_posts', 0):,}"),
        _field("Reels", f"{data.get('total_reels', 0):,}"),
        _field("Highlights", f"{data.get('total_highlights', 0):,}"),
        _field("PFP Changes", f"{data.get('pfp_change_count', 0)}"),
        _section("Cooldown State"),
        _field("Posts", cd.get("posts", "Ready")),
        _field("Reels", cd.get("reels", "Ready")),
        _field("Highlights", cd.get("highlights", "Ready")),
        _field("Stories", cd.get("stories", "Ready")),
        _field("PFP", cd.get("pfp", "Ready")),
        _section("Empty Poll Counters"),
        _field("Posts", f"{emp.get('posts', 0)} consecutive empty"),
        _field("Reels", f"{emp.get('reels', 0)} consecutive empty"),
        _field("Highlights", f"{emp.get('highlights', 0)} consecutive empty"),
        _field("Stories", f"{emp.get('stories', 0)} consecutive empty"),
        _SEP,
        _field("Last Synced", _fmt_dt(data.get("last_synced_at"))),
        _field("Upload Success Rate", f"{data.get('success_rate', 100):.1f}%"),
        _field("DLQ Items", f"{data.get('dlq_items', 0)} pending"),
    ]
    return _truncate("\n".join(lines))


# ---------------------------------------------------------------------------
# /queue
# ---------------------------------------------------------------------------

def queue_state(current: dict | None, upcoming: list[dict],
                bootstrap_lane: list[dict]) -> str:
    lines = ["Scheduler Queue", _SEP]

    if current:
        lines.append(
            f"\nNow Polling    @{current['ig_username']}  "
            f"{current.get('content_type', 'unknown')}  "
            f"(started {_fmt_dt(current.get('started_at'))})"
        )
    else:
        lines.append("\nNow Polling    idle")

    if upcoming:
        lines.append("\nUp Next")
        for i, item in enumerate(upcoming[:10], 1):
            types = ", ".join(item.get("eligible_types", []))
            lines.append(f"  #{i:<3} @{item['ig_username']:<20} {types or 'all types'}")
    else:
        lines.append("\nUp Next    Queue is empty")

    if bootstrap_lane:
        lines.append("\nBootstrap Lane (lower priority)")
        for i, item in enumerate(bootstrap_lane[:5], 1):
            progress = item.get("bootstrap_progress_count", 0)
            lines.append(f"  #{i:<3} @{item['ig_username']:<20} {progress:,} items fetched so far")

    return _truncate("\n".join(lines))


# ---------------------------------------------------------------------------
# /dlq
# ---------------------------------------------------------------------------

def dlq_list(items: list[dict], total_pending: int | None = None) -> str:
    if not items:
        return "Dead Letter Queue\n" + _SEP + "\nNo pending items. All uploads are healthy."

    count = total_pending if total_pending is not None else len(items)
    lines = [f"Dead Letter Queue ({count} pending)", _SEP]
    for i, item in enumerate(items, 1):
        lines.append(f"\n{i}. UQiD      {item.get('uqid', 'n/a')}")
        lines.append(f"   Account   @{item.get('ig_username', 'unknown')}")
        lines.append(f"   Type      {item.get('media_type', 'unknown')}")
        lines.append(f"   Reason    {item.get('failure_reason', 'unknown')}")
        lines.append(f"   Attempts  {item.get('attempt_count', 0)} / 5")
        lines.append(f"   Queued    {_fmt_dt(item.get('queued_at'))}")
        lines.append(f"   Status    {item.get('status', 'pending').capitalize()}")

    return _truncate("\n".join(lines))


def dlq_retry_queued(uqid: str) -> str:
    lines = [
        "DLQ Retry Queued",
        _SEP,
        _field("UQiD", uqid),
        _field("Action", "Manual retry initiated"),
        _field("Note", "Will attempt upload immediately outside the 24h auto-retry cycle"),
    ]
    return "\n".join(lines)


def dlq_clear_confirmed(uqid: str) -> str:
    lines = [
        "DLQ Item Abandoned",
        _SEP,
        _field("UQiD", uqid),
        _field("Status", "Abandoned"),
        _field("Action", "Marked permanently abandoned. No further retries."),
    ]
    return "\n".join(lines)


def dlq_not_found(uqid: str) -> str:
    return f"DLQ item not found: {uqid}\nNo matching pending item exists."


def dlq_retry_result(ref: str, result: dict) -> str:
    """Format the result of a /dlq retry command."""
    if result.get("success"):
        lines = [
            "DLQ Retry Successful",
            _SEP,
            _field("Reference", ref),
            _field("Result", "Uploaded successfully"),
            _field("UQiD", result.get("uqid") or "N/A"),
            "",
            "Item has been removed from DLQ and recorded in media ledger.",
        ]
    else:
        lines = [
            "DLQ Retry Failed",
            _SEP,
            _field("Reference", ref),
            _field("Result", "Failed"),
            _field("Detail", result.get("message", "Unknown error")),
            "",
            "Item remains in DLQ. Check /dlq for current status.",
        ]
    return _truncate("\n".join(lines))


def dlq_clear_result(ref: str, result: dict) -> str:
    """Format the result of a /dlq clear command."""
    if result.get("success"):
        lines = [
            "DLQ Item Abandoned",
            _SEP,
            _field("Reference", ref),
            _field("Status", "Abandoned permanently"),
            _field("Action", "No further retries will be attempted"),
            "",
            result.get("message", ""),
        ]
    else:
        lines = [
            "DLQ Clear Failed",
            _SEP,
            _field("Reference", ref),
            _field("Detail", result.get("message", "Unknown error")),
        ]
    return _truncate("\n".join(lines))


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------

def system_status(checks: dict) -> str:
    lines = ["System Health Check", _SEP]
    for component, (state, detail) in checks.items():
        marker = "OK" if state else "FAIL"
        line = f"  [{marker}]  {component:<30} {detail}"
        lines.append(line)
    lines.append("")
    all_ok = all(state for state, _ in checks.values())
    lines.append("No issues detected." if all_ok else "One or more components need attention.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# /config
# ---------------------------------------------------------------------------

def config_updated(key: str, old_value: str, new_value: str) -> str:
    lines = [
        "Config Updated",
        _SEP,
        _field("Key", key),
        _field("Previous Value", old_value),
        _field("New Value", new_value),
        "",
        "Change takes effect immediately.",
    ]
    return "\n".join(lines)


def config_invalid(key: str, reason: str) -> str:
    lines = [
        "Config Update Failed",
        _SEP,
        _field("Key", key),
        _field("Reason", reason),
    ]
    return "\n".join(lines)


def config_list(items: list[dict]) -> str:
    lines = ["Current Config Values", _SEP]
    for item in items:
        lines.append(f"  {item['key']:<40} {item['value']:<10}  {item.get('description', '')}")
    lines.append(f"\nTotal: {len(items)} settings. Change with /config <key> <value>")
    return _truncate("\n".join(lines))


# ---------------------------------------------------------------------------
# /help
# ---------------------------------------------------------------------------

def help_text() -> str:
    lines = [
        "ChannelCast Command Reference",
        _SEP,
        "",
        "Account Management",
        "  /add <username> [u2] [u3]    Add one or more Instagram accounts to track.",
        "                               Each account gets its own private Telegram channel.",
        "  /remove <username>           Deactivate an account. Channel and archive preserved.",
        "  /pause <username>            Temporarily halt polling. Data and timers preserved.",
        "  /resume <username>           Resume polling for a paused account.",
        "  /list                        Show all tracked accounts with status and cooldowns.",
        "",
        "Inspection",
        "  /stats                       Full system dashboard.",
        "  /stats <username>            Per-account breakdown with cooldown state.",
        "  /queue                       Current scheduler queue and bootstrap lane.",
        "",
        "Dead Letter Queue",
        "  /dlq                         List all failed upload items.",
        "  /dlq retry <uqid>            Force an immediate retry for one DLQ item.",
        "  /dlq clear <uqid>            Permanently abandon a DLQ item.",
        "",
        "System",
        "  /status                      Quick health check of all system components.",
        "  /config                      List all configurable thresholds.",
        "  /config <key> <value>        Update a config threshold.",
        "  /help                        Show this reference.",
        "",
        "Only the bot owner can use these commands.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Generic error / access denied
# ---------------------------------------------------------------------------

def access_denied() -> str:
    return "Access denied. ChannelCast only responds to its owner."


def unknown_command(cmd: str) -> str:
    return f"Unknown command: {cmd}\nUse /help for the full command list."


def error_response(context: str, detail: str = "") -> str:
    lines = [
        f"Error during: {context}",
        detail if detail else "An unexpected error occurred. Check system logs.",
    ]
    return "\n".join(lines)
