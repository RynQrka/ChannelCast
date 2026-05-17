"""
main.py

ChannelCast entry point — Phase 10 complete startup sequence.

Startup order:
  1. Install asyncio signal handlers (SIGTERM, SIGINT)
  2. Initialize database (schema + config defaults)
  3. Run all health checks — abort on any ERROR
  4. Build PTB bot application
  5. Inject bot app into alerting module
  6. Register cleanup sweep for /tmp on shutdown
  7. Send startup alert to owner
  8. Start all workers concurrently:
     a. PTB bot (polling for commands)
     b. Scheduler (media polling loop)
     c. Monitor (background checks + DLQ retry)
  9. Wait for shutdown signal
 10. Clean shutdown: finish current item, flush DB, sweep /tmp, alert owner

All workers run as asyncio tasks. If any critical worker crashes, shutdown
is requested and all workers exit cleanly before process exit.
"""

from __future__ import annotations

import asyncio
import sys

from bot.bot import build_application
from core.alerting import set_bot_app, alert_shutdown_initiated, alert_shutdown_complete
from core.logger import get_logger
from core.shutdown import (
    install_asyncio_signal_handlers,
    is_shutdown_requested,
    request_shutdown,
    clean_exit,
)
from db.init import initialize_database
from core.health import run_health_checks, HealthStatus
from workers.cleanup import register_shutdown_sweep, sweep_tmp_dir

log = get_logger(__name__)

BANNER = """
╔══════════════════════════════════════════╗
║           C H A N N E L C A S T         ║
║   Instagram → Telegram Archive Pipeline  ║
╚══════════════════════════════════════════╝
"""


async def startup() -> tuple[bool, object | None]:
    """
    Run all startup procedures.

    Returns (ok, bot_app):
      ok:      True if safe to start workers
      bot_app: PTB Application instance (or None on failure)
    """
    print(BANNER)

    # 1. Database
    log.info("Initializing database")
    try:
        initialize_database()
    except Exception as exc:
        log.error("Database initialization failed: %s", exc)
        return False, None

    # 2. Health checks
    log.info("Running startup health checks")
    report = run_health_checks()

    log.info("─" * 60)
    for line in report.summary_lines():
        log.info(line)
    log.info("─" * 60)

    if report.has_errors:
        log.error(
            "Critical health checks failed. "
            "Fix the issues above and restart ChannelCast."
        )
        return False, None

    # 3. Build bot application
    log.info("Building bot application")
    try:
        bot_app = build_application()
    except Exception as exc:
        log.error("Failed to build bot application: %s", exc)
        return False, None

    # 4. Wire alerting
    set_bot_app(bot_app)

    # 5. Register cleanup hook
    register_shutdown_sweep()

    # 6. Sweep /tmp for orphaned files from previous run
    orphans = sweep_tmp_dir()
    if orphans:
        log.info("Startup sweep: removed %d orphaned file(s) from /tmp", orphans)

    log.info("Startup complete — all systems ready")
    return True, bot_app


async def run_workers(bot_app: object) -> None:
    """
    Start all workers as concurrent asyncio tasks and wait for shutdown.

    Workers started:
      - PTB bot (command handler polling)
      - Scheduler (Instagram polling loop)
      - Monitor (background metric checks + DLQ auto-retry)
    """
    from workers.scheduler import run_scheduler
    from workers.scraper import scrape_account
    from core.monitor import run_monitor

    log.info("Starting all workers")

    # PTB Application polling — runs as a task
    async def run_bot():
        async with bot_app:
            await bot_app.initialize()
            await bot_app.start()
            await bot_app.updater.start_polling(
                allowed_updates=["message"],
                drop_pending_updates=True,
            )
            # Keep running until shutdown
            while not is_shutdown_requested():
                await asyncio.sleep(1)
            # Clean bot shutdown
            await bot_app.updater.stop()
            await bot_app.stop()
            log.info("Bot stopped cleanly")

    tasks = [
        asyncio.create_task(run_bot(),            name="bot"),
        asyncio.create_task(
            run_scheduler(scrape_fn=scrape_account),
            name="scheduler",
        ),
        asyncio.create_task(run_monitor(),        name="monitor"),
    ]

    log.info("All workers started: %s", ", ".join(t.get_name() for t in tasks))

    # Wait until any task finishes (crash) or shutdown is requested
    done, pending = await asyncio.wait(
        tasks,
        return_when=asyncio.FIRST_COMPLETED,
    )

    # If any task finished unexpectedly, request shutdown
    for task in done:
        if task.exception():
            log.error(
                "Worker '%s' crashed: %s",
                task.get_name(), task.exception(),
            )
            request_shutdown(reason=f"worker_crash:{task.get_name()}")

    # Cancel remaining tasks
    for task in pending:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    log.info("All workers stopped")


async def main() -> None:
    loop = asyncio.get_running_loop()
    install_asyncio_signal_handlers(loop)

    ok, bot_app = await startup()
    if not ok:
        clean_exit(code=1)
        return

    # Send startup notification
    try:
        from core.alerting import alert_owner
        await alert_owner("startup", "ChannelCast started successfully. All systems operational.")
    except Exception:
        pass

    try:
        await run_workers(bot_app)
    except Exception as exc:
        log.error("Fatal error in run_workers: %s", exc)
        request_shutdown(reason="fatal_error")

    # Graceful shutdown sequence
    log.info("Beginning graceful shutdown sequence")
    try:
        await alert_shutdown_initiated()
    except Exception:
        pass

    # Final /tmp sweep
    sweep_tmp_dir()

    try:
        await alert_shutdown_complete()
    except Exception:
        pass

    clean_exit(code=0)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
