"""A self-hosted Redlib instance as a Reddit source (github.com/redlib-org/redlib).

Redlib serves HTML, so this module turns its post pages into the same `Thread` model the API and
archive paths produce; the junk filter, storage and rendering are shared (see reddit.py).

Network: Redlib is an internal container (private address), which `netsafe` refuses by design, so
this module has its own small client that may talk to ONE host only: the configured
`reddit_redlib_url`. The request path is built from validated ids (sub, post id, comment id),
never from the shared URL; the body is size capped, the whole request has a deadline, and a
redirect is followed only when it stays on the base URL (at most three). Nothing found in a page
is ever requested from Redlib except through that path building.

Media: Redlib proxies pictures and video under its own paths (/img/, /preview/pre/,
/preview/external-pre/, /vid/, /hls/). They are mapped back to the real i.redd.it, preview.redd.it,
external-preview.redd.it and v.redd.it URLs and fetched from there through `netsafe` like the
other two sources' media: one media path for all sources, Redlib's proxy load stays small, and a
Redlib outage costs no pictures of a thread already read.

Anything unusable (Redlib down, answering an error, markup that changed, Reddit blocking it) is
`Unavailable`: the caller logs the reason and tries the next source.
"""

import re
import time
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from ..config import Settings
from ..urls import reddit_user_agent
from .reddit import DELETED_BODIES, Comment, Post, Thread, find_chain

SUB_RE = re.compile(r"^[A-Za-z0-9_]{1,21}$")
ID_RE = re.compile(r"^[a-z0-9]{1,20}$")
MAX_REDIRECTS = 3
MAX_DOM_DEPTH = 300  # open elements inside each other; deeper pages are not real Redlib pages
TRANSPORT: httpx.BaseTransport | None = None  # tests put a mock transport here


class Unavailable(Exception):
    """Redlib cannot serve this post right now (message: why)."""


# ---- the client ----------------------------------------------------------------------------


def build_path(sub: str | None, post_id: str, comment_id: str | None) -> str:
    """The Redlib path for a post or a comment with its parents, from validated ids only."""
    if sub is not None and not SUB_RE.match(sub):
        raise Unavailable(f"invalid subreddit name {sub[:30]!r}")
    for what, value in (("post", post_id), ("comment", comment_id)):
        if value is not None and not ID_RE.match(value):
            raise Unavailable(f"invalid {what} id {value[:30]!r}")
    base = f"/r/{sub}/comments/{post_id}/_/" if sub else f"/comments/{post_id}/_/"
    if comment_id:
        return f"{base}{comment_id}/?context=9999&sort=top"
    return f"{base}?sort=top"


def _base(s: Settings) -> tuple[str, str]:
    """(origin, scheme://host[:port]) of the configured Redlib; refuses anything but a plain
    http(s) URL without credentials."""
    parts = urlsplit(s.reddit_redlib_url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username \
            or parts.password:
        raise Unavailable("reddit_redlib_url is not a plain http(s) URL")
    try:
        port = parts.port
    except ValueError as e:
        raise Unavailable("reddit_redlib_url has an invalid port") from e
    origin = f"{parts.scheme}://{parts.hostname}" + (f":{port}" if port else "")
    return origin.lower(), origin.lower() + parts.path.rstrip("/")


def get_page(s: Settings, path: str) -> str:
    """The HTML of one Redlib page. Raises Unavailable for anything that is not a usable page."""
    origin, base = _base(s)
    url = base + path
    stop = time.monotonic() + 4 * s.page_timeout_s
    try:
        with httpx.Client(transport=TRANSPORT, timeout=s.page_timeout_s, follow_redirects=False,
                          trust_env=False,
                          headers={"User-Agent": reddit_user_agent(), "Accept": "text/html",
                                   "Accept-Encoding": "identity"}) as client:
            for _ in range(MAX_REDIRECTS + 1):
                if time.monotonic() > stop:
                    raise Unavailable("Redlib took too long")
                with client.stream("GET", url) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        url = urljoin(url, r.headers.get("location", ""))
                        sp = urlsplit(url)
                        if f"{sp.scheme}://{sp.netloc}".lower() != origin:
                            raise Unavailable("Redlib redirected away from its own address")
                        continue
                    if r.status_code != 200:
                        raise Unavailable(f"Redlib answered HTTP {r.status_code}")
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    if ctype != "text/html":
                        raise Unavailable(f"Redlib answered {ctype or 'no content type'}")
                    buf = bytearray()
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > s.reddit_redlib_max_bytes:
                            raise Unavailable("Redlib page too large")
                        if time.monotonic() > stop:
                            raise Unavailable("Redlib took too long")
                    return buf.decode("utf-8", errors="replace")
            raise Unavailable("too many redirects")
    except httpx.HTTPError as e:
        raise Unavailable(f"Redlib unreachable: {e.__class__.__name__}") from e
    except (OSError, ValueError) as e:
        raise Unavailable(f"Redlib request failed: {e.__class__.__name__}") from e


# ---- a small DOM from html.parser ----------------------------------------------------------

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
        "source", "track", "wbr"}
