"""Reddit posts and comments, read through the official Data API (app-only OAuth).

What is saved depends on what was shared:
- a COMMENT (source key `<post>:<comment>`): the chain of ancestors from the top-level comment
  down to it (always kept, a deleted ancestor as a placeholder so the chain stays readable),
  the comment itself (marked), a few of its best replies and their best reply, plus the post;
- a POST: the post and its best top-level comments with a few best replies, shallow.

Kinds: a text, link or picture post becomes kind "thread": the post and the comments are
transcript segments (one per line, no times), pictures are the frames. A post with a
reddit-hosted video stays a "video"; the discussion lines are kept in `sources.meta.thread` and
the asr stage appends them to the speech transcript, so they are searchable, exported and read
by the extract stage like any transcript.

Everything Reddit returns is untrusted third-party text. It is stored only as transcript
segments, so it travels the same paths and UNTRUSTED markers as any transcript or article.

Network: only through `reeldex.netsafe`, with an honest User-Agent (no browser spoofing).
Sources, in order: Reddit's official Data API (when the credentials file exists), a self-hosted
Redlib (reddit_redlib_url, see reddit_redlib.py), then the Arctic Shift archive
(public, no key, Reddit's own JSON; it lags for very new posts, so a post or comment
it lacks is retried by the worker and finally saved as a bookmark with the reason
"reddit_unavailable"). 429, 5xx, timeouts raise, so the worker retries. Tokens are cached in
memory and never logged. Media is fetched from Reddit's media hosts through netsafe.
"""

import base64
import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

import httpx

from ..config import Settings
from ..kinds import THREAD
from ..logging_setup import log
from ..netsafe import (
    BlockedError,
    DeadlineError,
    Fetched,
    FetchError,
    HTTPStatusError,
    TemporaryDNSError,
    WrongTypeError,
    fetch,
    status_is_temporary,
)
from ..urls import reddit_user_agent
from . import nonvideo
from .base import StageContext

logger = logging.getLogger(__name__)

JSON_TYPES = ("application/json",)
DELETED_BODIES = {"[deleted]", "[removed]"}
VIDEO_HOSTS = {"v.redd.it"}
# Post text must not pose as the owner's shared comment (the extract prompt trusts that marker).
_MARKER = re.compile(r"^(?:\s*\[SHARED COMMENT\]\s*)+", re.I)
MEDIA_HOSTS = {"i.redd.it", "v.redd.it", "preview.redd.it", "external-preview.redd.it"}
BOT_NAME_CASE = re.compile(r"(?:[_\-]bot|Bot|BOT|B0t)\d*$")
# replies that add nothing (compared after lower-casing and stripping punctuation)
LOW_VALUE = {
    "this", "lol", "lmao", "lmfao", "rofl", "haha", "hahaha", "same", "same here", "me too",
    "agreed", "agree", "true", "yes", "yep", "yeah", "no", "nope", "thanks", "thank you", "ty",
    "wow", "nice", "cool", "ok", "okay", "k", "bump", "first", "this guy", "this right here",
    "underrated", "based", "facts", "exactly", "truth", "relevant username", "username checks out",
    "came here to say this", "so true", "mood", "big mood", "oof", "yup", "ikr", "fr", "bruh",
    "1", "plus one", "upvote", "cries", "dead", "lolol", "good bot", "bad bot",
}  # fmt: skip


class RedditAuth(Exception):
    """Reddit refuses us (no app credentials, bad credentials, or a 401/403 answer)."""


class Gone(Exception):
    """The post does not exist (anymore) or is not reachable for an app."""


# ---- the tree ------------------------------------------------------------------------------


@dataclass
class Comment:
    id: str
    author: str
    body: str
    score: int
    depth: int
    stickied: bool = False
    distinguished: str | None = None
    replies: list[Comment] = field(default_factory=list)

    @property
    def deleted(self) -> bool:
        return self.body.strip() in DELETED_BODIES or not self.body.strip()


