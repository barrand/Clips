"""ScriptAgent: drafts complete scripts from ideas using Gemini."""

from __future__ import annotations

import json
from typing import Any

import structlog
from sqlalchemy.orm import Session

from clips.agents.gemini_client import generate_json
from clips.db.models import ContentItem, ContentStatus
from clips.orchestrator.state_machine import transition, increment_generated

logger = structlog.get_logger()

SYSTEM_INSTRUCTION = """You are a TikTok clip editor who curates and sequences moments from classic \
TV shows. You create edit plans, NOT narration scripts.

CRITICAL RULES:
1. The ORIGINAL show audio is the content. There is NO AI voiceover or narration.
2. Text overlays are MINIMAL: a brief title card (first 2-3 seconds), optional ranking numbers \
or short labels between clips, and burned-in subtitles from the original dialogue.
3. The show's performances, dialogue, and reactions do all the work.
4. You are selecting, sequencing, and pacing great moments — not writing new words.
5. Think like a video editor, not a scriptwriter.
6. You MUST ONLY use episodes and timestamps from the AVAILABLE MEDIA provided. \
Do NOT invent timestamps or reference scenes not present in the provided dialogue. \
The media context includes character-attributed dialogue (who says each line) and scene analysis. \
Use this to accurately describe what happens and who is involved in each shot.
7. CRITICAL SHOT RULES: \
A "shot" is one CONTINUOUS piece of video. If characters are in the same location having the same \
conversation, that is ONE shot — not two or three. Never split a continuous conversation across \
multiple shots. A shot should only end when the scene CHANGES (different location, different \
characters, or a meaningful time jump). \
Each shot should be 8-25 seconds and capture a COMPLETE exchange: setup, dialogue, punchline, reaction. \
Set timestamp_start to the BEGINNING of the conversation and timestamp_end to AFTER the last reaction. \
Never make a shot shorter than 5 seconds. \
BAD: Splitting "04:47 -> 04:55" and "04:55 -> 05:08" as two shots (same conversation, same scene). \
GOOD: One shot "04:47 -> 05:08" covering the entire exchange. \
Only create a new shot when cutting to a DIFFERENT scene or moment.

You output valid JSON objects with the exact fields specified."""

SCRIPT_SCHEMA_HINT = """
Create a TikTok edit plan for the following content idea.

IMPORTANT: This is an EDIT PLAN, not a narration script. The original show audio plays throughout. \
Text overlays should be very minimal (title card, ranking numbers, brief labels only).

Output a JSON object with these exact fields:
- "edit_notes": string, brief editor notes on pacing, tone, and what makes this sequence work \
(this is internal reference, not shown to viewers)
- "title_card": string, brief on-screen text shown in first 2-3 seconds to hook the viewer \
(e.g., "Kramer's Top 5 Entrances 🚪", "George tries to lie his way out...", "This scene is PERFECT")
- "script_caption": string, TikTok caption text (under 2200 chars, engaging, with a call to action)
- "script_hashtags": string, comma-separated hashtags (5-10, mix of broad and niche)
- "script_shot_list": array of shot objects, each with:
  - "shot_number": integer
  - "episode": string (e.g., "S04E11")
  - "season": integer
  - "episode_number": integer
  - "episode_title": string
  - "timestamp_start": string (e.g., "00:12:34")
  - "timestamp_end": string (e.g., "00:12:48")
  - "description": string, what happens in this moment (for editor reference)
  - "text_overlay": string, optional brief on-screen text for this clip \
(e.g., "#5", "#4", "vs.", "Meanwhile...", or empty string for no overlay)
  - "transition": string, one of "cut", "fade", "swipe"

Keep the total video between 30-90 seconds. Let the original performances carry the content.
"""


