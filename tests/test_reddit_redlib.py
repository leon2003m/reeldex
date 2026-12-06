# ruff: noqa: F811
"""Redlib as a Reddit source: the HTML parser, the single-host client, id validation, media
mapping and the fall-through order. Hand-made pages in tests/data/reddit/redlib_*.html follow
Redlib's templates (templates/post.html, comment.html, utils.html). No live network."""

import json
from pathlib import Path

import httpx
import pytest
from test_nonvideo import run_all, source
from test_reddit import (  # noqa: F401  (fixtures)
    COMMENT_URL,
    POST_URL,
    Api,
    api,
    creds,
    load,
    png,
    segments,
)

from reeldex.netsafe import HTTPStatusError
from reeldex.pipeline import ingest
from reeldex.stages import fetch, links, reddit
from reeldex.stages import reddit_redlib as rl

pytestmark = pytest.mark.portable

DATA = Path(__file__).parent / "data" / "reddit"
BASE = "http://redlib:8080"


def page(name: str) -> str:
    return (DATA / name).read_text()


@pytest.fixture
def redlib(monkeypatch, settings):
    """A canned Redlib behind the single-host client: path -> (status, body, headers)."""

    class Redlib:
        def __init__(self):
            self.paths: list[str] = []
            self.routes: dict[str, tuple] = {}
            self.default = ("redlib_comment.html", 200)
            self.error: Exception | None = None

        def handler(self, req: httpx.Request) -> httpx.Response:
            self.paths.append(req.url.raw_path.decode())
            if self.error:
                raise self.error
            for prefix, resp in self.routes.items():
                if self.paths[-1].startswith(prefix):
                    return resp
            name, status = self.default
            return httpx.Response(status, text=page(name) if name else "",
                                  headers={"content-type": "text/html; charset=utf-8"})

    def dead(*a, **k):  # links found in comments must not touch the network
        raise HTTPStatusError(404)

    monkeypatch.setattr(links, "fetch", dead)
    r = Redlib()
    monkeypatch.setattr(rl, "TRANSPORT", httpx.MockTransport(r.handler))
    settings.reddit_redlib_url = BASE
    return r


# ---- the parser ----------------------------------------------------------------------------


def test_parses_a_comment_page_with_its_parents(settings):
    th = rl.parse_thread(page("redlib_comment.html"), "abc123", "c4")
    assert th.shared == "c4" and th.post.subreddit == "munich" and th.post.author == "noodlefan"
    assert th.post.title == "Best ramen in Munich?"  # the flair link is not part of the title
    assert th.post.score == 321 and th.post.created == "2024-11-07"
    assert th.post.body == "Visiting next week.\nNo tourist traps please."
    lines = reddit.thread_lines(th, settings)
    body = lines[3:]
    assert body[0].startswith("u/alice (50 points, depth 0): Try Ramen")
    assert body[1] == "[deleted comment, depth 1]"
    assert body[2].startswith("u/bob (-3 points, depth 2)")
    assert body[3].startswith("[SHARED COMMENT] u/carol (12 points, depth 3): Went last month")
    assert "Get the miso ramen." in body[3] and "(https://example.com/menu)" in body[3]
    # the script in the page head holds a fake comment div: it must not be parsed
    assert sum("u/carol" in x for x in lines) == 1
    names = [x.split(" (")[0] for x in body[4:]]
    assert names == ["u/dave", "u/gina", "u/ivy", "u/kim", "u/lee"]
    assert "4 points" not in " ".join(body[4:])  # gina keeps only her best reply
    assert "1500 points" in body[6]  # "1.5k" is read from the exact title
    joined = "\n".join(lines)
    assert "RemindMeBot" not in joined and "lol" not in joined and "frank" not in joined


def test_post_page_gives_the_best_top_level_comments(settings):
    th = rl.parse_thread(page("redlib_post.html"), "abc123", None)
    assert th.shared is None and len(th.comments) == 9
    got = [p.comment.id for p in reddit.select_for_post(th.comments, settings)]
    assert got[0] == "a2" and "a1" not in got and "a3" not in got and "a4" not in got
    assert {"a5", "a9"} <= set(got) and "a2a1x" not in got and "a7" not in got


def test_moderator_and_deleted_markers():
    th = rl.parse_thread(page("redlib_post.html"), "abc123", None)
    by_id = {c.id: c for c in th.comments}
    assert by_id["a1"].distinguished == "moderator" and by_id["a1"].author == "AutoModerator"
    assert by_id["a3"].deleted and by_id["a3"].author == "[deleted]"


