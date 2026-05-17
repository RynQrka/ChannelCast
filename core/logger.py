"""
core/logger.py

Structured internal logger for ChannelCast.
All logs go to stdout with a consistent format. No log files — keep it simple
and let the process supervisor (systemd, docker, etc.) handle log capture.
"""

from __future__ import annotations

import logging
import sys
from typing import Any


_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)-30s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def _configure_root() -> None:
    """Configure the root logger once at import time."""
    root = logging.getLogger()
    if root.handlers:
        return  # already configured

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATE_FORMAT))
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    # Silence noisy third-party loggers
    for noisy in ("pyrogram", "httpx", "httpcore", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


_configure_root()


def get_logger(name: str) -> logging.Logger:
    """
    Return a named logger. Use module-level __name__ as the name.

    Usage:
        log = get_logger(__name__)
        log.info("Message here")
        log.error("Something broke: %s", detail)
    """
    return logging.getLogger(name)


def set_debug(enabled: bool = True) -> None:
    """Flip the root logger to DEBUG level for verbose output during dev."""
    level = logging.DEBUG if enabled else logging.INFO
    logging.getLogger().setLevel(level)


class LogContext:
    """
    Context manager that temporarily binds extra fields to a logger via
    a LoggerAdapter. Useful for attaching account/media context to a log
    block without passing it on every call.

    Usage:
        with LogContext(log, account="@cristiano", phase="scrape") as ctx:
            ctx.info("Starting delta fetch")
            ctx.warning("Empty result set")
    """

    def __init__(self, logger: logging.Logger, **fields: Any) -> None:
        self._logger = logger
        self._fields = fields
        self._adapter: logging.LoggerAdapter | None = None

    def __enter__(self) -> logging.LoggerAdapter:
        prefix = " | ".join(f"{k}={v}" for k, v in self._fields.items())
        extra = {"_ctx_prefix": prefix}

        class _PrefixAdapter(logging.LoggerAdapter):
            def process(self, msg: str, kwargs: Any) -> tuple[str, Any]:
                pfx = self.extra.get("_ctx_prefix", "")
                return f"[{pfx}] {msg}", kwargs

        self._adapter = _PrefixAdapter(self._logger, extra)
        return self._adapter

    def __exit__(self, *_: Any) -> None:
        pass