def _build_prompt(
    item: ContentItem,
    strategy_directives: list[dict[str, Any]],
    media_context: str,
) -> str:
    parts = [SCRIPT_SCHEMA_HINT]

    parts.append(f"\n\nCONTENT IDEA:\nTitle: {item.idea_title}\nConcept: {item.idea_concept}")

    if item.rejection_reasons:
        parts.append(
            f"\n\nPREVIOUS VERSION REJECTED. Avoid these issues and take a different approach:\n"
            f"{item.rejection_reasons}"
        )

    if strategy_directives:
        parts.append(
            f"\n\nACTIVE STRATEGY DIRECTIVES:\n{json.dumps(strategy_directives, indent=2)}"
        )

    parts.append(f"\n\nAVAILABLE MEDIA:\n{media_context}")

    parts.append(
        "\n\nCreate the edit plan. Select the best specific moments using the REAL dialogue "
        "and timestamps from the media context above. "
        "The original audio is the content — keep text overlays minimal. "
        "Use the timestamps from the subtitle data for timestamp_start and timestamp_end. "
        "IMPORTANT: One continuous conversation = ONE shot. Do NOT split a single conversation "
        "across multiple shots. Only start a new shot when cutting to a different scene, location, "
        "or set of characters. "
        "Aim for 2-5 shots of 10-25 seconds each. Total video should be 30-90 seconds."
    )

    return "".join(parts)


def draft_script(
    session: Session,
    item: ContentItem,
    api_key: str,
    model: str,
    strategy_directives: list[dict[str, Any]],
    media_context: str,
) -> ContentItem:
    """Draft a script for a single content idea."""
    prompt = _build_prompt(item, strategy_directives, media_context)

    logger.info("script_agent_drafting", content_item_id=item.id, title=item.idea_title)

    result = generate_json(
        api_key=api_key,
        model=model,
        system_instruction=SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.7,
        max_output_tokens=4000,
    )

    if not isinstance(result, dict):
        raise ValueError(f"Expected JSON object, got {type(result).__name__}")

    item.script_body = result.get("edit_notes", "")
    item.script_hook = result.get("title_card", "")
    item.script_caption = result.get("script_caption", "")
    item.script_hashtags = result.get("script_hashtags", "")
    item.script_shot_list = json.dumps(result.get("script_shot_list", []))
    item.strategy_directives = json.dumps(strategy_directives) if strategy_directives else None

    required_fields = [item.script_hook, item.script_caption, item.script_shot_list]
    if not all(required_fields):
        raise ValueError(f"Edit plan missing required fields for item {item.id}")

    shot_list = result.get("script_shot_list", [])
    if not shot_list:
        raise ValueError(f"Edit plan has no shots for item {item.id}")

    if item.status == ContentStatus.IDEA_GENERATED:
        transition(session, item, ContentStatus.SCRIPT_DRAFTED, details="Script drafted by ScriptAgent")

    logger.info("script_drafted", content_item_id=item.id, title=item.idea_title)
    return item


def run(
    session: Session,
    items: list[ContentItem],
    api_key: str,
    model: str,
    media_library_path: str,
) -> list[ContentItem]:
    """Draft scripts for a batch of ideas. Returns successfully drafted items."""
    from clips.agents.idea_scout import get_active_directives, get_media_context

    directives = get_active_directives(session)
    media_context = get_media_context(media_library_path, api_key=api_key, model=model)
    drafted: list[ContentItem] = []

    for item in items:
        if item.status not in (ContentStatus.IDEA_GENERATED, ContentStatus.SCRIPT_REJECTED):
            logger.warning(
                "script_agent_skip_wrong_status",
                content_item_id=item.id,
                status=item.status.value,
            )
            continue

        if item.status == ContentStatus.SCRIPT_REJECTED:
            transition(
                session, item, ContentStatus.SCRIPT_DRAFTED,
                details="Re-entering draft for re-generation after rejection",
            )
            session.flush()

        try:
            draft_script(session, item, api_key, model, directives, media_context)
            drafted.append(item)
        except Exception as e:
            logger.error(
                "script_draft_failed",
                content_item_id=item.id,
                error=str(e),
            )

    if drafted:
        increment_generated(session, count=len(drafted))
        session.commit()

    logger.info("script_agent_complete", drafted_count=len(drafted), total=len(items))
    return drafted
