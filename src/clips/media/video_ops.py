"""Low-level FFmpeg video operations for clip assembly."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import structlog

logger = structlog.get_logger()

OUTPUT_WIDTH = 1080
OUTPUT_HEIGHT = 1920
OUTPUT_FPS = 30

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_FFMPEG_BIN = str(_PROJECT_ROOT / "bin" / "ffmpeg")
if not os.path.isfile(_FFMPEG_BIN):
    _FFMPEG_BIN = "ffmpeg"

_FFPROBE_BIN = "ffprobe"

_HAS_DRAWTEXT: bool | None = None
_HAS_SUBTITLES: bool | None = None


def _check_filter(name: str) -> bool:
    try:
        result = subprocess.run(
            [_FFMPEG_BIN, "-filters", "-hide_banner"],
            capture_output=True, text=True, timeout=10,
        )
        return f" {name} " in result.stdout or f" {name}\n" in result.stdout
    except Exception:
        return False


def has_drawtext() -> bool:
    global _HAS_DRAWTEXT
    if _HAS_DRAWTEXT is None:
        _HAS_DRAWTEXT = _check_filter("drawtext")
        if not _HAS_DRAWTEXT:
            logger.warning("ffmpeg_missing_filter", filter="drawtext",
                           hint="Install ffmpeg with libfreetype for text overlays")
    return _HAS_DRAWTEXT


def has_subtitles_filter() -> bool:
    global _HAS_SUBTITLES
    if _HAS_SUBTITLES is None:
        _HAS_SUBTITLES = _check_filter("subtitles") or _check_filter("ass")
        if not _HAS_SUBTITLES:
            logger.warning("ffmpeg_missing_filter", filter="subtitles/ass",
                           hint="Install ffmpeg with libass for burned-in subtitles")
    return _HAS_SUBTITLES


def _run_ffmpeg(args: list[str], description: str = "") -> subprocess.CompletedProcess:
    cmd = [_FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "warning"] + args
    logger.debug("ffmpeg_cmd", cmd=" ".join(cmd), description=description)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        logger.error("ffmpeg_failed", stderr=result.stderr, description=description)
        raise RuntimeError(f"FFmpeg failed ({description}): {result.stderr[:500]}")
    return result


def probe_duration(video_path: str) -> float:
    result = subprocess.run(
        [_FFPROBE_BIN, "-v", "quiet", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", video_path],
        capture_output=True, text=True, timeout=30,
    )
    return float(result.stdout.strip())


def _ts_to_secs(ts: str) -> float:
    """Parse 'HH:MM:SS' or 'HH:MM:SS.mmm' to seconds."""
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def cut_segment(
    video_path: str,
    start_ts: str,
    end_ts: str,
    output_path: str,
) -> str:
    """Cut a segment from a video file with frame-accurate timing.

    Places -ss after -i so FFmpeg decodes from the start and seeks to the
    exact frame rather than relying on keyframe-based fast seek, which can
    be inaccurate with MKV containers.
    """
    duration = _ts_to_secs(end_ts) - _ts_to_secs(start_ts)
    _run_ffmpeg(
        ["-i", video_path,
         "-ss", start_ts, "-t", f"{duration:.3f}",
         "-c:v", "libx264", "-preset", "fast", "-crf", "20",
         "-c:a", "aac", "-b:a", "128k",
         "-r", str(OUTPUT_FPS),
         output_path],
        description=f"cut {start_ts}-{end_ts}",
    )
    return output_path


def make_vertical(
    input_path: str,
    output_path: str,
    width: int = OUTPUT_WIDTH,
    height: int = OUTPUT_HEIGHT,
) -> str:
    """Convert a 4:3 clip to 9:16 vertical with blurred background fill."""
    vf = (
        f"split[bg][fg];"
        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},boxblur=20:5[blurred];"
        f"[fg]scale={width}:-2:force_original_aspect_ratio=decrease[scaled];"
        f"[blurred][scaled]overlay=(W-w)/2:(H-h)/2"
    )
    _run_ffmpeg(
        ["-i", input_path,
         "-vf", vf,
         "-c:v", "libx264", "-preset", "fast", "-crf", "20",
         "-c:a", "copy",
         "-r", str(OUTPUT_FPS),
         output_path],
        description="make_vertical",
    )
    return output_path


def burn_subtitles(
    input_path: str,
    srt_path: str,
    output_path: str,
    offset_seconds: float = 0.0,
) -> str:
    """Burn SRT subtitles directly into a video clip.

    Returns input_path unchanged if subtitle filters are not available.
    """
    if not has_subtitles_filter():
        logger.info("subtitle_burn_skipped", reason="no subtitle filter available")
        return input_path

    escaped_srt = srt_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    style = "FontSize=16,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,MarginV=40"
    vf = f"subtitles={escaped_srt}:force_style='{style}'"

    _run_ffmpeg(
        ["-i", input_path,
         "-vf", vf,
         "-c:v", "libx264", "-preset", "fast", "-crf", "20",
         "-c:a", "copy",
         output_path],
        description="burn_subtitles",
    )
    return output_path


def add_text_overlay(
    input_path: str,
    output_path: str,
    text: str,
    duration: float = 3.0,
    font_size: int = 48,
    position: str = "top",
) -> str:
    """Add a text overlay that appears for `duration` seconds at the start.

    Returns input_path unchanged if drawtext filter is not available.
    """
    if not has_drawtext():
        logger.info("text_overlay_skipped", reason="no drawtext filter available")
        return input_path

    escaped_text = text.replace("'", "'\\''").replace(":", "\\:")
    y_expr = "h*0.08" if position == "top" else "(h-th)/2"

    vf = (
        f"drawtext=text='{escaped_text}'"
        f":fontsize={font_size}"
        f":fontcolor=white"
        f":borderw=3:bordercolor=black"
        f":x=(w-tw)/2:y={y_expr}"
        f":enable='lt(t,{duration})'"
    )

    _run_ffmpeg(
        ["-i", input_path,
         "-vf", vf,
         "-c:v", "libx264", "-preset", "fast", "-crf", "20",
         "-c:a", "copy",
         output_path],
        description="text_overlay",
    )
    return output_path


def add_shot_overlay(
    input_path: str,
    output_path: str,
    text: str,
    font_size: int = 60,
) -> str:
    """Add a persistent text overlay (e.g. '#3') to the entire clip.

    Returns input_path unchanged if drawtext filter is not available.
    """
    if not text:
        return input_path

    if not has_drawtext():
        return input_path

    escaped_text = text.replace("'", "'\\''").replace(":", "\\:")
    vf = (
        f"drawtext=text='{escaped_text}'"
        f":fontsize={font_size}"
        f":fontcolor=white"
        f":borderw=4:bordercolor=black"
        f":x=(w-tw)/2:y=h*0.06"
    )

    _run_ffmpeg(
        ["-i", input_path,
         "-vf", vf,
         "-c:v", "libx264", "-preset", "fast", "-crf", "20",
         "-c:a", "copy",
         output_path],
        description=f"shot_overlay: {text}",
    )
    return output_path


def concatenate_clips(clip_paths: list[str], output_path: str) -> str:
    """Concatenate multiple video clips using ffmpeg concat demuxer."""
    if len(clip_paths) == 1:
        os.rename(clip_paths[0], output_path)
        return output_path

    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        for path in clip_paths:
            f.write(f"file '{path}'\n")
        concat_list = f.name

    try:
        _run_ffmpeg(
            ["-f", "concat", "-safe", "0", "-i", concat_list,
             "-c:v", "libx264", "-preset", "fast", "-crf", "20",
             "-c:a", "aac", "-b:a", "128k",
             "-r", str(OUTPUT_FPS),
             output_path],
            description=f"concatenate {len(clip_paths)} clips",
        )
    finally:
        os.unlink(concat_list)

    return output_path
