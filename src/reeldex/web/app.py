"""Web UI (FastAPI + Jinja2, server-rendered). Read-only, except Ask history, account settings
and the owner's edits of an entry (location, own photos, dates).

Every request gets a read-only session (`get_conn`). The only writes are the POST routes of the Ask
page (`ask_db`, tables ask_chats/ask_messages only), under /account (UI language, profile
photo, account deletion) and under /entries/<id>/ (set or remove the location of a place, which
only writes that entry's geo columns; upload and delete own photos, which only touch the
entry_images table and the web-writable image directory; add, change and remove date ranges, which
only touch that entry's entry_dates rows): they open their own write connection
and touch only the caller's data, and every state-changing request must be same-origin
(middleware below).

Auth model: the app sits behind oauth2-proxy, which replaces X-Forwarded-User with the Keycloak
subject. Whoever has a Keycloak account gets a reeldex account on first login (`accounts`); every
query is scoped to that user's id. A missing identity or a disabled account gets a 403 page. There
is no login, session or token logic here.
`REELDEX_WEB_DEV_USER` (local dev only) acts as that user without headers.

All data shown (titles, captions, transcripts, summaries, links) is untrusted: Jinja autoescape
is on, nothing is marked safe, external links go through `safe_url` and the CSP forbids inline
script.
"""

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import mimetypes
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit
from zoneinfo import ZoneInfo

import jinja2
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.requests import ClientDisconnect
from starlette.routing import Match

from .. import (
    accounts,
    ailink,
    calaccess,
    dates,
    db,
    dedupe,
    duplicates,
    entrykinds,
    geocode,
    llm,
    merge,
    pipeline,
    removal,
)
from ..bot.format import CLAUDE_MAX, CLAUDE_PREFIX, NOTE_MAX, claude_line, claude_text
from ..config import Settings, get_settings
from ..export import find_source, normalize_ref
from ..geocode import osm_url
from ..kinds import source_kind
from ..llm import LLMError
from ..sponsorblock import in_ranges, ranges_of
from ..stages import asr
from ..stages.base import STAGE_ORDER
from ..storage import MediaStore
from ..units import servings_count
from . import (
    account,
    ask,
    ask_db,
    ask_jobs,
    avatars,
    collection_store,
    entry_images,
    entry_site,
    entry_status,
    export,
    i18n,
    library_filter,
    media,
    notes,
    present,
    progress,
    queries,
    recipe_translate,
    share,
    sourceinfo,
)
from .compress import CompressMiddleware
from .i18n import N_

logger = logging.getLogger(__name__)

