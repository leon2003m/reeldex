"""Stage 2: download the video + metadata with yt-dlp (or import a local file)."""

import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .. import ytdlp_hook
from ..config import Settings
from ..kinds import VIDEO, source_kind
from ..logging_setup import log
from ..netsafe import HTTPStatusError
from ..poi import clean_poi
from ..sponsorblock import chapter_segments, lookup_segments, merge_segments
from . import nonvideo, reddit
from .base import PermanentError, StageContext, register

logger = logging.getLogger(__name__)

AUTH_HINTS = re.compile(
    r"login|log in|sign in|cookies|private|rate-limit|authenticat|age-restricted|confirm you",
    re.I,
)
# yt-dlp answers that mean "there is no video here" (deleted, never existed, a photo post),
# as opposed to a network or service problem that a retry may fix
NO_VIDEO_HINTS = re.compile(
    r"unsupported url|no video|video unavailable|not available|does not exist|isn't available"
    r"|has been (removed|deleted)|HTTP Error (404|410)|page not found|not found",
    re.I,
)
RATE_LIMIT_HINTS = re.compile(r"rate.?limit|too many requests|HTTP Error 429", re.I)
LOGIN_HINTS = re.compile(r"log.?in|sign.?in|cookies", re.I)
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv"}
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".oga", ".wav", ".flac", ".aac"}
MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS
MIME_EXT = {
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/x-matroska": ".mkv", "video/x-msvideo": ".avi",
    "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/aac": ".aac",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav", "audio/flac": ".flac",
    "audio/x-flac": ".flac", "audio/webm": ".webm",
}  # fmt: skip


def cookie_path(settings: Settings, platform: str) -> Path:
    return settings.secrets_dir / f"{platform}.cookies.txt"


def check_cookie_file(path: Path) -> str | None:
    """Return a problem description if the Netscape cookie file is unusable/expired."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        return f"cookie file unreadable ({e.__class__.__name__})"
    expiries = []
    cookie_lines = 0
    for line in lines:
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.startswith("#"):
            continue
        cookie_lines += 1
        f = line.split("\t")
        if len(f) >= 7 and f[4].isdigit() and int(f[4]) > 0:
            expiries.append(int(f[4]))
    if not cookie_lines:
        return "cookie file is empty"
    if expiries and max(expiries) < time.time():
        return "all cookies in the file are expired"
    return None


def _fmt_duration(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    return f"{h} h {rem // 60} min" if h else f"{rem // 60} min"


def duration_problem(duration: float | None, settings: Settings) -> str | None:
    """Why a video of this length is refused, else None. Unknown duration is allowed."""
    limit = settings.max_video_duration_s
    if limit and duration and duration > limit:
        return (f"The video is too long ({_fmt_duration(duration)}); "
                f"the limit is {_fmt_duration(limit)}.")  # fmt: skip
    return None


def limit_problem(info: dict, settings: Settings) -> str | None:
    """Why yt-dlp info is refused before any download (live stream, too long), else None."""
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        return "Live streams are not supported."
    return duration_problem(info.get("duration"), settings)


def _size_problem(info: dict, settings: Settings) -> str | None:
    limit = settings.max_download_bytes
    parts = info.get("requested_formats") or [info]
    sizes = [p.get("filesize") or p.get("filesize_approx") or 0 for p in parts]
    if limit and sum(sizes) > limit:
        return (f"The video is too large (about {sum(sizes) // 1024**2} MiB); "
                f"the limit is {limit // 1024**2} MiB.")  # fmt: skip
    return None


def _ydl_download(url: str, outdir: Path, settings: Settings, cookiefile: Path | None) -> dict:
    import yt_dlp

    opts = {
        "outtmpl": str(outdir / "video.%(ext)s"),
        "format": settings.ytdlp_format,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "restrictfilenames": True,
        "writeinfojson": False,
        "check_formats": False,
        "match_filter": _match_filter(settings),
    }
    if settings.max_download_bytes:
        opts["max_filesize"] = settings.max_download_bytes
    if cookiefile:
        opts["cookiefile"] = str(cookiefile)
    if settings.ytdlp_proxy:
        opts["proxy"] = settings.ytdlp_proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        ytdlp_hook.install(ydl)  # optional TikTok POI; best-effort, never raises
        return ydl.sanitize_info(ydl.extract_info(url, download=True))


def _match_filter(settings: Settings):
    def check(info, *, incomplete=False):
        problem = limit_problem(info, settings)
        if problem:
            raise PermanentError(problem)
        return None

    return check


def ffprobe_duration(path: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json",
             str(path)],
            capture_output=True, text=True, timeout=60, check=True,
        )  # fmt: skip
        return float(json.loads(out.stdout)["format"]["duration"])
    except subprocess.SubprocessError, KeyError, ValueError:
        return None


class NotAVideo(Exception):
    """The link is not a video we can get (`reason`: gone | login). Not a failure: the source
    becomes a photo post or a bookmark."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail)
        self.reason = reason


