"""IdeaScoutAgent: generates ranked content concepts from the media library."""

from __future__ import annotations

import json
from typing import Any

import structlog
from sqlalchemy.orm import Session

from clips.agents.gemini_client import generate_json
from clips.db.models import ContentItem, ContentStatus
from clips.orchestrator.state_machine import create_idea, get_daily_stats

logger = structlog.get_logger()

SYSTEM_INSTRUCTION = """You are a TikTok content curator specializing in viral short-form clips \
from classic TV shows and movies. You find the funniest, most dramatic, and most memorable MOMENTS \
from shows and package them for TikTok.

CRITICAL RULES:
1. The content is the ORIGINAL show footage and audio. There is NO voiceover narration. \
The show speaks for itself. You are selecting and sequencing great moments, not writing scripts.
2. The only text you add is a brief on-screen title/hook and optional ranking numbers or labels.
3. You MUST ONLY reference episodes and scenes that appear in the AVAILABLE MEDIA LIBRARY below. \
Do NOT invent episodes or scenes you don't see in the dialogue excerpts.
4. Use the real dialogue excerpts provided to identify the best moments.

You always output valid JSON arrays. Each idea must be unique and use a different format or angle."""

IDEA_SCHEMA_HINT = """
Output a JSON array of exactly {batch_size} ideas. Each idea must have:
- "title": string, short on-screen hook text (e.g., "Kramer's Top 5 Entrances", "George Can't Stop Lying")
- "concept": string, 2-3 sentences describing which specific moments/scenes to feature and why they work
- "source": string, one of "internal_prompt", "reddit", "trend", "strategy_directive"
- "provenance": string, source URL or reference (empty string if internal)
- "format_type": string, one of "ranking", "comparison", "best_of", "dramatic_entry", "fan_theory", "compilation", "single_moment"

Focus on ideas where the original dialogue and performances ARE the content. \
Think: iconic scenes, funny reactions, running gags, character moments, memorable quotes.
"""


def _build_prompt(
    batch_size: int,
    media_context: str,
    strategy_directives: list[dict[str, Any]],
    recent_rejections: list[str],
    existing_ideas: list[str],
) -> str:
    parts = [IDEA_SCHEMA_HINT.format(batch_size=batch_size)]

    parts.append(f"\n\nAVAILABLE MEDIA LIBRARY:\n{media_context}")

    if strategy_directives:
        parts.append(
            f"\n\nACTIVE STRATEGY DIRECTIVES (follow these priorities):\n"
            f"{json.dumps(strategy_directives, indent=2)}"
        )

    if recent_rejections:
        parts.append(
            "\n\nRECENTLY REJECTED IDEAS (avoid similar concepts):\n"
            + "\n".join(f"- {r}" for r in recent_rejections)
        )

    if existing_ideas:
        parts.append(
            "\n\nALREADY CREATED (DO NOT duplicate or closely resemble ANY of these — "
            "each new idea must feature DIFFERENT scenes, angles, and characters):\n"
            + "\n".join(f"- {t}" for t in existing_ideas)
        )

    parts.append(
        f"\n\nGenerate {batch_size} unique, diverse content ideas. "
        "Each idea MUST cover different scenes and use a different format/angle "
        "than everything listed above. Do NOT rehash the same moments with a new title."
    )

    return "".join(parts)


def get_media_context(media_library_path: str, api_key: str = "", model: str = "") -> str:
    """Build a text summary of available media from episode analyses.

    If api_key/model are provided, runs deep episode analysis (cached) and
    returns character-attributed context. Falls back to raw subtitles otherwise.
    """
    from clips.media.subtitle_ops import scan_media_library, build_media_context

    episodes = scan_media_library(media_library_path)
    if not episodes:
        return "No episodes currently indexed in the media library."

    if api_key and model:
        from clips.agents.episode_analyzer import analyze_all, build_rich_media_context

        analyses = analyze_all(episodes, api_key, model)
        if analyses:
            return build_rich_media_context(episodes, analyses)

    return build_media_context(episodes)


def get_active_directives(session: Session) -> list[dict[str, Any]]:
    from clips.db.models import StrategyDirective

    directives = (
        session.query(StrategyDirective)
        .order_by(StrategyDirective.created_at.desc())
        .limit(10)
        .all()
    )
    return [
        {"topic": d.topic, "format_type": d.format_type, "action": d.action, "reasoning": d.reasoning}
        for d in directives
    ]


def get_recent_rejections(session: Session, limit: int = 10) -> list[str]:
    rejected = (
        session.query(ContentItem)
        .filter(ContentItem.status == ContentStatus.SCRIPT_REJECTED)
        .order_by(ContentItem.updated_at.desc())
        .limit(limit)
        .all()
    )
    return [
        f"{item.idea_title}: {item.rejection_reasons or 'no reason given'}"
        for item in rejected
    ]


def get_existing_ideas(session: Session) -> list[str]:
    """Return title + concept for all active and recently completed items."""
    items = (
        session.query(ContentItem)
        .filter(ContentItem.status != ContentStatus.FAILED)
        .order_by(ContentItem.created_at.desc())
        .limit(50)
        .all()
    )
    return [
        f"{item.idea_title}: {item.idea_concept or '(no concept)'}"
        for item in items
    ]


def run(
    session: Session,
    api_key: str,
    model: str,
    batch_size: int,
    media_library_path: str,
) -> list[ContentItem]:
    """Generate a batch of content ideas. Returns list of created ContentItems."""
    media_context = get_media_context(media_library_path, api_key=api_key, model=model)
    directives = get_active_directives(session)
    rejections = get_recent_rejections(session)
    existing = get_existing_ideas(session)

    stats = get_daily_stats(session)
    remaining_cap = max(0, 15 - stats.scripts_generated)
    actual_batch = min(batch_size, remaining_cap)

    if actual_batch <= 0:
        logger.info("daily_cap_reached", scripts_generated=stats.scripts_generated)
        return []

    prompt = _build_prompt(actual_batch, media_context, directives, rejections, existing)

    logger.info("idea_scout_generating", batch_size=actual_batch)

    ideas_json = generate_json(
        api_key=api_key,
        model=model,
        system_instruction=SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.9,
        max_output_tokens=2000,
    )

    if not isinstance(ideas_json, list):
        logger.error("idea_scout_unexpected_format", type=type(ideas_json).__name__)
        return []

    created: list[ContentItem] = []
    for idea_data in ideas_json[:actual_batch]:
        try:
            item = create_idea(
                session=session,
                title=idea_data.get("title", "Untitled"),
                concept=idea_data.get("concept", ""),
                source=idea_data.get("source", "internal_prompt"),
                provenance=idea_data.get("provenance", ""),
            )
            if item:
                created.append(item)
        except Exception as e:
            logger.error("idea_creation_failed", error=str(e), idea=idea_data)

    session.commit()
    logger.info("idea_scout_complete", ideas_created=len(created))
    return created
