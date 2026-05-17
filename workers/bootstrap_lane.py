"""
workers/bootstrap_lane.py

Bootstrap lane manager.

Bootstrapping accounts (bootstrap_complete = 0) run in a separate
lower-priority queue. Active (delta) accounts always take priority.
The bootstrap lane only advances when no active account is being processed.

Human-like jitter is enforced throughout bootstrap:
  - 8s–30s  between individual media items
  - 45s–120s between batches/pages of results
  - Occasional longer pauses 3min–8min randomly injected (~10% chance)

Bootstrap progress is tracked in accounts.bootstrap_progress_count.
On completion, bootstrap_complete is set to 1 and the account moves
into the main delta queue on the next scheduler cycle.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from typing import Any

from core.logger import get_logger
from core.shutdown import is_shutdown_requested
from db.init import get_config_int
from db.queries.accounts import set_bootstrap_complete
from db.queries.scheduler import get_accounts_for_scheduler, update_polled_at

log = get_logger(__name__)


@dataclass
class BootstrapLane:
    """
    Manages the ordered list of accounts waiting for bootstrap.
    Accounts are added when /add provisions a new account.
    Removed when bootstrap completes or account is deactivated.
    """
    _queue: list[dict[str, Any]] = field(default_factory=list)
    _current: dict[str, Any] | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        self._lock = asyncio.Lock()

    async def load_from_db(self) -> None:
        """
        Populate the bootstrap queue from DB on startup.
        Only includes active accounts where bootstrap_complete = 0.
        """
        all_accounts = get_accounts_for_scheduler()
        bootstrapping = [
            a for a in all_accounts if not a.get("bootstrap_complete")
        ]
        async with self._lock:
            self._queue = bootstrapping
        log.info(
            "Bootstrap lane loaded: %d account(s) pending full history fetch",
            len(bootstrapping),
        )

    async def add(self, account: dict[str, Any]) -> None:
        """Add a newly provisioned account to the end of the bootstrap queue."""
        async with self._lock:
            # Avoid duplicates
            existing_ids = {a["account_id"] for a in self._queue}
            if account["account_id"] not in existing_ids:
                self._queue.append(account)
                log.info(
                    "Bootstrap lane: added @%s (queue depth: %d)",
                    account["ig_username"],
                    len(self._queue),
                )

    async def remove(self, account_id: str) -> None:
        """Remove an account from the queue (e.g. on /remove or /pause)."""
        async with self._lock:
            self._queue = [
                a for a in self._queue if a["account_id"] != account_id
            ]

    async def peek_queue(self) -> list[dict[str, Any]]:
        """Return a snapshot of the current bootstrap queue."""
        async with self._lock:
            return list(self._queue)

    async def get_current(self) -> dict[str, Any] | None:
        async with self._lock:
            return self._current

    async def pop_next(self) -> dict[str, Any] | None:
        """
        Pop and return the next account to bootstrap.
        Returns None if queue is empty.
        """
        async with self._lock:
            if not self._queue:
                self._current = None
                return None
            self._current = self._queue.pop(0)
            return self._current

    async def complete(self, account_id: str) -> None:
        """
        Mark bootstrap as complete for an account.
        Updates DB and clears current.
        """
        set_bootstrap_complete(account_id)
        async with self._lock:
            if self._current and self._current["account_id"] == account_id:
                self._current = None
        log.info("Bootstrap complete for account_id=%s", account_id)

    def is_empty(self) -> bool:
        return len(self._queue) == 0 and self._current is None


async def bootstrap_jitter_item() -> None:
    """
    Sleep between individual media item fetches during bootstrap.
    8s–30s base, with ~10% chance of a long pause (3min–8min).
    """
    if random.random() < 0.10:
        pause = random.uniform(180, 480)
        log.debug("Bootstrap: long human-pause %.0fs", pause)
        await asyncio.sleep(pause)
    else:
        pause = random.uniform(8, 30)
        await asyncio.sleep(pause)


async def bootstrap_jitter_batch() -> None:
    """Sleep between batches/pages during bootstrap. 45s–120s."""
    pause = random.uniform(45, 120)
    log.debug("Bootstrap: batch-pause %.0fs", pause)
    await asyncio.sleep(pause)


# Module-level singleton shared across the application
bootstrap_lane = BootstrapLane()