class _Snapshot:
    """Re-index of a finished source: the files this stage may delete (video, frames, audio) are
    moved aside first. A failed run puts them back (the database side rolls back with the job);
    a successful one keeps the old file only if nothing replaced it and a media asset row still
    points at it. Files cannot be rolled back with the transaction, so this does it by hand."""

    def __init__(self, ctx: StageContext):
        self.ctx = ctx
        self.dir = ctx.source_dir / ".reindex-prev"
        self.moved: list[tuple[Path, Path]] = []  # (original, backup)

    def _move_back(self, orig: Path, back: Path, *, replace: bool) -> None:
        if not back.exists():
            return
        if orig.exists():
            if not replace:
                self.ctx.discard(back)  # after the commit: a rollback needs this copy
                return
            orig.unlink()
        orig.parent.mkdir(parents=True, exist_ok=True)
        back.replace(orig)

    def __enter__(self):
        out = self.ctx.source_dir
        if self.dir.is_dir():  # left by a crashed run: put its files back first
            for back in [p for p in self.dir.rglob("*") if p.is_file()]:
                self._move_back(out / back.relative_to(self.dir), back, replace=False)
            shutil.rmtree(self.dir, ignore_errors=True)
        files = [*out.glob("video.*"), *(out / "frames").glob("*")]
        files += [self.ctx.store.abs(r["path"]) for r in self.ctx.conn.execute(
            "SELECT path FROM media_assets WHERE source_id = %s AND kind = 'audio'",
            (self.ctx.source["id"],))]  # fmt: skip
        for f in files:
            if f.is_file() and not f.is_symlink():
                try:
                    back = self.dir / f.relative_to(out)
                except ValueError:
                    continue
                back.parent.mkdir(parents=True, exist_ok=True)
                f.replace(back)
                self.moved.append((f, back))
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            for orig, back in self.moved:
                if exc_type is not None:
                    self._move_back(orig, back, replace=True)
                    continue
                row = self.ctx.conn.execute(
                    "SELECT 1 FROM media_assets WHERE source_id = %s AND path = %s",
                    (self.ctx.source["id"], self.ctx.store.rel(orig)),
                ).fetchone()
                if row:
                    self._move_back(orig, back, replace=False)
                else:
                    self.ctx.discard(back)  # after the commit: a rollback needs this copy
        finally:
            if exc_type is not None:  # failed: everything is back; on success the backups stay
                shutil.rmtree(self.dir, ignore_errors=True)  # until flush_discards
        return False


@register("fetch")
def run(ctx: StageContext) -> None:
    if ctx.source.get("reindex") == "keep":
        ctx.prev_kind = source_kind(ctx.source)
        with _Snapshot(ctx):
            return _fetch(ctx)
    return _fetch(ctx)


TOKEN = ".token"  # in the aside: written after a successful download, see _aside_committed


def _aside_committed(ctx: StageContext, aside: Path) -> bool:
    """True if the run that set this aside finished and its transaction committed, so the aside
    is only a leftover (the process died before flush_discards). The token in the aside is also in
    the new video row's meta; a rolled-back run left the old row, which does not carry it. No
    token means the run died during the download: the aside is the trusted copy."""
    try:
        token = (aside / TOKEN).read_text().strip()
    except OSError:
        return False
    rows = ctx.conn.execute(
        "SELECT meta FROM media_assets WHERE source_id = %s AND user_id = %s AND kind = 'video'",
        (ctx.source["id"], ctx.user_id),
    ).fetchall()
    if not rows:  # the new run ended in a bookmark or photo post: no video row either way
        return True
    return any((r["meta"] or {}).get("fetch_token") == token for r in rows)


