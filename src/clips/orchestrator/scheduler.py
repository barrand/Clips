"""Scheduler: APScheduler-based backlog check and generation cycle."""

from __future__ import annotations


import structlog
from sqlalchemy.orm import Session, sessionmaker

from clips.agents import clip_assembly, idea_scout, script_agent
from clips.config import Settings
from clips.db.models import ContentItem, ContentStatus
from clips.orchestrator.state_machine import can_generate

logger = structlog.get_logger()


async def run_generation_cycle(
    session_factory: sessionmaker[Session],
    settings: Settings,
    send_for_review_fn,
    force: bool = False,
) -> None:
    """Single generation cycle: check backlog, generate ideas+scripts, send for review.

    When force=True (manual /generate trigger), skip the backlog check
    but still respect the daily cap.
    """
    with session_factory() as session:
        from clips.orchestrator.state_machine import get_daily_stats

        stats = get_daily_stats(session)
        if stats.scripts_generated >= settings.script_daily_cap:
            logger.info(
                "generation_skipped",
                reason="daily cap reached",
                scripts_generated=stats.scripts_generated,
            )
            return

        if not force and not can_generate(session, settings.script_backlog_target, settings.script_daily_cap):
            logger.info(
                "generation_skipped",
                reason="backlog full",
            )
            return

        logger.info("generation_cycle_start")

        ideas = idea_scout.run(
            session=session,
            api_key=settings.google_api_key,
            model=settings.gemini_model,
            batch_size=settings.script_batch_size,
            media_library_path=str(settings.media_library_path),
        )

        if not ideas:
            logger.info("no_ideas_generated")
            return

        scripts = script_agent.run(
            session=session,
            items=ideas,
            api_key=settings.google_api_key,
            model=settings.gemini_model,
            media_library_path=str(settings.media_library_path),
        )

        for item in scripts:
            try:
                await send_for_review_fn(item)
            except Exception as e:
                logger.error(
                    "send_for_review_failed",
                    content_item_id=item.id,
                    error=str(e),
                )

        logger.info(
            "generation_cycle_complete",
            ideas_created=len(ideas),
            scripts_drafted=len(scripts),
        )


async def run_rejection_regeneration(
    session_factory: sessionmaker[Session],
    settings: Settings,
    content_id: int,
    send_for_review_fn,
) -> None:
    """Re-generate a script after rejection, using the rejection feedback."""
    with session_factory() as session:
        item = session.query(ContentItem).get(content_id)
        if not item or item.status != ContentStatus.SCRIPT_REJECTED:
            logger.warning(
                "regeneration_skip",
                content_id=content_id,
                reason="not in rejected state",
            )
            return

        if not can_generate(session, settings.script_backlog_target, settings.script_daily_cap):
            logger.info(
                "regeneration_skipped_cap",
                content_id=content_id,
                reason="daily cap reached",
            )
            return

        logger.info("rejection_regeneration_start", content_id=content_id)

        scripts = script_agent.run(
            session=session,
            items=[item],
            api_key=settings.google_api_key,
            model=settings.gemini_model,
            media_library_path=str(settings.media_library_path),
        )

        for drafted_item in scripts:
            try:
                await send_for_review_fn(drafted_item)
            except Exception as e:
                logger.error(
                    "send_for_review_failed",
                    content_item_id=drafted_item.id,
                    error=str(e),
                )


async def run_assembly_cycle(
    session_factory: sessionmaker[Session],
    settings: Settings,
    send_preview_fn,
) -> None:
    """Assemble clips for all approved scripts and send previews for Gate 2 review."""
    with session_factory() as session:
        assembled = clip_assembly.run(
            session=session,
            media_library_path=str(settings.media_library_path),
            output_path=str(settings.output_path),
        )

        for item in assembled:
            try:
                await send_preview_fn(item)
            except Exception as e:
                logger.error(
                    "send_preview_failed",
                    content_item_id=item.id,
                    error=str(e),
                )

        logger.info("assembly_cycle_complete", assembled=len(assembled))
