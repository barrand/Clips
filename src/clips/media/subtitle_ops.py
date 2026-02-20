"""Subtitle operations: parse SRT files into searchable dialogue index."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import pysubs2
import structlog

logger = structlog.get_logger()

EPISODE_TITLES = {
    "S08E06": "The Fatigues",
    "S08E13": "The Comeback",
}

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".webm"}


@dataclass
class SubtitleLine:
    episode: str
    episode_title: str
    index: int
    start: str  # HH:MM:SS,mmm
    end: str
    text: str


@dataclass
class EpisodeIndex:
    episode: str
    episode_title: str
    video_path: str
    subtitle_path: str | None
    lines: list[SubtitleLine] = field(default_factory=list)
    full_text: str = ""


def ms_to_timestamp(ms: int) -> str:
    hours = ms // 3_600_000
    ms %= 3_600_000
    minutes = ms // 60_000
    ms %= 60_000
    seconds = ms // 1_000
    millis = ms % 1_000
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def ms_to_short(ms: int) -> str:
    hours = ms // 3_600_000
    ms %= 3_600_000
    minutes = ms // 60_000
    ms %= 60_000
    seconds = ms // 1_000
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def parse_episode_code(filename: str) -> str | None:
    match = re.match(r"(S\d{2}E\d{2})", filename, re.IGNORECASE)
    return match.group(1).upper() if match else None


def load_subtitle_file(srt_path: str, episode: str) -> list[SubtitleLine]:
    title = EPISODE_TITLES.get(episode, "Unknown")
    subs = pysubs2.load(srt_path)
    lines = []
    for i, event in enumerate(subs):
        if event.is_comment:
            continue
        text = event.plaintext.strip()
        if not text:
            continue
        lines.append(SubtitleLine(
            episode=episode,
            episode_title=title,
            index=i,
            start=ms_to_timestamp(event.start),
            end=ms_to_timestamp(event.end),
            text=text,
        ))
    return lines


def scan_media_library(library_path: str) -> list[EpisodeIndex]:
    """Scan media library and build episode index with subtitles."""
    episodes: list[EpisodeIndex] = []
    library = Path(library_path)

    if not library.exists():
        logger.warning("media_library_not_found", path=library_path)
        return episodes

    for show_dir in sorted(library.iterdir()):
        if not show_dir.is_dir():
            continue

        video_files = {}
        srt_files = {}

        for f in sorted(show_dir.iterdir()):
            ep_code = parse_episode_code(f.name)
            if not ep_code:
                continue
            if f.suffix.lower() in VIDEO_EXTENSIONS:
                video_files[ep_code] = str(f)
            elif f.suffix.lower() == ".srt":
                srt_files[ep_code] = str(f)

        for ep_code, video_path in video_files.items():
            srt_path = srt_files.get(ep_code)
            title = EPISODE_TITLES.get(ep_code, "Unknown")

            lines = []
            full_text = ""
            if srt_path:
                try:
                    lines = load_subtitle_file(srt_path, ep_code)
                    full_text = " ".join(line.text for line in lines)
                except Exception as e:
                    logger.error("subtitle_parse_error", path=srt_path, error=str(e))

            episodes.append(EpisodeIndex(
                episode=ep_code,
                episode_title=title,
                video_path=video_path,
                subtitle_path=srt_path,
                lines=lines,
                full_text=full_text,
            ))

            logger.info(
                "episode_indexed",
                episode=ep_code,
                title=title,
                subtitle_lines=len(lines),
                has_srt=srt_path is not None,
            )

    return episodes


def get_dialogue_for_range(
    episodes: list[EpisodeIndex],
    episode_code: str,
    start_ts: str,
    end_ts: str,
) -> list[str]:
    """Return dialogue lines from an episode between two timestamps.

    Timestamps can be 'HH:MM:SS' or 'HH:MM:SS,mmm'.
    """
    ep = None
    code_upper = episode_code.upper()
    for e in episodes:
        if e.episode.upper() == code_upper:
            ep = e
            break
    if not ep or not ep.lines:
        return []

    def _to_ms(ts: str) -> int:
        ts = ts.replace(",", ".")
        parts = ts.split(":")
        if len(parts) == 3:
            return int(float(parts[0]) * 3_600_000 + float(parts[1]) * 60_000 + float(parts[2]) * 1_000)
        if len(parts) == 2:
            return int(float(parts[0]) * 60_000 + float(parts[1]) * 1_000)
        return int(float(parts[0]) * 1_000)

    start_ms = _to_ms(start_ts)
    end_ms = _to_ms(end_ts)

    result: list[str] = []
    for line in ep.lines:
        line_start = _to_ms(line.start)
        line_end = _to_ms(line.end)
        if line_end <= start_ms or line_start >= end_ms:
            continue
        text = line.text.strip()
        if text and text not in result:
            result.append(text)
    return result


def build_media_context(episodes: list[EpisodeIndex], max_dialogue_chars: int = 20000) -> str:
    """Build a text summary for LLM prompts, including real dialogue excerpts."""
    if not episodes:
        return "No episodes available in media library."

    parts = [f"AVAILABLE EPISODES ({len(episodes)} total):\n"]

    for ep in episodes:
        parts.append(f"\n--- {ep.episode}: \"{ep.episode_title}\" ---")
        parts.append(f"Video: {os.path.basename(ep.video_path)}")

        if ep.lines:
            parts.append(f"Subtitle lines: {len(ep.lines)}")
            parts.append(f"Duration: {ep.lines[0].start} to {ep.lines[-1].end}")
            parts.append("\nKEY DIALOGUE EXCERPTS:")

            chars_used = 0
            per_ep_limit = max_dialogue_chars // max(len(episodes), 1)

            for line in ep.lines:
                entry = f"  [{line.start.split(',')[0]}] {line.text}"
                if chars_used + len(entry) > per_ep_limit:
                    parts.append("  ... (more dialogue available)")
                    break
                parts.append(entry)
                chars_used += len(entry)
        else:
            parts.append("(no subtitle data available)")

    return "\n".join(parts)
