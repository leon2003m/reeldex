"""Saved links that are not videos: articles, photo carousels, and plain bookmarks.

Called by the fetch stage. Everything that is fetched from the internet goes through
`reeldex.netsafe` (public addresses only, size caps, no JavaScript).

What ends where:
- a readable page -> kind "article": its text is stored as the transcript (one segment per
  paragraph, no timestamps), the lead image becomes the only frame;
- a TikTok photo post -> kind "photos": the pictures become the frames;
- anything unreadable (login wall, deleted, no text, not a web page) -> kind "bookmark": the
  link, a title if the page gave one, and the owner's note. That is a finished source.

Permanent and transient problems are told apart: a page that answers 4xx, a file that is not a
web page, an address we refuse, an unknown host: permanent, so a bookmark. A timeout, a
connection error, a 5xx / 429, a DNS outage: `RuntimeError`, which the worker retries and, when
the tries run out, shows as a failure that can be reprocessed. An outage must not turn into
a bookmark.
"""

import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from ..db import Jsonb
from ..kinds import ARTICLE, BOOKMARK, PHOTOS
from ..logging_setup import log
from ..netsafe import (
    TEXT_TYPES,
    BlockedError,
    DeadlineError,
    Fetched,
    FetchError,
    HTTPStatusError,
    TemporaryDNSError,
    WrongTypeError,
    fetch,
)
from ..poi import clean_poi
from .base import PermanentError, StageContext
from .media import _ffmpeg

logger = logging.getLogger(__name__)

IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
# TikTok serves its photo data only to something that looks like a phone browser.
BROWSER_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Mobile Safari/537.36"
)
TRANSIENT_STATUS = {408, 425, 429}
MAX_SEGMENTS = 400


class Unreadable(Exception):
    """The link will not give us content, and retrying will not change that (message: why)."""


def get(ctx: StageContext, url: str, *, accept=TEXT_TYPES, max_bytes: int | None = None,
        user_agent: str | None = None) -> Fetched:  # fmt: skip
    """netsafe.fetch with the outcome sorted: Unreadable (permanent) or RuntimeError (retry)."""
    s = ctx.settings
    kw = {"user_agent": user_agent} if user_agent else {}
    try:
        host = urlsplit(url).hostname or "host"
    except ValueError as e:  # e.g. "https://[x/a.jpg": this link is unusable, the post is not
        raise Unreadable(f"invalid URL: {e}") from e
    try:
        return fetch(url, max_bytes=max_bytes or s.page_max_bytes, timeout=s.page_timeout_s,
                     max_redirects=s.links_max_redirects, accept_types=accept, **kw)  # fmt: skip
    except HTTPStatusError as e:
        if e.status in TRANSIENT_STATUS or e.status >= 500:
            raise RuntimeError(f"{host} answered HTTP {e.status}") from e
        raise Unreadable(f"{host} answered HTTP {e.status}") from e
    except (TemporaryDNSError, DeadlineError) as e:
        raise RuntimeError(str(e)[:300]) from e
    except (BlockedError, WrongTypeError, FetchError) as e:
        raise Unreadable(str(e)[:300]) from e
    except (httpx.HTTPError, OSError) as e:
        raise RuntimeError(f"{host}: {e.__class__.__name__}: {str(e)[:200]}") from e


# ---- bookkeeping ---------------------------------------------------------------------------


def _set_kind(ctx: StageContext, kind: str, reason: str | None = None) -> None:
    meta = {k: v for k, v in (ctx.source.get("meta") or {}).items()
            if k not in ("kind", "bookmark_reason")}  # fmt: skip
    meta["kind"] = kind
    if reason:
        meta["bookmark_reason"] = reason
    ctx.update_source(meta=meta)


def reset_kind(ctx: StageContext) -> None:
    """A re-run starts from 'video': drop what an earlier run decided."""
    meta = ctx.source.get("meta") or {}
    if "kind" in meta or "bookmark_reason" in meta:
        ctx.update_source(meta={k: v for k, v in meta.items()
                                if k not in ("kind", "bookmark_reason")})  # fmt: skip


def _clear_frames(ctx: StageContext) -> None:
    ctx.clear_assets("frame")
    ctx.clear_assets("audio")
    frames_dir = ctx.source_dir / "frames"
    if frames_dir.exists():
        for f in frames_dir.iterdir():
            ctx.discard(f)


