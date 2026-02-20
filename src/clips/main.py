"""Clips: main entry point. Starts the Telegram bot and scheduler."""

from __future__ import annotations

import asyncio

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from clips.config import get_settings
from clips.db.models import init_db
from clips.integrations.telegram_bot import ApprovalBot
from clips.orchestrator.scheduler import run_assembly_cycle, run_generation_cycle, run_rejection_regeneration

logger = structlog.get_logger()


def main() -> None:
    settings = get_settings()

    import logging

    log_level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(
        format="%(message)s",
        level=log_level,
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler("clips.log"),
        ],
    )
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
    )

    logger.info("clips_starting", version="0.1.0")

    session_factory = init_db(settings.database_url)
    logger.info("database_initialized", url=settings.database_url)

    bot = ApprovalBot(
        token=settings.telegram_bot_token,
        chat_id=settings.telegram_chat_id,
        session_factory=session_factory,
        media_library_path=str(settings.media_library_path),
    )
    app = bot.build_app()

    def on_rejection(content_id: int) -> None:
        asyncio.ensure_future(
            run_rejection_regeneration(
                session_factory=session_factory,
                settings=settings,
                content_id=content_id,
                send_for_review_fn=bot.send_script_for_review,
            )
        )

    def on_generate() -> None:
        asyncio.ensure_future(
            run_generation_cycle(
                session_factory=session_factory,
                settings=settings,
                send_for_review_fn=bot.send_script_for_review,
                force=True,
            )
        )

    def on_assemble() -> None:
        asyncio.ensure_future(
            run_assembly_cycle(
                session_factory=session_factory,
                settings=settings,
                send_preview_fn=bot.send_preview_for_review,
            )
        )

    bot.on_rejection_callback = on_rejection
    bot.on_generate_callback = on_generate
    bot.on_assemble_callback = on_assemble

    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        run_generation_cycle,
        trigger=IntervalTrigger(hours=settings.scheduler_check_interval_hours),
        kwargs={
            "session_factory": session_factory,
            "settings": settings,
            "send_for_review_fn": bot.send_script_for_review,
        },
        id="generation_cycle",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        run_assembly_cycle,
        trigger=IntervalTrigger(minutes=30),
        kwargs={
            "session_factory": session_factory,
            "settings": settings,
            "send_preview_fn": bot.send_preview_for_review,
        },
        id="assembly_cycle",
        replace_existing=True,
        max_instances=1,
    )

    async def post_init(application) -> None:
        scheduler.start()
        logger.info(
            "scheduler_started",
            interval_hours=settings.scheduler_check_interval_hours,
        )

        logger.info("running_initial_generation_cycle")
        try:
            await run_generation_cycle(
                session_factory=session_factory,
                settings=settings,
                send_for_review_fn=bot.send_script_for_review,
            )
        except Exception as e:
            logger.error("initial_generation_failed", error=str(e))

        await bot.send_alert(
            "Clips Bot started. Use /status for pipeline status, /queue for pending reviews."
        )

    async def post_shutdown(application) -> None:
        scheduler.shutdown(wait=False)
        logger.info("scheduler_stopped")

    app.post_init = post_init
    app.post_shutdown = post_shutdown

    logger.info("clips_ready", message="Starting Telegram bot polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