@dataclass
class Post:
    id: str
    title: str
    author: str
    subreddit: str
    body: str
    link: str | None
    score: int
    created: str | None  # YYYY-MM-DD (UTC)
    permalink: str
    images: list[str]
    video_url: str | None
    video_fallback: str | None = None


@dataclass
class Thread:
    post: Post
    comments: list[Comment]  # top level (a shared comment: one chain, top-most ancestor first)
    shared: str | None = None  # id of the shared comment
    via: str = "api"  # which source answered: "api" (Reddit) or "archive" (Arctic Shift)


def _int(v, default: int = 0) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else default


def _str(v) -> str:
    return v if isinstance(v, str) else ""


# Reply levels kept from untrusted JSON; deeper replies are cut off (no thread is this deep).
MAX_COMMENT_LEVELS = 200


def parse_comments(listing, depth: int = 0, _level: int = 0) -> list[Comment]:
    """Comments of a Reddit listing; kind "more" (load more) and anything odd is skipped.
    Replies below MAX_COMMENT_LEVELS levels are dropped."""
    out: list[Comment] = []
    if _level >= MAX_COMMENT_LEVELS:
        return out
    children = ((listing or {}).get("data") or {}).get("children") if isinstance(
        listing, dict) else None
    for ch in children or []:
        if not isinstance(ch, dict) or ch.get("kind") != "t1" or not isinstance(
                ch.get("data"), dict):
            continue
        c = comment_from(ch["data"], depth)
        c.replies = parse_comments(ch["data"].get("replies"), c.depth + 1, _level + 1)
        out.append(c)
    return out


def comment_from(d: dict, depth: int = 0) -> Comment:
    """One comment object (Reddit's or the archive's), without its replies."""
    dist = d.get("distinguished")
    return Comment(
        id=_str(d.get("id")),
        author=_str(d.get("author")) or "[deleted]",
        body=_str(d.get("body")),
        score=_int(d.get("score"), 1),
        depth=_int(d.get("depth"), depth),
        stickied=bool(d.get("stickied")),
        distinguished=dist if isinstance(dist, str) else None,
    )


def find_chain(comments: list[Comment], target: str) -> list[Comment] | None:
    """The comments from a top-level one down to `target`, or None if it is not in the tree."""
    for c in comments:
        if c.id == target:
            return [c]
        rest = find_chain(c.replies, target)
        if rest is not None:
            return [c, *rest]
    return None


# ---- the junk filter (deterministic, no model) -----------------------------------------------


def is_bot(author: str) -> bool:
    a = author.strip()
    return a.lower() == "automoderator" or bool(BOT_NAME_CASE.search(a))


def low_value(text: str) -> bool:
    """Emoji-only or a one-word agreement: nothing a reader would want to keep."""
    t = " ".join(re.sub(r"[^\w+\s]", " ", text.lower()).split())
    if not re.search(r"[^\W_]", text):
        return True  # no letter or digit at all (emoji, punctuation)
    return t in LOW_VALUE or t.replace(" ", "") in ("+1", "11")


def is_junk(c: Comment, min_score: int) -> bool:
    """True for a comment not worth keeping on its own. Members of a shared chain skip this."""
    if c.deleted or is_bot(c.author) or c.stickied or c.distinguished in ("moderator", "admin"):
        return True
    return c.score < min_score or low_value(c.body)


def _best(comments: list[Comment], n: int, min_score: int) -> list[Comment]:
    """The `n` best non-junk comments (highest score first; Reddit's own order breaks ties)."""
    good = [c for c in comments if not is_junk(c, min_score)]
    return sorted(good, key=lambda c: -c.score)[: max(n, 0)]


@dataclass
class Picked:
    comment: Comment
    role: str  # "chain" | "shared" | "reply" | "top"


def select_for_comment(chain: list[Comment], s: Settings) -> list[Picked]:
    """Ancestors and the shared comment (all kept), then its best replies and their best reply."""
    out = [Picked(c, "chain") for c in chain[:-1]] + [Picked(chain[-1], "shared")]
    for r in _best(chain[-1].replies, s.reddit_comment_replies, s.reddit_min_score):
        out.append(Picked(r, "reply"))
        out += [Picked(rr, "reply")
                for rr in _best(r.replies, s.reddit_reply_replies, s.reddit_min_score)]
    return out


