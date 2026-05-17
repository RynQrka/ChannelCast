"""
core/queue_state.py

Shared in-memory queue state. Written by the Scheduler, read by /queue handler.

Thread-safe via a simple lock — the Scheduler runs in an asyncio task and
the bot handler reads from the main event loop, so asyncio.Lock is correct.

No persistence: queue state is rebuilt from DB on every restart.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class QueueState:
    """
    Snapshot of the Scheduler's current processing state.
    Replaced atomically on every update.
    """
    current: dict[str, Any] | None = None          # account being polled right now
    upcoming: list[dict[str, Any]] = field(default_factory=list)   # next in delta queue
    bootstrap_lane: list[dict[str, Any]] = field(default_factory=list)  # bootstrap queue
    scheduler_running: bool = False
    rate_limited_until: str | None = None          # ISO timestamp if cooling down


_state = QueueState()
_lock = asyncio.Lock()


async def update_state(**kwargs: Any) -> None:
    """Update one or more fields of the shared queue state atomically."""
    async with _lock:
        for k, v in kwargs.items():
            if hasattr(_state, k):
                setattr(_state, k, v)


async def get_state() -> QueueState:
    """Return a snapshot copy of the current queue state."""
    async with _lock:
        return QueueState(
            current=_state.current,
            upcoming=list(_state.upcoming),
            bootstrap_lane=list(_state.bootstrap_lane),
            scheduler_running=_state.scheduler_running,
            rate_limited_until=_state.rate_limited_until,
        )


def get_state_sync() -> QueueState:
    """
    Synchronous read of queue state — for use in bot handlers that cannot
    await. Safe because we only read (no mutation) and Python's GIL makes
    simple attribute reads atomic.
    """
    return QueueState(
        current=_state.current,
        upcoming=list(_state.upcoming),
        bootstrap_lane=list(_state.bootstrap_lane),
        scheduler_running=_state.scheduler_running,
        rate_limited_until=_state.rate_limited_until,
    )