SKIP = {"script", "style", "svg", "template"}
BLOCK = {"p", "div", "li", "ul", "ol", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6",
         "tr", "table", "hr", "figure", "figcaption", "details", "summary"}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent", "text")

    def __init__(self, tag: str, attrs: dict | None = None, parent: Node | None = None):
        self.tag, self.attrs, self.parent = tag, attrs or {}, parent
        self.children: list[Node] = []
        self.text = ""  # for tag "#text" and "#comment"

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())

    def walk(self):
        for c in self.children:
            yield c
            yield from c.walk()

    def find(self, tag: str | None = None, cls: str | None = None, id_: str | None = None):
        for n in self.walk():
            if n.tag.startswith("#"):
                continue
            if (tag is None or n.tag == tag) and (cls is None or cls in n.classes) and (
                    id_ is None or n.attrs.get("id") == id_):
                return n
        return None

    def find_all(self, tag: str | None = None, cls: str | None = None) -> list[Node]:
        return [n for n in self.walk() if not n.tag.startswith("#")
                and (tag is None or n.tag == tag) and (cls is None or cls in n.classes)]

    def child(self, tag: str | None = None, cls: str | None = None):
        for c in self.children:
            if not c.tag.startswith("#") and (tag is None or c.tag == tag) and (
                    cls is None or cls in c.classes):
                return c
        return None


class _Builder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.cur = self.root
        self.skip = 0
        self.depth = 0
        self.comments: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self.skip:
            self.skip += tag in SKIP
            return
        if tag in SKIP:
            self.skip = 1
            return
        n = Node(tag, {k: v or "" for k, v in attrs}, self.cur)
        self.cur.children.append(n)
        if tag not in VOID:
            self.depth += 1
            if self.depth > MAX_DOM_DEPTH:
                raise Unavailable("Redlib's page is nested too deeply")
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        if not self.skip and tag not in SKIP:
            self.cur.children.append(Node(tag, {k: v or "" for k, v in attrs}, self.cur))

    def handle_endtag(self, tag):
        if self.skip:
            self.skip -= tag in SKIP
            return
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is not self.root:
            while self.cur is not n.parent:  # closes n and anything still open inside it
                self.cur = self.cur.parent
                self.depth -= 1

    def handle_data(self, data):
        if self.skip:
            return
        t = Node("#text", parent=self.cur)
        t.text = data
        self.cur.children.append(t)

    def handle_comment(self, data):
        self.comments.append(data.strip())


def parse_dom(html: str) -> tuple[Node, list[str]]:
    b = _Builder()
    b.feed(html)
    b.close()
    return b.root, b.comments


def text_of(node: Node | None, keep_links: bool = True) -> str:
    """Readable text of an element: block elements and <br> start new lines, a link whose address
    differs from its text is followed by the address (so a link in a comment is not lost)."""
    out: list[str] = []

    def rec(n: Node):
        if n.tag == "#text":
            out.append(n.text)
            return
        if n.tag in ("br", "hr"):
            out.append("\n")
            return
        if n.tag == "img":
            return
        block = n.tag in BLOCK
        if block:
            out.append("\n")
        for c in n.children:
            rec(c)
        if keep_links and n.tag == "a":
            href = n.attrs.get("href", "")
            label = text_of(n, False).strip()
            if href.startswith(("http://", "https://")) and href.rstrip("/") != label.rstrip("/") \
                    and href not in label:
                out.append(f" ({href})")
        if block:
            out.append("\n")

    if node is not None:
        rec(node)
    lines = (" ".join(line.split()) for line in "".join(out).splitlines())
    return "\n".join(line for line in lines if line)


# ---- media paths back to Reddit's hosts ----------------------------------------------------

_MEDIA = (
    (re.compile(r"^/img/([\w.\-/%~]+(?:\?[^\s#]*)?)$"), "https://i.redd.it/{0}"),
    (re.compile(r"^/preview/pre/([\w.\-/%~]+(?:\?[^\s#]*)?)$"), "https://preview.redd.it/{0}"),
    (re.compile(r"^/preview/external-pre/([\w.\-/%~]+(?:\?[^\s#]*)?)$"),
     "https://external-preview.redd.it/{0}"),
)
_VID = re.compile(r"^/(?:vid|hls)/([A-Za-z0-9]{3,20})/")
_REAL = re.compile(r"^https://(?:i|preview|external-preview)\.redd\.it/")