def select_for_post(comments: list[Comment], s: Settings) -> list[Picked]:
    """Best top-level comments, each with its best replies, down to `reddit_post_depth`."""

    def walk(c: Comment, level: int, role: str) -> list[Picked]:
        out = [Picked(c, role)]
        if level < s.reddit_post_depth:
            for r in _best(c.replies, s.reddit_post_replies, s.reddit_min_score):
                out += walk(r, level + 1, "reply")
        return out

    out: list[Picked] = []
    for c in _best(comments, s.reddit_post_comments, s.reddit_min_score):
        out += walk(c, 0, "top")
    return out


# ---- text ----------------------------------------------------------------------------------


def _one_line(text: str, n: int) -> str:
    t = " ".join(text.split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def comment_line(p: Picked, max_chars: int) -> str:
    c = p.comment
    if c.deleted:
        return f"[deleted comment, depth {c.depth}]"
    mark = "[SHARED COMMENT] " if p.role == "shared" else ""
    return (f"{mark}u/{c.author} ({c.score} points, depth {c.depth}): "
            f"{_one_line(c.body, max_chars)}")


def post_lines(post: Post, max_chars: int) -> list[str]:
    head = f"Reddit post in r/{post.subreddit} by u/{post.author} ({post.score} points"
    head += f", {post.created})" if post.created else ")"
    lines = [f"{head}: {_one_line(post.title, 300)}"]
    body = post.body.strip()
    if body and body not in DELETED_BODIES:
        for para in body.splitlines():
            para = _MARKER.sub("", " ".join(para.split()))
            if para:
                lines.append(para[:max_chars])
    if post.link:
        lines.append(f"Link: {post.link}")
    return lines


def thread_lines(th: Thread, s: Settings) -> list[str]:
    """Post, then the picked comments, within `reddit_max_thread_chars` (the chain is first)."""
    lines = post_lines(th.post, s.reddit_max_comment_chars)
    if th.shared:
        chain = find_chain(th.comments, th.shared)
        picks = select_for_comment(chain, s) if chain else select_for_post(th.comments, s)
    else:
        picks = select_for_post(th.comments, s)
    total = sum(len(x) for x in lines)
    for p in picks:
        line = comment_line(p, s.reddit_max_comment_chars)
        if total + len(line) > s.reddit_max_thread_chars and p.role not in ("chain", "shared"):
            break
        lines.append(line)
        total += len(line)
    return lines


# ---- the post ------------------------------------------------------------------------------


def _date(ts) -> str | None:
    if isinstance(ts, int | float) and not isinstance(ts, bool) and ts > 0:
        try:
            return datetime.fromtimestamp(ts, UTC).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _is_reddit_url(url: str) -> bool:
    h = _host(url)
    return h == "redd.it" or h == "reddit.com" or h.endswith(".reddit.com") or h in MEDIA_HOSTS


def _https(url) -> str | None:
    return url if isinstance(url, str) and url.startswith("https://") else None


def _media(url) -> str | None:
    """An https URL on a Reddit media host, else None (archive JSON is not trusted for hosts)."""
    return url if _https(url) and _host(url) in MEDIA_HOSTS else None


def gallery_images(d: dict) -> list[str]:
    meta = d.get("media_metadata")
    items = ((d.get("gallery_data") or {}).get("items")) if isinstance(
        d.get("gallery_data"), dict) else None
    if not isinstance(meta, dict):
        return []
    ids = [i.get("media_id") for i in items or [] if isinstance(i, dict)] or list(meta)
    out = []
    for mid in ids:
        m = meta.get(mid)
        if not isinstance(m, dict) or m.get("status") not in (None, "valid"):
            continue
        src = m.get("s") if isinstance(m.get("s"), dict) else {}
        url = _media(src.get("u")) or _media(src.get("gif"))
        if url:
            out.append(url)
    return out


def preview_images(d: dict) -> list[str]:
    prev = d.get("preview")
    for im in (prev.get("images") if isinstance(prev, dict) else None) or []:
        src = im.get("source") if isinstance(im, dict) else None
        url = _media((src or {}).get("url"))
        if url:
            return [url]
    return []


def reddit_video(d: dict) -> dict | None:
    for key in ("secure_media", "media"):
        m = d.get(key)
        v = m.get("reddit_video") if isinstance(m, dict) else None
        if isinstance(v, dict):
            return v
    return None


def parse_post(listing) -> Post | None:
    try:
        d = listing["data"]["children"][0]["data"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(d, dict) or not _str(d.get("id")):
        return None
    cross = d.get("crosspost_parent_list")
    media = cross[0] if isinstance(cross, list) and cross and isinstance(cross[0], dict) else d
    url = _str(d.get("url_overridden_by_dest") or d.get("url"))
    video = reddit_video(d) or reddit_video(media)
    video_url = fallback = None
    if video:
        for key in ("hls_url", "dash_url"):
            u = _https(video.get(key))
            if u and _host(u) in VIDEO_HOSTS:
                if video_url is None:
                    video_url = u
                else:
                    fallback = u
    images = gallery_images(d) or gallery_images(media)
    if not images and not video_url:
        if d.get("post_hint") == "image" and _https(url) and _host(url) in MEDIA_HOSTS:
            images = [url]
        else:
            images = preview_images(d) or preview_images(media)
    link = None
    if url and not d.get("is_self") and not _is_reddit_url(url):
        link = url
    permalink = _str(d.get("permalink"))
    return Post(
        id=_str(d.get("id")), title=_str(d.get("title")),
        author=_str(d.get("author")) or "[deleted]",
        subreddit=_str(d.get("subreddit")), body=_str(d.get("selftext") or media.get("selftext")),
        link=link, score=_int(d.get("score")), created=_date(d.get("created_utc")),
        permalink=f"https://www.reddit.com{permalink}" if permalink.startswith("/") else "",
        images=images, video_url=video_url, video_fallback=fallback,
    )


def parse_thread(data, shared: str | None) -> Thread | None:
    if not isinstance(data, list) or len(data) < 2:
        return None
    post = parse_post(data[0])
    if post is None:
        return None
    comments = parse_comments(data[1])
    return Thread(post, comments, shared if shared and find_chain(comments, shared) else None)


# ---- the API -------------------------------------------------------------------------------

_TOKENS: dict[str, tuple[str, float]] = {}  # key (hash of the credentials) -> (token, expiry)
_TOKEN_LOCK = threading.Lock()
_RATE_UNTIL: dict[str, float] = {}  # host -> monotonic time before which it asked us to wait


def clear_cache() -> None:
    with _TOKEN_LOCK:
        _TOKENS.clear()
    _RATE_UNTIL.clear()


def _call(s: Settings, url: str, **kw) -> Fetched:
    """netsafe.fetch with the outcome sorted: RedditAuth (401/403), Gone (404/410),
    RuntimeError (retry: 429, 5xx, timeouts, DNS) or Unreadable (anything else permanent)."""
    host = _host(url) or "reddit"
    if time.monotonic() < _RATE_UNTIL.get(host, 0.0):
        raise RuntimeError(f"{host} rate limit: waiting for the window to reset"
                           ) from HTTPStatusError(429)
    try:
        f = fetch(url, max_bytes=s.reddit_max_bytes, timeout=s.page_timeout_s,
                  user_agent=reddit_user_agent(), accept_types=JSON_TYPES, **kw)  # fmt: skip
    except HTTPStatusError as e:
        if e.status in (401, 403):
            raise RedditAuth(f"{host} answered HTTP {e.status}") from e
        if e.status in (404, 410):
            raise Gone(f"{host} answered HTTP {e.status}") from e
        if status_is_temporary(e.status):
            if e.status == 429:
                _RATE_UNTIL[host] = time.monotonic() + min(e.retry_after or 60.0, 600.0)
            raise RuntimeError(f"{host} answered HTTP {e.status}") from e
        raise nonvideo.Unreadable(f"{host} answered HTTP {e.status}") from e
    except (TemporaryDNSError, DeadlineError) as e:
        raise RuntimeError(str(e)[:300]) from e
    except (BlockedError, WrongTypeError, FetchError) as e:
        raise nonvideo.Unreadable(str(e)[:300]) from e
    except (httpx.HTTPError, OSError) as e:
        raise RuntimeError(f"{host}: {e.__class__.__name__}: {str(e)[:200]}") from e
    _note_rate(host, f)
    return f


def _note_rate(host: str, f: Fetched) -> None:
    """Honour X-Ratelimit-*: with none left, no call before the window resets."""
    try:
        left = float(f.headers.get("x-ratelimit-remaining", "1"))
        reset = float(f.headers.get("x-ratelimit-reset", "0"))
    except ValueError:
        return
    if left < 1 and reset > 0:
        _RATE_UNTIL[host] = time.monotonic() + min(reset, 600.0)


def _token(s: Settings, creds: tuple[str, str], force: bool = False) -> str:
    key = hashlib.sha256(":".join(creds).encode()).hexdigest()
    with _TOKEN_LOCK:
        cached = _TOKENS.get(key)
        if cached and not force and time.monotonic() < cached[1]:
            return cached[0]
    basic = base64.b64encode(f"{creds[0]}:{creds[1]}".encode()).decode()
    try:
        f = _call(s, s.reddit_token_url, method="POST", data=b"grant_type=client_credentials",
                  headers={"Authorization": f"Basic {basic}",
                           "Content-Type": "application/x-www-form-urlencoded"})
        body = json.loads(f.body)
        token, ttl = body["access_token"], float(body.get("expires_in") or 3600)
        if not isinstance(token, str) or not token:
            raise ValueError("no token")
    except (Gone, nonvideo.Unreadable) as e:
        raise RedditAuth(f"Reddit refused the app credentials ({e})") from e
    except (ValueError, KeyError, TypeError) as e:
        raise RedditAuth("Reddit's token answer was unusable") from e
    with _TOKEN_LOCK:
        _TOKENS[key] = (token, time.monotonic() + max(ttl - 60.0, 30.0))
    return token


def api_query(post_id: str, comment_id: str | None, s: Settings) -> str:
    q = f"raw_json=1&sort=confidence&limit={s.reddit_fetch_limit}"
    if comment_id:
        return f"/comments/{quote(post_id)}?comment={quote(comment_id)}&context=8&depth=8&{q}"
    return f"/comments/{quote(post_id)}?depth={s.reddit_post_depth + 2}&{q}"


def load_official(s: Settings, creds: tuple[str, str], post_id: str,
                  comment_id: str | None) -> Thread:
    """The thread from Reddit's Data API (app-only OAuth). Raises RedditAuth, Gone,
    nonvideo.Unreadable or RuntimeError."""
    query = api_query(post_id, comment_id, s)
    for attempt in (0, 1):
        token = _token(s, creds, force=attempt == 1)
        try:
            f = _call(s, f"{s.reddit_api_url}{query}",
                      headers={"Authorization": f"bearer {token}"})
            break
        except RedditAuth:
            if attempt == 1:
                raise
    try:
        th = parse_thread(json.loads(f.body), comment_id)
    except RecursionError as e:  # JSON nested far deeper than any real thread
        raise nonvideo.Unreadable("Reddit's answer was nested too deeply") from e
    except ValueError as e:
        raise nonvideo.Unreadable("Reddit's answer was not JSON") from e
    if th is None:
        raise Gone("no post in Reddit's answer")
    return th


# ---- the archive (Arctic Shift): no key needed ----------------------------------------------


class Missing(Exception):
    """The archive does not hold the post or comment (yet): it lags behind Reddit."""


ARCTIC_MAX_ANCESTORS = 10


def _arctic(s: Settings, path: str) -> list[dict]:
    f = _call(s, s.reddit_arctic_url + path)
    try:
        data = json.loads(f.body)["data"]
    except RecursionError as e:  # JSON nested far deeper than any real thread
        raise nonvideo.Unreadable("the archive's answer was nested too deeply") from e
    except (ValueError, KeyError, TypeError) as e:
        raise nonvideo.Unreadable("the archive's answer was unusable") from e
    if not isinstance(data, list):
        raise nonvideo.Unreadable("the archive's answer was unusable")
    return [d for d in data if isinstance(d, dict)]


def load_archive(s: Settings, post_id: str, comment_id: str | None) -> Thread:
    """The thread from the Arctic Shift archive (Reddit's own JSON objects, public, no key).
    A shared comment: its ancestors are walked up by parent_id, its replies come from the
    comment tree below it. Raises Missing when the post or the comment is not archived yet."""
    posts = _arctic(s, f"/api/posts/ids?ids={quote(post_id)}")
    post = parse_post({"data": {"children": [{"kind": "t3", "data": posts[0]}]}}) if posts else None
    if post is None:
        raise Missing("post not in the archive")
    limit = f"limit={s.reddit_fetch_limit}&start_breadth={s.reddit_fetch_limit}"
    if comment_id is None:
        tree = _arctic(s, f"/api/comments/tree?link_id={quote(post_id)}&{limit}"
                          f"&start_depth={s.reddit_post_depth + 2}")
        return Thread(post, parse_comments({"data": {"children": tree}}), None)
    found = _arctic(s, f"/api/comments/ids?ids={quote(comment_id)}")
    if not found:
        raise Missing("comment not in the archive")
    chain = [comment_from(found[0])]
    parent = _str(found[0].get("parent_id"))
    while parent.startswith("t1_") and len(chain) <= ARCTIC_MAX_ANCESTORS:
        up = _arctic(s, f"/api/comments/ids?ids={quote(parent[3:])}")
        if not up:
            break  # an ancestor the archive lacks: the chain starts below it
        chain.append(comment_from(up[0]))
        parent = _str(up[0].get("parent_id"))
    chain.reverse()
    for i, c in enumerate(chain):
        c.depth = i  # relative to the top of what we have
    tree = _arctic(s, f"/api/comments/tree?link_id={quote(post_id)}&parent_id={quote(comment_id)}"
                      f"&{limit}&start_depth=3")
    below = parse_comments({"data": {"children": tree}}, len(chain))
    for c in below:
        if c.id == comment_id:  # the tree may hold the comment itself: take its replies
            below = c.replies
            break
    _shift_depth(below, len(chain))
    chain[-1].replies = below
    for up_c, down in zip(chain, chain[1:], strict=False):
        up_c.replies = [down]
    return Thread(post, [chain[0]], comment_id)


def _shift_depth(comments: list[Comment], depth: int) -> None:
    for c in comments:
        c.depth = depth
        _shift_depth(c.replies, depth + 1)


def load_thread(s: Settings, post_id: str, comment_id: str | None,
                sub: str | None = None) -> tuple[Thread, str]:
    """(thread, which source answered: "api" | "redlib" | "archive"). Order: Reddit's official
    API when the credentials file exists, then a self-hosted Redlib (when `reddit_redlib_url` is
    set), then the Arctic Shift archive. A source that refuses us, does not know the post or is
    unusable sends us on to the next one (the reason is logged); a transient failure of the API
    or the archive raises (the worker retries). Raises Missing when no source had it."""
    creds = s.reddit_credentials()
    if creds is not None:
        try:
            return load_official(s, creds, post_id, comment_id), "api"
        except (RedditAuth, Gone, nonvideo.Unreadable) as e:
            logger.info("reddit api could not serve %s (%s); trying the next source", post_id,
                        str(e)[:120])
    if s.reddit_redlib_url.strip():
        from . import reddit_redlib  # imports this module's models: not at the top

        try:
            return reddit_redlib.load(s, sub, post_id, comment_id), "redlib"
        except reddit_redlib.Unavailable as e:
            logger.info("redlib could not serve %s (%s); trying the next source", post_id,
                        str(e)[:160])
    if not s.reddit_archive:
        raise Missing("no Reddit source is configured or none had the post")
    return load_archive(s, post_id, comment_id), "archive"


# ---- the stage -----------------------------------------------------------------------------


def sub_of(url: str) -> str | None:
    """The subreddit in a stored canonical Reddit URL (…/r/<sub>/comments/…), if any."""
    m = re.match(r"^https://www\.reddit\.com/r/([^/]+)/", url or "")
    return m.group(1) if m else None


def split_key(source_key: str) -> tuple[str, str | None]:
    _, _, rest = source_key.partition(":")
    post, _, comment = rest.partition(":")
    return post, comment or None


def fetch_reddit(ctx: StageContext) -> Thread | None:
    """Load the thread. None: the source already ended as a bookmark ("reddit_unavailable").
    What the archive does not hold yet is retried by the worker (bounded by the job's tries),
    then it becomes the bookmark."""
    post_id, comment_id = split_key(ctx.source["source_key"])
    sid = str(ctx.source["id"])
    try:
        th, used = load_thread(ctx.settings, post_id, comment_id, sub_of(ctx.source["url"]))
    except (Missing, nonvideo.Unreadable) as e:
        job = ctx.job or {}
        if isinstance(e, Missing) and job.get("attempts", 1) < job.get("max_attempts", 1):
            raise RuntimeError(f"Reddit post not available yet: {e}") from e
        log(logger, logging.INFO, "reddit unavailable", source=sid, why=str(e)[:200])
        nonvideo.save_bookmark(ctx, "reddit_unavailable")
        return None
    th.via = used
    return th


def _meta(ctx: StageContext, th: Thread, **extra) -> dict:
    keep = ("thread", "reddit", "published")
    meta = {k: v for k, v in (ctx.source.get("meta") or {}).items() if k not in keep}
    meta["reddit"] = {"subreddit": th.post.subreddit, "post": th.post.id, "via": th.via,
                      **({"comment": th.shared} if th.shared else {})}
    if th.post.created:
        meta["published"] = th.post.created
    meta.update(extra)
    return meta


def _caption(th: Thread) -> str:
    c = f"r/{th.post.subreddit}"
    return f"{c} · {th.post.link}" if th.post.link else c


def store_thread(ctx: StageContext, th: Thread) -> None:
    """Kind "thread": the post and the comments are the text, the post's pictures the frames."""
    s = ctx.settings
    lines = thread_lines(th, s)
    nonvideo._clear_frames(ctx)
    n = nonvideo._download_images(ctx, th.post.images) if th.post.images else 0
    nonvideo._store_text(ctx, lines, None)
    ctx.update_source(title=_one_line(th.post.title, 300) or None, author=th.post.author,
                      caption=_caption(th), duration_s=None)
    ctx.update_source(meta=_meta(ctx, th))
    nonvideo._set_kind(ctx, THREAD)
    log(logger, logging.INFO, "fetched reddit thread", source=str(ctx.source["id"]),
        lines=len(lines), images=n, shared=bool(th.shared))  # fmt: skip


def video_meta(ctx: StageContext, th: Thread, info: dict) -> dict:
    """For a reddit-hosted video: the discussion goes to meta.thread (the asr stage appends it
    to the transcript); title, author and caption come from the post."""
    lines = thread_lines(th, ctx.settings)
    ctx.update_source(meta=_meta(ctx, th, thread=lines))
    body = th.post.body.strip()
    caption = "\n".join([_caption(th), *([] if body in DELETED_BODIES else [body])]).strip()
    return {**info, "title": _one_line(th.post.title, 300) or info.get("title"),
            "author": th.post.author, "caption": caption[:2000], "published": th.post.created}


def thread_segments(source: dict, start: float) -> list[dict]:
    """The discussion lines of a video post as transcript segments placed at `start`."""
    lines = (source.get("meta") or {}).get("thread")
    if not isinstance(lines, list):
        return []
    return [{"id": i, "start": start, "end": start, "text": str(x)}
            for i, x in enumerate(x for x in lines if isinstance(x, str) and x.strip())]
