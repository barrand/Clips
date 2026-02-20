"""Episode Analyzer: deep per-episode analysis with character attribution, scene segmentation, and thematic tagging.

When a .script.txt file is available, character attribution is parsed deterministically
from the script (which has "Character: dialogue" format). SRT timestamps are aligned to
script lines via fuzzy text matching. The LLM is only used for summaries, themes, and
clip potential ratings.

When no script is available, falls back to LLM-based analysis from raw subtitles.
"""

from __future__ import annotations

import json
import os
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import structlog

from clips.agents.gemini_client import generate_json
from clips.media.subtitle_ops import EpisodeIndex, SubtitleLine

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Prompts (used only for LLM-based fallback or thematic enrichment)
# ---------------------------------------------------------------------------

ANALYSIS_SYSTEM_NO_SCRIPT = """\
You are an expert TV analyst performing a detailed scene-by-scene breakdown of a TV episode. \
You are given the complete subtitle/dialogue text with timestamps. Your job is to:

1. SEGMENT the episode into distinct scenes. A scene changes when the LOCATION changes, \
the set of characters changes significantly, or there is a meaningful time jump.
2. ATTRIBUTE every dialogue line to the character who speaks it. Use your deep knowledge \
of the show, character voices, speech patterns, and context to determine who is speaking.
3. SUMMARIZE what happens in each scene — the plot points, jokes, conflicts, and dynamics.
4. TAG each scene with themes and qualities that make it interesting for short-form content.

CRITICAL RULES:
- You MUST attribute EVERY line of dialogue to a specific character name.
- Pay close attention to conversational flow and scene changes.
- Scene boundaries should be placed where a real editor would cut.
- Be precise with timestamps — use the subtitle timestamps provided.
- For themes, think broadly: humor, economics, philosophy, psychology, social dynamics, \
religion, culture, war, ethics, workplace politics, dating, family, identity, etc.
- Include a "clip_potential" rating (1-5).

You output valid JSON objects."""

CHUNK_SCHEMA = """\
Analyze this SEGMENT of an episode's subtitle data. Output a JSON object with:

- "scenes": array of scene objects found in THIS segment. Each scene has:
  - "scene_number": integer (sequential within this segment, will be renumbered later)
  - "location": string (e.g., "Jerry's Apartment", "Monk's Café")
  - "timestamp_start": string (HH:MM:SS from first subtitle in scene)
  - "timestamp_end": string (HH:MM:SS from last subtitle in scene)
  - "characters": array of strings — characters present in this scene
  - "summary": string — what happens in this scene (2-4 sentences)
  - "themes": array of strings — deeper themes (e.g., "workplace-politics", \
"deception", "social-etiquette", "economics", "philosophy", "family-dynamics", "identity")
  - "clip_potential": integer 1-5
  - "clip_notes": string — if clip_potential >= 3, briefly explain what makes this clipable
  - "dialogue": array of dialogue objects:
    - "ts": string (HH:MM:SS)
    - "character": string (who speaks this line)
    - "line": string (the dialogue text)

Include EVERY line of dialogue with character attribution. A scene boundary occurs when \
the location or character group changes significantly."""

SUMMARY_SCHEMA = """\
You are given the scene-by-scene analysis of a full episode. Produce a brief JSON object:

- "main_characters": array of strings — characters who appear significantly
- "episode_summary": string — 2-3 sentence overview of the episode's plots

Output ONLY this JSON object."""

THEME_SYSTEM = """\
You are a TV analyst. Given a scene description and dialogue from a classic sitcom, \
output a JSON object with:
- "summary": string (2-4 sentences about what happens and why it's funny/interesting)
- "themes": array of strings (broader themes: humor, economics, philosophy, psychology, \
social-dynamics, religion, culture, war, ethics, workplace-politics, dating, family, identity, etc.)
- "clip_potential": integer 1-5 (5 = iconic/viral moment, 1 = pure setup)
- "clip_notes": string (if clip_potential >= 3, explain what makes it clipable, else empty)

Output ONLY this JSON object."""

# ---------------------------------------------------------------------------
# Script parsing (deterministic, no LLM)
# ---------------------------------------------------------------------------