def _store_text(ctx: StageContext, paragraphs: list[str], language: str | None) -> None:
    if not paragraphs:
        ctx.conn.execute("DELETE FROM transcripts WHERE source_id = %s", (ctx.source["id"],))
        return
    segments = [{"id": i, "start": 0.0, "end": 0.0, "text": p}
                for i, p in enumerate(paragraphs[:MAX_SEGMENTS])]  # fmt: skip
    ctx.conn.execute(
        "INSERT INTO transcripts (source_id, user_id, language, segments) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (source_id) DO UPDATE SET "
        "language = EXCLUDED.language, segments = EXCLUDED.segments, created_at = now()",
        (ctx.source["id"], ctx.user_id, language, Jsonb(segments)),
    )


def _add_image(ctx: StageContext, data: bytes, index: int) -> bool:
    """Downscaled JPEG of the picture as frame `index`; False if it is not a usable image."""
    frames_dir = ctx.source_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    raw = frames_dir / f"raw_{index:04d}"
    dest = frames_dir / f"frame_{index:04d}.jpg"
    tmp = frames_dir / f"new_{index:04d}.jpg"  # a bad picture must not clobber an earlier frame
    raw.write_bytes(data)
    try:
        w = ctx.settings.frame_max_width
        _ffmpeg(["-i", str(raw), "-frames:v", "1", "-vf", f"scale='min({w},iw)':-2",
                 "-q:v", "3", str(tmp)], ctx.settings)  # fmt: skip
    except RuntimeError:
        tmp.unlink(missing_ok=True)
        return False
    finally:
        raw.unlink(missing_ok=True)
    if not tmp.is_file() or tmp.stat().st_size < 100:
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(dest)
    ctx.add_asset("frame", dest, meta={"index": index})
    return True


def _download_images(ctx: StageContext, urls: list[str]) -> int:
    """Fetch and store pictures as frames, in order. A picture that cannot be had is skipped;
    a transient failure raises (the whole stage is retried)."""
    n = 0
    for url in urls[: ctx.settings.photo_max_images]:
        try:
            f = get(ctx, url, accept=IMAGE_TYPES, max_bytes=ctx.settings.photo_max_bytes)
        except Unreadable as e:
            log(logger, logging.INFO, "image skipped", source=str(ctx.source["id"]),
                why=str(e)[:120])  # fmt: skip
            continue
        if _add_image(ctx, f.body, n + 1):
            n += 1
    return n


def save_bookmark(ctx: StageContext, reason: str, *, title: str | None = None,
                  author: str | None = None, caption: str | None = None,
                  image_url: str | None = None) -> None:  # fmt: skip
    """End the fetch with nothing but the link: a title if there is one, the page's own
    description, and (best effort) its lead image.

    Never for a finished source being re-indexed that was more than a bookmark (a video, an
    article, photos): the link going dead or behind a login must not erase what it was."""
    if ctx.source.get("reindex") == "keep" and ctx.prev_kind not in (None, BOOKMARK):
        raise PermanentError(f"the page is no longer readable ({reason}); kept the earlier copy")
    _clear_frames(ctx)
    _store_text(ctx, [], None)
    host = (urlsplit(ctx.source["url"]).hostname or "").removeprefix("www.")
    ctx.update_source(title=(title or None), author=(author or host or None),
                      caption=(caption or None), duration_s=None)  # fmt: skip
    if image_url:
        try:
            _download_images(ctx, [image_url][:1])
        except RuntimeError:
            pass  # the picture is a nicety; a bookmark does not wait for it
    _set_kind(ctx, BOOKMARK, reason)
    log(logger, logging.INFO, "saved as bookmark", source=str(ctx.source["id"]), reason=reason,
        platform=ctx.source["platform"])  # fmt: skip


# ---- web pages -----------------------------------------------------------------------------


@dataclass
class Page:
    title: str | None
    author: str | None
    description: str | None
    image_url: str | None
    paragraphs: list[str]


def parse_page(f: Fetched, max_chars: int) -> Page:
    """Readable text and metadata of a fetched page (trafilatura; never raises on bad markup)."""
    if f.content_type == "text/plain":
        text = f.body.decode("utf-8", errors="replace")[:max_chars]
        return Page(None, None, None, None, _paragraphs(text))
    import trafilatura  # lazy: the web image imports the stage registry without pipeline deps

    html = f.body.decode("utf-8", errors="replace")
    title = author = description = image = None
    try:
        meta = trafilatura.extract_metadata(html, default_url=f.final_url)
        if meta:
            title, author, description, image = (
                meta.title, meta.author or meta.sitename, meta.description, meta.image)
    except Exception:  # noqa: BLE001  (hostile markup must not fail the stage)
        pass
    try:
        text = trafilatura.extract(html, include_comments=False, include_tables=False) or ""
    except Exception:  # noqa: BLE001
        text = ""
    if image:
        try:
            image = urljoin(f.final_url, image)
            if urlsplit(image).scheme not in ("http", "https"):
                image = None
        except ValueError:  # e.g. "https://[x/a.jpg": the page is fine, only the picture is not
            image = None
    return Page(_one_line(title, 300), _one_line(author, 120), _one_line(description, 1000),
                image, _paragraphs(text[:max_chars]))  # fmt: skip


