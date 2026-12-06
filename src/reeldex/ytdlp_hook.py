"""Read TikTok's creator-set location tag (POI) out of the page data yt-dlp already downloads.

yt-dlp's TikTok extractor parses `itemInfo.itemStruct` but drops `poi`. We subclass TikTokIE,
let the parent build the info dict untouched, and copy the cleaned POI into
`info["reeldex_poi"]`. No extra request is made.

Failure is harmless by construction:
- The override forwards *args/**kwargs to the parent unchanged, so a changed parent signature
  cannot break the call; the parent's result is always returned as it is.
- Everything we add runs inside a try/except; any problem means "no POI".
- Installing the hook is best-effort: if yt-dlp lacks the class or method, nothing is installed
  and the stock extractor is used. A rename in a later yt-dlp simply means our override is never
  called.
- At most one warning per process is logged.
"""

import logging

from .poi import clean_poi

logger = logging.getLogger(__name__)

INFO_KEY = "reeldex_poi"
_warned = False


def _warn_once(msg: str) -> None:
    global _warned
    if not _warned:
        _warned = True
        logger.warning("tiktok POI hook: %s (continuing without POI)", msg)


def poi_from_item(item) -> dict | None:
    """Cleaned POI from a TikTok itemStruct dict (`poi`, or `poiInfo`), or None. Never raises."""
    try:
        if not isinstance(item, dict):
            return None
        return clean_poi(item.get("poi")) or clean_poi(item.get("poiInfo"))
    except Exception:
        return None


def _make_class():
    from yt_dlp.extractor.tiktok import TikTokIE

    if not callable(getattr(TikTokIE, "_parse_aweme_video_web", None)):
        raise AttributeError("TikTokIE._parse_aweme_video_web not found")

    class PoiTikTokIE(TikTokIE):
        @classmethod
        def ie_key(cls):  # same key as the stock extractor, so it replaces it in place
            return TikTokIE.ie_key()

        def _parse_aweme_video_web(self, *args, **kwargs):
            info = super()._parse_aweme_video_web(*args, **kwargs)  # parent errors propagate as-is
            try:
                item = next((a for a in (*args, *kwargs.values()) if isinstance(a, dict)), None)
                poi = poi_from_item(item)
                if poi and isinstance(info, dict):
                    info[INFO_KEY] = poi
            except Exception as e:
                _warn_once(f"{e.__class__.__name__}: {str(e)[:100]}")
            return info

    return PoiTikTokIE


def install(ydl) -> bool:
    """Swap the TikTok extractor of this YoutubeDL for the POI-reading subclass, keeping its
    position in the extractor order. Never raises; returns whether the hook is active."""
    try:
        ydl.add_info_extractor(_make_class()())
        return True
    except Exception as e:
        _warn_once(f"not installed: {e.__class__.__name__}: {str(e)[:100]}")
        return False
