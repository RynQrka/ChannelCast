"""
workers/scheduler.py

Scheduler Worker — the Brain of ChannelCast.

Responsibilities:
  1. Build and maintain the priority-ordered processing queue
  2. Enforce strictly sequential account processing (one at a time, always)
  3. Apply per-content-type cooldown checks before handing to Scraper
  4. Apply post-poll sleep jitter (22s–96s on media found, 0.5s–3s on empty)
  5. Handle startup drift prevention (stagger accounts on restart)
  6. Expose current queue state to /queue handler via queue_state module
  7. Respect shutdown flag — finish current item, then exit cleanly

Queue ordering:
  Accounts are sorted by seconds_until_next_eligible() ascending —
  accounts with the longest-expired cooldowns come first.

Bootstrap lane:
  Accounts with bootstrap_complete=0 are in the bootstrap lane (separate).
  Main queue always processes before the bootstrap lane advances.

Rate limiting:
  When the Scraper signals a rate limit, the Scheduler enters a cooling
  window (15min–45min, from config) before resuming. All polling halts.
  The cooling window duration is stored in queue_state for /queue display.

The Scheduler does not scrape or upload. It orchestrates only.
Scraper and Uploader are called as coroutines from here (Phase 6/7).
In Phase 5, the Scheduler is fully implemented except for the actual
scrape/upload calls — those are stubbed with a no-op that returns
an empty result, allowing the full scheduling logic to be tested.
"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Coroutine

from core.alerting import alert_rate_limit, alert_session_expired, alert_session_rotated, alert_shutdown_initiated, alert_shutdown_complete
from core.logger import get_logger
from core.queue_state import update_state
from core.shutdown import is_shutdown_requested, request_shutdown
from db.init import get_config_int
from db.queries.scheduler import (
    CONTENT_TYPES,
    get_accounts_for_scheduler,
    get_eligible_types,
    seconds_until_next_eligible,
    update_polled_at,
    increment_empty_counter,
    reset_empty_counter,
)
from workers.bootstrap_lane import bootstrap_lane
from workers.recovery import run_recovery_cycle
from core.session_rotation import rotate_if_due

log = get_logger(__name__)

# Type alias for the scrape callable injected from Phase 6
# Signature: (account, eligible_types) -> dict[str, list]
#   Returns {content_type: [media_item, ...]}
ScrapeCallable = Callable[
    [dict[str, Any], list[str]],
    Coroutine[Any, Any, dict[str, list]],
]


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def run_scheduler(
    scrape_fn: ScrapeCallable | None = None,
) -> None:
    """
    Main scheduler loop. Runs until shutdown is requested.

    Args:
        scrape_fn: Coroutine callable from the Scraper Worker (Phase 6).
                   If None (Phase 5 testing), a no-op stub is used.
    """
    if scrape_fn is None:
        scrape_fn = _noop_scrape

    log.info("Scheduler starting")
    await update_state(scheduler_running=True)

    # Load bootstrap accounts from DB
    await bootstrap_lane.load_from_db()

    # Startup drift prevention: stagger accounts with expired cooldowns
    await _apply_startup_stagger()

    try:
        while not is_shutdown_requested():
            await _scheduler_tick(scrape_fn)

            # Brief yield to allow other coroutines to run
            await asyncio.sleep(0.1)

    except asyncio.CancelledError:
        log.info("Scheduler task cancelled")
    except SessionExpiredSignal as exc:
        log.error("Session expired — halting scheduler: %s", exc)
        await alert_session_expired(str(exc))
        request_shutdown(reason="session_expired")
    except Exception as exc:
        log.error("Scheduler crashed: %s", exc, exc_info=True)
        request_shutdown(reason=f"scheduler_crash: {exc}")
    finally:
        await update_state(
            scheduler_running=False,
            current=None,
        )
        log.info("Scheduler stopped")


# ---------------------------------------------------------------------------
# Internal scheduling logic
# ---------------------------------------------------------------------------

async def _scheduler_tick(scrape_fn: ScrapeCallable) -> None:
    """
    One iteration of the scheduler loop:
    1. Refresh account list from DB
    2. Build priority-sorted delta queue
    3. Pick the next eligible account
    4. Hand it to the scrape function
    5. Apply post-poll sleep
    6. If no delta account ready, try bootstrap lane
    7. If nothing to do at all, sleep briefly and retry
    """
    all_accounts = get_accounts_for_scheduler()
    delta_accounts = [a for a in all_accounts if a.get("bootstrap_complete")]

    # Sort: smallest seconds_until_next_eligible first
    delta_accounts.sort(key=lambda a: seconds_until_next_eligible(a))

    # Build upcoming list for /queue display (skip current)
    upcoming = []
    for a in delta_accounts:
        eligible = get_eligible_types(a)
        upcoming.append({
            "ig_username": a["ig_username"],
            "eligible_types": eligible,
            "wait_seconds": seconds_until_next_eligible(a),
        })

    await update_state(upcoming=upcoming[:10])  # cap for display

    # Find first account with at least one eligible content type
    target = None
    for account in delta_accounts:
        eligible = get_eligible_types(account)
        if eligible:
            target = account
            break

    if target:
        await _poll_account(target, scrape_fn)
        return

    # No delta account ready — try bootstrap lane
    bootstrap_account = await bootstrap_lane.pop_next()
    if bootstrap_account:
        await _run_bootstrap(bootstrap_account, scrape_fn)
        return

    # Nothing ready — all accounts in cooldown. Use this idle window
    # to run recovery checks for private/unavailable accounts.
    await _run_idle_tasks()
    log.debug("Scheduler: all accounts in cooldown, sleeping 10s")
    await _interruptible_sleep(10)


async def _poll_account(
    account: dict[str, Any],
    scrape_fn: ScrapeCallable,
) -> None:
    """
    Process one delta-poll cycle for an account.
    Handles eligible type selection, scraping, cooldown updates,
    empty counter management, and post-poll sleep.
    """
    username = account["ig_username"]
    eligible = get_eligible_types(account)

    log.info(
        "Scheduler: polling @%s — eligible types: %s",
        username, ", ".join(eligible),
    )

    await update_state(current={
        "ig_username": username,
        "content_types": eligible,
        "started_at": _now_iso(),
    })

    found_any_media = False

    try:
        results = await scrape_fn(account, eligible)
        _reset_rate_limit_multiplier()
    except RateLimitSignal:
        await _handle_rate_limit()
        return
    except Exception as exc:
        log.error("Scrape error for @%s: %s", username, exc, exc_info=True)
        # Don't crash the scheduler — move to next account
        await update_state(current=None)
        return

    # Process results per content type
    for ct in eligible:
        items = results.get(ct, [])
        # Update polled_at regardless of whether media was found
        update_polled_at(account["account_id"], ct)

        if items:
            found_any_media = True
            reset_empty_counter(account["account_id"], ct)
            log.info(
                "Scheduler: @%s — %s found %d item(s)",
                username, ct, len(items),
            )
        else:
            increment_empty_counter(account["account_id"], ct)
            log.debug("Scheduler: @%s — %s empty", username, ct)

    await update_state(current=None)

    # Post-poll sleep
    if found_any_media:
        sleep_min = get_config_int("success_sleep_min", fallback=22)
        sleep_max = get_config_int("success_sleep_max", fallback=96)
        sleep_s = random.uniform(sleep_min, sleep_max)
        log.info(
            "Scheduler: @%s done — media found, sleeping %.0fs before next account",
            username, sleep_s,
        )
        await _interruptible_sleep(sleep_s)
    else:
        # No new media — micro-jitter only
        jitter = random.uniform(0.5, 3.0)
        log.debug("Scheduler: @%s empty — micro-jitter %.1fs", username, jitter)
        await asyncio.sleep(jitter)

    # Startup stagger sleep if needed
    await startup_stagger_sleep_if_needed()


async def _run_bootstrap(
    account: dict[str, Any],
    scrape_fn: ScrapeCallable,
) -> None:
    """
    Run a bootstrap chunk for one account.

    In Phase 5 (no real scraper), this just marks bootstrap complete after
    a simulated pass. In Phase 6+, scrape_fn drives the actual fetch with
    human-like jitter between items.
    """
    username = account["ig_username"]
    log.info("Scheduler: bootstrapping @%s", username)

    await update_state(current={
        "ig_username": username,
        "content_types": CONTENT_TYPES,
        "started_at": _now_iso(),
        "mode": "bootstrap",
    })

    try:
        results = await scrape_fn(account, CONTENT_TYPES)
        _reset_rate_limit_multiplier()
    except RateLimitSignal:
        await bootstrap_lane.add(account)  # re-queue
        await _handle_rate_limit()
        return
    except Exception as exc:
        log.error("Bootstrap error for @%s: %s", username, exc, exc_info=True)
        await bootstrap_lane.add(account)  # re-queue for retry
        await update_state(current=None)
        return

    total = sum(len(v) for v in results.values())

    if total == 0:
        # Scraper returned empty — bootstrap complete (no history or done)
        await bootstrap_lane.complete(account["account_id"])
        log.info("Scheduler: bootstrap complete for @%s (no items returned)", username)
    else:
        # More items may exist — re-queue for next bootstrap chunk
        await bootstrap_lane.add(account)
        log.info(
            "Scheduler: bootstrap chunk done for @%s (%d items), re-queued",
            username, total,
        )

    await update_state(current=None)


async def _run_idle_tasks() -> None:
    """
    Tasks that run only during genuinely idle windows — when no account
    is being polled and the queue is empty or all cooling.

    Currently runs:
    - Recovery cycle (checks private/unavailable accounts for public status)
    - Session rotation (if due and system is idle)
    """
    # Recovery checks — never during active polling
    try:
        summary = await run_recovery_cycle(is_idle=True)
        if any(summary[k] > 0 for k in ("recovered", "deleted")):
            log.info("Idle recovery: %s", summary)
    except Exception as exc:
        log.error("Idle recovery error: %s", exc)

    # Session rotation — only when genuinely idle
    try:
        rotated = rotate_if_due(idle=True)
        if rotated:
            log.info("Session rotated during idle window")
            await alert_session_rotated(scheduled=True)
    except Exception as exc:
        log.error("Idle session rotation error: %s", exc)



# ---------------------------------------------------------------------------
# Startup drift prevention
# ---------------------------------------------------------------------------

async def _apply_startup_stagger() -> None:
    """
    On startup, all accounts may have expired cooldowns simultaneously.
    Instead of polling them all at once (thundering herd), stagger their
    initial entries with a random delay between each account.

    Stagger range: startup_stagger_min to startup_stagger_max seconds (config)
    Strictly sequential — no two accounts enter the queue simultaneously.
    """
    all_accounts = get_accounts_for_scheduler()
    expired = [
        a for a in all_accounts
        if a.get("bootstrap_complete") and seconds_until_next_eligible(a) == 0.0
    ]

    if len(expired) <= 1:
        return  # Nothing to stagger

    stagger_min = get_config_int("startup_stagger_min", fallback=30)
    stagger_max = get_config_int("startup_stagger_max", fallback=80)

    log.info(
        "Startup stagger: %d accounts with expired cooldowns — spreading %ds–%ds apart",
        len(expired), stagger_min, stagger_max,
    )

    # Artificially set last_polled_at for accounts after the first,
    # spreading them out so they don't all become eligible at the same instant.
    # We do this by tracking offset — the scheduler's natural ordering will
    # then sequence them correctly.
    #
    # Simpler approach: just sleep between the first few ticks on startup.
    # We flag this with a startup mode variable checked in the main loop.
    # For correctness we mark _stagger_remaining.
    _set_stagger_count(len(expired) - 1)
    log.info("Startup stagger: will add %ds–%ds gap before each subsequent account",
             stagger_min, stagger_max)


# Stagger state — tracks how many inter-account stagger sleeps remain on startup
_stagger_remaining: int = 0


def _set_stagger_count(n: int) -> None:
    global _stagger_remaining
    _stagger_remaining = n


async def startup_stagger_sleep_if_needed() -> None:
    """
    Called by _poll_account after processing each account during startup.
    Consumes one stagger slot and sleeps the configured range.
    """
    global _stagger_remaining
    if _stagger_remaining <= 0:
        return

    _stagger_remaining -= 1
    stagger_min = get_config_int("startup_stagger_min", fallback=30)
    stagger_max = get_config_int("startup_stagger_max", fallback=80)
    delay = random.uniform(stagger_min, stagger_max)
    log.info("Startup stagger: sleeping %.0fs before next account", delay)
    await _interruptible_sleep(delay)


# ---------------------------------------------------------------------------
# Rate limit handling
# ---------------------------------------------------------------------------

_rate_limit_multiplier: int = 1


def _reset_rate_limit_multiplier() -> None:
    global _rate_limit_multiplier
    if _rate_limit_multiplier > 1:
        log.info("Scrape succeeded — resetting rate limit backoff multiplier to 1")
        _rate_limit_multiplier = 1


async def _handle_rate_limit() -> None:
    """
    Pause all scraping when a rate limit signal is received.
    Sleeps for a random window from config multiplied by backoff, then resumes.
    """
    global _rate_limit_multiplier
    min_m = get_config_int("rate_limit_cooldown_min", fallback=15)
    max_m = get_config_int("rate_limit_cooldown_max", fallback=45)
    base_cool = random.uniform(min_m * 60, max_m * 60)
    cool_seconds = base_cool * _rate_limit_multiplier

    multiplier_cap = get_config_int("cooldown_multiplier_cap", fallback=4)

    until_dt = datetime.now(timezone.utc) + timedelta(seconds=cool_seconds)
    until_iso = until_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    await update_state(
        current=None,
        rate_limited_until=until_iso,
    )

    log.warning(
        "Rate limit detected (multiplier: %dx) — pausing all scraping for %.0f minutes",
        _rate_limit_multiplier,
        cool_seconds / 60,
    )

    await alert_rate_limit(cool_seconds / 60)
    await _interruptible_sleep(cool_seconds)
    await update_state(rate_limited_until=None)
    log.info("Rate limit cooling window complete — resuming")

    # Double the multiplier for the next rate limit (capped at multiplier_cap)
    _rate_limit_multiplier = min(_rate_limit_multiplier * 2, multiplier_cap)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _interruptible_sleep(seconds: float) -> None:
    """
    Sleep in 1-second chunks so we can respond to shutdown signals quickly.
    """
    remaining = seconds
    while remaining > 0 and not is_shutdown_requested():
        chunk = min(1.0, remaining)
        await asyncio.sleep(chunk)
        remaining -= chunk


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def _noop_scrape(
    account: dict[str, Any],
    eligible_types: list[str],
) -> dict[str, list]:
    """
    No-op scrape stub used during Phase 5 testing.
    Returns empty results for all eligible types.
    """
    return {ct: [] for ct in eligible_types}


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------

class RateLimitSignal(Exception):
    """
    Raised by the Scraper Worker when Instagram rate limiting is detected.
    Caught by the Scheduler to trigger the cooling window.
    """


class SessionExpiredSignal(Exception):
    """
    Raised by the Scraper Worker when the instaloader session has expired.
    Caught by the Scheduler to halt all polling and alert the owner.
    """
