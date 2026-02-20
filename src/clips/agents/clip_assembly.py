"""ClipAssemblyAgent: assembles approved edit plans into TikTok-ready video clips."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pysubs2
import structlog
from sqlalchemy.orm import Session

from clips.db.models import ContentItem, ContentStatus
from clips.media.subtitle_ops import get_dialogue_for_range, scan_media_library, EpisodeIndex
from clips.media.video_ops import (
    add_shot_overlay,
    add_text_overlay,
    burn_subtitles,
    concatenate_clips,
    cut_segment,
    make_vertical,
    probe_duration,
)
from clips.orchestrator.state_machine import transition

logger = structlog.get_logger()


def _ts_to_seconds(ts: str) -> float:
    """Parse 'HH:MM:SS' or 'HH:MM:SS.mmm' to seconds."""
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def _extract_subtitle_segment(
    srt_path: str,
    start_ts: str,
    end_ts: str,
    output_srt_path: str,
) -> str | None:
    """Extract a time-shifted subtitle segment from an SRT file."""
    try:
        subs = pysubs2.load(srt_path)
    except Exception as e:
        logger.warning("srt_load_failed", path=srt_path, error=str(e))
        return None

    start_ms = int(_ts_to_seconds(start_ts) * 1000)
    end_ms = int(_ts_to_seconds(end_ts) * 1000)

    segment = pysubs2.SSAFile()
    segment.info = subs.info.copy()
    segment.styles = subs.styles.copy()

    for event in subs:
        if event.is_comment:
            continue
        if event.end <= start_ms or event.start >= end_ms:
            continue
        new_event = event.copy()
        new_event.start = max(0, new_event.start - start_ms)
        new_event.end = min(end_ms - start_ms, new_event.end - start_ms)
        if new_event.end > new_event.start:
            segment.events.append(new_event)

    if not segment.events:
        return None

    segment.save(output_srt_path, format_="srt")
    return output_srt_path


def _snap_to_subtitles(
    episode: EpisodeIndex,
    start_ts: str,
    end_ts: str,
    pad_before: float = 0.15,
    pad_after: float = 0.3,
) -> tuple[str, str]:
    """Expand cut boundaries so every overlapping subtitle line is fully included.

    The LLM often picks timestamps that land mid-line, causing dialogue to get
    chopped.  This finds all subtitle events that overlap with the requested
    range, then widens the range to the earliest start / latest end of those
    events.

    Padding is capped so it never extends into the previous/next subtitle event
    outside the intended range (avoids picking up unrelated dialogue).

    Returns (adjusted_start, adjusted_end) in HH:MM:SS.mmm format.
    """
    if not episode.subtitle_path:
        return start_ts, end_ts

    try:
        subs = pysubs2.load(episode.subtitle_path)
    except Exception:
        return start_ts, end_ts

    req_start_ms = int(_ts_to_seconds(start_ts) * 1000)
    req_end_ms = int(_ts_to_seconds(end_ts) * 1000)

    overlapping: list[pysubs2.SSAEvent] = []
    for event in subs:
        if event.is_comment or not event.plaintext.strip():
            continue
        if event.end <= req_start_ms or event.start >= req_end_ms:
            continue
        overlapping.append(event)

    if not overlapping:
        return start_ts, end_ts

    earliest_ms = min(e.start for e in overlapping)
    latest_ms = max(e.end for e in overlapping)

    # Find the nearest subtitle BEFORE our range to cap backward padding
    prev_end_ms = 0
    next_start_ms = None
    for event in subs:
        if event.is_comment or not event.plaintext.strip():
            continue
        if event.end <= earliest_ms:
            prev_end_ms = max(prev_end_ms, event.end)
        if event.start >= latest_ms:
            if next_start_ms is None or event.start < next_start_ms:
                next_start_ms = event.start

    desired_pad_before = int(pad_before * 1000)
    desired_pad_after = int(pad_after * 1000)

    # Cap padding so we don't bleed into adjacent subtitle events
    max_pad_before = earliest_ms - prev_end_ms if prev_end_ms else desired_pad_before
    max_pad_after = (next_start_ms - latest_ms) if next_start_ms else desired_pad_after

    actual_pad_before = min(desired_pad_before, max(0, max_pad_before))
    actual_pad_after = min(desired_pad_after, max(0, max_pad_after))

    snapped_start = max(0, earliest_ms - actual_pad_before)
    snapped_end = latest_ms + actual_pad_after

    def _ms_to_ts(ms: int) -> str:
        h = ms // 3_600_000
        ms %= 3_600_000
        m = ms // 60_000
        ms %= 60_000
        s = ms // 1_000
        frac = ms % 1_000
        return f"{h:02d}:{m:02d}:{s:02d}.{frac:03d}"

    new_start = _ms_to_ts(snapped_start)
    new_end = _ms_to_ts(snapped_end)

    if snapped_start != req_start_ms or snapped_end != req_end_ms:
        logger.debug(
            "timestamps_snapped",
            original_start=start_ts,
            original_end=end_ts,
            snapped_start=new_start,
            snapped_end=new_end,
        )

    return new_start, new_end


def _find_episode(
    episodes: list[EpisodeIndex],
    episode_code: str,
) -> EpisodeIndex | None:
    code_upper = episode_code.upper()
    for ep in episodes:
        if ep.episode.upper() == code_upper:
            return ep
    return None


def _write_script_file(
    item: ContentItem,
    episodes: list[EpisodeIndex],
    output_dir: str,
) -> str | None:
    """Write a human-readable script with character attribution alongside the clip video."""
    from clips.agents.episode_analyzer import get_attributed_dialogue, load_cached_analysis

    analyses: dict[str, dict] = {}
    for ep in episodes:
        cached = load_cached_analysis(ep)
        if cached:
            analyses[ep.episode.upper()] = cached

    dest = os.path.join(output_dir, f"clip_{item.id}_script.txt")
    try:
        shots = _merge_overlapping_shots(
            json.loads(item.script_shot_list) if item.script_shot_list else []
        )
    except json.JSONDecodeError:
        shots = []

    lines: list[str] = []
    lines.append(item.idea_title or "Untitled")
    lines.append(item.idea_concept or "")
    lines.append("")
    lines.append(f'[TITLE CARD]  "{item.script_hook or item.idea_title}"')
    lines.append("")

    for shot in shots:
        shot_num = shot.get("shot_number", "?")
        ep_code = shot.get("episode", "")
        ep_title = shot.get("episode_title", "")
        ts_start = shot.get("timestamp_start", "")
        ts_end = shot.get("timestamp_end", "")
        description = shot.get("description", "")
        overlay = shot.get("text_overlay", "")

        header = f"SCENE {shot_num}"
        if ep_title:
            header += f'  "{ep_title}"'
        lines.append(header)

        if description:
            lines.append(description)

        analysis = analyses.get(ep_code.upper())
        if analysis:
            attributed = get_attributed_dialogue(analysis, ts_start, ts_end)
            if attributed:
                lines.append("")
                for d in attributed[:12]:
                    lines.append(f'  {d["character"].upper()}: "{d["line"]}"')
        else:
            dialogue = get_dialogue_for_range(episodes, ep_code, ts_start, ts_end)
            if dialogue:
                lines.append("")
                for d in dialogue[:12]:
                    lines.append(f'  "{d}"')

        if overlay:
            lines.append(f"\n  [on screen: {overlay}]")

        lines.append("")

    lines.append("---")
    if item.script_caption:
        lines.append(f"Caption: {item.script_caption}")
    if item.script_hashtags:
        lines.append(f"Tags: {item.script_hashtags}")

    os.makedirs(output_dir, exist_ok=True)
    with open(dest, "w") as f:
        f.write("\n".join(lines))

    logger.info("script_file_written", content_id=item.id, path=dest)
    return dest


def _merge_overlapping_shots(shot_list: list[dict]) -> list[dict]:
    """Merge consecutive shots from the same episode with overlapping timestamps."""
    if len(shot_list) < 2:
        return shot_list

    merged: list[dict] = [shot_list[0].copy()]

    for shot in shot_list[1:]:
        prev = merged[-1]
        same_ep = shot.get("episode", "").upper() == prev.get("episode", "").upper()

        if same_ep and prev.get("timestamp_end") and shot.get("timestamp_start"):
            prev_end = _ts_to_seconds(prev["timestamp_end"])
            cur_start = _ts_to_seconds(shot["timestamp_start"])

            if cur_start < prev_end + 1.0:
                prev["timestamp_end"] = shot["timestamp_end"]
                prev["description"] = (
                    prev.get("description", "") + " / " + shot.get("description", "")
                )
                if shot.get("text_overlay") and not prev.get("text_overlay"):
                    prev["text_overlay"] = shot["text_overlay"]
                logger.info(
                    "shots_merged",
                    shot_a=prev.get("shot_number"),
                    shot_b=shot.get("shot_number"),
                    new_end=shot["timestamp_end"],
                )
                continue

        new_shot = shot.copy()
        new_shot["shot_number"] = len(merged) + 1
        merged.append(new_shot)

    return merged


def assemble_clip(
    item: ContentItem,
    episodes: list[EpisodeIndex],
    output_dir: str,
) -> str:
    """Assemble a single content item into a final TikTok-ready MP4.

    Returns path to the final rendered video.
    """
    shot_list = _merge_overlapping_shots(json.loads(item.script_shot_list))
    title_card = item.script_hook or item.idea_title
    content_id = item.id

    work_dir = tempfile.mkdtemp(prefix=f"clips_{content_id}_")
    processed_shots: list[str] = []

    try:
        for shot in shot_list:
            shot_num = shot.get("shot_number", len(processed_shots) + 1)
            ep_code = shot.get("episode", "")
            ts_start = shot.get("timestamp_start", "")
            ts_end = shot.get("timestamp_end", "")
            overlay_text = shot.get("text_overlay", "")

            if not ep_code or not ts_start or not ts_end:
                logger.warning(
                    "shot_missing_fields",
                    content_id=content_id,
                    shot_number=shot_num,
                )
                continue

            duration = _ts_to_seconds(ts_end) - _ts_to_seconds(ts_start)
            if duration < 1.0:
                logger.warning(
                    "shot_too_short",
                    content_id=content_id,
                    shot_number=shot_num,
                    duration=duration,
                    start=ts_start,
                    end=ts_end,
                )
                continue

            episode = _find_episode(episodes, ep_code)
            if not episode:
                logger.warning(
                    "episode_not_found",
                    content_id=content_id,
                    episode=ep_code,
                )
                continue

            ts_start, ts_end = _snap_to_subtitles(episode, ts_start, ts_end)

            raw_cut = os.path.join(work_dir, f"shot_{shot_num:02d}_raw.mp4")
            cut_segment(episode.video_path, ts_start, ts_end, raw_cut)

            if not os.path.exists(raw_cut) or os.path.getsize(raw_cut) < 1000:
                logger.warning("cut_segment_empty", shot_number=shot_num)
                continue

            expected_dur = _ts_to_seconds(ts_end) - _ts_to_seconds(ts_start)
            try:
                actual_dur = probe_duration(raw_cut)
                if actual_dur < expected_dur * 0.7:
                    logger.warning(
                        "cut_duration_mismatch",
                        content_id=content_id,
                        shot_number=shot_num,
                        expected=f"{expected_dur:.1f}s",
                        actual=f"{actual_dur:.1f}s",
                        episode=ep_code,
                        hint="source file may be corrupt at this timestamp",
                    )
            except Exception:
                pass

            current = raw_cut

            if episode.subtitle_path:
                seg_srt = os.path.join(work_dir, f"shot_{shot_num:02d}.srt")
                srt_out = _extract_subtitle_segment(
                    episode.subtitle_path, ts_start, ts_end, seg_srt,
                )
                if srt_out:
                    subbed = os.path.join(work_dir, f"shot_{shot_num:02d}_subbed.mp4")
                    result = burn_subtitles(current, srt_out, subbed)
                    current = result

            vertical = os.path.join(work_dir, f"shot_{shot_num:02d}_vert.mp4")
            make_vertical(current, vertical)
            current = vertical

            if overlay_text:
                overlaid = os.path.join(work_dir, f"shot_{shot_num:02d}_overlay.mp4")
                result = add_shot_overlay(current, overlaid, overlay_text)
                current = result

            processed_shots.append(current)

        if not processed_shots:
            raise RuntimeError(f"No shots could be assembled for content #{content_id}")

        concat_path = os.path.join(work_dir, "concat.mp4")
        concatenate_clips(processed_shots, concat_path)

        final_path = os.path.join(work_dir, "final.mp4")
        final_path = add_text_overlay(concat_path, final_path, title_card, duration=3.0)

        os.makedirs(output_dir, exist_ok=True)
        dest = os.path.join(output_dir, f"clip_{content_id}.mp4")
        shutil.move(final_path, dest)

        _write_script_file(item, episodes, output_dir)

        logger.info(
            "clip_assembled",
            content_id=content_id,
            shots=len(processed_shots),
            output=dest,
        )
        return dest

    finally:
        for f in Path(work_dir).glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            os.rmdir(work_dir)
        except OSError:
            pass


def run(
    session: Session,
    media_library_path: str,
    output_path: str,
) -> list[ContentItem]:
    """Process all approved scripts into assembled clips."""
    from clips.orchestrator.state_machine import get_items_by_status

    items = get_items_by_status(session, ContentStatus.SCRIPT_APPROVED)
    if not items:
        logger.info("clip_assembly_no_items")
        return []

    episodes = scan_media_library(media_library_path)
    if not episodes:
        logger.error("clip_assembly_no_episodes")
        return []

    assembled: list[ContentItem] = []

    for item in items:
        try:
            clip_path = assemble_clip(item, episodes, output_path)
            item.preview_path = clip_path
            item.source_episodes = json.dumps(
                list({s.get("episode", "") for s in json.loads(item.script_shot_list)})
            )
            transition(
                session, item, ContentStatus.CLIPS_ASSEMBLED,
                details=f"Clip assembled: {clip_path}",
            )
            assembled.append(item)
        except Exception as e:
            logger.error(
                "clip_assembly_failed",
                content_id=item.id,
                error=str(e),
            )
            try:
                transition(session, item, ContentStatus.FAILED, details=f"Assembly failed: {e}")
            except Exception:
                pass

    session.commit()
    logger.info("clip_assembly_complete", assembled=len(assembled), total=len(items))
    return assembled