def test_more_replies_links_are_not_comments():
    th = rl.parse_thread(page("redlib_comment.html"), "abc123", "c4")
    shared = reddit.find_chain(th.comments, "c4")[-1]
    assert len(shared.replies) == 8 and all(r.id.startswith("r") for r in shared.replies)


def test_media_gallery_video_image_link():
    g = rl.parse_thread(page("redlib_gallery.html"), "abc123", None).post
    assert g.images == ["https://preview.redd.it/two.png?width=1080&s=def",
                        "https://i.redd.it/one.jpg"]
    v = rl.parse_thread(page("redlib_video.html"), "abc123", None).post
    assert v.video_url == "https://v.redd.it/vid1/HLSPlaylist.m3u8" and v.images == []
    i = rl.parse_thread(page("redlib_image.html"), "abc123", None).post
    assert i.images == ["https://i.redd.it/pic1.jpg"]
    link = rl.parse_thread(page("redlib_link.html"), "abc123", None).post
    assert link.link == "https://example.com/ramen-guide" and link.images == []


@pytest.mark.parametrize("src,real", [
    ("/img/abc.jpg", "https://i.redd.it/abc.jpg"),
    ("/preview/pre/x.png?width=640&s=sig", "https://preview.redd.it/x.png?width=640&s=sig"),
    ("/preview/external-pre/y.jpg?auto=webp", "https://external-preview.redd.it/y.jpg?auto=webp"),
    ("https://i.redd.it/abc.jpg", "https://i.redd.it/abc.jpg"),
    ("/thumb/a/t.jpg", None), ("/static/x.png", None), ("/img/../../etc", None),
    ("https://evil.example/img/a.jpg", None), ("//evil.example/a.jpg", None),
    ("http://127.0.0.1/img/a.jpg", None),
])
def test_media_paths_map_back_to_reddit_hosts_only(src, real):
    assert rl.real_image_url(src) == real


@pytest.mark.parametrize("src,real", [
    ("/hls/vid1/HLSPlaylist.m3u8?a=1", "https://v.redd.it/vid1/HLSPlaylist.m3u8"),
    ("/vid/vid1/720.mp4", "https://v.redd.it/vid1/HLSPlaylist.m3u8"),
    ("https://v.redd.it/vid1/DASH_720.mp4", "https://v.redd.it/vid1/HLSPlaylist.m3u8"),
    ("/vid/../x/720.mp4", None), ("https://evil.example/vid1/a.mp4", None),
])
def test_video_paths_map_to_the_hls_playlist(src, real):
    assert rl.real_video_url(src) == real


@pytest.mark.parametrize("html", ["", "<html></html>", page("redlib_blocked.html"),
                                  "<div class='post'><p>no title</p></div>"])
def test_changed_markup_or_a_blocked_page_is_unavailable(html):
    with pytest.raises(rl.Unavailable):
        rl.parse_thread(html, "abc123", None)


def test_missing_shared_comment_is_unavailable():
    with pytest.raises(rl.Unavailable, match="shared comment"):
        rl.parse_thread(page("redlib_post.html"), "abc123", "zzzz")


# ---- paths from validated ids --------------------------------------------------------------


def test_paths_are_built_from_ids():
    assert rl.build_path("munich", "abc123", None) == "/r/munich/comments/abc123/_/?sort=top"
    assert rl.build_path("munich", "abc123", "c4") == (
        "/r/munich/comments/abc123/_/c4/?context=9999&sort=top")
    assert rl.build_path(None, "abc123", None) == "/comments/abc123/_/?sort=top"


@pytest.mark.parametrize("sub,post,comment", [
    ("mun ich", "abc123", None), ("munich/../x", "abc123", None), ("a" * 22, "abc123", None),
    ("munich", "ABC123", None), ("munich", "abc/../x", None), ("munich", "abc123", "c4/../x"),
    ("munich", "abc123", "C4"), ("munich", "", None), ("munich", "abc123?x=1", None),
    ("munich", "abc123", "x#y"), ("mün", "abc123", None), ("munich", "a" * 21, None),
])
def test_invalid_ids_never_reach_the_network(redlib, settings, sub, post, comment):
    with pytest.raises(rl.Unavailable):
        rl.load(settings, sub, post, comment)
    assert redlib.paths == []


# ---- the single-host client ----------------------------------------------------------------


def test_client_asks_only_the_configured_host_with_an_honest_agent(redlib, settings):
    seen = {}

    def handler(req):
        seen.update(host=req.url.host, port=req.url.port, ua=req.headers["user-agent"],
                    auth=req.headers.get("authorization"))
        return httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})

    rl.TRANSPORT = httpx.MockTransport(handler)
    rl.get_page(settings, "/comments/abc123/_/")
    assert seen == {"host": "redlib", "port": 8080,
                    "ua": seen["ua"], "auth": None}
    assert seen["ua"].startswith("linux:reeldex:") and "Mozilla" not in seen["ua"]