def _one_line(text: str | None, n: int) -> str | None:
    t = " ".join((text or "").split())
    return t[:n] or None


def _paragraphs(text: str) -> list[str]:
    return [p for p in (" ".join(ln.split()) for ln in text.splitlines()) if p]


def fetch_web(ctx: StageContext) -> None:
    """Platform 'web': an article if there is readable text, else a bookmark."""
    s = ctx.settings
    try:
        f = get(ctx, ctx.source["url"])
    except Unreadable as e:
        _log_why(ctx, e)
        return save_bookmark(ctx, "unreadable")
    page = parse_page(f, s.page_max_text_chars)
    chars = sum(len(p) for p in page.paragraphs)
    if chars < s.page_min_chars:
        return save_bookmark(ctx, "no_text", title=page.title, author=page.author,
                             caption=page.description, image_url=page.image_url)  # fmt: skip
    _clear_frames(ctx)
    _store_text(ctx, page.paragraphs, None)
    ctx.update_source(title=page.title, author=page.author, caption=page.description,
                      duration_s=None)  # fmt: skip
    if page.image_url:
        try:
            _download_images(ctx, [page.image_url][:1])
        except RuntimeError:
            pass  # the lead image is a nicety; the text is saved
    _set_kind(ctx, ARTICLE)
    log(logger, logging.INFO, "fetched article", source=str(ctx.source["id"]), chars=chars,
        image=bool(page.image_url))  # fmt: skip


def _log_why(ctx: StageContext, e: Exception) -> None:
    log(logger, logging.INFO, "page unreadable", source=str(ctx.source["id"]), why=str(e)[:200])


# ---- TikTok photo posts --------------------------------------------------------------------

TT_STATE = re.compile(
    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S)


def photo_page_url(url: str) -> str | None:
    """The /photo/ form of a TikTok post URL (TikTok shows photo posts only there)."""
    m = re.match(r"^(https://www\.tiktok\.com/@[^/]+)/(?:video|photo)/(\d+)", url)
    return f"{m.group(1)}/photo/{m.group(2)}" if m else None


def tiktok_item(html: str) -> dict | None:
    m = TT_STATE.search(html)
    if not m:
        return None
    try:
        scope = json.loads(m.group(1))["__DEFAULT_SCOPE__"]
        item = scope["webapp.reflow.video.detail"]["itemInfo"]["itemStruct"]
    except (ValueError, KeyError, TypeError):
        return None
    return item if isinstance(item, dict) else None


def fetch_tiktok_photos(ctx: StageContext, url: str | None = None) -> None:
    """A TikTok photo post: the pictures become the frames. Without them: a bookmark."""
    page_url = photo_page_url(url or ctx.source["url"])
    if page_url is None:
        return save_bookmark(ctx, "unreadable")
    try:
        f = get(ctx, page_url, user_agent=BROWSER_UA)
    except Unreadable as e:
        _log_why(ctx, e)
        return save_bookmark(ctx, "gone")
    item = tiktok_item(f.body.decode("utf-8", errors="replace"))
    author = None
    if item:
        a = item.get("author")
        author = a.get("uniqueId") if isinstance(a, dict) else None
    desc = _one_line((item or {}).get("desc"), 2000)
    images = []
    for im in ((item or {}).get("imagePost") or {}).get("images") or []:
        try:
            images.append(im["imageURL"]["urlList"][0])
        except (KeyError, IndexError, TypeError):
            continue
    if not images:
        return save_bookmark(ctx, "no_images", title=desc and desc[:150], author=author,
                             caption=desc)  # fmt: skip
    _clear_frames(ctx)
    n = _download_images(ctx, images)
    if n == 0:
        return save_bookmark(ctx, "no_images", title=desc and desc[:150], author=author,
                             caption=desc)  # fmt: skip
    _store_text(ctx, [], None)
    ctx.update_source(title=desc and desc[:150], author=author, caption=desc, duration_s=None)
    poi = clean_poi((item or {}).get("poi")) or clean_poi((item or {}).get("poiInfo"))
    meta = {k: v for k, v in (ctx.source.get("meta") or {}).items() if k != "poi"}
    if poi:
        meta["poi"] = poi
    ctx.update_source(meta=meta)
    _set_kind(ctx, PHOTOS)
    log(logger, logging.INFO, "fetched photo post", source=str(ctx.source["id"]), images=n,
        of=len(images))  # fmt: skip