def _fetch(ctx: StageContext) -> None:
    """Fetch with the old video set aside: restored if the new download fails or the job does not
    commit, dropped (after the commit) otherwise."""
    outdir = ctx.source_dir
    aside = outdir / ".old-video"
    if aside.is_dir() and any(aside.iterdir()):
        if _aside_committed(ctx, aside):
            for left in aside.iterdir():
                left.unlink()  # the new video is the committed one: never restore over it
        else:
            # a killed earlier run left the good copy here: it is the trusted one, so whatever
            # video.* is in outdir (half-written download, .part files) goes and the aside
            # comes back
            for stale in outdir.glob("video.*"):
                stale.unlink(missing_ok=True)
            for left in aside.iterdir():
                if left.name != TOKEN:
                    left.replace(outdir / left.name)
    shutil.rmtree(aside, ignore_errors=True)  # an empty aside: killed before any file moved
    moved: list[tuple[Path, Path]] = []
    # also audio-only uploads (stored as video.<audio ext>)
    for old in outdir.glob("video.*"):
        aside.mkdir(exist_ok=True)
        moved.append((old, aside / old.name))
        old.replace(aside / old.name)
    token = uuid.uuid4().hex
    try:
        _fetch_new(ctx, token)
    except BaseException:
        for partial in outdir.glob("video.*"):  # half-written new download
            partial.unlink(missing_ok=True)
        for orig, back in moved:
            back.replace(orig)
        shutil.rmtree(aside, ignore_errors=True)
        raise
    if moved:
        # the old video is the only good copy until the job commits: the token marks the aside
        # as finished, and the files go after the commit (a rollback or a kill keeps them)
        (aside / TOKEN).write_text(token)
        for _, back in moved:
            ctx.discard(back)
        ctx.discard(aside / TOKEN)


def _fetch_new(ctx: StageContext, token: str = "") -> None:
    src = ctx.source
    outdir = ctx.source_dir
    # "keep" survives a re-fetch: read it before the rows go
    kept = ctx.conn.execute(
        "SELECT 1 FROM media_assets WHERE source_id = %s AND user_id = %s AND kind = 'video' "
        "AND keep = true AND deleted_at IS NULL", (src["id"], ctx.user_id)).fetchone() is not None
    # rows only: the files are held aside by _fetch (the transaction rolls rows back on failure)
    ctx.conn.execute(
        "DELETE FROM media_assets WHERE source_id = %s AND user_id = %s AND kind = 'video'",
        (src["id"], ctx.user_id),
    )
    nonvideo.reset_kind(ctx)

    if src["platform"] == "file":
        video, meta = _import_file(ctx, outdir)
    elif src["platform"] == "web":
        return nonvideo.fetch_web(ctx)
    elif src["platform"] == "reddit":
        thread = reddit.fetch_reddit(ctx)
        if thread is None:
            return  # ended as a bookmark
        video = None
        for url in (thread.post.video_url, thread.post.video_fallback):
            if url is None:
                continue
            try:
                video, meta = _download(ctx, outdir, url)
                break
            except NotAVideo as e:
                log(logger, logging.INFO, "reddit video not downloadable", source=str(src["id"]),
                    reason=e.reason)  # fmt: skip
        if video is None:  # a text or picture post, or a video we cannot get: the thread
            return reddit.store_thread(ctx, thread)
        meta = reddit.video_meta(ctx, thread, meta)
    elif src["platform"] == "tiktok" and "/photo/" in src["url"]:
        return nonvideo.fetch_tiktok_photos(ctx)  # yt-dlp does not know photo posts
    else:
        try:
            video, meta = _download(ctx, outdir)
        except NotAVideo as e:
            if src.get("reindex") == "keep" and ctx.prev_kind == VIDEO:
                # a finished video must not turn into a link or a photo post because the
                # original is gone or behind a login now: the earlier content stays
                raise PermanentError(
                    f"the original is no longer available ({e.reason}); kept the earlier copy"
                ) from e
            log(logger, logging.INFO, "not a video", source=str(src["id"]), reason=e.reason,
                detail=str(e)[:200])  # fmt: skip
            if src["platform"] == "tiktok" and e.reason == "gone":
                return nonvideo.fetch_tiktok_photos(ctx)  # maybe a photo post behind /video/
            return nonvideo.save_bookmark(ctx, e.reason)

    days = ctx.settings.video_retention_days
    # an upload has no origin URL to fetch again: never due. A kept video keeps its normal date
    # (keep overrides it), so it can expire again once keep is turned off.
    never = src["platform"] == "file"
    expires = datetime.now(UTC) + timedelta(days=days) if days > 0 and not never else None
    asset_id = ctx.add_asset("video", video, expires_at=expires,
                             meta={"bytes": video.stat().st_size,
                                   "fetch_token": token})  # fmt: skip
    if kept:
        ctx.conn.execute("UPDATE media_assets SET keep = true WHERE id = %s", (asset_id,))
    ctx.update_source(
        title=meta.get("title"),
        author=meta.get("author"),
        caption=meta.get("caption"),
        duration_s=meta.get("duration"),
    )
    _store_poi(ctx, meta)
    _store_published(ctx, meta)
    if src["platform"] == "youtube":
        _store_sponsor_segments(ctx, meta)
    log(logger, logging.INFO, "fetched", source=str(src["id"]), platform=src["platform"],
        bytes=video.stat().st_size)  # fmt: skip