def test_redirect_inside_the_base_url_is_followed_outside_is_refused(redlib, settings):
    ok = httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})
    hops = [httpx.Response(302, headers={"location": "/r/munich/comments/abc123/_/"}), ok]
    rl.TRANSPORT = httpx.MockTransport(lambda req: hops.pop(0))
    assert rl.get_page(settings, "/comments/abc123/_/") == "<html></html>"
    for loc in ("http://169.254.169.254/latest/", "http://redlib:9999/x", "https://redlib:8080/x",
                "http://evil.example/"):
        rl.TRANSPORT = httpx.MockTransport(
            lambda req, loc=loc: httpx.Response(302, headers={"location": loc}))
        with pytest.raises(rl.Unavailable, match="redirected away"):
            rl.get_page(settings, "/comments/abc123/_/")
    rl.TRANSPORT = httpx.MockTransport(
        lambda req: httpx.Response(302, headers={"location": "/loop"}))
    with pytest.raises(rl.Unavailable, match="redirects"):
        rl.get_page(settings, "/comments/abc123/_/")


@pytest.mark.parametrize("resp", [
    httpx.Response(404, text="nope", headers={"content-type": "text/html"}),
    httpx.Response(503, text="x", headers={"content-type": "text/html"}),
    httpx.Response(200, json={"a": 1}),
    httpx.Response(200, content=b"x" * 5000, headers={"content-type": "text/html"}),
])
def test_unusable_answers_are_unavailable(redlib, settings, resp):
    settings.reddit_redlib_max_bytes = 1000
    rl.TRANSPORT = httpx.MockTransport(lambda req: resp)
    with pytest.raises(rl.Unavailable):
        rl.get_page(settings, "/comments/abc123/_/")


def test_connection_errors_are_unavailable(redlib, settings):
    redlib.error = httpx.ConnectError("down")
    with pytest.raises(rl.Unavailable, match="unreachable"):
        rl.get_page(settings, "/comments/abc123/_/")


@pytest.mark.parametrize("url", ["ftp://redlib/", "http://user:pw@redlib:8080", "redlib:8080",
                                 "http://", "http://redlib:99999"])
def test_bad_base_urls_are_refused(settings, url):
    settings.reddit_redlib_url = url
    with pytest.raises(rl.Unavailable):
        rl.get_page(settings, "/comments/abc123/_/")


# ---- the order of sources ------------------------------------------------------------------


def test_redlib_serves_a_shared_comment_before_the_archive(conn, settings, api, redlib,
                                                           fake_services):
    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "thread"
    assert src["meta"]["reddit"] == {"subreddit": "munich", "post": "abc123", "via": "redlib",
                                     "comment": "c4"}
    assert redlib.paths == ["/r/munich/comments/abc123/_/c4/?context=9999&sort=top"]
    assert api.calls == []  # neither Reddit's API nor the archive was asked
    texts = segments(conn, res.source_id)
    assert any(t.startswith("[SHARED COMMENT] u/carol") for t in texts)
    assert src["title"] == "Best ramen in Munich?" and src["author"] == "noodlefan"
    assert src["meta"]["published"] == "2024-11-07"


def test_official_api_comes_before_redlib(conn, settings, api, creds, redlib, fake_services):
    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    assert source(conn, res.source_id)["meta"]["reddit"]["via"] == "api"
    assert redlib.paths == []


@pytest.mark.parametrize("how", ["http503", "http404", "blocked", "garbage", "down"])
def test_redlib_failures_fall_through_to_the_archive(conn, settings, api, redlib, how,
                                                     fake_services):
    if how == "http503":
        redlib.default = ("", 503)
    elif how == "http404":
        redlib.default = ("", 404)
    elif how == "blocked":
        redlib.default = ("redlib_blocked.html", 200)
    elif how == "garbage":
        redlib.default = ("redlib_link.html", 200)  # a post page, but not the shared comment
    else:
        redlib.error = httpx.ConnectError("down")
    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["reddit"]["via"] == "archive"
    assert redlib.paths and api.archive_calls()


def test_redlib_and_archive_both_down_is_retried_then_a_bookmark(conn, settings, api, redlib):
    from reeldex.worker import process_one

    redlib.default = ("", 503)
    api.missing = {"post"}
    res = ingest(conn, settings, POST_URL, "u")
    assert process_one(conn, settings)["outcome"] == "queued"
    conn.execute("UPDATE jobs SET attempts = max_attempts - 1, run_after = now() "
                 "WHERE stage = 'fetch'")
    conn.commit()
    run_all(conn, settings)
    assert source(conn, res.source_id)["meta"]["bookmark_reason"] == "reddit_unavailable"


