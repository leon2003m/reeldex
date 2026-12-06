"""URL / path normalization: derive (platform, post id, canonical url, source_key).

Pure functions except `follow_short_link`, which performs a few manual, host-allowlisted
redirect hops for share links (vm.tiktok.com etc.).
"""

import hashlib
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
IG_CODE = re.compile(r"^[A-Za-z0-9_-]{5,}$")
TT_ID = re.compile(r"^\d{8,25}$")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)

YT_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}
TT_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}
TT_SHORT_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}
IG_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
REDDIT_HOSTS = {"reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com",
                "np.reddit.com", "m.reddit.com", "amp.reddit.com"}
REDDIT_ID = re.compile(r"^[a-z0-9]{2,20}$")  # comment ids reach 13 chars (2026)
REDDIT_UA_NAME = "linux:reeldex"


def reddit_user_agent() -> str:
    from . import __version__

    return f"{REDDIT_UA_NAME}:{__version__} (self-hosted archiver)"


class ResolveError(ValueError):
    """Input could not be normalized to a supported source."""


@dataclass(frozen=True)
class Resolved:
    platform: str  # youtube | tiktok | instagram | reddit | web | file
    post_id: str
    url: str  # canonical URL, or absolute path for files

    @property
    def source_key(self) -> str:
        return f"{self.platform}:{self.post_id}"


def extract_url(text: str) -> str | None:
    m = URL_RE.search(text)
    return m.group(0).rstrip(".,);]") if m else None


def follow_short_link(url: str, allowed_hosts: set[str], max_hops: int = 5) -> str:
    """Follow redirects manually; every hop must stay on allowed_hosts. Returns final URL."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(max_hops):
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError as e:
            raise ResolveError(f"invalid redirect target: {e}") from e
        if host not in allowed_hosts:
            raise ResolveError(f"redirect left allowed hosts: {host}")
        if not _needs_follow(url):
            return url
        ua = reddit_user_agent() if host in REDDIT_HOSTS else "Mozilla/5.0"
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        try:
            with opener.open(req, timeout=15):
                return url
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            if e.code in (301, 302, 303, 307, 308) and loc:
                try:
                    url = urllib.request.urljoin(url, loc)
                except ValueError as e:  # a Location like "http://[x"
                    raise ResolveError(f"invalid redirect target: {e}") from e
                continue
            raise ResolveError(f"short link returned HTTP {e.code}") from e
        except OSError as e:
            raise ResolveError(f"short link unreachable: {e}") from e
    raise ResolveError("too many redirects")


def _is_ig_share(url: str) -> bool:
    return urlsplit(url).path.startswith("/share/")


def _needs_follow(url: str) -> bool:
    """True for share links that only redirect to the real post (worth a request)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if host in TT_SHORT_HOSTS:
        return True
    if host in TT_HOSTS and parts.path.startswith("/t/"):
        return True
    if host in REDDIT_HOSTS:
        segs = [x for x in parts.path.split("/") if x]
        return len(segs) >= 3 and segs[-2] == "s"
    return host in IG_HOSTS and _is_ig_share(url)


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def resolve_input(raw: str, short_link_resolver: Callable[[str], str] | None = None) -> Resolved:
    """Normalize a URL (or text containing one) or an existing local file path."""
    raw = raw.strip()
    if not raw:
        raise ResolveError("empty input")
    if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I):
        # not a URL: local file, or free text containing a URL
        p = Path(raw).expanduser()
        if p.is_file():
            p = p.resolve()
            return Resolved("file", _hash_file(p)[:32], str(p))
        found = extract_url(raw)
        if found is None:
            raise ResolveError(f"not a URL and not an existing file: {raw[:80]!r}")
        raw = found
    return _resolve_url(raw, short_link_resolver or _default_follow)


def _default_follow(url: str) -> str:
    return follow_short_link(url, TT_HOSTS | TT_SHORT_HOSTS | IG_HOSTS | REDDIT_HOSTS)


MAX_FOLLOW_DEPTH = 3


def _follow_once(host: str, path: str, follow: Callable[[str], str], depth: int) -> Resolved:
    if depth >= MAX_FOLLOW_DEPTH:
        raise ResolveError("too many nested share links")
    src = f"https://{host}{path}"
    dst = follow(src)
    if dst == src:
        raise ResolveError("share link did not redirect to a post")
    return _resolve_url(dst, follow, depth + 1)