def published_date(info: dict) -> str | None:
    """The post's own publish date (UTC, 'YYYY-MM-DD') from yt-dlp's info, else None."""
    ts = info.get("timestamp") or info.get("release_timestamp")
    if isinstance(ts, int | float) and not isinstance(ts, bool) and ts > 0:
        try:
            return datetime.fromtimestamp(ts, UTC).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", str(info.get("upload_date") or ""))
    if m:
        return "-".join(m.groups())
    return None


def _store_published(ctx: StageContext, meta: dict) -> None:
    """Publish date -> sources.meta.published (what a day and month without a year is resolved
    against, see dates.py). Kept when this run finds none; never fails."""
    pub = meta.get("published")
    old = ctx.source.get("meta") or {}
    if not pub or old.get("published") == pub:
        return
    ctx.update_source(meta={**old, "published": pub})


def _store_poi(ctx: StageContext, meta: dict) -> None:
    """Creator-set location tag -> sources.meta.poi (cleared when absent; never fails)."""
    poi = clean_poi(meta.get("poi"))
    old = ctx.source.get("meta") or {}
    if poi is None and "poi" not in old:
        return
    new_meta = {k: v for k, v in old.items() if k != "poi"}
    if poi:
        new_meta["poi"] = poi
    ctx.update_source(meta=new_meta)


def _store_sponsor_segments(ctx: StageContext, meta: dict) -> None:
    """SponsorBlock + clearly-sponsor chapters -> sources.meta.sponsor_segments (never fails)."""
    video_id = str(ctx.source["source_key"]).partition(":")[2]
    old_meta = ctx.source.get("meta") or {}
    looked_up = lookup_segments(ctx.settings, video_id)
    if looked_up is None:  # outage: keep what SponsorBlock said last time
        looked_up = [s for s in old_meta.get("sponsor_segments") or []
                     if isinstance(s, dict) and s.get("category") != "chapter"]  # fmt: skip
    segments = merge_segments(looked_up, chapter_segments(meta.get("chapters")))
    new_meta = {k: v for k, v in old_meta.items() if k != "sponsor_segments"}
    if segments:
        new_meta["sponsor_segments"] = segments
    ctx.update_source(meta=new_meta)
    log(logger, logging.INFO, "sponsor segments", source=str(ctx.source["id"]),
        segments=len(segments))  # fmt: skip


def _import_file(ctx: StageContext, outdir: Path) -> tuple[Path, dict]:
    src = ctx.source
    original = Path(src["url"])
    inbox = (ctx.settings.media_dir / "inbox").resolve()
    in_inbox = original.is_file() and not original.is_symlink() \
        and original.resolve().is_relative_to(inbox)  # fmt: skip
    if not original.is_file():
        # the inbox original is dropped after the first import: a re-run starts from the copy
        # `_fetch` set aside (video.* in .old-video)
        kept = sorted((outdir / ".old-video").glob("video.*"))
        if not kept:
            raise PermanentError("local file no longer exists")
        original = kept[0]
    # the retained original keeps the "video" asset name/kind even for audio-only uploads
    ext = original.suffix.lower() if original.suffix.lower() in MEDIA_EXTS else ".mp4"
    dest = outdir / f"video{ext}"
    duration = ffprobe_duration(original)
    problem = duration_problem(duration, ctx.settings)
    if problem:
        raise PermanentError(problem)
    shutil.copyfile(original, dest)
    if in_inbox:
        ctx.discard(original)  # after the commit; the stored copy is the only one that stays
    return dest, {
        "title": upload_title((src.get("meta") or {}).get("original_name") or original.name),
        "author": None,
        "caption": None,
        "duration": duration,
    }