def test_redlib_off_when_the_url_is_empty(conn, settings, api, fake_services):
    settings.reddit_redlib_url = ""
    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    assert source(conn, res.source_id)["meta"]["reddit"]["via"] == "archive"


def test_redlib_gallery_pictures_come_from_reddit_hosts_via_netsafe(conn, settings, api, redlib,
                                                                    png, fake_services):
    redlib.default = ("redlib_gallery.html", 200)
    for u in ("https://preview.redd.it/two.png?width=1080&s=def", "https://i.redd.it/one.jpg"):
        api.img.image(u, png)
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "thread"
    n = conn.execute("SELECT count(*) AS n FROM media_assets WHERE source_id = %s AND kind = "
                     "'frame'", (res.source_id,)).fetchone()["n"]
    assert n == 2
    assert [c[0] for c in api.img.calls] == [
        "https://preview.redd.it/two.png?width=1080&s=def", "https://i.redd.it/one.jpg"]
    assert len(redlib.paths) == 1  # Redlib served the page only, not the pictures


def test_redlib_video_post_goes_through_the_video_path(conn, settings, api, redlib, test_video,
                                                       monkeypatch, fake_services):
    redlib.default = ("redlib_video.html", 200)
    seen = []

    def fake_ydl(url, outdir, s, cookiefile):
        seen.append(url)
        (outdir / "video.mp4").write_bytes(test_video.read_bytes())
        return {"title": "x", "duration": 8}

    monkeypatch.setattr(fetch, "_ydl_download", fake_ydl)
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert seen == ["https://v.redd.it/vid1/HLSPlaylist.m3u8"]
    texts = segments(conn, res.source_id)
    assert texts[0] == "Hello there." and any("what mic" in t for t in texts)
    assert json.dumps(src["meta"]["reddit"]["via"]) == '"redlib"'


def test_redlib_link_post_keeps_the_link(conn, settings, api, redlib, fake_services,
                                         monkeypatch):
    redlib.default = ("redlib_link.html", 200)
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["caption"] == "r/munich · https://example.com/ramen-guide"
    assert "Link: https://example.com/ramen-guide" in segments(conn, res.source_id)


# ---- the Nachtalb fork: no ?context, the chain is walked through "Show parent comment" ------

FORK_IDS = ["19seepvp97ns3", "19seib3wl0y00", "19seqq9kyfj8k", "19seu6h4rcxsx"]
FORK_BASE = "/r/selfhosted/comments/1xs7z7z/_/"
FORK_PARENT_HREF = (
    "/r/selfhosted/comments/1xs7z7z/migrating_from_proton_google_what_should_i/"
    "19seqq9kyfj8k/#thread_nav")


def fork_routes(redlib, skip: tuple[str, ...] = ()):
    for cid in FORK_IDS:
        if cid not in skip:
            resp = httpx.Response(200, text=page(f"fork-{cid}.html"),
                                  headers={"content-type": "text/html; charset=utf-8"})
            redlib.routes[f"{FORK_BASE}{cid}/"] = resp


def chain_of(th):
    out, cs = [], th.comments
    while cs:
        assert len(cs) == 1 or not out or len(out) == 3
        out.append(cs[0])
        cs = cs[0].replies
    return out


def test_fork_post_page_parses(settings):
    th = rl.parse_thread(page("fork-post-1xs7z7z.html"), "1xs7z7z", None)
    assert th.shared is None and th.post.subreddit == "selfhosted" and th.post.title
    assert len(th.comments) >= 3 and all(c.depth == 0 and c.id for c in th.comments)


def test_fork_chain_is_walked_up(redlib, settings):
    fork_routes(redlib)
    th = rl.load(settings, "selfhosted", "1xs7z7z", "19seu6h4rcxsx")
    assert th.shared == "19seu6h4rcxsx" and th.post.id == "1xs7z7z"
    assert len(th.comments) == 1 and th.comments[0].id == FORK_IDS[0]
    ids, c = [], th.comments[0]
    while True:
        ids.append((c.id, c.depth))
        if c.id == "19seu6h4rcxsx":
            break
        assert len(c.replies) == 1  # only the ancestor path, no siblings
        c = c.replies[0]
    assert ids == [(x, i) for i, x in enumerate(FORK_IDS)]
    assert all(r.depth > 3 for r in _all_below(c))
    assert len(redlib.paths) == 4
    lines = reddit.thread_lines(th, settings)
    assert sum("[SHARED COMMENT]" in x for x in lines) == 1