def _resolve_url(raw: str, follow: Callable[[str], str], depth: int = 0) -> Resolved:
    try:
        parts = urlsplit(raw)
    except ValueError as e:  # e.g. "https://[x"
        raise ResolveError(f"invalid URL: {e}") from e
    if parts.scheme.lower() not in ("http", "https"):
        raise ResolveError(f"unsupported scheme: {parts.scheme!r}")
    if parts.username or parts.password:
        raise ResolveError("URLs with credentials are not accepted")
    host = (parts.hostname or "").lower().rstrip(".")
    segs = [s for s in parts.path.split("/") if s]
    query = dict(kv.split("=", 1) if "=" in kv else (kv, "") for kv in parts.query.split("&") if kv)

    if host == "youtu.be":
        return _yt(segs[0] if segs else "")
    if host in YT_HOSTS:
        if segs[:1] == ["watch"]:
            return _yt(query.get("v", ""))
        if len(segs) >= 2 and segs[0] in ("shorts", "live", "embed", "v"):
            return _yt(segs[1])
        return _web(parts)
    if host in TT_SHORT_HOSTS or (host in TT_HOSTS and segs[:1] == ["t"]):
        return _follow_once(host, parts.path, follow, depth)
    if host in TT_HOSTS:
        if len(segs) >= 3 and segs[0].startswith("@") and segs[1] in ("video", "photo"):
            return _tt(segs[2], segs[0], segs[1])
        if len(segs) == 2 and segs[0] == "v":
            return _tt(segs[1].removesuffix(".html"), None, "video")
        return _web(parts)
    if host == "redd.it":
        return _reddit(segs[0] if segs else "", None, None)
    if host in REDDIT_HOSTS:
        if len(segs) >= 3 and segs[-2] == "s":
            return _follow_once(host, parts.path, follow, depth)
        if "comments" in segs[:-1]:
            i = segs.index("comments")
            sub = segs[i - 1] if i >= 2 and segs[i - 2] == "r" else None
            cid = segs[i + 3] if len(segs) > i + 3 else None
            return _reddit(segs[i + 1], cid, sub)
        return _web(parts)
    if host in IG_HOSTS:
        if segs[:1] == ["share"]:
            return _follow_once(host, parts.path, follow, depth)
        # /reel/CODE, /reels/CODE, /p/CODE, /tv/CODE, /<user>/reel/CODE
        for i, s in enumerate(segs):
            if s in ("reel", "reels", "p", "tv") and i + 1 < len(segs):
                code = segs[i + 1]
                if not IG_CODE.match(code):
                    break
                return Resolved("instagram", code, f"https://www.instagram.com/reel/{code}/")
        return _web(parts)
    return _web(parts)


TRACKING_PARAM = re.compile(r"^(utm_.*|fbclid|gclid|msclkid|igshid|mc_cid|mc_eid)$", re.I)


def _web(parts) -> Resolved:
    """Any other http(s) link: an article, a page, a post we do not know. The canonical form
    drops the fragment, default ports and tracking parameters, so the same page shared twice
    from different apps is one source."""
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or ("." not in host and ":" not in host):
        raise ResolveError("URL has no usable host")
    try:
        port = parts.port
    except ValueError as e:
        raise ResolveError("invalid port") from e
    scheme = parts.scheme.lower()
    netloc = f"[{host}]" if ":" in host else host
    if port and port != (443 if scheme == "https" else 80):
        netloc += f":{port}"
    query = "&".join(
        kv for kv in parts.query.split("&") if kv and not TRACKING_PARAM.match(kv.split("=")[0])
    )
    url = urlunsplit((scheme, netloc, parts.path or "/", query, ""))
    return Resolved("web", hashlib.sha256(url.encode()).hexdigest()[:24], url)


def _reddit(post: str, comment: str | None, sub: str | None) -> Resolved:
    post = post.lower()
    if sub and not re.fullmatch(r"\w{1,30}", sub):
        sub = None
    sub = sub.lower() if sub else sub
    if not REDDIT_ID.match(post):
        raise ResolveError(f"invalid Reddit post id: {post[:20]!r}")
    base = f"https://www.reddit.com/r/{sub}/comments/{post}/" if sub else (
        f"https://www.reddit.com/comments/{post}/")
    if comment:
        comment = comment.lower()
        if not REDDIT_ID.match(comment):
            return Resolved("reddit", post, base)  # a trailing word, not a comment id
        return Resolved("reddit", f"{post}:{comment}", f"{base}_/{comment}/")
    return Resolved("reddit", post, base)


def _yt(vid: str) -> Resolved:
    if not YT_ID.match(vid):
        raise ResolveError(f"invalid YouTube video id: {vid[:20]!r}")
    return Resolved("youtube", vid, f"https://www.youtube.com/watch?v={vid}")


def _tt(vid: str, user: str | None, kind: str) -> Resolved:
    if not TT_ID.match(vid):
        raise ResolveError(f"invalid TikTok video id: {vid[:30]!r}")
    if user:
        return Resolved("tiktok", vid, f"https://www.tiktok.com/{user}/{kind}/{vid}")
    return Resolved("tiktok", vid, f"https://www.tiktok.com/@_/video/{vid}")