def real_image_url(src: str) -> str | None:
    """The Reddit-hosted address of a picture Redlib shows, or None for anything else."""
    if ".." in src.split("?")[0].split("/"):
        return None
    if _REAL.match(src):
        return src
    for rx, tmpl in _MEDIA:
        m = rx.match(src)
        if m:
            return tmpl.format(m.group(1))
    return None


def real_video_url(src: str) -> str | None:
    """The HLS playlist (video with audio) of a v.redd.it video, from a Redlib /vid/ or /hls/
    path or a v.redd.it address; the id is all that is taken."""
    m = _VID.match(src) or re.match(r"^https://v\.redd\.it/([A-Za-z0-9]{3,20})/", src)
    return f"https://v.redd.it/{m.group(1)}/HLSPlaylist.m3u8" if m else None


# ---- the post ------------------------------------------------------------------------------


def _int_title(node: Node | None, default: int = 1) -> int:
    if node is None:
        return default
    t = (node.attrs.get("title") or "").replace(",", "").strip()
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*([km]?)", " ".join(text_of(node).split()).lower())
    if m:
        return int(float(m.group(1)) * {"": 1, "k": 1000, "m": 1_000_000}[m.group(2)])
    return default


def _date(title: str) -> str | None:
    for fmt in ("%b %d %Y, %H:%M:%S UTC", "%b %d %Y, %H:%M:%S %Z", "%Y-%m-%d"):
        try:
            return datetime.strptime(title.strip()[:40], fmt).replace(tzinfo=UTC).date().isoformat()
        except ValueError:
            continue
    m = re.search(r"\d{4}-\d{2}-\d{2}", title)
    return m.group(0) if m else None


def parse_post(root: Node) -> Post | None:
    post = root.find("div", "post")
    if post is None or post.find("h1", "post_title") is None:
        return None
    title_node = post.find("h1", "post_title")
    title = " ".join(
        "".join(n.text for n in title_node.walk() if n.tag == "#text"
                and not any(p.tag in ("a", "small") for p in _parents(n, title_node))).split())
    sub = text_of(post.find("a", "post_subreddit")).removeprefix("r/")
    author = text_of(post.find("a", "post_author") or post.find("span", "post_author"))
    author = author.removeprefix("u/") or "[deleted]"
    images: list[str] = []
    video = link = None
    media = post.find("div", "post_media_content")
    if media is not None:
        for tag in media.find_all("video") + media.find_all("source"):
            src = tag.attrs.get("src", "")
            video = video or real_video_url(src)
        if video is None:
            node = media.find("a", "post_media_image")
            for src in ([node.attrs.get("href", "")] if node else []) + [
                    i.attrs.get("src", "") for i in media.find_all("img")]:
                u = real_image_url(src)
                if u:
                    images.append(u)
                    break
    gal = post.find("div", "gallery")
    if gal is not None:
        for fig in gal.find_all("figure"):
            img = fig.find("img")
            url = real_image_url(img.attrs.get("src", "")) if img else None
            if url is None and fig.find("a"):
                url = real_image_url(fig.find("a").attrs.get("href", ""))
            if url:
                images.append(url)
    node = post.find("a", id_="post_url")
    if node is not None:
        href = node.attrs.get("href", "")
        if href.startswith(("http://", "https://")) and not _is_reddit(href):
            link = href
    body = text_of(post.find("div", "post_body"))
    return Post(
        id="", title=title, author=author, subreddit=sub, body=body, link=link,
        score=_int_title(post.find("div", "post_score")),
        created=_date((post.find("span", "created") or Node("x")).attrs.get("title", "")),
        permalink="", images=images, video_url=video,
    )


def _parents(n: Node, stop: Node):
    p = n.parent
    while p is not None and p is not stop:
        yield p
        p = p.parent


def _is_reddit(url: str) -> bool:
    try:
        h = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return h == "redd.it" or h == "reddit.com" or h.endswith((".reddit.com", ".redd.it"))


# ---- the comments --------------------------------------------------------------------------


# The Nachtalb fork writes "[deleted] — view deleted comment" with a link to an undelete service.
_FORK_DELETED = re.compile(
    r"^(\[(?:deleted|removed)\]) — view deleted (?:comment|post)(?: \(\S+\))?$")


def _deleted_marker(body: str) -> str:
    m = _FORK_DELETED.match(body.strip())
    return m.group(1) if m else body