def _all_below(c):
    for r in c.replies:
        yield r
        yield from _all_below(r)


def test_fork_top_level_comment_needs_no_extra_fetch(redlib, settings):
    fork_routes(redlib)
    th = rl.load(settings, "selfhosted", "1xs7z7z", "19seepvp97ns3")
    assert th.comments[0].id == "19seepvp97ns3" and th.comments[0].depth == 0
    assert len(redlib.paths) == 1


def test_fork_missing_parent_page_is_unavailable(redlib, settings):
    fork_routes(redlib, skip=("19seib3wl0y00",))
    redlib.default = ("", 404)
    with pytest.raises(rl.Unavailable):
        rl.load(settings, "selfhosted", "1xs7z7z", "19seu6h4rcxsx")


def test_fork_parent_page_without_the_comment_is_unavailable(redlib, settings):
    fork_routes(redlib, skip=("19seqq9kyfj8k",))
    redlib.routes[f"{FORK_BASE}19seqq9kyfj8k/"] = httpx.Response(
        200, text=page("redlib_comment.html"), headers={"content-type": "text/html"})
    with pytest.raises(rl.Unavailable):
        rl.load(settings, "selfhosted", "1xs7z7z", "19seu6h4rcxsx")


def _with_link(href: str) -> str:
    html = page("fork-19seu6h4rcxsx.html")
    old = FORK_PARENT_HREF
    assert old in html
    return html.replace(old, href)


@pytest.mark.parametrize("href", [
    "/r/selfhosted/comments/zzzzzz/slug/19seqq9kyfj8k/#thread_nav",  # another post
    "https://evil.example/r/selfhosted/comments/1xs7z7z/slug/19seqq9kyfj8k/",  # foreign host
    "/r/selfhosted/comments/1xs7z7z/slug/NOT-AN-ID/",  # invalid id
    "/r/selfhosted/comments/1xs7z7z/slug/",  # no comment id
])
def test_fork_unusable_parent_link_is_not_followed(redlib, settings, href):
    redlib.default = ("", 200)
    redlib.routes[f"{FORK_BASE}19seu6h4rcxsx/"] = httpx.Response(
        200, text=_with_link(href), headers={"content-type": "text/html"})
    th = rl.load(settings, "selfhosted", "1xs7z7z", "19seu6h4rcxsx")
    assert len(redlib.paths) == 1 and th.comments[0].id == "19seu6h4rcxsx"


def test_fork_hop_limit_and_loops(redlib, settings, monkeypatch):
    # every page claims its parent is the next numbered id: an endless chain
    n = {"i": 0}
    base = page("fork-19seu6h4rcxsx.html")
    link = "/r/selfhosted/comments/1xs7z7z/s/19seqq9kyfj8k/#thread_nav"
    old = FORK_PARENT_HREF

    def handler(req):
        redlib.paths.append(req.url.raw_path.decode())
        n["i"] += 1
        html = base.replace(old, link.replace("19seqq9kyfj8k", f"p{n['i']}x"))
        html = html.replace('id="19seu6h4rcxsx" class="comment"',
                            f'id="{redlib.paths[-1].split("/")[-2]}" class="comment"', 1)
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    monkeypatch.setattr(rl, "TRANSPORT", httpx.MockTransport(handler))
    with pytest.raises(rl.Unavailable):
        rl.load(settings, "selfhosted", "1xs7z7z", "19seu6h4rcxsx")
    assert len(redlib.paths) == rl.MAX_PARENT_HOPS + 1


def test_fork_deleted_marker_is_the_plain_marker():
    # The fork adds a link to an undelete service; reeldex keeps only "[deleted]".
    _, _, comments = rl._read(page("fork-19seepvp97ns3.html"), "1xs7z7z")
    top = rl.find_chain(comments, "19seepvp97ns3")[0]
    assert top.body == "[deleted]"
    assert "pullpush" not in top.body


def test_very_deep_html_is_unavailable_not_a_recursion_error():
    html = "<html><body>" + "<div class='comment'>" * 5000 + "</div>" * 5000 + "</body></html>"
    with pytest.raises(rl.Unavailable, match="nested too deeply"):
        rl.parse_thread(html, "abc123", None)


def test_html_nesting_below_the_limit_still_parses():
    inner = "<div class='comment' id='c1'><div class='comment_body'><p>hi</p></div></div>"
    html = page("redlib_post.html").replace(
        "</body>", "<div>" * 50 + inner + "</div>" * 50 + "</body>")
    assert rl.parse_thread(html, "abc123", None)
