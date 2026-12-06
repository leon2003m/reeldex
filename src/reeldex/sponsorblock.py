"""SponsorBlock lookup (crowd-sourced sponsor/ad segments for YouTube) and range helpers.

Privacy: only the first 4 hex chars of sha256(videoID) are sent (k-anonymity endpoint); the
response holds segments for every video sharing that prefix and ours is picked locally.
A lookup never raises; lookup_segments returns None on a failure.
"""

import hashlib
import logging
import re

import httpx

from .config import Settings
from .logging_setup import log

logger = logging.getLogger(__name__)

CATEGORIES = ("sponsor", "selfpromo", "interaction")
CHAPTER_SPONSOR_RE = re.compile(
    r"^\W*(sponsors?|sponsored( by| segment| message)?|ads?|advert(isement)?s?|werbung|"
    r"anzeige|paid promotion|today'?s sponsor)\W*$",
    re.I,
)


def hash_prefix(video_id: str) -> str:
    return hashlib.sha256(video_id.encode()).hexdigest()[:4]


def parse_segments(data, video_id: str) -> list[dict]:
    """Pick our video out of a k-anonymity response; returns [{start, end, category}]."""
    out = []
    if not isinstance(data, list):
        return out
    for vid in data:
        if not isinstance(vid, dict) or vid.get("videoID") != video_id:
            continue
        for seg in vid.get("segments") or []:
            try:
                start, end = (float(x) for x in seg["segment"])
                cat = str(seg.get("category") or "sponsor")
            except (KeyError, TypeError, ValueError):
                continue
            if end > start >= 0 and cat in CATEGORIES:
                out.append({"start": round(start, 2), "end": round(end, 2), "category": cat})
    return out


def lookup_segments(settings: Settings, video_id: str) -> list[dict] | None:
    """Sponsor segments for a YouTube video. [] means SponsorBlock has none (or the lookup is
    disabled); None means an outage (HTTP error, bad status, unreadable answer): unknown."""
    if not settings.sponsorblock or not video_id:
        return []
    url = f"{settings.sponsorblock_url.rstrip('/')}/api/skipSegments/{hash_prefix(video_id)}"
    cats = "[" + ",".join(f'"{c}"' for c in CATEGORIES) + "]"
    try:
        with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), trust_env=False) as c:
            r = c.get(url, params={"categories": cats})
        if r.status_code == 404:
            return []
        if r.status_code != 200:
            log(logger, logging.WARNING, "sponsorblock: unexpected status", status=r.status_code)
            return None
        data = r.json()
        if not isinstance(data, list):
            raise ValueError("not a list")
        return parse_segments(data, video_id)
    except (httpx.HTTPError, ValueError) as e:
        log(logger, logging.WARNING, "sponsorblock: lookup failed", error=e.__class__.__name__)
        return None


def fetch_segments(settings: Settings, video_id: str) -> list[dict]:
    """Like lookup_segments, but an outage reads as []."""
    return lookup_segments(settings, video_id) or []


def chapter_segments(chapters) -> list[dict]:
    """Segments from yt-dlp chapters whose title is clearly a sponsor/ad chapter."""
    out = []
    for ch in chapters or []:
        try:
            title = str(ch.get("title") or "")
            start, end = float(ch["start_time"]), float(ch["end_time"])
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if end > start >= 0 and CHAPTER_SPONSOR_RE.match(title):
            out.append({"start": round(start, 2), "end": round(end, 2), "category": "chapter"})
    return out


def merge_segments(*lists: list[dict]) -> list[dict]:
    """Union of segment lists, sorted; overlapping/touching ranges are merged."""
    items = sorted((s for lst in lists for s in lst), key=lambda s: (s["start"], s["end"]))
    out: list[dict] = []
    for s in items:
        if out and s["start"] <= out[-1]["end"]:
            out[-1]["end"] = max(out[-1]["end"], s["end"])
        else:
            out.append(dict(s))
    return out


def ranges_of(meta: dict | None) -> list[tuple[float, float]]:
    out = []
    for s in (meta or {}).get("sponsor_segments") or []:
        try:
            out.append((float(s["start"]), float(s["end"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def in_ranges(ranges: list[tuple[float, float]], start: float, end: float | None = None) -> bool:
    """True if the span [start, end] (a point when end is None) overlaps any range."""
    if end is None or end <= start:
        return any(a <= start < b for a, b in ranges)
    return any(start < b and end > a for a, b in ranges)