_RANDOM_NAME = re.compile(
    r"[0-9a-f]{8}-?([0-9a-f]{4}-?){3}[0-9a-f]{12}|[0-9a-f]{16,}", re.I
)  # uuid or hex hash


def upload_title(name: str | None, cap: int = 120) -> str | None:
    """Title for an upload from its (untrusted) file name: no path, no extension, no control
    characters, capped. None when the name is missing or only random (uuid/hash): the pages then
    show the same fallback as for any untitled source."""
    base = re.split(r"[\\/]", str(name or ""))[-1]
    if Path(base).suffix.lower() in MEDIA_EXTS:
        base = Path(base).stem
    base = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", base)
    base = " ".join(base.split())[:cap].strip()
    if not base or _RANDOM_NAME.fullmatch(base):
        return None
    return base


def _download(ctx: StageContext, outdir: Path, url: str | None = None) -> tuple[Path, dict]:
    platform = ctx.source["platform"]
    cpath = cookie_path(ctx.settings, platform)
    have_cookies = cpath.is_file()
    if have_cookies:
        problem = check_cookie_file(cpath)
        if problem:
            raise PermanentError(
                f"{platform} cookies unusable: {problem}. Replace {cpath.name} in the secrets dir."
            )
    # yt-dlp rewrites its cookiejar on exit, so give it a throwaway copy; the original
    # stays untouched (read-only secrets). The copy is deleted afterwards; contents never logged.
    with tempfile.TemporaryDirectory(prefix="reeldex-ck-") as tmp:
        cookiefile = None
        if have_cookies:
            cookiefile = Path(tmp) / "cookies.txt"
            shutil.copyfile(cpath, cookiefile)
        try:
            info = _ydl_download(url or ctx.source["url"], outdir, ctx.settings, cookiefile)
        except PermanentError:
            raise
        except Exception as e:
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).strip()
            if RATE_LIMIT_HINTS.search(msg):
                # Instagram says "rate-limit" for posts that need a login too: not surely
                # temporary then, so not revived later (the normal retries still run).
                cause = e if LOGIN_HINTS.search(msg) else HTTPStatusError(429)
                raise RuntimeError(f"{platform} is rate-limiting us: {msg[:300]}") from cause
            if platform != "youtube" and NO_VIDEO_HINTS.search(msg) and not AUTH_HINTS.search(msg):
                raise NotAVideo("gone", msg) from e
            if AUTH_HINTS.search(msg):
                if platform != "youtube" and not have_cookies:
                    raise NotAVideo("login", msg) from e
                if have_cookies:
                    raise PermanentError(
                        f"{platform} refused the request although cookies are configured "
                        f"({cpath.name}); they are probably expired or invalid. yt-dlp: {msg[:300]}"
                    ) from e
                raise PermanentError(
                    f"{platform.capitalize()} returned no video: the post doesn't exist, is "
                    f"private, or needs a login (place a Netscape cookies.txt at "
                    f"<secrets_dir>/{cpath.name}). yt-dlp: {msg[:300]}"
                ) from e
            raise RuntimeError(f"download failed: {msg[:500]}") from e
    files = [p for p in outdir.glob("video.*") if p.suffix.lower() in VIDEO_EXTS]
    if not files:
        problem = _size_problem(info or {}, ctx.settings)
        if problem:
            raise PermanentError(problem)
        raise RuntimeError("yt-dlp finished but produced no video file")
    video = max(files, key=lambda p: p.stat().st_size)
    return video, {
        "title": info.get("title"),
        "author": info.get("uploader") or info.get("channel") or info.get("creator"),
        "caption": info.get("description"),
        "duration": info.get("duration") or ffprobe_duration(video),
        "chapters": info.get("chapters"),
        "poi": info.get(ytdlp_hook.INFO_KEY),
        "published": published_date(info),
    }