HERE = Path(__file__).parent
CSP = (
    "default-src 'self'; script-src 'self' 'inline-speculation-rules'; "
    "style-src 'self'; img-src 'self' data: blob:; "
    "media-src 'self'; font-src 'self'; connect-src 'self'; worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
# Only the header oauth2-proxy always overwrites. No fallbacks: a header the proxy does not set
# would pass a client-supplied value straight through.
IDENTITY_HEADER = "x-forwarded-user"  # the Keycloak subject
USERNAME_HEADER = "x-forwarded-preferred-username"  # display label for a new account only
TILES_ROUTE = "/tiles/basemap.pmtiles"
IMMUTABLE_PRIVATE = "private, max-age=31536000, immutable"  # /media/frame/<uuid> never changes
LIVE_MIN_CHARS = 2  # live search starts here; keep in sync with static/app.js
ASK_MAX_TOKENS = ask.ASK_MAX_TOKENS
ASK_PING_S = 10.0  # SSE comment while the model is still reading the prompt (keeps proxies open)
ASK_SNAP_S = 0.12  # at most this often a snapshot of the streamed text goes to the browser
ASK_MAX_RAW = 20000  # chars of model output kept, whatever the server sends
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_BODY = 64 * 1024  # largest request body of a POST (the photo upload has its own limit)
UPLOAD_BODY = avatars.MAX_BYTES + 64 * 1024  # the photo plus its multipart framing
AVATAR_ERRORS = {
    "empty": (400, N_("No photo was received. Please try again.")),
    "too_large": (413, N_("That photo is too large. The limit is 5 MB.")),
    "not_image": (415, N_("That file is not a supported image. Use a JPEG, PNG or WebP photo.")),
    "too_big_pixels": (413, N_("That image has too many pixels. Choose a smaller photo.")),
    "failed": (500, N_("The photo could not be saved. Please try again in a moment.")),
}  # fmt: skip
VOICE_PATH = "/voice/transcribe"
VOICE_BODY = 6 * 1024 * 1024  # a few minutes of browser-compressed speech; held in memory only
VOICE_TYPES = {"audio/webm": "webm", "video/webm": "webm", "audio/mp4": "mp4", "video/mp4": "mp4",
               "audio/x-m4a": "m4a", "audio/aac": "aac", "audio/ogg": "ogg",
               "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav"}  # fmt: skip
VOICE_ERRORS = {
    "unavailable": (503, N_("Dictation is not available right now. Your text is unchanged.")),
    "timeout": (504, N_("Transcription took too long. Your text is unchanged.")),
    "rejected": (422, N_("That recording could not be read. Your text is unchanged.")),
    "empty": (400, N_("No recording was received.")),
    "type": (415, N_("That audio format is not supported.")),
}  # fmt: skip
MERGE_ERRORS = {  # refusals of merge.merge_entries: (code, message)
    "the entries are of different types": (
        "types", N_("Only entries of the same type can be merged.")),
    "the notes of the entries together are too long for one note": (
        "notes", N_("The combined notes are too long. Shorten them before merging.")),
}
# Missing and foreign ids get exactly the same message; never expose ownership.
MERGE_MISSING = ("missing", N_("One or more entries were not found."))
MERGE_FAILED = ("failed", N_("Nothing was merged. Please try again."))
DUPLICATE_ERRORS = dict([*MERGE_ERRORS.values(), MERGE_MISSING, MERGE_FAILED])
IMAGE_UPLOAD_PATH = re.compile(r"/entries/[0-9a-fA-F-]{36}/images")
IMAGE_UPLOAD_BODY = entry_images.MAX_BYTES + 64 * 1024
IMAGE_ERRORS = {
    **{k: AVATAR_ERRORS[k] for k in ("empty", "not_image", "too_big_pixels", "failed")},
    "too_large": (413, N_("That photo is too large. The limit is 10 MB.")),
    "too_many": (409, N_("This entry already has 12 photos. Delete one to add another.")),
}  # fmt: skip


def check_dev_user(settings: Settings, host: str) -> None:
    """The dev identity bypass is only allowed on loopback."""
    if settings.web_dev_user and host != "127.0.0.1":
        raise RuntimeError("REELDEX_WEB_DEV_USER is refused unless bound to 127.0.0.1")


# ---- template helpers -------------------------------------------------------------------------


def safe_url(url) -> str | None:
    """The URL if it is a plain http(s) URL with a host, else None (never javascript:, data:...)."""
    if not isinstance(url, str):
        return None
    u = url.strip()
    try:
        parts = urlsplit(u)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    if any(c in u for c in " \t\r\n\"'<>\\`"):
        return None
    return u


def fmt_ts(sec) -> str:
    if sec is None:
        return ""
    s = int(sec)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def video_at(url, platform, t) -> str | None:
    """Link to the original at time t where the platform supports it (YouTube), else None."""
    u = safe_url(url)
    if not u or t is None or platform != "youtube":
        return None
    host = (urlsplit(u).hostname or "").lower()
    if not (host.endswith("youtube.com") or host == "youtu.be"):
        return None
    return f"{u}{'&' if '?' in u else '?'}t={int(t)}s"


def first_sentence(text, limit: int = 160) -> str:
    """The first sentence of a summary, clipped (a list row's one-line gloss)."""
    t = " ".join(str(text or "").split())
    for i, ch in enumerate(t):
        if ch in ".!?" and (i + 1 == len(t) or t[i + 1] == " "):
            t = t[: i + 1]
            break
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


@functools.cache
def _zone(name: str):
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001  (unknown zone name: keep the stored time zone)
        return None


def local_dt(dt, tz_name: str):
    """An aware timestamp in the owner's time zone (the DB returns UTC); naive values unchanged."""
    tz = _zone(tz_name)
    return dt.astimezone(tz) if tz and isinstance(dt, datetime) and dt.tzinfo else dt


def fmt_dt(dt, tz_name: str = "Europe/Berlin") -> str:
    return local_dt(dt, tz_name).strftime("%Y-%m-%d %H:%M") if dt else ""


def fmt_date(dt, tz_name: str = "Europe/Berlin") -> str:
    return local_dt(dt, tz_name).strftime("%Y-%m-%d") if dt else ""


def payload_fields(payload: dict | None) -> list[tuple[str, object]]:
    """Extra payload fields worth showing besides title/summary."""
    skip = {"title", "summary", "kind", "highlights", "ingredients", "steps", "servings",
            "photo_frame_id", "maps_url", "_cover", "_auto"}
    return [(k, v) for k, v in (payload or {}).items()
            if k not in skip and v not in (None, "", [], {})]  # fmt: skip


def entry_title(row: dict) -> str:
    p = row.get("payload") or {}
    return str(p.get("title") or p.get("name") or row.get("natural_key")
               or i18n.gettext("(untitled)"))


def photo_url(payload: dict | None, full: bool = False) -> str:
    """The entry's image: the owner's chosen cover (`_cover`, see queries.COVER_PAYLOAD; the
    400 px file, or the 1600 px one for `full`), else /media/frame/<id> for the payload's
    photo_frame_id (uuid-validated), else the stored automatic picture (`_auto`, a token) of a place
    that has none, else ''."""
    c = (payload or {}).get("_cover")
    if c:
        try:
            size = entry_images.FULL if full else entry_images.THUMB
            return f"/media/entry-image/{uuid.UUID(str(c))}/{size}"
        except ValueError:
            pass
    v = (payload or {}).get("photo_frame_id")
    try:
        if v:
            return f"/media/frame/{uuid.UUID(str(v))}"
    except ValueError:
        pass
    a = (payload or {}).get("_auto")
    if a and entry_images.TOKEN_RE.fullmatch(str(a)):
        return f"/media/entry-auto/{a}/{entry_images.FULL if full else entry_images.THUMB}"
    return ""


def maps_link(payload: dict | None) -> str:
    """Payload maps_url if it is a plain http(s) URL, else a Google Maps search fallback."""
    p = payload or {}
    u = safe_url(p.get("maps_url"))
    if u:
        return u
    name = str(p.get("name") or p.get("title") or "").strip()
    where = str(p.get("address") or p.get("city") or "").strip()
    q = ", ".join(x for x in (name, where) if x)
    if not q:
        return ""
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(q)


def as_list(v) -> list[str]:
    if not isinstance(v, list):
        return []
    return [str(x) for x in v if isinstance(x, (str, int, float)) and str(x).strip()]


def ingredient_rows(v) -> list[dict]:
    out = []
    for i in v if isinstance(v, list) else []:
        if isinstance(i, dict):
            item = str(i.get("item") or "").strip()
            amount = str(i.get("amount") or "").strip()
        else:
            item, amount = str(i).strip(), ""
        if item or amount:
            out.append({"item": item, "amount": amount})
    return out


def card_data(e: dict, groups: list[dict]) -> dict:
    """Plain, JSON-safe content of an entry's share card (one source for the HTML card, the
    print view and the PNG that static/card.js draws). Untrusted text, never marked safe."""
    p = e.get("payload") or {}
    first = groups[0] if groups else {}
    place, recipe = e["type"] == "place", e["type"] == "recipe"
    return {
        "id": str(e["id"]),
        "type": present.type_label(str(e["type"])),
        "kind": str(p.get("kind") or "") if place else "",
        "category": str(p.get("category") or ""),
        "title": entry_title(e),
        "where": str(p.get("address") or p.get("city") or "") if place else "",
        "servings": str(p.get("servings") or "") if recipe else "",
        "summary": str(p.get("summary") or ""),
        "highlights": present.dedupe_highlights(as_list(p.get("highlights"))),
        "ingredients": ingredient_rows(p.get("ingredients")) if recipe else [],
        "steps": as_list(p.get("steps")) if recipe else [],
        "photo": photo_url(p, True),
        "author": str(first.get("author") or ""),
        "platform": present.platform_label(str(first.get("platform") or ""))
        if first.get("platform") else "",
    }


@functools.cache
def static_url(path: str) -> str:
    """/static/<path>?v=<content hash>: a changed file gets a new URL (no stale phone cache)."""
    try:
        digest = hashlib.sha256((HERE / "static" / path).read_bytes()).hexdigest()[:10]
    except OSError:
        return f"/static/{path}"
    return f"/static/{path}?v={digest}"


def build_templates(tz_name: str = "Europe/Berlin") -> Jinja2Templates:
    env = jinja2.Environment(  # autoescape for every template, never `|safe` on data
        loader=jinja2.FileSystemLoader(str(HERE / "templates")), autoescape=True
    )
    t = Jinja2Templates(env=env)
    t.env.filters.update(ts=fmt_ts, cap=present.cap, filesize=present.filesize,
                         short_date=lambda dt: present.short_date(local_dt(dt, tz_name)),
                         platform_label=present.platform_label, initial=present.initial,
                         entry_meta=present.entry_meta, type_line=present.entry_type_line,
                         kind_name=present.kind_name,
                         dedupe=present.dedupe_highlights, type_label=present.type_label,
                         category_label=present.category_label,
                         source_title=lambda s: present.clean_title(s.get("title"),
                                                                    s.get("author")),
                         dt=lambda dt: fmt_dt(dt, tz_name),
                         date=lambda dt: fmt_date(dt, tz_name), safe_url=safe_url,
                         entry_title=entry_title, payload_fields=payload_fields,
                         photo_url=photo_url,
                         maps_link=maps_link, as_list=as_list, ingredient_rows=ingredient_rows,
                         osm_url=lambda lat, lon: osm_url(lat, lon),
                         bold=ask.bold_segments, first_sentence=first_sentence,
                         span_text=present.span_text, time_text=present.time_text,
                         month_text=present.month_text, day_text=present.day_text,
                         weekday_text=present.weekday_text,
                         date_long=present.date_long)  # fmt: skip
    t.env.globals.update(_=i18n.gettext_html, ngettext=i18n.ngettext_html, gettext=i18n.gettext,
                         LANG_NAMES=i18n.LANG_NAMES, video_at=video_at,
                         TILES_ROUTE=TILES_ROUTE, static_url=static_url,
                         qurl=present.qurl, TYPES=present.TYPE_ORDER,
                         entry_status_options=entry_status.options,
                         STATUS_LABEL=present.STATUS_LABEL, KIND_LABEL=present.KIND_LABEL)
    t.env.globals.update(AVATAR_MAX_BYTES=avatars.MAX_BYTES)
    t.env.globals.update(claude_line=claude_line, claude_text=claude_text,
                         CLAUDE_PREFIX=CLAUDE_PREFIX,
                         CLAUDE_MAX=CLAUDE_MAX)
    return t


# ---- auth + request context -------------------------------------------------------------------


@dataclass
class Ctx:
    conn: object
    uid: uuid.UUID
    user: str
    settings: Settings
    lang: str = i18n.DEFAULT_LANG
    avatar: str = ""  # token of the current photo, '' = none
    display: str = ""

    @property
    def label(self) -> str:
        return self.display or self.user


_POOLS: list = []  # every pool created here, so tests can close them
_POOL_LOCK = threading.Lock()


def close_pools() -> None:
    while _POOLS:
        _POOLS.pop().close()


def get_pool(app: FastAPI):
    pool = getattr(app.state, "pool", None)
    if pool is None:
        with _POOL_LOCK:
            pool = getattr(app.state, "pool", None)
            if pool is None:
                pool = app.state.pool = db.make_pool(app.state.settings)
                _POOLS.append(pool)
    return pool


def get_conn(request: Request) -> Iterator:
    # Pooled: no connect per request. Web endpoints only read; the pool rolls back (never commits)
    # whatever transaction state is left when the connection is returned.
    pool = get_pool(request.app)
    try:
        conn = pool.getconn()
    except db.PoolTimeout:  # e.g. every idle connection died at once (Postgres restart): once more
        conn = pool.getconn()
    try:
        conn.read_only = True
        yield conn
    finally:
        try:
            conn.rollback()  # explicit, so the pool has nothing to warn about
        except db.DB_ERROR:
            pass  # broken connection: putconn discards it
        pool.putconn(conn)


@contextmanager
def write_conn(settings: Settings) -> Iterator:
    """A separate, writable session for the routes that write (get_conn stays read-only). Callers
    commit explicitly; anything uncommitted is rolled back when the connection closes."""
    conn = db.connect(settings)
    try:
        yield conn
    finally:
        conn.close()


sse = ask_jobs.sse


class Forbidden(Exception):
    pass


def get_ctx(request: Request, conn=Depends(get_conn)) -> Ctx:
    settings: Settings = request.app.state.settings
    if settings.web_dev_user:
        row = accounts.find_by_name(conn, settings.web_dev_user)
    else:
        subject = (request.headers.get(IDENTITY_HEADER) or "").strip()
        if not accounts.valid_subject(subject):
            raise Forbidden()
        row = accounts.find_identity(conn, accounts.WEB, subject)
        if row is None:  # first login of this Keycloak account
            with write_conn(settings) as wc:
                row = accounts.provision_web(wc, subject, request.headers.get(USERNAME_HEADER))
    if row is None or row["disabled_at"] is not None:
        raise Forbidden()
    return Ctx(conn, row["id"], row["name"], settings,
               i18n.norm_lang(row["language"]) or i18n.DEFAULT_LANG, row["avatar_token"] or "",
               row["display_name"] or "")  # fmt: skip


ERRORS = {
    403: (N_("This isn't yours to see"),
          N_("This account is disabled, or the item belongs to someone else.")),
    404: (N_("Nothing saved here"),
          N_("This page doesn't exist, or it was never saved to your library.")),
    500: (N_("Something broke on our side"),
          N_("The page could not be built. Try again in a moment.")),
}  # fmt: skip


def page_args(page: int, size: int) -> tuple[int, int]:
    page = max(1, page)
    return size, (page - 1) * size


PAGE_SIZE_COOKIE = "reeldex_ps"
PAGE_SIZE_STEPS = (25, 50, 100)
ALL_ROWS = 2**31 - 1  # "All": one page; still a bound parameter, never built into the SQL


def page_size_options(default: int) -> list[str]:
    """The offered sizes (the configured default is always one of them), then 'all'."""
    return [*(str(n) for n in sorted({*PAGE_SIZE_STEPS, default})), "all"]


def page_size_choice(options: list[str], value: str | None) -> str | None:
    v = (value or "").strip().lower()
    return v if v in options else None


MANIFEST = {
    "id": "/", "name": "reeldex", "short_name": "reeldex", "start_url": "/", "scope": "/",
    "display": "standalone", "background_color": "#191816", "theme_color": "#191816",
    "user_preferences": {"color_scheme": {
        "light": {"background_color": "#FAF9F7", "theme_color": "#FAF9F7"},
        "dark": {"background_color": "#191816", "theme_color": "#191816"}}},
    "description": "Your saved videos, filed.",
    "share_target": {"action": "/share", "method": "GET",
                     "params": {"title": "title", "text": "text", "url": "url"}},
    "icons": [
        {"src": "/static/pwa/icon-192.png", "sizes": "192x192", "type": "image/png",
         "purpose": "any"},
        {"src": "/static/pwa/icon-512.png", "sizes": "512x512", "type": "image/png",
         "purpose": "any"},
        {"src": "/static/pwa/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
         "purpose": "maskable"},
    ],
}  # fmt: skip
# Static files the offline page needs (the service worker stores exactly these).
OFFLINE_ASSETS = ("tokens.css", "app.css", "theme.js", "boot.js", "favicon.svg", "share.css",
                  "share.js", "app.js", "reading.css", "voice.js", "back.js", "dates.js",
                  "dates.css",
                  "vendor/fullcalendar/global.js", "vendor/fullcalendar/breezy/global.js",
                  "vendor/fullcalendar/skeleton.css", "vendor/fullcalendar/breezy/theme.css")
OFFLINE_FONTS = ("/static/vendor/fonts/Geist-Variable.woff2",
                 "/static/vendor/fonts/GeistMono-Variable.woff2")  # fmt: skip


# The map library, fetched by the worker in the background (not needed offline).
WARM_ASSETS = ("vendor/maplibre-gl-csp.js", "vendor/maplibre-gl-csp-worker.js", "vendor/pmtiles.js",
               "vendor/basemaps.js", "vendor/maplibre-gl.css", "map.js", "mapsnap.js")  # fmt: skip


def offline_icons() -> list[str]:
    """The CSS masks load icons/*.svg without ?v=, so the worker stores those exact URLs (the
    nav icons were blank offline); the files are part of asset_version, so a change still lands."""
    return sorted(f"/static/icons/{p.name}" for p in (HERE / "static" / "icons").glob("*.svg"))


def precache_urls() -> list[str]:
    return [static_url(a) for a in OFFLINE_ASSETS] + list(OFFLINE_FONTS) + offline_icons()


def asset_version() -> str:
    """Changes whenever any file the worker stores changes (so old caches get dropped)."""
    h = hashlib.sha256()
    for u in precache_urls():
        h.update(u.encode())
        try:
            h.update((HERE / u.split("?")[0].removeprefix("/")).read_bytes())
        except OSError:
            pass
    h.update((HERE / "static" / "sw.js").read_bytes())
    h.update((HERE / "templates" / "offline.html").read_bytes())
    return h.hexdigest()[:12]


ACCOUNT_HEADER = "X-Reeldex-Account"
PURGE_HEADER = "X-Reeldex-Purge"


def account_key(uid) -> str:
    """Opaque per-account value for the service worker's reading cache: a partition key only
    (never a credential). Derived from the internal users.id; nothing about the login."""
    return hashlib.sha256(str(uid).encode()).hexdigest()[:16]


def parse_focus(v: str | None) -> str:
    """`?focus=` / `?sel=` value: a canonical uuid string or ''."""
    try:
        return str(uuid.UUID(str(v))) if v else ""
    except ValueError:
        return ""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="reeldex", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.ask_lock = asyncio.Lock()  # one Ask generation at a time (the LLM is shared)
    app.state.ask_tasks = set()  # keeps fire-and-forget cleanup tasks alive
    app.state.ask_jobs = ask_jobs.AskJobs()  # background answers, in memory only
    templates = build_templates(settings.timezone)
    templates.env.globals["SOURCE"] = sourceinfo.source_info(settings)
    store = MediaStore(settings.media_dir)

    def add_headers(resp):
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        # not no-referrer: browsers then send `Origin: null` on our own plain form POSTs, which the
        # cross-site check refuses. Other sites still get no referrer.
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Permissions-Policy"] = "microphone=(self)"  # dictation only
        return resp

    def cookie_lang(request: Request) -> str:
        return i18n.norm_lang(request.cookies.get(i18n.LANG_COOKIE)) or i18n.DEFAULT_LANG

    def json_error(request: Request, status: int, msg: str, lang: str | None = None):
        with i18n.use_lang(lang or cookie_lang(request)):
            text = i18n.gettext(msg)
        return JSONResponse({"ok": False, "error": text}, status_code=status,
                            headers={"Cache-Control": "no-store"})  # fmt: skip

    def has_handler(request: Request) -> bool:
        """A route accepts this method and path (anything else just gets its 404/405)."""
        return any(r.matches(request.scope)[0] == Match.FULL for r in app.routes)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if request.method not in SAFE_METHODS and has_handler(request):
            # The session is a cookie from the auth proxy, so every state-changing request must
            # demonstrably come from our own pages (checked before anything is parsed).
            if not account.same_origin(request.headers, account.own_hosts(request.headers)):
                blocked = N_("This request was blocked because it came from another site.")
                return add_headers(json_error(request, 403, blocked))
            # The body is read into memory (the container's disk is read-only), so its size is
            # capped on the declared length before anything is read.
            try:
                size = int(request.headers.get("content-length", ""))
            except ValueError:
                size = -1
            if size < 0:
                return add_headers(json_error(
                    request, 411, N_("This request needs a Content-Length header.")))
            limit, too_big = MAX_BODY, N_("That request is too large.")
            if request.url.path == "/account/avatar":
                limit, too_big = UPLOAD_BODY, AVATAR_ERRORS["too_large"][1]
            elif request.url.path == VOICE_PATH:
                limit, too_big = VOICE_BODY, N_("That recording is too long.")
            elif IMAGE_UPLOAD_PATH.fullmatch(request.url.path):
                limit, too_big = IMAGE_UPLOAD_BODY, IMAGE_ERRORS["too_large"][1]
            if size > limit:
                return add_headers(json_error(request, 413, too_big))
        resp = add_headers(await call_next(request))
        if (request.url.path.startswith("/static/") and "v" in request.query_params
                and resp.status_code == 200):  # URL carries the content hash: never stale
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif request.url.path.startswith("/static/vendor/") and resp.status_code == 200:
            # vendored glyphs, sprites, fonts: fixed files, URLs unhashed (built by MapLibre)
            resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp

    app.add_middleware(CompressMiddleware, skip_paths=(TILES_ROUTE,))

    def respond(request: Request, name: str, context: dict, lang: str | None = None, **kw):
        """TemplateResponse rendered in the given language (default: the language cookie)."""
        with i18n.use_lang(lang or cookie_lang(request)):
            resp = templates.TemplateResponse(request, name, {"lang": i18n.current_lang.get(),
                                                              **context}, **kw)
        chosen = getattr(request.state, "page_size", None)  # an explicit ?size= is remembered
        if chosen:
            resp.set_cookie(PAGE_SIZE_COOKIE, chosen, max_age=365 * 24 * 3600, path="/",
                            samesite="lax", httponly=True, secure=request.url.scheme == "https")
        return resp

    def error_page(request: Request, code: int):
        """Error page inside the app shell. The user and the counts only appear when the existing
        identity machinery (get_conn + get_ctx, unchanged) resolves one; otherwise a bare shell."""
        user, shell, lang, avatar = None, None, None, ""
        gen = get_conn(request)
        try:
            conn = next(gen)
            ctx = get_ctx(request, conn)
            user, shell = ctx.label, queries.shell_counts(ctx.conn, ctx.uid)
            lang, avatar = ctx.lang, ctx.avatar
        except Exception:  # noqa: BLE001  (Forbidden, DB down...: the page must still render)
            pass
        finally:
            gen.close()
        resp = respond(
            request, "error.html",
            {"code": code, "user": user, "shell": shell, "nav": "", "tiles_ok": False,
             "msg": ERRORS.get(code, ERRORS[500]), "acct": {"avatar": avatar}},
            lang, status_code=code,
        )  # fmt: skip
        return add_headers(resp)

    @app.exception_handler(Forbidden)
    async def _forbidden(request: Request, exc: Forbidden):
        return error_page(request, 403)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        return error_page(request, exc.status_code)

    @app.exception_handler(Exception)
    async def _server_error(request: Request, exc: Exception):
        logger.exception("unhandled error on %s", request.url.path)
        return error_page(request, 500)

    def render(request: Request, name: str, ctx: Ctx, **kw) -> HTMLResponse:
        resp = respond(
            request, name,
            {"user": ctx.label, "tiles_ok": settings.web_tiles_file.is_file(),
             "shell": queries.shell_counts(ctx.conn, ctx.uid),
             "acct": {"avatar": ctx.avatar}, **kw},
            ctx.lang,
        )  # fmt: skip
        resp.headers[ACCOUNT_HEADER] = account_key(ctx.uid)  # which account this page is for
        return resp

    def list_size(request: Request) -> tuple[int, str]:
        """(rows per page, choice) for a list: ?size= wins and is remembered in a cookie; a junk
        value gives the default; else the cookie; else the default."""
        default = settings.web_page_size
        options = page_size_options(default)
        raw = request.query_params.get("size")
        if raw:
            choice = page_size_choice(options, raw)
            if choice:
                request.state.page_size = choice
        else:
            choice = page_size_choice(options, request.cookies.get(PAGE_SIZE_COOKIE))
        choice = choice or str(default)
        return (ALL_ROWS if choice == "all" else int(choice)), choice

    def pager(request: Request, total: int, page: int, size: int, choice: str = "") -> dict:
        from urllib.parse import urlencode

        pages = max(1, ceil(total / size))
        base = {k: v for k, v in request.query_params.items() if k not in ("page", "sel")}

        def url(p: int) -> str:
            return "?" + urlencode({**base, "page": p})

        options = page_size_options(settings.web_page_size)
        rest = {k: v for k, v in base.items() if k != "size"}
        sizes = [{"value": o, "url": "?" + urlencode({**rest, "size": o}),
                  "current": o == choice} for o in options]
        return {"page": page, "pages": pages, "total": total, "sizes": sizes,
                "show_sizes": total > int(options[0]),
                "prev": url(page - 1) if page > 1 else None,
                "next": url(page + 1) if page < pages else None}  # fmt: skip

    # ---- sources -------------------------------------------------------------------------

    def source_list_ctx(request: Request, ctx: Ctx, page, platform, status, q, sort) -> dict:
        size, choice = list_size(request)
        size, off = page_args(page, size)
        status = status if status in queries.STATUSES else ""
        q = q.strip()[:200]
        sort = "oldest" if sort == "oldest" else ""
        rows, total = queries.list_sources(ctx.conn, ctx.uid, platform or None, status or None,
                                           size, off, q or None, sort == "oldest")  # fmt: skip
        return {"rows": rows, "platform": platform, "status": status, "q": q, "sort": sort,
                "statuses": queries.STATUSES,
                "pager": pager(request, total, max(1, page), size, choice)}  # fmt: skip

    @app.get("/", response_class=HTMLResponse)
    def sources_home(request: Request, ctx: Ctx = Depends(get_ctx), page: int = 1,
                     platform: str = "", status: str = "", q: str = "",
                     sort: str = ""):  # fmt: skip
        return render(request, "sources.html", ctx, nav="sources", selected="",
                      progress=progress.snapshot(ctx.conn, ctx.uid),
                      **source_list_ctx(request, ctx, page, platform, status, q, sort))

    @app.get("/sources/fragment", response_class=HTMLResponse)
    def sources_fragment(request: Request, ctx: Ctx = Depends(get_ctx), page: int = 1,
                         platform: str = "", status: str = "", q: str = "", sort: str = "",
                         sel: str = ""):  # fmt: skip
        return respond(
            request, "_source_list.html",
            {"selected": parse_focus(sel),
             **source_list_ctx(request, ctx, page, platform, status, q, sort)},
            ctx.lang, headers={"Cache-Control": "no-store"},
        )  # fmt: skip

    @app.get("/sources/{source_id}", response_class=HTMLResponse)
    def source_page(request: Request, source_id: uuid.UUID, ctx: Ctx = Depends(get_ctx),
                    t: float | None = None, page: int = 1, platform: str = "",
                    status: str = "", q: str = "", sort: str = ""):  # fmt: skip
        src = queries.get_source(ctx.conn, ctx.uid, source_id)
        if not src:
            raise HTTPException(404)
        d = queries.source_detail(ctx.conn, ctx.uid, src)
        my_note, d["notes"] = notes.split_source_notes(d["notes"])
        sponsor = ranges_of(src.get("meta"))
        segs = []
        if d["transcript"]:
            for s in d["transcript"]["segments"] or []:
                text = " ".join(str(s.get("text", "")).split())
                if text:
                    start = s.get("start")
                    spons = start is not None and in_ranges(sponsor, start)
                    segs.append({"start": start, "text": text, "sponsor": bool(spons),
                                 "on": False})  # fmt: skip
        if t is not None and segs:
            # the segment playing at t (the last one starting at or before it), else the first
            hit = 0
            for i, sg in enumerate(segs):
                if sg["start"] is not None and sg["start"] <= t:
                    hit = i
            segs[hit]["on"] = True
        by_stage = {j["stage"]: j for j in d["jobs"]}
        stages = [by_stage[s] for s in STAGE_ORDER if s in by_stage]
        groups: dict[str, list] = {}
        for e in d["entries"]:
            groups.setdefault(e["type"], []).append(e)
        groups = {k: groups[k] for k in present.TYPE_ORDER if k in groups} | {
            k: v for k, v in groups.items() if k not in present.TYPE_ORDER}  # fmt: skip
        places = [
            {"id": str(e["id"]), "lat": e["lat"], "lon": e["lon"], "conf": e["geo_confidence"],
             "title": entry_title(e), "url": f"/entries/{e['id']}"}
            for e in d["entries"] if e["type"] == "place" and e["lat"] is not None
            and geocode.is_pin(e["geo_confidence"], e["payload"])
        ]  # fmt: skip
        transcript_copy = export.transcript_text(d["transcript"]["segments"]) if segs else ""
        video = media.playable_video(ctx.conn, ctx.uid, source_id, store)
        return render(request, "source.html", ctx, src=src, segs=segs, stages=stages, video=video,
                      transcript_copy=transcript_copy,
                      kind=source_kind(src),
                      bookmark_reason=(src.get("meta") or {}).get("bookmark_reason"),
                      groups=groups, places=places, nav="sources", selected=str(source_id),
                      t=t, my_note=my_note, note_max=NOTE_MAX,
                      sponsor_segments=(src.get("meta") or {}).get("sponsor_segments") or [],
                      **d,
                      **source_list_ctx(request, ctx, page, platform, status, q, sort))  # fmt: skip

    @app.get("/media/frame/{frame_id}")
    def frame_image(frame_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        row = ctx.conn.execute(
            "SELECT path FROM media_assets WHERE id = %s AND user_id = %s AND kind = 'frame'",
            (frame_id, ctx.uid),
        ).fetchone()
        if not row:
            raise HTTPException(404)
        try:
            path = store.abs(row["path"])
        except ValueError:
            raise HTTPException(404) from None
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/jpeg",
                            headers={"Cache-Control": IMMUTABLE_PRIVATE})

    @app.get("/media/video/{source_id}")
    def source_video(source_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        """The stored video of the caller's source. FileResponse answers Range requests (206)."""
        row = media.playable_video(ctx.conn, ctx.uid, source_id, store)
        if not row:
            raise HTTPException(404)
        try:
            path = store.abs(row["path"])
        except ValueError:
            raise HTTPException(404) from None
        if not path.is_file():
            raise HTTPException(404)
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return FileResponse(path, media_type=kind, headers={"Cache-Control": "private, no-cache"})

    @app.post("/sources/{source_id}/keep")
    async def source_keep(request: Request, source_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        """The "Keep video" switch. Same-origin is enforced for every POST by the middleware."""
        raw = (await request.body())[:2048].decode("utf-8", "replace")
        keep = (parse_qs(raw).get("keep") or [""])[0] == "1"

        def save() -> bool:
            with write_conn(settings) as wc:
                ok = media.set_keep(wc, ctx.uid, source_id, keep)
                wc.commit()
                return ok

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return RedirectResponse(f"/sources/{source_id}#video", status_code=303,
                                headers={"Cache-Control": "no-store"})

    # ---- entries -------------------------------------------------------------------------

    def entry_list_ctx(request: Request, ctx: Ctx, page, type, category, q, sort,
                       status: str = "", kind: str = "") -> dict:
        size, choice = list_size(request)
        size, off = page_args(page, size)
        q = q.strip()[:200]
        sort = "oldest" if sort == "oldest" else ""
        kind = entrykinds.key_of(kind[:80]) if kind.strip() else ""
        status = status if entry_status.valid(status) else ""
        rows, total = queries.list_entries(ctx.conn, ctx.uid, type or None, category or None,
                                           q or None, size, off, sort == "oldest",
                                           status or None, kind or None)  # fmt: skip
        return {"rows": rows, "total": total, "type": type, "category": category, "q": q,
                "sort": sort, "estatus": status,
                "kind": kind, "kinds": queries.kind_facets(ctx.conn, ctx.uid),
                "pager": pager(request, total, max(1, page), size, choice)}  # fmt: skip

    @app.get("/entries",response_class=HTMLResponse)
    def entries_page(request: Request, ctx: Ctx = Depends(get_ctx), page: int = 1,
                     type: str = "", category: str = "", q: str = "", sort: str = "",
                     status: str = "", kind: str = ""):  # fmt: skip
        return render(request, "entries.html", ctx, nav="entries", selected="",
                      progress=progress.snapshot(ctx.conn, ctx.uid),
                      duplicates=duplicates.count(ctx.conn, ctx.uid),
                      **entry_list_ctx(request, ctx, page, type, category, q, sort, status, kind))

    @app.get("/progress", response_class=HTMLResponse)
    def progress_card(request: Request, ctx: Ctx = Depends(get_ctx)):
        """The processing card for the signed-in account (the page polls this while work is
        unfinished): the card's markup, or an empty body once nothing is queued or running.
        Counts only this account's jobs; never cached, never kept by the service worker."""
        return respond(
            request, "_progress.html", {"progress": progress.snapshot(ctx.conn, ctx.uid)},
            ctx.lang, headers={"Cache-Control": "no-store", ACCOUNT_HEADER: account_key(ctx.uid)},
        )  # fmt: skip

    @app.get("/entries/fragment", response_class=HTMLResponse)
    def entries_fragment(request: Request, ctx: Ctx = Depends(get_ctx), page: int = 1,
                         type: str = "", category: str = "", q: str = "", sort: str = "",
                         sel: str = "", status: str = "", kind: str = ""):  # fmt: skip
        return respond(
            request, "_entry_list.html",
            {"selected": parse_focus(sel),
             **entry_list_ctx(request, ctx, page, type, category, q, sort, status, kind)},
            ctx.lang, headers={"Cache-Control": "no-store"},
        )  # fmt: skip

    @app.get("/entries/{entry_id}", response_class=HTMLResponse)
    def entry_page(request: Request, entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx),
                   page: int = 1, type: str = "", category: str = "", q: str = "",
                   sort: str = "", status: str = "", kind: str = ""):  # fmt: skip
        e = queries.get_entry(ctx.conn, ctx.uid, entry_id)
        if not e:
            raise HTTPException(404)
        groups = queries.entry_evidence(ctx.conn, ctx.uid, entry_id)
        points = []
        if e["lat"] is not None and e["lon"] is not None:
            points = [{"id": str(entry_id), "lat": e["lat"], "lon": e["lon"],
                       "conf": e["geo_confidence"], "title": entry_title(e),
                       "url": f"/map?focus={entry_id}"}]  # fmt: skip
        rv = recipe_state(request, ctx, e, entry_id) if e["type"] == "recipe" else None
        if rv is not None:  # only a food recipe gets the recipe tools (units, servings, translate)
            rv["tools"] = entrykinds.is_food(e["kind_key"], e["payload"])
        return render(request, "entry.html", ctx, e=e, groups=groups, places=points,
                      nav="entries", selected=str(entry_id), rv=rv,
                      loc_error=request.query_params.get("loc") == "invalid",
                      can_search_places=settings.geocoder == "photon",
                      my_note=notes.entry_note(ctx.conn, ctx.uid, entry_id), note_max=NOTE_MAX,
                      images=entry_images.list_images(ctx.conn, ctx.uid, entry_id),
                      auto=entry_images.auto_photo(ctx.conn, ctx.uid, entry_id),
                      entry_dates=dates.for_entry(ctx.conn, ctx.uid, entry_id),
                      my_collections=collection_store.for_entry(ctx.conn, ctx.uid, entry_id),
                      coll_error=request.query_params.get("coll", ""),
                      site=entry_site.for_entry(ctx.conn, ctx.uid, entry_id),
                      dates_error=request.query_params.get("dates", ""),
                      twin=queries.entry_cards(
                          ctx.conn, ctx.uid,
                          [i for i in [duplicates.partner(ctx.conn, ctx.uid, entry_id)] if i]),
                      similar=queries.similar_entries(ctx.conn, ctx.uid, entry_id,
                                                      settings.similar_max_dist),
                      img_error=IMAGE_ERRORS.get(request.query_params.get("img", ""), (0, ""))[1],
                      IMAGE_MAX=entry_images.MAX_PER_ENTRY,
                      IMAGE_MAX_BYTES=entry_images.MAX_BYTES,
                      duplicates=duplicates.count(ctx.conn, ctx.uid),
                      **entry_list_ctx(request, ctx, page, type, category, q, sort, status, kind))

    # ---- recipe: convert units, scale servings, translate ------------------------------------
    # View state lives in the URL (?units=metric &scale=2 | &servings=4 &tr=0 = original).
    # The translation is cached derived data (recipe_translations); the entry is never changed.

    RECIPE_KEYS = ("units", "scale", "servings", "tr")

    def recipe_url(request: Request, entry_id, **changes) -> str:
        q = {k: v for k, v in request.query_params.items() if k not in changes and k != "trerr"}
        q.update({k: v for k, v in changes.items() if v not in (None, "")})
        return f"/entries/{entry_id}" + ("?" + urlencode(q) if q else "") + "#recipe"

    def recipe_state(request: Request, ctx: Ctx, e: dict, entry_id: uuid.UUID) -> dict:
        qp = request.query_params
        fields = recipe_translate.recipe_fields(e["payload"])
        h = recipe_translate.source_hash(fields)
        tr = recipe_translate.cached(ctx.conn, ctx.uid, entry_id, ctx.lang, h)
        want_orig = qp.get("tr") == "0"
        translated = tr is not None and not want_orig  # default view; never calls the model
        shown = tr if translated else fields
        base = servings_count(shown["servings"])
        factor = recipe_translate.parse_factor(qp.get("scale", ""), qp.get("servings", ""), base)
        metric = qp.get("units") == "metric"
        lang = ctx.lang if translated else recipe_translate.content_lang(fields, ctx.lang)
        v = recipe_translate.view(shown, metric=metric, factor=factor, lang=lang,
                                  original=fields if translated else None)
        has_text = bool(fields["ingredients"] or fields["steps"] or fields["summary"])
        scales = [{"label": lbl, "active": abs(factor - f) < 1e-9,
                   "url": recipe_url(request, entry_id, scale=None if f == 1.0 else f"{f:g}",
                                     servings=None)}
                  for f, lbl in zip(recipe_translate.SCALES, ("½×", "1×", "2×", "3×"),
                                    strict=True)]
        target = round(base * factor) if base and factor != 1.0 else base
        keep = {k: qp[k] for k in RECIPE_KEYS[:3] if qp.get(k)}
        err = qp.get("trerr")
        return {
            "v": v, "metric": metric, "translated": translated, "scales": scales,
            "units_url": recipe_url(request, entry_id, units=None if metric else "metric"),
            "base": base, "target": target,
            "keep": keep, "form_action": f"/entries/{entry_id}/translate"
                                         + ("?" + urlencode(keep) if keep else ""),
            "orig_url": recipe_url(request, entry_id, tr="0"),
            "tr_url": recipe_url(request, entry_id, tr=None),
            "tr_off": want_orig,
            "has_translation": tr is not None,
            "can_translate": has_text and not recipe_translate.already_in(fields, ctx.lang),
            "error": err if err in ("down", "bad") else "",
        }

    @app.post("/entries/{entry_id}/translate")
    async def recipe_translate_action(request: Request, entry_id: uuid.UUID,
                                      ctx: Ctx = Depends(get_ctx)):
        e = queries.get_entry(ctx.conn, ctx.uid, entry_id)
        if not e or e["type"] != "recipe" or not entrykinds.is_food(e["kind_key"], e["payload"]):
            raise HTTPException(404)
        keep = {k: request.query_params[k] for k in RECIPE_KEYS[:3] if request.query_params.get(k)}

        def back(**kw):
            q = urlencode({**keep, **kw})
            return RedirectResponse(f"/entries/{entry_id}" + ("?" + q if q else "") + "#recipe",
                                    status_code=303, headers={"Cache-Control": "no-store"})

        fields = recipe_translate.recipe_fields(e["payload"])
        h = recipe_translate.source_hash(fields)
        if recipe_translate.already_in(fields, ctx.lang):
            return back()
        if recipe_translate.cached(ctx.conn, ctx.uid, entry_id, ctx.lang, h) is not None:
            return back()
        try:
            out = await run_in_threadpool(recipe_translate.translate, settings, fields, ctx.lang)
        except LLMError:
            return back(trerr="down")
        except recipe_translate.TranslateError:
            return back(trerr="bad")

        def save() -> bool:
            with write_conn(settings) as wc:
                return recipe_translate.store(wc, ctx.uid, entry_id, ctx.lang, h, out)

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return back()

    # ---- share card: HTML/print view and the JSON the PNG is drawn from ------------------------

    def card_or_404(ctx: Ctx, entry_id: uuid.UUID) -> dict:
        e = queries.get_entry(ctx.conn, ctx.uid, entry_id)  # scoped to the caller's user id
        if not e:
            raise HTTPException(404)
        if e["type"] == "recipe" and not entrykinds.is_food(e["kind_key"], e["payload"]):
            raise HTTPException(404)  # a how-to has no recipe card
        return card_data(e, queries.entry_evidence(ctx.conn, ctx.uid, entry_id))

    @app.get("/entries/{entry_id}/card", response_class=HTMLResponse)
    def entry_card(request: Request, entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        return render(request, "card.html", ctx, c=card_or_404(ctx, entry_id))

    @app.get("/entries/{entry_id}/card.json")
    def entry_card_json(entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        return JSONResponse(card_or_404(ctx, entry_id), headers={"Cache-Control": "no-store"})

    @app.get("/entries/{entry_id}/menu.pdf")
    def entry_menu_pdf(entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        """Our stored copy of the menu PDF (untrusted bytes from the internet: sandboxed by its
        the site CSP, never sniffed)."""
        data = entry_site.menu_pdf(ctx.conn, ctx.uid, entry_id)
        if data is None:
            raise HTTPException(404)
        return Response(data, media_type="application/pdf", headers={
            "Content-Disposition": 'inline; filename="menu.pdf"',
            "Cache-Control": "private, max-age=3600"})

    # ---- entry edits by the owner: location ----------------------------------------------------
    # Writes only the caller's own place entry (`WHERE user_id = ctx.uid`); another user's entry
    # answers exactly like a missing one (404). The search is read-only and fail-soft: when Photon
    # does not answer the page offers the coordinate fields, which always work.

    def own_place_or_404(ctx: Ctx, entry_id: uuid.UUID) -> None:
        row = ctx.conn.execute(
            "SELECT 1 FROM entries WHERE id = %s AND user_id = %s AND type = 'place'",
            (entry_id, ctx.uid),
        ).fetchone()
        if row is None:
            raise HTTPException(404)

    @app.get("/entries/{entry_id}/location/search")
    def location_search(entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx),
                        q: str = Query("", max_length=200)):  # fmt: skip
        own_place_or_404(ctx, entry_id)
        q = q.strip()
        hdr = {"Cache-Control": "no-store"}
        if len(q) < 2:
            return JSONResponse({"ok": True, "results": []}, headers=hdr)
        try:
            results = geocode.suggest(settings, q, ctx.lang if ctx.lang in ("de", "en") else None)
        except geocode.GeocodeUnavailable:
            return JSONResponse({"ok": False, "unavailable": True, "results": []}, headers=hdr)
        return JSONResponse({"ok": True, "results": results}, headers=hdr)

    @app.post("/entries/{entry_id}/location")
    async def location_set(request: Request, entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        raw = (await request.body())[:4096].decode("utf-8", "replace")
        form = parse_qs(raw)
        coords = geocode.valid_coords((form.get("lat") or [""])[0].strip().replace(",", "."),
                                      (form.get("lon") or [""])[0].strip().replace(",", "."))
        here = f"/entries/{entry_id}"
        if coords is None:
            return RedirectResponse(f"{here}?loc=invalid#location", status_code=303,
                                    headers={"Cache-Control": "no-store"})

        def save() -> bool:
            with write_conn(settings) as wc:
                ok = geocode.set_manual(wc, ctx.uid, entry_id, coords[0], coords[1],
                                        (form.get("label") or [""])[0])
                wc.commit()
                return ok

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return RedirectResponse(f"{here}#location", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.post("/entries/{entry_id}/location/remove")
    async def location_remove(entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        def clear() -> bool:
            with write_conn(settings) as wc:
                ok = geocode.clear_location(wc, ctx.uid, entry_id)
                wc.commit()
                return ok

        if not await run_in_threadpool(clear):
            raise HTTPException(404)
        return RedirectResponse(f"/entries/{entry_id}#location", status_code=303,
                                headers={"Cache-Control": "no-store"})

    # ---- entry edits by the owner: dates -----------------------------------------------------
    # Plain form posts (no JS needed), for an entry of any type. Everything goes through
    # reeldex.dates, which filters on the caller's id; an entry or range that is not theirs answers
    # 404 like a missing one. An invalid form goes back to the page with a message.

    async def date_form(request: Request) -> dates.Span:
        raw = (await request.body())[:4096].decode("utf-8", "replace")
        form = parse_qs(raw)

        def one(name: str) -> str:
            return (form.get(name) or [""])[0].strip()

        return dates.parse_form(one("start"), one("end"), one("start_time"), one("end_time"),
                                one("label"))

    def dates_done(entry_id: uuid.UUID, error: str = ""):
        q = f"?dates={error}" if error else ""
        return RedirectResponse(f"/entries/{entry_id}{q}#dates", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.post("/entries/{entry_id}/dates")
    async def date_add(request: Request, entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        try:
            span = await date_form(request)

            def save() -> bool:
                with write_conn(settings) as wc:
                    ok = dates.add(wc, ctx.uid, entry_id, span)
                    wc.commit()
                    return ok

            ok = await run_in_threadpool(save)
        except dates.InvalidDate as e:
            return dates_done(entry_id, "many" if str(e) == "many" else "invalid")
        if not ok:
            raise HTTPException(404)
        return dates_done(entry_id)

    @app.post("/entries/{entry_id}/dates/{date_id}")
    async def date_change(request: Request, entry_id: uuid.UUID, date_id: uuid.UUID,
                          ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        try:
            span = await date_form(request)

            def save() -> bool:
                with write_conn(settings) as wc:
                    ok = dates.update(wc, ctx.uid, entry_id, date_id, span)
                    wc.commit()
                    return ok

            ok = await run_in_threadpool(save)
        except dates.InvalidDate:
            return dates_done(entry_id, "invalid")
        if not ok:
            raise HTTPException(404)
        return dates_done(entry_id)

    @app.post("/entries/{entry_id}/dates/{date_id}/remove")
    async def date_remove(entry_id: uuid.UUID, date_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        def clear() -> bool:
            with write_conn(settings) as wc:
                ok = dates.remove(wc, ctx.uid, entry_id, date_id)
                wc.commit()
                return ok

        if not await run_in_threadpool(clear):
            raise HTTPException(404)
        return dates_done(entry_id)

    # ---- what is on: the owner's dated entries, ongoing, upcoming, past -----------------------

    DATES_VIEWS = ("list", "month", "week")

    @app.get("/dates", response_class=HTMLResponse)
    def dates_page(request: Request, ctx: Ctx = Depends(get_ctx), view: str = "", m: str = "",
                   w: str = "", d: str = ""):
        """One page shell for the list, the month and the week. The calendar itself runs in the
        browser (static/dates.js, over the vendored FullCalendar) and reads its events from
        /dates/events; the link only says which view and day to open (the old ?m= and ?w= links
        still do: the first of that month, the day in that week)."""
        today = dates.today_for(settings)
        day = dates.parse_day(d) or dates.parse_day(w) or dates.parse_month(m)
        ag = dates.agenda(ctx.conn, ctx.uid, today)
        return render(request, "dates.html", ctx, nav="dates", selected="", today=today,
                      view="list", start_view=view if view in DATES_VIEWS else (
                          "month" if day else ""),
                      start_day=day, ongoing=ag["ongoing"],
                      upcoming_months=dates.months(ag["upcoming"]),
                      n_upcoming=len(ag["upcoming"]), past=ag["past"])

    @app.get("/dates/events")
    def dates_events(ctx: Ctx = Depends(get_ctx), start: str = "", end: str = ""):
        """The calendar's events: the signed-in owner's live date ranges that touch
        [start, end) (ISO days; at most CAL_DAYS_MAX days). One event per range, all-day, `end`
        exclusive as the calendar wants it; the rest is in `extendedProps` for the day list."""
        first, stop = dates.parse_day(start), dates.parse_day(end)
        if first is None or stop is None or not first < stop or (
                (stop - first).days > dates.CAL_DAYS_MAX):
            raise HTTPException(400)
        today = dates.today_for(settings)
        rows = dates.calendar_rows(ctx.conn, ctx.uid, first, stop - timedelta(days=1))
        with i18n.use_lang(ctx.lang):
            events = [calendar_event(r, today) for r in rows]
        return JSONResponse({"start": first.isoformat(), "end": stop.isoformat(), "events": events},
                            headers={"Cache-Control": "private, no-cache",
                                     ACCOUNT_HEADER: account_key(ctx.uid)})

    def calendar_event(r: dict, today) -> dict:
        web = r["web_url"] if r["origin"] != "manual" and (r["web_url"] or "")[:4] == "http" else ""
        return {
            "id": str(r["id"]), "title": entry_title(r),
            "start": r["starts_on"].isoformat(),
            "end": (r["ends_on"] + timedelta(days=1)).isoformat(), "allDay": True,
            "classNames": ["t-" + (r["type"] if r["type"] in present.TYPE_ORDER else "place")],
            "extendedProps": {
                "entry": str(r["entry_id"]), "type": r["type"],
                "eventType": r.get("event_type") or "",
                "from": r["starts_on"].isoformat(), "to": r["ends_on"].isoformat(),
                "span": present.span_text(r, today), "time": present.time_text(r),
                "label": r["label"] or "", "assumed": bool(r["year_assumed"]),
                "photo": photo_url(r["payload"]), "initial": present.initial(entry_title(r)),
                "webUrl": web, "webHost": (web.split("/") + ["", "", ""])[2] if web else "",
            },
        }

    # ---- entry edits by the owner: own photos --------------------------------------------------
    # Served only to their owner through get_ctx (the id is looked up with `user_id = ctx.uid`).
    # Upload: avatars.py's checks (size, Pillow, re-encode that drops EXIF/GPS, random names).
    # A foreign or missing entry/image answers 404 in every route, nothing else is revealed.

    def image_failure(request: Request, ctx: Ctx, entry_id: uuid.UUID, code: str):
        status, text = IMAGE_ERRORS[code]
        if wants_json(request):
            return json_error(request, status, text, ctx.lang)
        return RedirectResponse(f"/entries/{entry_id}?img={code}#photos", status_code=303,
                                headers={"Cache-Control": "no-store"})

    def image_done(request: Request, entry_id: uuid.UUID, body: dict):
        if wants_json(request):
            return JSONResponse({"ok": True, **body}, headers={"Cache-Control": "no-store"})
        return RedirectResponse(f"/entries/{entry_id}#photos", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.get("/media/entry-image/{image_id}/{size}")
    def entry_image_file(image_id: uuid.UUID, size: int, ctx: Ctx = Depends(get_ctx)):
        row = entry_images.lookup(ctx.conn, ctx.uid, image_id)
        path = entry_images.image_path(settings.web_entry_image_dir, ctx.uid,
                                       row["token"] if row else "", size)
        if path is None or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/webp",
                            headers={"Cache-Control": IMMUTABLE_PRIVATE})

    @app.get("/media/entry-auto/{token}/{size}")
    def entry_auto_file(token: str, size: int, ctx: Ctx = Depends(get_ctx)):
        row = entry_images.auto_lookup(ctx.conn, ctx.uid, token)
        path = entry_images.image_path(settings.web_entry_image_dir, ctx.uid,
                                       row["token"] if row else "", size)
        if path is None or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/webp",
                            headers={"Cache-Control": IMMUTABLE_PRIVATE})

    @app.post("/entries/{entry_id}/images")
    async def entry_image_upload(request: Request, entry_id: uuid.UUID,
                                 ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        def store(data: bytes) -> dict:
            files, (w, h) = entry_images.process(data)  # validates, re-encodes (CPU work)
            with write_conn(settings) as wc:
                # the lock serializes concurrent uploads, so the cap cannot be overshot
                own = wc.execute("SELECT 1 FROM entries WHERE id = %s AND user_id = %s FOR UPDATE",
                                 (entry_id, ctx.uid)).fetchone()
                if own is None:
                    raise HTTPException(404)
                n = wc.execute("SELECT count(*) AS n FROM entry_images WHERE entry_id = %s "
                               "AND user_id = %s", (entry_id, ctx.uid)).fetchone()["n"]
                if n >= entry_images.MAX_PER_ENTRY:
                    raise entry_images.AvatarError("too_many")
                token = entry_images.write_files(settings.web_entry_image_dir, ctx.uid, files)
                image_id = db.new_id()
                try:
                    wc.execute(
                        "INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                        "VALUES (%s, %s, %s, %s, %s, %s)",
                        (image_id, ctx.uid, entry_id, token, w, h))  # fmt: skip
                    wc.execute(
                        "UPDATE entries SET cover_image_id = %s WHERE id = %s AND user_id = %s "
                        "AND cover_image_id IS NULL", (image_id, entry_id, ctx.uid))
                    wc.commit()
                except BaseException:
                    entry_images.remove_files(settings.web_entry_image_dir, ctx.uid, token)
                    raise
            return image_urls(image_id, w, h)

        try:
            raw = await request.body()
        except ClientDisconnect:  # the user left mid-upload: nobody is waiting, nothing was written
            return Response(status_code=400)
        data = avatars.multipart_file(request.headers.get("content-type", ""), raw, "photo")
        try:
            body = await run_in_threadpool(store, data or b"")
        except entry_images.AvatarError as e:
            return image_failure(request, ctx, entry_id, e.code)
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001  (disk, DB: one inline message, details in the log)
            logger.exception("entry image save failed")
            return image_failure(request, ctx, entry_id, "failed")
        return image_done(request, entry_id, {"image": body})

    def image_urls(image_id: uuid.UUID, w: int, h: int) -> dict:
        return {"id": str(image_id), "width": w, "height": h,
                "full": f"/media/entry-image/{image_id}/{entry_images.FULL}",
                "thumb": f"/media/entry-image/{image_id}/{entry_images.THUMB}"}  # fmt: skip

    @app.post("/entries/{entry_id}/images/{image_id}/delete")
    async def entry_image_delete(request: Request, entry_id: uuid.UUID, image_id: uuid.UUID,
                                 ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        def remove() -> str | None:
            with write_conn(settings) as wc:
                own = wc.execute(
                    "SELECT cover_image_id FROM entries WHERE id = %s AND user_id = %s FOR UPDATE",
                    (entry_id, ctx.uid)).fetchone()
                if own is None:
                    return None
                row = wc.execute(
                    "DELETE FROM entry_images WHERE id = %s AND entry_id = %s AND user_id = %s "
                    "RETURNING token", (image_id, entry_id, ctx.uid)).fetchone()  # fmt: skip
                if row and own["cover_image_id"] == image_id:
                    wc.execute(
                        "UPDATE entries SET cover_image_id = (SELECT id FROM entry_images "
                        "WHERE entry_id = %s AND user_id = %s ORDER BY created_at, id LIMIT 1) "
                        "WHERE id = %s AND user_id = %s",
                        (entry_id, ctx.uid, entry_id, ctx.uid))
                wc.commit()
            return row["token"] if row else None

        try:
            token = await run_in_threadpool(remove)
        except Exception:  # noqa: BLE001
            logger.exception("entry image delete failed")
            return image_failure(request, ctx, entry_id, "failed")
        if token is None:
            raise HTTPException(404)
        try:  # the row is gone for good; if a file stays, the worker's purge item removes it
            entry_images.remove_files(settings.web_entry_image_dir, ctx.uid, token)
        except Exception:  # noqa: BLE001
            logger.exception("entry image files could not be removed")
        return image_done(request, entry_id, {})

    # ---- the owner's typed notes (entry page, source page) -------------------------------------
    # Plain form posts (no JS needed). The text is cut to NOTE_MAX, empty text removes the note,
    # and only the caller's own entry or source is touched (otherwise 404, like a missing one).

    async def note_text(request: Request) -> str:
        raw = (await request.body())[:NOTE_MAX * 8 + 1024].decode("utf-8", "replace")
        return (parse_qs(raw).get("body") or [""])[0]

    @app.post("/entries/{entry_id}/note")
    async def entry_note_save(request: Request, entry_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        text = await note_text(request)

        def save() -> bool:
            with write_conn(settings) as wc:
                return notes.set_entry_note(wc, ctx.uid, entry_id, text)

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return RedirectResponse(f"/entries/{entry_id}#note", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.post("/entries/{entry_id}/status")
    async def entry_status_save(request: Request, entry_id: uuid.UUID,
                                ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        """One tap on the entry page: set the entry's triage status (see entry_status.py). A plain
        form post; the same-origin check is the middleware's. Only the caller's own entry."""
        raw = (await request.body())[:1024].decode("utf-8", "replace")
        value = (parse_qs(raw).get("status") or [""])[0]
        if not entry_status.valid(value):
            raise HTTPException(400)

        def save() -> bool:
            with write_conn(settings) as wc:
                return entry_status.set_status(wc, ctx.uid, entry_id, value)

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return RedirectResponse(f"/entries/{entry_id}#status", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.post("/sources/{source_id}/note")
    async def source_note_save(request: Request, source_id: uuid.UUID,
                               ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        text = await note_text(request)

        def save() -> bool:
            with write_conn(settings) as wc:
                return notes.set_source_note(wc, ctx.uid, source_id, text)

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return RedirectResponse(f"/sources/{source_id}#note", status_code=303,
                                headers={"Cache-Control": "no-store"})

    # ---- collections: named lists of the owner's entries ---------------------------------------
    # Plain form posts (no JS needed), the same cross-site check as every POST. Each statement in
    # collection_store names the caller's user id; a collection or entry that is not theirs is a
    # 404 like a missing one.

    async def form_fields(request: Request) -> dict[str, list[str]]:
        raw = (await request.body())[:16384].decode("utf-8", "replace")
        return parse_qs(raw)

    def mosaic(covers: list[dict]) -> list[str]:
        """Up to four picture URLs for a collection's cover; entries with a picture come first."""
        urls = [u for c in covers if (u := photo_url(c["payload"]))]
        return urls[:collection_store.COVER_TILES]

    @app.get("/collections", response_class=HTMLResponse)
    def collections_page(request: Request, ctx: Ctx = Depends(get_ctx)):
        rows = collection_store.list_collections(ctx.conn, ctx.uid)
        for r in rows:
            r["tiles"] = mosaic(r["covers"])
        return render(request, "collections.html", ctx, nav="collections", selected="",
                      rows=rows, name_max=collection_store.NAME_MAX,
                      error=request.query_params.get("coll", ""))

    @app.post("/collections")
    async def collection_create(request: Request, ctx: Ctx = Depends(get_ctx)):
        name = ((await form_fields(request)).get("name") or [""])[0]

        def save():
            with write_conn(settings) as wc:
                return collection_store.create(wc, ctx.uid, name)

        cid = await run_in_threadpool(save)
        if cid is None:
            bad = "invalid" if not collection_store.clean_name(name) else "taken"
            return RedirectResponse(f"/collections?coll={bad}", status_code=303,
                                    headers={"Cache-Control": "no-store"})
        return RedirectResponse(f"/collections/{cid}", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.get("/collections/{collection_id}", response_class=HTMLResponse)
    def collection_page(request: Request, collection_id: uuid.UUID, ctx: Ctx = Depends(get_ctx),
                        page: int = 1):
        c = collection_store.get_collection(ctx.conn, ctx.uid, collection_id)
        if not c:
            raise HTTPException(404)
        size, choice = list_size(request)
        size, off = page_args(page, size)
        rows, total = collection_store.list_entries(ctx.conn, ctx.uid, collection_id, size, off)
        return render(request, "collection.html", ctx, nav="collections", selected="", c=c,
                      rows=rows, total=total, name_max=collection_store.NAME_MAX,
                      error=request.query_params.get("coll", ""),
                      pager=pager(request, total, max(1, page), size, choice))

    @app.post("/collections/{collection_id}/rename")
    async def collection_rename(request: Request, collection_id: uuid.UUID,
                                ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        name = ((await form_fields(request)).get("name") or [""])[0]

        def save():
            with write_conn(settings) as wc:
                return collection_store.rename(wc, ctx.uid, collection_id, name)

        result = await run_in_threadpool(save)
        if result == "missing":
            raise HTTPException(404)
        err = "" if result == "ok" else f"?coll={result}"
        return RedirectResponse(f"/collections/{collection_id}{err}", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.post("/collections/{collection_id}/delete")
    async def collection_delete(collection_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        def save() -> bool:
            with write_conn(settings) as wc:
                return collection_store.delete(wc, ctx.uid, collection_id)

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return RedirectResponse("/collections", status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.post("/entries/{entry_id}/collections")
    async def entry_collections_save(request: Request, entry_id: uuid.UUID,
                                     ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        """Set which collections the entry is in: the ticked boxes (`c`), plus a new one by name
        (`new`, made when missing). Ids that are not the caller's are ignored."""
        f = await form_fields(request)
        wanted = set()
        for v in f.get("c", [])[:200]:
            try:
                wanted.add(uuid.UUID(v))
            except ValueError:
                pass
        new = (f.get("new") or [""])[0]

        def save() -> bool:
            with write_conn(settings) as wc:
                if not wc.execute("SELECT 1 FROM entries WHERE id = %s AND user_id = %s",
                                  (entry_id, ctx.uid)).fetchone():
                    return False
                if collection_store.clean_name(new):
                    cid = collection_store.create_or_get(wc, ctx.uid, new)
                    if cid:
                        wanted.add(cid)
                return collection_store.set_for_entry(wc, ctx.uid, entry_id, wanted)

        if not await run_in_threadpool(save):
            raise HTTPException(404)
        return RedirectResponse(f"/entries/{entry_id}#collections", status_code=303,
                                headers={"Cache-Control": "no-store"})

    # The main image of an entry: one of the owner's own photos of that same entry. The row must
    # belong to this user AND this entry, checked in the UPDATE itself; anything else is a 404.

    @app.post("/entries/{entry_id}/images/{image_id}/cover")
    async def entry_cover_set(request: Request, entry_id: uuid.UUID, image_id: uuid.UUID,
                              ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        def save() -> bool:
            with write_conn(settings) as wc:
                row = wc.execute(
                    "UPDATE entries SET cover_image_id = %s WHERE id = %s AND user_id = %s "
                    "AND EXISTS (SELECT 1 FROM entry_images WHERE id = %s AND entry_id = %s "
                    "AND user_id = %s) RETURNING id",
                    (image_id, entry_id, ctx.uid, image_id, entry_id, ctx.uid)).fetchone()
                wc.commit()
            return row is not None

        try:
            ok = await run_in_threadpool(save)
        except Exception:  # noqa: BLE001
            logger.exception("entry cover save failed")
            return image_failure(request, ctx, entry_id, "failed")
        if not ok:
            raise HTTPException(404)
        return image_done(request, entry_id, {"cover": str(image_id)})

    @app.post("/entries/{entry_id}/auto-photo/remove")
    async def entry_auto_remove(request: Request, entry_id: uuid.UUID,
                                ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        def remove() -> str | None:
            with write_conn(settings) as wc:
                token = entry_images.dismiss_auto(wc, ctx.uid, entry_id)
                wc.commit()
            return token

        try:
            token = await run_in_threadpool(remove)
        except Exception:  # noqa: BLE001
            logger.exception("automatic picture removal failed")
            return image_failure(request, ctx, entry_id, "failed")
        if token is None:
            raise HTTPException(404)
        try:  # the purge item the same transaction queued removes them if this fails
            entry_images.remove_files(settings.web_entry_image_dir, ctx.uid, token)
        except Exception:  # noqa: BLE001
            logger.exception("automatic picture files could not be removed")
        return image_done(request, entry_id, {})

    @app.post("/entries/{entry_id}/cover/reset")
    async def entry_cover_reset(request: Request, entry_id: uuid.UUID,
                                ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        def clear() -> bool:
            with write_conn(settings) as wc:
                row = wc.execute(
                    "UPDATE entries SET cover_image_id = NULL WHERE id = %s AND user_id = %s "
                    "RETURNING id", (entry_id, ctx.uid)).fetchone()
                wc.commit()
            return row is not None

        try:
            ok = await run_in_threadpool(clear)
        except Exception:  # noqa: BLE001
            logger.exception("entry cover reset failed")
            return image_failure(request, ctx, entry_id, "failed")
        if not ok:
            raise HTTPException(404)
        return image_done(request, entry_id, {"cover": None})

    # ---- search --------------------------------------------------------------------------

    @app.get("/search", response_class=HTMLResponse)
    def search_page(request: Request, ctx: Ctx = Depends(get_ctx), q: str = "", type: str = "",
                    kind: str = "", status: str = "", collection: str = "",
                    country: str = ""):  # fmt: skip
        q = q.strip()[:200]
        res, sem, notice = None, [], None
        fil = library_filter.clean(ctx.conn, ctx.uid, {
            "type": type, "kind": kind, "status": status, "collection": collection,
            "country": country})  # fmt: skip
        if q:
            res = queries.search(ctx.conn, ctx.uid, q, filters=fil)
            sem, notice = queries.semantic_entries(ctx.conn, settings, ctx.uid, q, filters=fil)
            seen = {r["id"] for r in res["entries"]}
            sem = [r for r in sem if r["id"] not in seen]
        return render(request, "search.html", ctx, q=q, res=res, sem=sem, notice=notice,
                      fil=fil, fopts=library_filter.options(ctx.conn, ctx.uid),
                      hl=queries.split_highlight, nav="search", selected="")  # fmt: skip

    @app.get("/search/fragment", response_class=HTMLResponse)
    def search_fragment(request: Request, ctx: Ctx = Depends(get_ctx), q: str = "",
                        compact: bool = False, type: str = "", kind: str = "", status: str = "",
                        collection: str = "", country: str = ""):  # fmt: skip
        """Result list as an HTML fragment for live search (same query, filters and scoping as
        /search).

        compact=1 is a short list: top rows only, no semantic search (embedding call).
        """
        q = q.strip()[:200]
        if len(q) < LIVE_MIN_CHARS:
            return HTMLResponse("", headers={"Cache-Control": "no-store"})
        fil = library_filter.clean(ctx.conn, ctx.uid, {
            "type": type, "kind": kind, "status": status, "collection": collection,
            "country": country})  # fmt: skip
        res = queries.search(ctx.conn, ctx.uid, q, limit=4 if compact else 20, filters=fil)
        sem, notice = [], None
        if not compact:
            sem, notice = queries.semantic_entries(ctx.conn, settings, ctx.uid, q, filters=fil)
            seen = {r["id"] for r in res["entries"]}
            sem = [r for r in sem if r["id"] not in seen]
        return respond(
            request, "_search_results.html",
            {"q": q, "res": res, "sem": sem, "notice": notice, "compact": compact,
             "hl": queries.split_highlight},
            ctx.lang, headers={"Cache-Control": "no-store"},
        )  # fmt: skip

    # ---- map -----------------------------------------------------------------------------

    def place_features(ctx: Ctx, rows: list[dict]) -> dict:
        def label(kind):
            with i18n.use_lang(ctx.lang):
                return present.place_kind_label(kind)
        feats = []
        for r in rows:
            p = r["payload"] or {}
            feats.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
                "properties": {
                    "id": str(r["id"]), "title": entry_title(r),
                    "category": p.get("category") or "",
                    "kind": str(p.get("kind") or ""),
                    "kind_label": label(p.get("kind")),
                    "summary": str(p.get("summary") or ""),
                    "highlights": present.dedupe_highlights(as_list(p.get("highlights"))),
                    "address": str(p.get("address") or p.get("city") or ""),
                    "maps_url": maps_link(p),
                    "photo": photo_url(p),
                    "conf": r["geo_confidence"] or "exact",
                    "source_id": str(r["source_id"]) if r["source_id"] else "",
                    "source_title": r["source_title"] or "",
                },
            })  # fmt: skip
        return {"type": "FeatureCollection", "features": feats}

    @app.get("/map", response_class=HTMLResponse)
    def map_page(request: Request, ctx: Ctx = Depends(get_ctx), category: str = "",
                 focus: str = ""):  # fmt: skip
        category = category[:200]
        # Every place is sent, whatever the category: the page filters in place (no reload, no
        # fetch) and the same URL still opens filtered. `category` only picks what starts visible.
        every = queries.map_places(ctx.conn, ctx.uid, None)
        rows, unpinned = queries.split_pins(every)
        pins = {r["id"] for r in rows}
        unpinned_by: dict[str, int] = {}
        for r in every:
            if r["id"] not in pins:
                c = str((r["payload"] or {}).get("category") or "")
                if c:
                    unpinned_by[c] = unpinned_by.get(c, 0) + 1
        visible = {r["id"] for r in rows
                   if not category or str((r["payload"] or {}).get("category") or "") == category}
        return render(request, "map.html", ctx, nav="map", rows=rows, category=category,
                      unpinned=unpinned,
                      unpinned_by=unpinned_by, visible=visible, snap_ns=account_key(ctx.uid),
                      places=place_features(ctx, rows),
                      focus=parse_focus(focus), selected=parse_focus(focus))  # fmt: skip

    @app.get("/map/places.json")
    def places_json(ctx: Ctx = Depends(get_ctx), category: str = Query("", max_length=200)):
        rows, _ = queries.split_pins(queries.map_places(ctx.conn, ctx.uid, category or None))
        return JSONResponse(place_features(ctx, rows), headers={"Cache-Control": "no-store"})

    @app.get(TILES_ROUTE)
    def tiles(ctx: Ctx = Depends(get_ctx)):
        # FileResponse implements HTTP Range (206) and conditional requests.
        if not settings.web_tiles_file.is_file():
            raise HTTPException(404)
        return FileResponse(settings.web_tiles_file, media_type="application/octet-stream",
                            headers={"Cache-Control": "private, max-age=3600"})  # fmt: skip

    # ---- ask: AI chat over the user's own library (local LLM only) ---------------------------
    # GET pages are read-only. The two POST routes are the app's only writers (chat history) and
    # check the request origin. Everything the model says is untrusted: see web/ask.py.

    def ask_user_content(question: str, filters: dict) -> dict:
        return {"text": question, **({"filters": filters} if filters else {})}

    def ask_thread(conn, uid, msgs: list[dict]) -> list[dict]:
        out = []
        for m in msgs:
            c = m["content"] or {}
            if m["role"] == "user":
                out.append({"role": "user", "text": str(c.get("text") or ""),
                            "filters": library_filter.labels(conn, uid, library_filter.stored(
                                conn, uid, c.get("filters")))})  # fmt: skip
            else:
                view = ask.resolve_answer(conn, uid, c)
                view["mid"] = str(m["id"])
                out.append({"role": "assistant", "view": view})
        return out

    @app.get("/ask", response_class=HTMLResponse)
    @app.get("/ask/{chat_id}", response_class=HTMLResponse)
    def ask_page(request: Request, ctx: Ctx = Depends(get_ctx), chat_id: uuid.UUID | None = None):
        jobs: ask_jobs.AskJobs = app.state.ask_jobs
        if chat_id is None:
            if request.query_params.get("new") == "1":
                jobs.remember(ctx.uid, None)
            else:
                try:
                    # A savepoint keeps a failed lookup from poisoning the page's connection.
                    with ctx.conn.transaction():
                        active = jobs.active_chat(ctx.uid)
                        if ctx.uid not in jobs.active:
                            recent = ask_db.recent_chat(ctx.conn, ctx.uid)
                            active = recent["id"] if recent else None
                        if active and ask_db.get_chat(ctx.conn, ctx.uid, active):
                            jobs.remember(ctx.uid, active)
                            return RedirectResponse(f"/ask/{active}", status_code=303,
                                                    headers={"Cache-Control": "no-store"})
                except Exception:  # noqa: BLE001 (resume is optional; always show a usable page)
                    logger.exception("ask: resuming the chat failed")
        chat, thread = None, []
        if chat_id:
            chat = ask_db.get_chat(ctx.conn, ctx.uid, chat_id)
            if not chat:
                raise HTTPException(404)
            thread = ask_thread(ctx.conn, ctx.uid, ask_db.chat_messages(ctx.conn, ctx.uid, chat_id))
        last = next((m["view"] for m in reversed(thread) if m["role"] == "assistant"), None)
        job = jobs.get(ctx.uid, chat_id) if chat_id else None
        running = bool(job and job.running)
        if chat_id:
            jobs.remember(ctx.uid, chat_id)
        waiting = bool(thread) and thread[-1]["role"] == "user"
        resp = render(request, "ask.html", ctx, nav="ask", selected="", chat=chat, thread=thread,
                      chats=ask_db.list_chats(ctx.conn, ctx.uid), last_view=last,
                      fopts=library_filter.options(ctx.conn, ctx.uid),
                      retry=waiting and not running, running=waiting and running,
                      max_question=ask.MAX_QUESTION)  # fmt: skip
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def ask_store(uid, chat_id, question: str, retry: bool, filters: dict | None = None):
        """Store the user's message (new chat if needed) with its filters. Runs in a thread.
        A retry or a resend answers the stored question with the filters stored with it."""
        filters = filters or {}
        with contextlib.closing(db.connect(settings)) as w:  # the one write path
            history: list[dict] = []
            if chat_id is None:
                chat_id = ask_db.create_chat(w, uid, ask_db.make_title(question))
                ask_db.add_message(w, uid, chat_id, "user", ask_user_content(question, filters))
            else:
                history = ask_db.chat_messages(w, uid, chat_id)
                if retry:  # answer the question that is already stored, do not store it twice
                    if not history or history[-1]["role"] != "user":
                        raise LookupError("nothing to retry")
                    question = str((history[-1]["content"] or {}).get("text") or "")
                    filters = library_filter.stored(w, uid, (history[-1]["content"] or {}
                                                            ).get("filters"))  # fmt: skip
                    history = history[:-1]
                elif (history and history[-1]["role"] == "user"
                      and str((history[-1]["content"] or {}).get("text") or "") == question):
                    # the same question is still unanswered (a resend after the stream died
                    # before "start"): answer it once, do not store it twice
                    filters = library_filter.stored(w, uid, (history[-1]["content"] or {}
                                                            ).get("filters"))  # fmt: skip
                    history = history[:-1]
                else:
                    ask_db.add_message(w, uid, chat_id, "user", ask_user_content(question, filters))
            w.commit()
        return chat_id, question, history, filters

    def ask_retrieve(uid, question: str, history: list[dict], filters: dict | None = None):
        """Search the library for the question and build the prompt. Runs in a thread."""
        prev = ask.previous_question(history)
        with contextlib.closing(db.connect(settings)) as r:
            r.read_only = True
            retrieved = ask.retrieve(r, settings, uid, question, prev,
                                     carry=ask.previous_cited(history), filters=filters)
        return retrieved, ask.build_messages(question, retrieved, history)

    def ask_chips(uid, question: str, answer: dict, retrieved, lang: str) -> list[str]:
        """The next-search chips (see ask.next_chips). Runs in a thread, never raises."""
        return ask.next_chips(settings, uid, question, answer, retrieved, lang)[0]

    def ask_more(uid, answer: dict, retrieved) -> list[str]:
        """Ids for the "show more" control (see ask.more_entries). Runs in a thread."""
        try:
            with contextlib.closing(db.connect(settings)) as r:
                r.read_only = True
                return ask.more_entries(r, uid, retrieved, answer)
        except Exception:  # noqa: BLE001  (an extra; the answer is stored without it)
            logger.exception("ask: listing more entries failed")
            return []

    def ask_finish(uid, chat_id, content: dict, lang: str) -> dict:
        """Store the validated answer and render what the browser swaps in. Runs in a thread."""
        with contextlib.closing(db.connect(settings)) as w:
            mid = ask_db.add_message(w, uid, chat_id, "assistant", content)
            w.commit()
        return ask_render(uid, chat_id, content, mid, lang)

    def ask_stored(uid, chat_id, lang: str) -> dict | None:
        """The chat's newest message rendered as a `done` payload when it is an answer (a retry
        after the answer was already stored); None otherwise. Runs in a thread."""
        with contextlib.closing(db.connect(settings)) as r:
            r.read_only = True
            msgs = ask_db.chat_messages(r, uid, chat_id)
        if not msgs or msgs[-1]["role"] != "assistant":
            return None
        return ask_render(uid, chat_id, msgs[-1]["content"] or {}, msgs[-1]["id"], lang)

    def ask_render(uid, chat_id, content: dict, mid, lang: str) -> dict:
        with contextlib.closing(db.connect(settings)) as r:
            r.read_only = True
            view = ask.resolve_answer(r, uid, content)
            view["mid"] = str(mid)
            chat = ask_db.get_chat(r, uid, chat_id)
            chats = ask_db.list_chats(r, uid)
        env = templates.env
        common = {"tiles_ok": settings.web_tiles_file.is_file(), "chats": chats, "chat": chat,
                  "v": view}  # fmt: skip
        with i18n.use_lang(lang):
            return {
                "chat_id": str(chat_id), "title": chat["title"] if chat else "",
                "message_html": env.get_template("_ask_message.html").render(follow=True, **common),
                "aside_html": env.get_template("_ask_aside.html").render(**common),
                "recent_html": env.get_template("_ask_recent.html").render(**common),
            }  # fmt: skip

    def ask_started(uid, chat_id, lang: str) -> dict:
        """The sidebar and title as soon as the chat exists, so a failed answer still shows them."""
        with contextlib.closing(db.connect(settings)) as r:
            r.read_only = True
            chat = ask_db.get_chat(r, uid, chat_id)
            chats = ask_db.list_chats(r, uid)
        with i18n.use_lang(lang):
            recent = templates.env.get_template("_ask_recent.html").render(chats=chats, chat=chat)
        return {"title": chat["title"] if chat else "", "recent_html": recent}

    async def ask_run(job: ask_jobs.Job, chat_id, question: str, retry: bool, lang: str,
                      filters: dict | None = None):
        """The background job: status, start, snap (live text), then one terminal event, done
        (validated html) or error (kind). Holds the single Ask slot for its whole life and frees
        it before the terminal event goes out. Nobody's disconnect reaches it; only app shutdown
        cancels it."""
        lock = app.state.ask_lock
        outcome: tuple[str, dict] = ("error", {"kind": "internal"})
        stream = nxt = None
        try:
            job.emit("status", {"phase": "search"})
            try:
                chat_id, question, history, filters = await run_in_threadpool(
                    ask_store, job.uid, chat_id, question, retry, filters)
            except LookupError:
                outcome = ("error", {"kind": "gone"})
                if retry and chat_id is not None:
                    try:  # the answer finished and was stored; the stream just never said so
                        stored = await run_in_threadpool(ask_stored, job.uid, chat_id, lang)
                    except Exception:  # noqa: BLE001
                        logger.exception("ask: reading the stored answer failed")
                        stored = None
                    if stored:
                        outcome = ("done", stored)
                return
            except Exception:  # noqa: BLE001  (the page must answer with a sentence, not a trace)
                logger.exception("ask: preparing the answer failed")
                return
            app.state.ask_jobs.remember(job.uid, chat_id)
            job.chat_id = chat_id  # known from here on: the chat can be re-opened while we search
            try:
                started = await run_in_threadpool(ask_started, job.uid, chat_id, lang)
            except Exception:  # noqa: BLE001  (cosmetic; the answer can still run)
                logger.exception("ask: rendering the sidebar failed")
                started = {}
            job.emit("start", {"chat_id": str(chat_id), **started})
            try:
                retrieved, messages = await run_in_threadpool(
                    ask_retrieve, job.uid, question, history, filters)
            except Exception:  # noqa: BLE001
                logger.exception("ask: searching the library failed")
                return
            job.emit("status", {"phase": "answer"})
            loop = asyncio.get_running_loop()
            deadline = loop.time() + settings.llm_timeout_s
            stream = llm.chat_stream(settings, messages, max_tokens=ASK_MAX_TOKENS,
                                     read_timeout=settings.llm_timeout_s,
                                     temperature=ask.ANSWER_TEMPERATURE)
            raw, shown, last_snap = "", None, 0.0
            try:
                while True:
                    nxt = asyncio.ensure_future(stream.__anext__())
                    left = deadline - loop.time()
                    if left <= 0:
                        raise TimeoutError
                    finished, _pending = await asyncio.wait({nxt}, timeout=left)
                    if not finished:
                        raise TimeoutError
                    try:
                        piece = nxt.result()
                    except StopAsyncIteration:
                        break
                    finally:
                        nxt = None
                    raw += piece
                    if len(raw) > ASK_MAX_RAW:
                        break
                    now = time.monotonic()
                    if now - last_snap >= ASK_SNAP_S:
                        parts = ask.live_parts(raw)
                        if parts != shown:
                            shown, last_snap = parts, now
                            job.emit("snap", {"parts": parts})
            except llm.LLMBusy:
                outcome = ("error", {"kind": "busy"})
                return
            except TimeoutError:
                logger.warning("ask: the LLM did not finish within %ss", settings.llm_timeout_s)
                outcome = ("error", {"kind": "timeout"})
                return
            except llm.LLMError as e:
                logger.warning("ask: LLM unavailable: %s", e)
                outcome = ("error", {"kind": "llm"})
                return
            answer = ask.parse_reply(raw, retrieved)
            if not answer["parts"]:
                outcome = ("error", {"kind": "llm"})
                return
            answer["followups"] = await run_in_threadpool(
                ask_chips, job.uid, question, answer, retrieved, lang)
            content = {**answer, "checked": {"entries": retrieved.n_entries,
                                             "transcripts": retrieved.n_transcripts}}  # fmt: skip
            if more := await run_in_threadpool(ask_more, job.uid, answer, retrieved):
                content["more"] = more
            try:
                payload = await run_in_threadpool(ask_finish, job.uid, chat_id, content, lang)
            except Exception:  # noqa: BLE001
                logger.exception("ask: storing the answer failed")
                return
            outcome = ("done", payload)
        finally:
            ask_release(lock)
            if nxt is not None and not nxt.done():
                nxt.cancel()  # unwinds the upstream request by itself
            elif stream is not None:
                task = asyncio.ensure_future(stream.aclose())
                app.state.ask_tasks.add(task)
                task.add_done_callback(app.state.ask_tasks.discard)
            job.emit(*outcome)

    def ask_release(lock: asyncio.Lock) -> None:
        if lock.locked():
            lock.release()

    async def ask_start(uid, chat_id, question: str, retry: bool, lang: str,
                        filters: dict | None = None) -> ask_jobs.Job | None:
        """Take the Ask slot and start the job; None when the slot is taken."""
        lock = app.state.ask_lock
        if lock.locked():
            return None
        await lock.acquire()  # free, so it returns without yielding: no one can slip in
        job = app.state.ask_jobs.create(uid, chat_id)

        def _done(t: asyncio.Future) -> None:
            if job.running:  # cancelled (shutdown) or crashed: never leave a spinner or the slot
                ask_release(lock)
                job.emit("error", {"kind": "internal"})

        job.task = asyncio.ensure_future(ask_run(job, chat_id, question, retry, lang, filters))
        job.task.add_done_callback(_done)
        return job

    ASK_SSE_HEADERS = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"}

    async def busy_stream():
        yield sse("error", {"kind": "busy"})

    @app.post("/ask/send")
    async def ask_send(request: Request, ctx: Ctx = Depends(get_ctx)):
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400)
        text, retry = body.get("text"), body.get("retry") is True
        text = text.strip() if isinstance(text, str) else ""
        if not retry and not (0 < len(text) <= ask.MAX_QUESTION):
            raise HTTPException(400)
        chat_id = None
        if body.get("chat_id"):
            try:
                chat_id = uuid.UUID(str(body["chat_id"]))
            except ValueError:
                raise HTTPException(400) from None
            if not await run_in_threadpool(ask_db.get_chat, ctx.conn, ctx.uid, chat_id):
                raise HTTPException(404)
        elif retry:
            raise HTTPException(400)
        filters = await run_in_threadpool(library_filter.clean, ctx.conn, ctx.uid,
                                          body.get("filters"))
        job = await ask_start(ctx.uid, chat_id, text, retry, ctx.lang, filters)
        body_iter = job.subscribe() if job else busy_stream()
        return StreamingResponse(body_iter, media_type="text/event-stream",
                                 headers=ASK_SSE_HEADERS)  # fmt: skip

    @app.get("/ask/{chat_id}/stream")
    async def ask_attach(chat_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        """Re-attach to this user's job for this chat: the current state, then live events. Looked
        up by the caller's own user id and chat id only; anything else is the same `idle`."""
        job = app.state.ask_jobs.get(ctx.uid, chat_id)

        async def idle():
            yield sse("idle", {})

        return StreamingResponse(job.subscribe() if job else idle(),
                                 media_type="text/event-stream",
                                 headers=ASK_SSE_HEADERS)  # fmt: skip

    # ---- exports: answers and transcripts leave the app as plain text --------------------------
    # Read-only GETs, scoped by user id (another user's ids are a 404). Everything exported is
    # untrusted text: file names are sanitised to ASCII and the body is never rendered as HTML.

    def export_labels() -> dict:
        return {"general": i18n.gettext("Not from your library"),
                "sources": i18n.gettext("Sources")}  # fmt: skip

    def answer_parts(view: dict, fallback_base: str = "") -> list[dict]:
        """A resolved answer as plain parts for web/export.py (links only when they are safe)."""
        base = (settings.public_base_url.strip() or fallback_base).rstrip("/")
        base = base if safe_url(base) else ""
        parts = []
        for p in view["parts"]:
            entries = [{"n": it["n"], "title": entry_title(it["row"]),
                        "where": (it["row"]["payload"] or {}).get("city") or "",
                        "url": f"{base}/entries/{it['row']['id']}" if base else ""}
                       for it in p["entries"]]  # fmt: skip
            sources = []
            for s in p["sources"]:
                src = s["src"]
                url = (video_at(src["url"], src["platform"], s["t"]) or safe_url(src["url"])
                       or (f"{base}/sources/{src['id']}" if base else ""))
                sources.append({"title": s["title"], "url": url, "t": s["t"]})
            parts.append({"kind": p["kind"], "text": p["text"], "entries": entries,
                          "sources": sources})  # fmt: skip
        return parts

    def ask_export(view: dict) -> dict:
        """The two clipboard texts of an answer (used by _ask_message.html)."""
        parts, labels = answer_parts(view), export_labels()
        return {"md": export.answer_markdown(parts, labels),
                "wa": export.answer_whatsapp(parts, labels)}  # fmt: skip

    templates.env.globals["ask_export"] = ask_export

    def text_download(text: str, name: str, media_type: str) -> Response:
        return Response(text, media_type=f"{media_type}; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store"})  # fmt: skip

    @app.get("/ask/{chat_id}/answers/{message_id}/answer.md")
    def ask_answer_md(request: Request, chat_id: uuid.UUID, message_id: uuid.UUID,
                      ctx: Ctx = Depends(get_ctx)):  # fmt: skip
        found = ask_db.get_answer(ctx.conn, ctx.uid, chat_id, message_id)
        if not found:
            raise HTTPException(404)
        view = ask.resolve_answer(ctx.conn, ctx.uid, found["content"])
        with i18n.use_lang(ctx.lang):
            parts = answer_parts(view, str(request.base_url))  # the file is read outside
            text = export.answer_markdown(parts, export_labels(), found["question"])
        name = export.answer_filename(found["question"] or found["title"],
                                      fmt_date(datetime.now(UTC), settings.timezone))
        return text_download(text, name, "text/markdown")

    def own_transcript_or_404(ctx: Ctx, source_id: uuid.UUID) -> tuple[dict, list]:
        src = queries.get_source(ctx.conn, ctx.uid, source_id)
        segs = queries.transcript_segments(ctx.conn, ctx.uid, source_id) if src else []
        if not src or not segs:
            raise HTTPException(404)
        return src, segs

    @app.get("/sources/{source_id}/transcript.srt")
    def source_transcript_srt(source_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        src, segs = own_transcript_or_404(ctx, source_id)
        text = export.transcript_srt(segs)
        if not text:  # only untimed text: there is nothing to put in a subtitle file
            raise HTTPException(404)
        name = export.ascii_filename(src["title"], "srt", "transcript")
        return text_download(text, name, "application/x-subrip")

    @app.get("/sources/{source_id}/transcript.txt")
    def source_transcript_txt(source_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        src, segs = own_transcript_or_404(ctx, source_id)
        text = export.transcript_text(segs)
        if not text:
            raise HTTPException(404)
        name = export.ascii_filename(src["title"], "txt", "transcript")
        return text_download(text, name, "text/plain")

    @app.post("/ask/{chat_id}/delete")
    def ask_delete(chat_id: uuid.UUID, ctx: Ctx = Depends(get_ctx)):
        with write_conn(settings) as wc:
            ask_db.delete_chat(wc, ctx.uid, chat_id)
            wc.commit()
        return RedirectResponse("/ask", status_code=303)

    # ---- delete from select mode (sources list, entries list) ----------------------------------
    # The web container has no vault and a read-only media dir, so only database rows go here;
    # files and remote copies are queued for the worker in purge_items (removal.py).

    DELETE_MAX = 200

    async def picked_ids(request: Request) -> list[uuid.UUID]:
        raw = (await request.body())[:DELETE_MAX * 40].decode("utf-8", "replace")
        out: list[uuid.UUID] = []
        for v in parse_qs(raw).get("id", []):
            try:
                u = uuid.UUID(v.strip())
            except ValueError:
                continue
            if u not in out:
                out.append(u)
        return out[:DELETE_MAX]

    @app.post("/sources/delete")
    async def sources_delete(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)
        if not ids:
            return json_error(request, 400, N_("Nothing was selected."), ctx.lang)

        def run():
            with write_conn(settings) as wc:
                return removal.remove_sources(wc, ctx.uid, ids)

        try:
            res = await run_in_threadpool(run)
        except Exception:  # noqa: BLE001 - the transaction rolled back: nothing was removed
            logger.exception("source delete failed")
            return json_error(request, 500, N_("Nothing was deleted. Please try again."), ctx.lang)
        return JSONResponse({"ok": True, "removed": [str(i) for i in res.sources],
                             "entries": [str(i) for i in res.entries],
                             "busy": [str(i) for i in res.busy]},
                            headers={"Cache-Control": "no-store"})  # fmt: skip

    # ---- AI link: a signed, expiring link to the caller's own sources ---------------------------
    # reeldex only signs; nginx verifies (deploy/ai-link). Every ref must belong to the caller.

    def ai_secret() -> str | None:
        """The signing secret, or None while the feature is off (no secret file, no base URL)."""
        if not settings.ai_link_base():
            return None
        try:
            return ailink.read_secret(settings.ai_link_secret_path)
        except (OSError, ValueError):
            return None

    def ai_minutes() -> int:
        return max(1, round(settings.ai_link_ttl_s / 60)) if ai_secret() else 0

    templates.env.globals["ai_link_minutes"] = ai_minutes

    @app.post("/ai-link")
    async def ai_link_sign(request: Request, ctx: Ctx = Depends(get_ctx)):
        secret = ai_secret()
        if secret is None:
            raise HTTPException(404)
        raw = (await request.body())[:ailink.MAX_REFS * 40 + 1024].decode("utf-8", "replace")
        refs: list[str] = []
        for v in parse_qs(raw).get("ref", []):
            ref = normalize_ref(v)
            if ref is None:
                return json_error(request, 400, N_("Nothing was selected."), ctx.lang)
            if ref not in refs:
                refs.append(ref)
        if not refs:
            return json_error(request, 400, N_("Nothing was selected."), ctx.lang)
        if len(refs) > ailink.MAX_REFS:
            return json_error(request, 400, N_("Too many videos selected."), ctx.lang)

        def owned() -> bool:
            return all(find_source(ctx.conn, r, ctx.uid) is not None for r in refs)

        if not await run_in_threadpool(owned):
            raise HTTPException(404)
        path = ailink.signed_path(ctx.uid, refs, secret, settings.ai_link_ttl_s)
        return JSONResponse({"url": settings.ai_link_base() + path},
                            headers={"Cache-Control": "no-store"})  # fmt: skip

    @app.post("/entries/delete")
    async def entries_delete(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)
        if not ids:
            return json_error(request, 400, N_("Nothing was selected."), ctx.lang)

        def run():
            with write_conn(settings) as wc:
                known = {r["id"] for r in wc.execute(
                    "SELECT id FROM entries WHERE id = ANY(%s) AND user_id = %s",
                    (ids, ctx.uid))}  # fmt: skip
                removal.remove_entries(wc, settings, ctx.uid, list(known), defer_files=True)
                return known

        try:
            gone = await run_in_threadpool(run)
        except Exception:  # noqa: BLE001
            logger.exception("entry delete failed")
            return json_error(request, 500, N_("Nothing was deleted. Please try again."), ctx.lang)
        return JSONResponse({"ok": True, "removed": [str(i) for i in gone], "busy": []},
                            headers={"Cache-Control": "no-store"})  # fmt: skip

    # ---- duplicate review: plain forms, each answer is a redirect back to the page ------------

    def back_to_duplicates(error: str = "", forget: list | None = None) -> RedirectResponse:
        # forget: the entries of a merge. app.js drops their saved offline copies.
        url = present.qurl("/duplicates", error=error)
        if forget:
            url += "?" + urlencode([("forget", str(i)) for i in forget])
        return RedirectResponse(url, status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.get("/duplicates", response_class=HTMLResponse)
    def duplicates_page(request: Request, ctx: Ctx = Depends(get_ctx), error: str = "",
                        entry: uuid.UUID | None = None, page: int = 1,
                        forget: list[uuid.UUID] = Query([])):  # noqa: B008
        page = min(max(page, 1), 10_000)
        size = duplicates.PAGE_SIZE
        ids = duplicates.open_pairs(ctx.conn, ctx.uid, size, (page - 1) * size, entry)
        total = duplicates.count(ctx.conn, ctx.uid, entry)
        every = list({i for pair in ids for i in pair})
        cards = queries.entry_cards(ctx.conn, ctx.uid, every)
        facts = duplicates.facts(ctx.conn, ctx.uid, every)
        spans = dates.for_entries(ctx.conn, ctx.uid, every)
        for i, e in cards.items():
            e.update(facts.get(i, {}), dates=spans.get(i, []))
        pairs = [{"sides": [cards[a], cards[b]],
                  "keep": duplicates.richer(cards[a], cards[b])["id"]}
                 # an entry merged or deleted between the queries: its pair is left out
                 for a, b in ids if {a, b} <= cards.keys() & facts.keys()]
        return render(request, "duplicates.html", ctx, nav="entries", pairs=pairs,
                      total=total, entry=entry, page=page,
                      older=page * size < total, forget=forget[:2],
                      today=dates.today_for(settings), error=DUPLICATE_ERRORS.get(error, ""))

    @app.post("/duplicates/merge")
    async def duplicates_merge(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        keep = next((i for i in ids if str(i) == form.get("keep", [""])[0]), None)
        if len(ids) != 2 or keep is None:
            return back_to_duplicates(MERGE_MISSING[0])

        def run():
            with write_conn(settings) as wc:
                merge.merge_entries(wc, settings, ctx.uid, keep,
                                    [i for i in ids if i != keep], defer_files=True)

        try:
            await run_in_threadpool(run)
        except merge.MergeError as exc:
            return back_to_duplicates(MERGE_ERRORS.get(str(exc), MERGE_MISSING)[0])
        except Exception:  # noqa: BLE001
            logger.exception("duplicate merge failed")
            return back_to_duplicates(MERGE_FAILED[0])
        return back_to_duplicates(forget=ids)

    @app.post("/duplicates/reject")
    async def duplicates_reject(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)

        def run():
            with write_conn(settings) as wc:
                return dedupe.reject_pair(wc, ctx.uid, *ids)

        if len(ids) != 2 or not await run_in_threadpool(run):
            return back_to_duplicates(MERGE_MISSING[0])
        return back_to_duplicates()

    @app.post("/entries/merge")
    async def entries_merge(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)
        if len(ids) < 2:
            return json_error(request, 400, N_("Select at least two entries to merge."), ctx.lang)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        try:
            keep = uuid.UUID(form.get("keep", [""])[0].strip())
        except ValueError:
            keep = None
        if keep not in ids:
            return json_error(request, 400, N_("Choose a selected entry to keep."), ctx.lang)
        merged = [i for i in ids if i != keep]

        def run():
            with write_conn(settings) as wc:
                merge.merge_entries(wc, settings, ctx.uid, keep, merged, defer_files=True)

        try:
            await run_in_threadpool(run)
        except merge.MergeError as exc:
            message = MERGE_ERRORS.get(str(exc), MERGE_MISSING)[1]
            return json_error(request, 400, message, ctx.lang)
        except Exception:  # noqa: BLE001
            logger.exception("entry merge failed")
            return json_error(request, 500, MERGE_FAILED[1], ctx.lang)
        return JSONResponse({"ok": True, "kept": str(keep), "removed": [str(i) for i in merged]},
                            headers={"Cache-Control": "no-store"})  # fmt: skip

    @app.post("/entries/keep-apart")
    async def entries_keep_apart(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)
        if len(ids) != 2:
            return json_error(
                request, 400, N_("Select exactly two entries to keep apart."), ctx.lang
            )

        def run():
            with write_conn(settings) as wc:
                return dedupe.reject_pair(wc, ctx.uid, *ids)

        try:
            ok = await run_in_threadpool(run)
        except Exception:  # noqa: BLE001
            logger.exception("entry keep-apart failed")
            return json_error(request, 500, N_("Nothing was changed. Please try again."), ctx.lang)
        if not ok:
            return json_error(request, 400, N_("One or more entries were not found."), ctx.lang)
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    # ---- re-index from select mode -------------------------------------------------------------
    # Pushes the user's own sources through the current pipeline again (see
    # pipeline.reindex_sources for the caps and the "stays done" rules). Only database rows change
    # here; the worker does the work. Ids of other users are ignored exactly like in delete.

    def reindex_reply(res, skipped: int = 0) -> JSONResponse:
        return JSONResponse({"ok": True, "queued": len(res.queued), "busy": len(res.busy),
                             "over_limit": len(res.over_limit), "failed": len(res.failed),
                             "skipped": skipped},
                            headers={"Cache-Control": "no-store"})  # fmt: skip

    @app.post("/sources/reindex")
    async def sources_reindex(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)
        if not ids:
            return json_error(request, 400, N_("Nothing was selected."), ctx.lang)

        def run():
            with write_conn(settings) as wc:
                return pipeline.reindex_sources(wc, settings, ctx.uid, ids)

        try:
            res = await run_in_threadpool(run)
        except Exception:  # noqa: BLE001
            logger.exception("source reindex failed")
            return json_error(request, 500, N_("Nothing was queued. Please try again."), ctx.lang)
        return reindex_reply(res)

    @app.post("/entries/reindex")
    async def entries_reindex(request: Request, ctx: Ctx = Depends(get_ctx)):
        ids = await picked_ids(request)
        if not ids:
            return json_error(request, 400, N_("Nothing was selected."), ctx.lang)

        def run():
            with write_conn(settings) as wc:
                known = [r["id"] for r in wc.execute(
                    "SELECT id FROM entries WHERE id = ANY(%s) AND user_id = %s ORDER BY id",
                    (ids, ctx.uid))]  # fmt: skip
                rows = wc.execute(
                    "SELECT DISTINCT v.source_id, v.entry_id FROM evidence v "
                    "JOIN sources s ON s.id = v.source_id AND s.user_id = %s "
                    "WHERE v.entry_id = ANY(%s) ORDER BY v.source_id", (ctx.uid, known)
                ).fetchall()
                wc.commit()
                sids = list(dict.fromkeys(r["source_id"] for r in rows))
                with_source = {r["entry_id"] for r in rows}
                res = pipeline.reindex_sources(wc, settings, ctx.uid, sids)
                return res, len(known) - len(with_source)

        try:
            res, skipped = await run_in_threadpool(run)
        except Exception:  # noqa: BLE001
            logger.exception("entry reindex failed")
            return json_error(request, 500, N_("Nothing was queued. Please try again."), ctx.lang)
        return reindex_reply(res, skipped)

    # ---- account settings (the only writes of the web app) ------------------------------------
    # Same-origin is enforced by the middleware for every non-GET. Identity is the one every
    # other route uses (get_ctx); the user can only change their own row and avatar files.

    def wants_json(request: Request) -> bool:
        return "application/json" in (request.headers.get("accept") or "")

    @app.get("/media/avatar/{size}")
    def avatar_image(size: int, ctx: Ctx = Depends(get_ctx)):
        path = avatars.avatar_path(settings.web_avatar_dir, ctx.uid, ctx.avatar, size)
        if path is None or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/webp",
                            headers={"Cache-Control": "private, max-age=31536000, immutable"})

    def avatar_urls(token: str) -> dict:
        if not token:
            return {}
        return {str(n): f"/media/avatar/{n}?v={token}" for n in avatars.SIZES}

    @app.post("/account/avatar")
    async def avatar_upload(request: Request, ctx: Ctx = Depends(get_ctx)):
        def fail(code: str):
            status, msg = AVATAR_ERRORS[code]
            return json_error(request, status, msg, ctx.lang)

        def store(data: bytes):
            files = avatars.process_avatar(data)  # validates, crops, re-encodes (CPU work)
            try:
                with write_conn(settings) as wc:
                    token = avatars.write_files(settings.web_avatar_dir, ctx.uid, files)
                    avatars.set_avatar_token(wc, ctx.uid, token)
            except BaseException:
                avatars.prune_files(settings.web_avatar_dir, ctx.uid, keep=ctx.avatar or None)
                raise
            avatars.prune_files(settings.web_avatar_dir, ctx.uid, keep=token)
            return token

        data = avatars.multipart_file(request.headers.get("content-type", ""),
                                      await request.body(), "photo")
        try:
            token = await run_in_threadpool(store, data or b"")
        except avatars.AvatarError as e:
            return fail(e.code)
        except Exception:  # noqa: BLE001  (disk, DB: one inline message, details in the log)
            logger.exception("avatar save failed")
            return fail("failed")
        return JSONResponse({"ok": True, "urls": avatar_urls(token)},
                            headers={"Cache-Control": "no-store"})  # fmt: skip

    @app.post(VOICE_PATH)
    async def voice_transcribe(request: Request, ctx: Ctx = Depends(get_ctx)):
        """Dictation: the audio body in, the text out. Held in memory only, never stored, never
        sent to the LLM; the field it ends up in is filled by the browser."""
        def fail(code: str):
            status, msg = VOICE_ERRORS[code]
            return json_error(request, status, msg, ctx.lang)

        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in VOICE_TYPES:
            return fail("type")
        try:
            data = await request.body()
        except ClientDisconnect:  # the user left mid-upload: nobody is waiting
            return Response(status_code=400)
        if len(data) < 200:  # no real clip is this small
            return fail("empty")
        try:
            text = await asr.transcribe_voice(settings, data, f"voice.{VOICE_TYPES[ctype]}", ctype)
        except asr.VoiceError as e:
            return fail(e.kind)
        return JSONResponse({"ok": True, "text": text}, headers={"Cache-Control": "no-store"})

    @app.post("/account/avatar/remove")
    def avatar_remove(request: Request, ctx: Ctx = Depends(get_ctx)):  # no body needed
        try:
            with write_conn(settings) as wc:
                avatars.set_avatar_token(wc, ctx.uid, None)
            avatars.prune_files(settings.web_avatar_dir, ctx.uid, keep=None)
        except Exception:  # noqa: BLE001
            logger.exception("avatar remove failed")
            status, msg = AVATAR_ERRORS["failed"]
            return json_error(request, status, msg, ctx.lang)
        return JSONResponse({"ok": True, "urls": {}}, headers={"Cache-Control": "no-store"})

    DELETE_WORD = "delete"  # typed by the user; the same in every UI language

    def account_page(request: Request, ctx: Ctx, delete_error: bool = False, status: int = 200,
                     calendar_token: str | None = None):
        calendar = None
        if settings.caldav_url:  # empty: the calendar service is not offered here
            calendar = {"url": settings.caldav_url, "token": calendar_token,
                        "login": calaccess.status(ctx.conn, ctx.uid)}
        resp = respond(
            request, "account.html",
            {"user": ctx.label, "nav": "", "tiles_ok": False,
             "shell": queries.shell_counts(ctx.conn, ctx.uid), "acct": {"avatar": ctx.avatar},
             "delete_word": DELETE_WORD, "delete_error": delete_error, "calendar": calendar,
             "disk": media.disk_usage(ctx.conn, ctx.uid),
             "retention_days": settings.video_retention_days},
            ctx.lang, status_code=status, headers={"Cache-Control": "no-store"},
        )  # fmt: skip
        resp.headers[ACCOUNT_HEADER] = account_key(ctx.uid)
        return resp

    @app.get("/source", response_class=HTMLResponse)
    def source_code_page(request: Request, ctx: Ctx = Depends(get_ctx)):
        return respond(
            request, "source_code.html",
            {"user": ctx.label, "nav": "", "tiles_ok": False,
             "shell": queries.shell_counts(ctx.conn, ctx.uid), "acct": {"avatar": ctx.avatar}},
            ctx.lang,
        )  # fmt: skip

    @app.get("/account", response_class=HTMLResponse)
    def account_settings(request: Request, ctx: Ctx = Depends(get_ctx)):
        return account_page(request, ctx)

    def delete_account(uid: uuid.UUID) -> None:
        with write_conn(settings) as wc:
            accounts.delete_account(wc, uid)
            wc.commit()

    @app.post("/account/delete")
    async def account_delete(request: Request, ctx: Ctx = Depends(get_ctx)):
        # Only ever the caller's own account: the id comes from get_ctx, never from the request.
        raw = (await request.body())[:2048].decode("utf-8", "replace")
        word = (parse_qs(raw).get("confirm") or [""])[0].strip().casefold()
        if word != DELETE_WORD:
            return account_page(request, ctx, delete_error=True, status=400)
        await run_in_threadpool(delete_account, ctx.uid)
        try:  # the database is the source of truth; leftover photos must not fail the deletion
            await run_in_threadpool(avatars.prune_files, settings.web_avatar_dir, ctx.uid, None)
        except Exception:  # noqa: BLE001
            logger.exception("avatar files of a deleted account could not be removed")
        try:  # own entry photos: rows went with the account, the files go now (the worker's
            # purge items are the safety net)
            await run_in_threadpool(entry_images.remove_user_files,
                                    settings.web_entry_image_dir, ctx.uid)
        except Exception:  # noqa: BLE001
            logger.exception("entry image files of a deleted account could not be removed")
        # No redirect to the proxy's sign-out: the SSO session would log the user straight back
        # in and create a new empty account. A page of its own, rendered without a user row.
        return add_headers(respond(request, "goodbye.html", {}, ctx.lang,
                                   headers={"Cache-Control": "no-store",
                                            PURGE_HEADER: "reading"}))  # fmt: skip

    CALENDAR_ACTIONS = {"create": calaccess.create, "rotate": calaccess.rotate}

    def change_calendar_login(uid: uuid.UUID, action: str) -> str | None:
        """The new token, if this action made one. Only ever the caller's own login."""
        with write_conn(settings) as wc:
            if action == "remove":
                calaccess.remove(wc, uid)
                made = None
            else:
                made = CALENDAR_ACTIONS[action](wc, uid)
            wc.commit()
            try:  # the worker repeats this within a minute; the change itself is committed
                calaccess.write_users_file(wc, settings)
            except OSError:
                logger.exception("calendar logins file could not be written")
        return made[1] if made else None

    @app.post("/account/calendar")
    async def account_calendar(request: Request, ctx: Ctx = Depends(get_ctx)):
        if not settings.caldav_url:
            raise HTTPException(status_code=404)
        raw = (await request.body())[:2048].decode("utf-8", "replace")
        action = (parse_qs(raw).get("action") or [""])[0]
        if action != "remove" and action not in CALENDAR_ACTIONS:
            return json_error(request, 400, N_("Unknown action."), ctx.lang)
        token = await run_in_threadpool(change_calendar_login, ctx.uid, action)
        # no redirect: the token exists only in this one no-store response
        return account_page(request, ctx, calendar_token=token)

    @app.post("/account/language")
    async def set_language(request: Request, ctx: Ctx = Depends(get_ctx)):
        raw = (await request.body())[:2048].decode("utf-8", "replace")
        language = (parse_qs(raw).get("language") or [""])[0].strip().lower()
        lang = i18n.norm_lang(language)
        if lang is None or lang != language:
            return json_error(request, 400, N_("Unknown language."), ctx.lang)

        def save():
            with write_conn(settings) as wc:
                account.set_language(wc, ctx.uid, lang)

        await run_in_threadpool(save)
        if wants_json(request):
            resp: Response = JSONResponse({"ok": True, "language": lang})
        else:  # plain form post (no JS): back to the page the form was on
            resp = RedirectResponse(local_referer(request), status_code=303)
        resp.headers["Cache-Control"] = "no-store"
        resp.set_cookie(i18n.LANG_COOKIE, lang, max_age=365 * 24 * 3600, path="/",
                        samesite="lax", httponly=True, secure=request.url.scheme == "https")
        return resp

    def local_referer(request: Request) -> str:
        """Path (+query) of the Referer when it is one of our own pages, else '/'."""
        try:
            ref = urlsplit(request.headers.get("referer") or "")
        except ValueError:
            return "/"
        if ref.netloc.lower() in account.own_hosts(request.headers) and ref.path.startswith("/") \
                and not ref.path.startswith("//") and "\\" not in ref.path:
            return ref.path + (f"?{ref.query}" if ref.query else "")
        return "/"

    # ---- share target: save a link shared from another app ------------------------------------
    # GET /share only shows the screen (no side effects); the capture is the POST below, which is
    # same-origin only. What was shared is third-party text: only its first http(s) URL is used.

    @app.get("/share", response_class=HTMLResponse)
    def share_page(request: Request, ctx: Ctx = Depends(get_ctx)):
        q = request.query_params
        url = share.extract_share_url(q.get("url"), q.get("text"), q.get("title"))
        ctxd = {"url": url, "state": None, "note_max": NOTE_MAX}
        return respond(request, "share.html", ctxd, ctx.lang,
                       headers={"Cache-Control": "no-store"})

    def capture(user: str, uid, url: str, note: str) -> dict:
        with write_conn(settings) as wc:
            return share.capture_url(settings, wc, user, uid, url, note)

    @app.post("/share/capture")
    async def share_capture(request: Request, ctx: Ctx = Depends(get_ctx)):
        try:
            if "json" in request.headers.get("content-type", ""):
                body = await request.json()
            else:
                raw = (await request.body())[:20000].decode("utf-8", "replace")
                body = {k: v[0] for k, v in parse_qs(raw).items()}  # urlencoded form (no JS)
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400)
        url = share.extract_share_url(body.get("url"), body.get("text"), body.get("title"))
        # Only the separate "note" field is the owner's typing; title/text never become a note.
        note = body.get("note")
        note = notes.clean(note[:NOTE_MAX * 8] if isinstance(note, str) else "")
        out, code = {"ok": False, "status": "invalid"}, 422
        if url:
            try:
                out = await run_in_threadpool(capture, ctx.user, ctx.uid, url, note)
                out, code = {"ok": True, **out}, 200
            except share.ShareError:
                pass
        headers = {"Cache-Control": "no-store"}
        if wants_json(request):
            return JSONResponse(out, status_code=code, headers=headers)
        state = out["status"] if code == 200 else "failed"
        ctxd = {"url": url, "state": state, "source_path": out.get("path"),
                "note_saved": bool(note) and code == 200, "note_max": NOTE_MAX}
        return respond(request, "share.html", ctxd, ctx.lang,
                       status_code=code, headers=headers)

    # ---- installable app (PWA): manifest, service worker, offline page ------------------------
    # None of these carry user data. The manifest link uses crossorigin="use-credentials" because
    # the whole site sits behind the proxy's session cookie.

    @app.get("/manifest.webmanifest")
    def manifest() -> JSONResponse:
        return JSONResponse(MANIFEST, media_type="application/manifest+json",
                            headers={"Cache-Control": "no-cache"})  # fmt: skip

    sw_source = (HERE / "static" / "sw.js").read_text()

    @app.get("/sw.js")
    def service_worker() -> Response:
        pre = json.dumps(precache_urls())
        warm = json.dumps([static_url(a) for a in WARM_ASSETS])
        body = (sw_source.replace("__VERSION__", asset_version()).replace("__PRECACHE__", pre)
                .replace("__WARM__", warm))  # fmt: skip
        headers = {"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"}
        return Response(body, media_type="text/javascript", headers=headers)

    @app.get("/offline", response_class=HTMLResponse)
    def offline_page(request: Request):
        return respond(request, "offline.html", {}, headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return FileResponse(HERE / "static" / "favicon.svg", media_type="image/svg+xml",
                            headers={"Cache-Control": "public, max-age=86400"})


    async def stop_ask_jobs() -> None:
        # a running answer ends with the process; after a restart it is gone (the chat keeps the
        # question and offers a retry)
        tasks = app.state.ask_jobs.cancel_all()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    app.router.on_shutdown.append(stop_ask_jobs)
    return app