def _parse_script(script_text: str) -> list[dict[str, Any]]:
    """Parse a script.txt into scenes with character-attributed dialogue.

    Handles two common formats:
      Format A (e.g. S08E06): "New scene. Location description. Character: dialogue"
      Format B (e.g. S08E13): "[Location] Stage direction. CHARACTER: dialogue"
    """
    has_brackets = bool(re.search(r"\[[\w\s']+\]", script_text))

    if has_brackets:
        return _parse_script_bracket(script_text)
    return _parse_script_narrative(script_text)


def _extract_dialogue(text: str) -> tuple[list[dict[str, str]], set[str]]:
    """Extract character-attributed dialogue from a block of script text."""
    dialogue_lines: list[dict[str, str]] = []
    characters: set[str] = set()

    pattern = re.compile(
        r"(?<![a-z])"
        r"([A-Z][A-Za-z]+(?:\s(?:O\.C\.|[A-Z][A-Za-z]+))?)"
        r"\s*(?:\([^)]*\))?\s*:\s*"
        r"(.+?)(?="
        r"\s+[A-Z][A-Za-z]+(?:\s(?:O\.C\.|[A-Z][A-Za-z]+))?\s*(?:\([^)]*\))?\s*:"
        r"|$)",
        re.DOTALL,
    )

    for match in pattern.finditer(text):
        character = match.group(1).strip()
        if character.upper() in ("O.C.", "INT", "EXT"):
            continue
        line_text = re.sub(r"\s+", " ", match.group(2).strip())
        if line_text:
            char_title = character.title()
            dialogue_lines.append({"character": char_title, "line": line_text})
            characters.add(char_title)

    return dialogue_lines, characters


def _parse_script_bracket(script_text: str) -> list[dict[str, Any]]:
    """Parse bracket-format scripts: [Location] ... CHARACTER: dialogue"""
    parts = re.split(r"(?=\[[\w\s',.&]+\])", script_text)

    scenes: list[dict[str, Any]] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue

        loc_match = re.match(r"\[([^\]]+)\]", part)
        if not loc_match:
            continue
        location = loc_match.group(1).strip()

        # Skip non-scene markers like [Insert], [END], credits
        if location.upper() in ("INSERT", "END"):
            continue
        if "transcribed" in part.lower()[:100]:
            continue

        dialogue_lines, characters = _extract_dialogue(part)
        if not dialogue_lines:
            continue

        scenes.append({
            "scene_number": len(scenes) + 1,
            "location": location,
            "characters": sorted(characters),
            "dialogue": dialogue_lines,
        })

    return scenes


def _parse_script_narrative(script_text: str) -> list[dict[str, Any]]:
    """Parse narrative-format scripts: New scene. Location. Character: dialogue"""
    raw_scenes = re.split(r"\n\n(?=(?:New scene|First scene|Cut to)\b)", script_text, flags=re.IGNORECASE)

    scenes: list[dict[str, Any]] = []
    for raw in raw_scenes:
        raw = raw.strip()
        if not raw:
            continue

        location_match = re.match(
            r"(?:New scene|First scene|Cut to)\b[.:]?\s*(.*?)(?=[A-Z][a-z]+\s*(?:\([^)]*\))?\s*:)",
            raw,
            re.IGNORECASE | re.DOTALL,
        )
        location = location_match.group(1).strip().rstrip(".") if location_match else "Unknown"

        dialogue_lines, characters = _extract_dialogue(raw)
        if not dialogue_lines:
            continue

        scenes.append({
            "scene_number": len(scenes) + 1,
            "location": location,
            "characters": sorted(characters),
            "dialogue": dialogue_lines,
        })

    return scenes


def _normalize(text: str) -> str:
    """Normalize text for fuzzy matching."""
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s]", "", text)
    return re.sub(r"\s+", " ", text)


