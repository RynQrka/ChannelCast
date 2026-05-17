"""
core/shutdown.py

Graceful shutdown handler. Registers SIGTERM and SIGINT handlers that set a
shared flag. All long-running loops across all workers check this flag and
exit cleanly when set.

Rules enforced:
- Current media item upload completes fully before exit
- No new polls are started once flag is set
- All pending DB writes are flushed
- /tmp is swept for orphaned files on exit
- Process exits with code 0 on clean shutdown
"""

from __future__ import annotations

import asyncio
import signal
import sys
from typing import Callable

from core.logger import get_logger

log = get_logger(__name__)

# The one shared flag. All workers import and check this.
_shutdown_requested: bool = False

# Registered cleanup coroutines to await before exit
_cleanup_hooks: list[Callable[[], None]] = []


def is_shutdown_requested() -> bool:
    """Check whether a shutdown has been requested. Poll this in all loops."""
    return _shutdown_requested


def request_shutdown(reason: str = "signal") -> None:
    """
    Programmatically request a shutdown. Can be called by any worker.
    Safe to call multiple times.
    """
    global _shutdown_requested
    if not _shutdown_requested:
        log.warning("Shutdown requested — reason: %s", reason)
        _shutdown_requested = True


def register_cleanup_hook(fn: Callable[[], None]) -> None:
    """
    Register a synchronous zero-argument callable to be run on shutdown.
    Hooks are called in registration order.
    """
    _cleanup_hooks.append(fn)


def _handle_signal(signum: int, _frame: object) -> None:
    try:
        sig_name = signal.Signals(signum).name
    except ValueError:
        sig_name = str(signum)
    log.warning("Received %s — initiating graceful shutdown", sig_name)
    request_shutdown(reason=sig_name)


def install_signal_handlers() -> None:
    """
    Install SIGTERM and SIGINT handlers. Call once at startup from the main
    entry point before starting any workers.

    Note: signal handlers must be installed from the main thread.
    For asyncio, we also register on the event loop so coroutines
    can react cleanly.
    """
    installed: list[str] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
            installed.append(signal.Signals(sig).name)
        except (ValueError, OSError) as exc:
            log.warning("Could not install handler for signal %r: %s", sig, exc)
    if installed:
        log.info("Shutdown signal handlers installed (%s)", ", ".join(installed))


def install_asyncio_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    """
    Register SIGTERM / SIGINT for graceful shutdown.

    On Unix (SelectorEventLoop), uses ``loop.add_signal_handler`` so shutdown
    integrates cleanly with asyncio.

    On Windows (ProactorEventLoop), ``add_signal_handler`` is not implemented;
    we fall back to :func:`install_signal_handlers` (``signal.signal``), which
    is sufficient to set the shared shutdown flag on Ctrl+C / SIGTERM.
    """

    def _async_handler(sig: signal.Signals) -> None:
        log.warning("Received %s — initiating graceful shutdown", sig.name)
        request_shutdown(reason=sig.name)

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _async_handler, sig)
    except (NotImplementedError, RuntimeError, AttributeError) as exc:
        log.info(
            "asyncio loop signal handlers unavailable (%s); using signal.signal() fallback",
            exc,
        )
        install_signal_handlers()
        return

    log.info("Asyncio shutdown signal handlers installed (SIGTERM, SIGINT)")


def run_cleanup_hooks() -> None:
    """
    Execute all registered cleanup hooks in order. Called from the main
    entry point after all workers have stopped.
    """
    if not _cleanup_hooks:
        return
    log.info("Running %d cleanup hook(s)...", len(_cleanup_hooks))
    for hook in _cleanup_hooks:
        try:
            hook()
        except Exception as exc:
            log.error("Cleanup hook %s raised: %s", hook.__name__, exc)
    log.info("All cleanup hooks complete")


def clean_exit(code: int = 0) -> None:
    """Run cleanup hooks and exit the process."""
    run_cleanup_hooks()
    log.info("ChannelCast shutdown complete — exit code %d", code)
    sys.exit(code)