def parse_comment(node: Node, depth: int) -> Comment:
    author_node = node.find("a", "comment_author") or node.find("span", "comment_author")
    author = text_of(author_node).removeprefix("u/") or "[deleted]"
    dist = None
    if author_node is not None:
        for c in ("moderator", "admin"):
            if c in author_node.classes:
                dist = c
    body_node = node.find("div", "comment_body")
    body = _deleted_marker(text_of(body_node))
    if body_node is None:  # "(Filtered content)" or a layout we do not know: nothing to keep
        body = ""
    c = Comment(
        id=node.attrs.get("id", ""), author=author, body=body,
        score=_int_title(node.find("p", "comment_score")), depth=depth, distinguished=dist,
    )
    replies = None
    for n in node.walk():
        if n.tag == "blockquote" and "replies" in n.classes:
            replies = n
            break
    for ch in (replies.children if replies is not None else []):
        if ch.tag == "div" and "comment" in ch.classes:  # a.deeper_replies is "load more"
            c.replies.append(parse_comment(ch, depth + 1))
    return c


def _top_comments(root: Node) -> list[Node]:
    out = []
    for n in root.find_all("div", "comment"):
        if not any(p.tag == "div" and "comment" in p.classes for p in _parents(n, root)):
            out.append(n)
    return out


MAX_PARENT_HOPS = 12
_PARENT_HREF = re.compile(
    r"^(?:/r/[A-Za-z0-9_]{1,21})?/comments/([a-z0-9]{1,20})/[^/?#]*/([a-z0-9]{1,20})/?(?:[?#].*)?$")


def parent_id(root: Node, post_id: str) -> str | None:
    """The id behind the page's "Show parent comment" link (the Nachtalb fork shows only the
    shared comment and links to its parent). Only the id is taken, and only when the link points
    into the expected post; the next address is built from it by `build_path`."""
    for a in root.find_all("a"):
        if text_of(a, False).strip() != "Show parent comment":
            continue
        m = _PARENT_HREF.match(a.attrs.get("href", ""))
        if m and m.group(1) == post_id and ID_RE.match(m.group(2)):
            return m.group(2)
        return None
    return None


def _set_depths(c: Comment, depth: int) -> None:
    c.depth = depth
    for r in c.replies:
        _set_depths(r, depth + 1)


def _read(html: str, post_id: str) -> tuple[Node, Post, list[Comment]]:
    root, _ = parse_dom(html)
    post = parse_post(root)
    if post is None:
        raise Unavailable("no post in Redlib's page (markup changed or not a post page)")
    post.id = post_id
    post.body = _deleted_marker(post.body)
    if post.body.strip() in DELETED_BODIES:
        post.body = post.body.strip()
    return root, post, [parse_comment(n, 0) for n in _top_comments(root)]


def parse_thread(html: str, post_id: str, comment_id: str | None) -> Thread:
    """The Thread of a Redlib post page. Raises Unavailable when it is not a post page."""
    _, post, comments = _read(html, post_id)
    if comment_id and not find_chain(comments, comment_id):
        raise Unavailable("the shared comment is not on Redlib's page")
    return Thread(post, comments, comment_id)


def _with_ancestors(s: Settings, sub: str | None, post_id: str, root: Node,
                    comments: list[Comment], comment_id: str) -> list[Comment]:
    """The chain of the shared comment, top-most ancestor first. A page that already holds the
    ancestors (upstream Redlib honours ?context) is used as it is; otherwise the "Show parent
    comment" links are followed one page at a time, at most MAX_PARENT_HOPS, never twice to the
    same id. A parent page that cannot be read, or a chain that is still not at the top after the
    last hop, raises Unavailable on purpose: a silently truncated chain would be stored for good,
    while the archive source (tried next) has the whole chain."""
    chain = find_chain(comments, comment_id) or []
    cur, seen = comment_id, {comment_id}
    for _ in range(MAX_PARENT_HOPS + 1):
        if chain[0].id != cur:  # the page brought its own ancestors: complete
            break
        pid = parent_id(root, post_id)
        if pid is None or pid in seen:
            break
        if len(seen) > MAX_PARENT_HOPS:
            raise Unavailable("the comment chain is longer than the hop limit")
        seen.add(pid)
        root, _, page_comments = _read(get_page(s, build_path(sub, post_id, pid)), post_id)
        up = find_chain(page_comments, pid)
        if not up:
            raise Unavailable("a parent comment is not on Redlib's page")
        for c in up:  # the ancestor path only, not the siblings' replies
            c.replies = []
        for a, b in zip(up, [*up[1:], chain[0]], strict=True):
            a.replies = [b]
        chain, cur = up + chain, pid
    _set_depths(chain[0], 0)
    return chain


def load(s: Settings, sub: str | None, post_id: str, comment_id: str | None) -> Thread:
    """The thread from Redlib, a shared comment with its whole ancestor chain. Raises Unavailable
    (the caller tries the next source)."""
    root, post, comments = _read(get_page(s, build_path(sub, post_id, comment_id)), post_id)
    if not comment_id:
        return Thread(post, comments, None)
    if not find_chain(comments, comment_id):
        raise Unavailable("the shared comment is not on Redlib's page")
    return Thread(post, _with_ancestors(s, sub, post_id, root, comments, comment_id)[:1],
                  comment_id)