def _extract_core_dialogue(line: str) -> str:
    """Strip stage directions from a dialogue line, keeping only spoken words."""
    cleaned = re.sub(r"\([^)]*\)", "", line)
    cleaned = re.sub(
        r"\b[A-Z][a-z]+ (?:walks|enters|exits|looks|runs|opens|closes|picks|puts|sits|"
        r"stands|gets|turns|comes|goes|grabs|reaches|takes|hands|drops|slams|"
        r"stares|waves|points|nods|shakes|pulls|pushes|throws|catches|leaves|"
        r"smiles|laughs|is |bounces|removes|appears|advances|leans|breaks|"
        r"spots|delivers|continues|approaches|raises|wipes|stops)\b.*?(?=[.!?](?:\s|$)|$)",
        "",
        cleaned,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if len(cleaned) > 5 else line


def _align_script_to_srt(
    script_scenes: list[dict[str, Any]],
    srt_lines: list[SubtitleLine],
) -> tuple[list[dict[str, Any]], float]:
    """Align script dialogue to SRT timestamps using fuzzy matching.

    Returns (scenes, confidence) where confidence is 0.0-1.0 indicating
    how well the SRT matches the script.
    """
    srt_norms = [_normalize(line.text) for line in srt_lines]
    total_lines = 0
    matched_lines = 0
    srt_idx = 0

    for scene in script_scenes:
        first_ts = None
        last_ts = None

        for d_line in scene["dialogue"]:
            total_lines += 1
            core = _extract_core_dialogue(d_line["line"])
            script_norm = _normalize(core)
            if len(script_norm) < 3:
                continue

            best_score = 0.0
            best_j = -1
            search_start = max(0, srt_idx - 10)
            search_end = min(len(srt_lines), srt_idx + 80)

            for j in range(search_start, search_end):
                srt_norm = srt_norms[j]
                if not srt_norm:
                    continue

                if srt_norm in script_norm or script_norm[:25] in srt_norm:
                    score = 0.95
                else:
                    compare_len = min(50, len(script_norm), len(srt_norm))
                    if compare_len < 5:
                        continue
                    score = SequenceMatcher(
                        None, script_norm[:compare_len], srt_norm[:compare_len]
                    ).ratio()

                # Prefer forward matches to avoid going backwards
                if j >= srt_idx and score > 0.55:
                    score += 0.05

                if score > best_score:
                    best_score = score
                    best_j = j

            if best_score >= 0.6 and best_j >= 0:
                ts = srt_lines[best_j].start.split(",")[0]
                d_line["ts"] = ts
                srt_idx = best_j + 1
                matched_lines += 1

                if first_ts is None:
                    first_ts = ts
                last_ts = srt_lines[best_j].end.split(",")[0]

        scene["timestamp_start"] = first_ts or "00:00:00"
        scene["timestamp_end"] = last_ts or scene.get("timestamp_start", "00:00:00")

    confidence = matched_lines / max(total_lines, 1)
    return script_scenes, confidence


# ---------------------------------------------------------------------------
# LLM thematic enrichment
# ---------------------------------------------------------------------------

def _enrich_scenes_with_themes(
    scenes: list[dict[str, Any]],
    episode: EpisodeIndex,
    api_key: str,
    model: str,
) -> list[dict[str, Any]]:
    """Use LLM to add summaries, themes, and clip_potential to pre-parsed scenes."""
    batch_size = 5
    for i in range(0, len(scenes), batch_size):
        batch = scenes[i:i + batch_size]
        if i > 0:
            time.sleep(2)

        scene_descriptions = []
        for s in batch:
            dialogue_text = "\n".join(
                f"  {d['character']}: {d['line']}" for d in s.get("dialogue", [])[:15]
            )
            scene_descriptions.append(
                f"Scene {s['scene_number']}: {s.get('location', '?')} "
                f"({s.get('timestamp_start', '?')} - {s.get('timestamp_end', '?')})\n"
                f"Characters: {', '.join(s.get('characters', []))}\n"
                f"Dialogue:\n{dialogue_text}"
            )

        prompt = (
            f"Analyze each scene from {episode.episode} \"{episode.episode_title}\" "
            f"and output a JSON array with one object per scene.\n\n"
            + "\n\n---\n\n".join(scene_descriptions)
        )

        try:
            result = generate_json(
                api_key=api_key,
                model=model,
                system_instruction=THEME_SYSTEM,
                user_prompt=prompt,
                temperature=0.3,
                max_output_tokens=4000,
            )

            enrichments = result if isinstance(result, list) else [result]
            for j, enrichment in enumerate(enrichments):
                if i + j < len(scenes) and isinstance(enrichment, dict):
                    scenes[i + j]["summary"] = enrichment.get("summary", "")
                    scenes[i + j]["themes"] = enrichment.get("themes", [])
                    scenes[i + j]["clip_potential"] = enrichment.get("clip_potential", 1)
                    scenes[i + j]["clip_notes"] = enrichment.get("clip_notes", "")
        except Exception as e:
            logger.warning("theme_enrichment_failed", batch_start=i, error=str(e))

    return scenes


# ---------------------------------------------------------------------------
# Cache / persistence
# ---------------------------------------------------------------------------

def _find_script_path(episode: EpisodeIndex) -> str | None:
    for base in [episode.subtitle_path, episode.video_path]:
        if base:
            candidate = Path(base).with_suffix(".script.txt")
            if candidate.exists():
                return str(candidate)
    return None


def _analysis_cache_path(episode: EpisodeIndex) -> Path:
    if episode.subtitle_path:
        return Path(episode.subtitle_path).with_suffix(".analysis.json")
    return Path(episode.video_path).with_suffix(".analysis.json")


def _cache_is_fresh(episode: EpisodeIndex) -> bool:
    cache = _analysis_cache_path(episode)
    if not cache.exists():
        return False
    cache_mtime = os.path.getmtime(cache)
    if episode.subtitle_path and os.path.exists(episode.subtitle_path):
        if os.path.getmtime(episode.subtitle_path) > cache_mtime:
            return False
    script_path = _find_script_path(episode)
    if script_path and os.path.getmtime(script_path) > cache_mtime:
        return False
    return True


def load_cached_analysis(episode: EpisodeIndex) -> dict[str, Any] | None:
    cache = _analysis_cache_path(episode)
    if not cache.exists():
        return None
    try:
        with open(cache) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("analysis_cache_read_error", episode=episode.episode, error=str(e))
        return None


def save_analysis(episode: EpisodeIndex, analysis: dict[str, Any]) -> Path:
    cache = _analysis_cache_path(episode)
    with open(cache, "w") as f:
        json.dump(analysis, f, indent=2, ensure_ascii=False)
    logger.info("analysis_saved", episode=episode.episode, path=str(cache))
    return cache


# ---------------------------------------------------------------------------
# LLM-only fallback (no script available)
# ---------------------------------------------------------------------------

def _chunk_lines(lines: list, chunk_size: int = 100) -> list[list]:
    return [lines[i:i + chunk_size] for i in range(0, len(lines), chunk_size)]


def _build_chunk_prompt(episode: EpisodeIndex, chunk: list, chunk_idx: int, total_chunks: int) -> str:
    parts = [CHUNK_SCHEMA]
    parts.append(f"\n\nEPISODE: {episode.episode} — \"{episode.episode_title}\"")
    parts.append(f"Segment {chunk_idx + 1} of {total_chunks}")
    parts.append(f"\nSubtitle lines {chunk[0].index}-{chunk[-1].index} of {len(episode.lines)} total")
    parts.append("\n\nSUBTITLE DATA FOR THIS SEGMENT:\n")
    for line in chunk:
        ts = line.start.split(",")[0]
        parts.append(f"[{ts}] {line.text}")
    return "\n".join(parts)


def _merge_continuation_scenes(all_scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(all_scenes) < 2:
        return all_scenes
    merged: list[dict[str, Any]] = [all_scenes[0]]
    for scene in all_scenes[1:]:
        prev = merged[-1]
        same_location = scene.get("location", "").lower() == prev.get("location", "").lower()
        same_chars = set(scene.get("characters", [])) == set(prev.get("characters", []))
        if same_location and same_chars:
            prev["timestamp_end"] = scene["timestamp_end"]
            prev["summary"] = prev.get("summary", "") + " " + scene.get("summary", "")
            prev["dialogue"] = prev.get("dialogue", []) + scene.get("dialogue", [])
            prev["themes"] = list(set(prev.get("themes", []) + scene.get("themes", [])))
            prev["clip_potential"] = max(prev.get("clip_potential", 1), scene.get("clip_potential", 1))
            if scene.get("clip_notes") and not prev.get("clip_notes"):
                prev["clip_notes"] = scene["clip_notes"]
        else:
            merged.append(scene)
    for i, scene in enumerate(merged, 1):
        scene["scene_number"] = i
    return merged


def _analyze_episode_llm_only(
    episode: EpisodeIndex,
    api_key: str,
    model: str,
) -> dict[str, Any]:
    """Fallback: LLM-based analysis when no script file is available."""
    chunks = _chunk_lines(episode.lines, chunk_size=100)
    logger.info(
        "analysis_starting_llm_only",
        episode=episode.episode,
        subtitle_lines=len(episode.lines),
        chunks=len(chunks),
    )

    all_scenes: list[dict[str, Any]] = []
    for i, chunk in enumerate(chunks):
        if i > 0:
            time.sleep(3)
        prompt = _build_chunk_prompt(episode, chunk, i, len(chunks))
        logger.info("analysis_chunk", episode=episode.episode, chunk=i + 1, total=len(chunks))
        result = generate_json(
            api_key=api_key, model=model,
            system_instruction=ANALYSIS_SYSTEM_NO_SCRIPT,
            user_prompt=prompt, temperature=0.3, max_output_tokens=8000,
        )
        if isinstance(result, dict):
            all_scenes.extend(result.get("scenes", []))
        elif isinstance(result, list):
            all_scenes.extend(result)

    return _merge_continuation_scenes(all_scenes)


# ---------------------------------------------------------------------------
# Main entry points
# ---------------------------------------------------------------------------

def analyze_episode(
    episode: EpisodeIndex,
    api_key: str,
    model: str,
    force: bool = False,
) -> dict[str, Any]:
    """Run deep analysis on an episode. Uses script for attribution when available."""
    if not force and _cache_is_fresh(episode):
        cached = load_cached_analysis(episode)
        if cached:
            logger.info("analysis_cache_hit", episode=episode.episode)
            return cached

    if not episode.lines:
        logger.warning("analysis_skip_no_subtitles", episode=episode.episode)
        return {"episode": episode.episode, "title": episode.episode_title, "scenes": []}

    script_path = _find_script_path(episode)
    if script_path:
        script_text = open(script_path).read()
        logger.info("script_loaded", episode=episode.episode, chars=len(script_text))

        scenes = _parse_script(script_text)
        logger.info("script_parsed", episode=episode.episode, scenes=len(scenes),
                     dialogue_lines=sum(len(s["dialogue"]) for s in scenes))

        scenes, alignment_confidence = _align_script_to_srt(scenes, episode.lines)
        logger.info("srt_aligned", episode=episode.episode,
                     confidence=f"{alignment_confidence:.1%}",
                     matched=f"{int(alignment_confidence * sum(len(s['dialogue']) for s in scenes))}/{sum(len(s['dialogue']) for s in scenes)}")

        if alignment_confidence < 0.2:
            logger.warning(
                "srt_mismatch_detected", episode=episode.episode,
                confidence=f"{alignment_confidence:.1%}",
                hint="SRT file may be for a different episode than the script",
            )

        scenes = _enrich_scenes_with_themes(scenes, episode, api_key, model)
    else:
        logger.info("no_script_available", episode=episode.episode)
        scenes = _analyze_episode_llm_only(episode, api_key, model)

    # Generate episode summary
    summary_prompt = SUMMARY_SCHEMA + f"\n\nEPISODE: {episode.episode} — \"{episode.episode_title}\"\n\nSCENES:\n"
    for s in scenes:
        summary_prompt += f"- Scene {s.get('scene_number')}: {s.get('location', '?')} — {s.get('summary', '')}\n"

    try:
        summary_result = generate_json(
            api_key=api_key, model=model,
            system_instruction="You summarize TV episodes. Output valid JSON only.",
            user_prompt=summary_prompt, temperature=0.3, max_output_tokens=1000,
        )
    except Exception:
        summary_result = {}

    analysis: dict[str, Any] = {
        "episode": episode.episode,
        "title": episode.episode_title,
        "main_characters": summary_result.get("main_characters", []) if isinstance(summary_result, dict) else [],
        "episode_summary": summary_result.get("episode_summary", "") if isinstance(summary_result, dict) else "",
        "scenes": scenes,
    }

    dialogue_count = sum(len(s.get("dialogue", [])) for s in scenes)
    logger.info("analysis_complete", episode=episode.episode, scenes=len(scenes), dialogue_lines=dialogue_count)

    save_analysis(episode, analysis)
    return analysis


def analyze_all(
    episodes: list[EpisodeIndex],
    api_key: str,
    model: str,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for ep in episodes:
        try:
            results[ep.episode] = analyze_episode(ep, api_key, model, force=force)
        except Exception as e:
            logger.error("analysis_failed", episode=ep.episode, error=str(e))
    return results


def get_attributed_dialogue(
    analysis: dict[str, Any],
    start_ts: str,
    end_ts: str,
) -> list[dict[str, str]]:
    """Get character-attributed dialogue lines for a timestamp range."""
    def _to_secs(ts: str) -> float:
        ts = ts.replace(",", ".").split(".")[0]
        parts = ts.split(":")
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        return float(parts[0])

    start_s = _to_secs(start_ts)
    end_s = _to_secs(end_ts)
    result: list[dict[str, str]] = []

    for scene in analysis.get("scenes", []):
        scene_start = _to_secs(scene.get("timestamp_start", "99:99:99"))
        scene_end = _to_secs(scene.get("timestamp_end", "00:00:00"))
        if scene_end < start_s or scene_start > end_s:
            continue
        for d in scene.get("dialogue", []):
            d_ts = _to_secs(d.get("timestamp", d.get("ts", "00:00:00")))
            if start_s - 2 <= d_ts <= end_s + 2:
                result.append({"character": d.get("character", "?"), "line": d.get("line", "")})

    return result


def build_rich_media_context(
    episodes: list[EpisodeIndex],
    analyses: dict[str, dict[str, Any]],
    max_chars: int = 40000,
) -> str:
    """Build LLM-ready context from episode analyses with character-attributed dialogue."""
    if not analyses:
        return "No episode analyses available."

    parts = [f"AVAILABLE EPISODES ({len(analyses)} analyzed):\n"]
    chars_per_ep = max_chars // max(len(analyses), 1)

    for ep in episodes:
        analysis = analyses.get(ep.episode)
        if not analysis:
            continue

        parts.append(f"\n{'='*60}")
        parts.append(f"EPISODE {ep.episode}: \"{analysis.get('title', ep.episode_title)}\"")
        parts.append(f"Summary: {analysis.get('episode_summary', 'N/A')}")
        parts.append(f"Main characters: {', '.join(analysis.get('main_characters', []))}")
        parts.append(f"Video: {os.path.basename(ep.video_path)}")

        chars_used = 0
        for scene in analysis.get("scenes", []):
            scene_header = (
                f"\n  SCENE {scene['scene_number']}: {scene.get('location', 'Unknown')} "
                f"({scene['timestamp_start']} - {scene['timestamp_end']})"
            )
            scene_chars = f"\n  Characters: {', '.join(scene.get('characters', []))}"
            scene_summary = f"\n  {scene.get('summary', '')}"
            scene_themes = f"\n  Themes: {', '.join(scene.get('themes', []))}"
            clip_info = ""
            if scene.get("clip_potential", 0) >= 3:
                clip_info = f"\n  Clip potential: {scene['clip_potential']}/5 — {scene.get('clip_notes', '')}"

            dialogue_lines = []
            for d in scene.get("dialogue", []):
                dialogue_lines.append(f"    {d['character'].upper()}: \"{d['line']}\"")
            dialogue_block = "\n".join(dialogue_lines)

            scene_text = f"{scene_header}{scene_chars}{scene_summary}{scene_themes}{clip_info}\n  Dialogue:\n{dialogue_block}"

            if chars_used + len(scene_text) > chars_per_ep:
                parts.append("\n  ... (more scenes available)")
                break

            parts.append(scene_text)
            chars_used += len(scene_text)

    return "\n".join(parts)
