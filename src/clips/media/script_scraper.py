"""Scrape Seinfeld episode scripts from seinfeldscripts.com."""

from __future__ import annotations

import re
import ssl
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger()

BASE_URL = "https://www.seinfeldscripts.com"

# Maps (season, episode) -> URL slug. Built from the episode index page.
# Only needs entries for episodes in the media library; others are fetched
# on demand via the index page.
_KNOWN_SLUGS: dict[tuple[int, int], str] = {}

# Cached full index: episode_number -> (title, url_path)
_EPISODE_INDEX: dict[int, tuple[str, str]] | None = None


def _make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _fetch_url(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=_make_ssl_context()) as resp:
        return resp.read().decode("utf-8", errors="replace")


class _ScriptExtractor(HTMLParser):
    """Extract the main script text from an episode page."""

    def __init__(self) -> None:
        super().__init__()
        self._in_content = False
        self._depth = 0
        self._parts: list[str] = []
        self._found_header = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "div":
            attr_dict = dict(attrs)
            if attr_dict.get("id") == "content":
                self._in_content = True
                self._depth = 0
            if self._in_content:
                self._depth += 1
        if tag == "h1":
            self._found_header = True
        if self._in_content and tag == "br":
            self._parts.append("\n")
        if self._in_content and tag == "p" and self._found_header:
            self._parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if self._in_content and tag == "div":
            self._depth -= 1
            if self._depth <= 0:
                self._in_content = False

    def handle_data(self, data: str) -> None:
        if self._in_content and self._found_header:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


class _IndexExtractor(HTMLParser):
    """Extract episode links from the main scripts index page."""

    def __init__(self) -> None:
        super().__init__()
        self._in_cell = False
        self._current_href: str | None = None
        self._current_text = ""
        self._entries: list[tuple[int, str, str]] = []
        self._last_number: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "td":
            self._in_cell = True
            self._current_text = ""
        if tag == "a" and self._in_cell:
            attr_dict = dict(attrs)
            href = attr_dict.get("href", "").strip()
            if href and (href.endswith(".htm") or href.endswith(".html")):
                self._current_href = href

    def handle_endtag(self, tag: str) -> None:
        if tag == "td":
            self._in_cell = False
            text = self._current_text.strip()
            if text.isdigit():
                self._last_number = int(text)
            elif self._current_href and self._last_number:
                title = text.split("(")[0].strip()
                self._entries.append((self._last_number, title, self._current_href))
                self._current_href = None

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_text += data

    def get_entries(self) -> list[tuple[int, str, str]]:
        return self._entries


# Season 8 episode numbering: episode 135 = S08E01, so S08E06 = 140, S08E13 = 147
_SEASON_OFFSETS = {
    1: 1, 2: 5, 3: 17, 4: 40, 5: 64, 6: 86, 7: 110, 8: 134, 9: 156,
}


def _episode_code_to_absolute(season: int, episode: int) -> int:
    return _SEASON_OFFSETS.get(season, 0) + episode


def _fetch_index() -> dict[int, tuple[str, str]]:
    global _EPISODE_INDEX
    if _EPISODE_INDEX is not None:
        return _EPISODE_INDEX

    logger.info("fetching_episode_index")
    html = _fetch_url(f"{BASE_URL}/seinfeld-scripts.html")
    parser = _IndexExtractor()
    parser.feed(html)

    _EPISODE_INDEX = {}
    for num, title, url in parser.get_entries():
        _EPISODE_INDEX[num] = (title, url)

    logger.info("episode_index_loaded", count=len(_EPISODE_INDEX))
    return _EPISODE_INDEX


def _clean_script_text(raw: str) -> str:
    """Clean extracted HTML text into a well-formatted script."""
    # Remove ad/boilerplate before the actual script
    lines = raw.split("\n")

    start_idx = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if re.match(r"(?:First scene|Opening scene|New scene|Cut to)", stripped, re.IGNORECASE):
            start_idx = i
            break
        if re.match(r"\[[\w\s',.&]+\]", stripped):
            start_idx = i
            break
        if re.match(r"(?:INT\.|EXT\.)", stripped, re.IGNORECASE):
            start_idx = i
            break
        if re.match(r"(JERRY|GEORGE|ELAINE|KRAMER)\s*:", stripped):
            start_idx = max(0, i - 2)
            break

    lines = lines[start_idx:]

    cleaned: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        # Skip common boilerplate
        if any(skip in stripped.lower() for skip in [
            "seinfeldscripts.com", "google_ad", "addthis", "facebook",
            "copyright", "<!--", "-->",
        ]):
            continue
        cleaned.append(stripped)

    # Join into paragraphs: group consecutive non-empty lines,
    # then separate scene breaks with blank lines
    result_lines: list[str] = []
    current_para: list[str] = []

    for line in cleaned:
        is_scene_marker = bool(re.match(
            r"(?:New scene|First scene|Cut to|\[[\w\s',.&]+\])",
            line, re.IGNORECASE,
        ))

        if is_scene_marker and current_para:
            result_lines.append(" ".join(current_para))
            result_lines.append("")
            current_para = [line]
        else:
            current_para.append(line)

    if current_para:
        result_lines.append(" ".join(current_para))

    return "\n".join(result_lines).strip() + "\n"


def scrape_episode_script(
    season: int,
    episode: int,
    output_dir: str | Path,
) -> Path | None:
    """Scrape a single episode script and save as SXXEXX.script.txt.

    Returns the path to the saved file, or None if the script couldn't be fetched.
    """
    ep_code = f"S{season:02d}E{episode:02d}"
    output_path = Path(output_dir) / f"{ep_code}.script.txt"

    abs_num = _episode_code_to_absolute(season, episode)
    index = _fetch_index()

    if abs_num not in index:
        logger.warning("episode_not_in_index", episode=ep_code, abs_num=abs_num)
        return None

    title, url = index[abs_num]
    if not url.startswith("http"):
        url = f"{BASE_URL}/{url}"

    logger.info("scraping_script", episode=ep_code, title=title, url=url)

    try:
        html = _fetch_url(url)
    except Exception as e:
        logger.error("script_fetch_failed", episode=ep_code, error=str(e))
        return None

    parser = _ScriptExtractor()
    parser.feed(html)
    raw_text = parser.get_text()

    if len(raw_text.strip()) < 500:
        logger.warning("script_too_short", episode=ep_code, length=len(raw_text.strip()))
        return None

    cleaned = _clean_script_text(raw_text)

    output_path.write_text(cleaned, encoding="utf-8")
    logger.info("script_saved", episode=ep_code, path=str(output_path), chars=len(cleaned))
    return output_path


def scrape_all_in_library(media_library_path: str | Path) -> list[Path]:
    """Scrape scripts for all episodes found in the media library that don't already have one."""
    from clips.media.subtitle_ops import scan_media_library

    episodes = scan_media_library(str(media_library_path))
    saved: list[Path] = []

    for ep in episodes:
        parts = re.match(r"S(\d+)E(\d+)", ep.episode, re.IGNORECASE)
        if not parts:
            continue

        season = int(parts.group(1))
        episode_num = int(parts.group(2))
        ep_dir = Path(ep.subtitle_path or ep.video_path).parent

        existing = ep_dir / f"{ep.episode}.script.txt"
        if existing.exists():
            logger.info("script_already_exists", episode=ep.episode, path=str(existing))
            continue

        time.sleep(2)
        path = scrape_episode_script(season, episode_num, ep_dir)
        if path:
            saved.append(path)

    return saved
