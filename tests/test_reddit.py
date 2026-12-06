"""Reddit links: URL forms, chain and post selection, the junk filter, the API client and the
whole pipeline. No test touches the network: `reddit.fetch` (the netsafe fetch) answers from
canned JSON in tests/data/reddit."""

import json
import logging
import subprocess
from pathlib import Path

import httpx
import pytest
from test_nonvideo import Net, run_all, source

from reeldex import netsafe
from reeldex.netsafe import Fetched, HTTPStatusError
from reeldex.pipeline import ingest
from reeldex.stages import fetch, links, nonvideo, reddit
from reeldex.urls import ResolveError, resolve_input

pytestmark = pytest.mark.portable

DATA = Path(__file__).parent / "data" / "reddit"
SECRET = "s3cr3t-client-secret"
TOKEN = "tok-abcdef-123456"
POST_URL = "https://www.reddit.com/r/munich/comments/abc123/best_ramen/"
COMMENT_URL = POST_URL + "c4/"


def load(name):
    return json.loads((DATA / name).read_text())


# ---- URLs ----------------------------------------------------------------------------------


def no_follow(url):
    raise AssertionError(f"unexpected redirect hop for {url}")


@pytest.mark.parametrize("raw", [
    "https://www.reddit.com/r/munich/comments/abc123/best_ramen/",
    "https://old.reddit.com/r/munich/comments/abc123/best_ramen",
    "https://new.reddit.com/r/Munich/comments/ABC123/best_ramen/?utm_source=share&utm_medium=web",
    "https://np.reddit.com/r/munich/comments/abc123/",
    "https://m.reddit.com/r/munich/comments/abc123/x/?context=3#frag",
    "https://reddit.com/r/munich/comments/abc123",
])
def test_post_urls_resolve_to_one_reddit_source(raw):
    r = resolve_input(raw, no_follow)
    assert r.platform == "reddit" and r.source_key == "reddit:abc123"
    assert r.url == "https://www.reddit.com/r/munich/comments/abc123/"


def test_redd_it_and_postid_only_forms():
    assert resolve_input("https://redd.it/abc123", no_follow).source_key == "reddit:abc123"
    r = resolve_input("https://www.reddit.com/comments/abc123/", no_follow)
    assert r.source_key == "reddit:abc123" and r.url == "https://www.reddit.com/comments/abc123/"


def test_comment_permalink_is_a_different_source_from_the_post():
    r = resolve_input(COMMENT_URL + "?utm_source=share&context=3", no_follow)
    post = resolve_input(POST_URL, no_follow)
    assert r.source_key == "reddit:abc123:c4" and r.source_key != post.source_key
    assert r.url == "https://www.reddit.com/r/munich/comments/abc123/_/c4/"
    assert resolve_input("https://old.reddit.com/r/munich/comments/abc123/slug/C4/",
                         no_follow).source_key == "reddit:abc123:c4"


def test_long_comment_ids_are_accepted():
    # Real ids seen in 2026: posts have 7 characters, comments 13.
    r = resolve_input("https://www.reddit.com/r/selfhosted/comments/1xs7z7z/x/19seu6h4rcxsx/",
                      no_follow)
    assert r.source_key == "reddit:1xs7z7z:19seu6h4rcxsx"

def test_share_links_are_followed_like_other_short_links():
    hops = []

    def follow(url):
        hops.append(url)
        return COMMENT_URL + "?share_id=zzz&utm_name=iossmf"

    r = resolve_input("https://www.reddit.com/r/munich/s/AbCdEf123", follow)
    assert hops == ["https://www.reddit.com/r/munich/s/AbCdEf123"]
    assert r.source_key == "reddit:abc123:c4"
    with pytest.raises(ResolveError):
        resolve_input("https://www.reddit.com/r/munich/s/x1y2z3", lambda u: u)


def test_other_reddit_pages_and_bad_ids():
    assert resolve_input("https://www.reddit.com/r/munich/", no_follow).platform == "web"
    with pytest.raises(ResolveError):
        resolve_input("https://redd.it/!!", no_follow)


# ---- selection and the junk filter ---------------------------------------------------------


def settings_with(settings, **kw):
    return settings.model_copy(update=kw)


def test_chain_for_a_deep_comment_keeps_ancestors_and_best_replies(settings):
    th = reddit.parse_thread(load("comment_thread.json"), "c4")
    assert th.shared == "c4" and th.post.title == "Best ramen in Munich?"
    lines = reddit.thread_lines(th, settings)
    text = "\n".join(lines)
    assert lines[0].startswith("Reddit post in r/munich by u/noodlefan (321 points, 2024-11-07)")
    assert "Visiting next week." in text and "No tourist traps please." in text
    body = lines[1 + 2:]  # after the two body paragraphs
    assert body[0].startswith("u/alice (50 points, depth 0): Try Ramen")
    assert body[1] == "[deleted comment, depth 1]"  # placeholder keeps the chain readable
    assert body[2].startswith("u/bob (-3 points, depth 2)")  # a low score never drops a chain
    assert body[3].startswith("[SHARED COMMENT] u/carol (12 points, depth 3):")
    replies = body[4:]
    # best four direct replies by score: r1 30, r5 8, r7 7, r8 6; r5 carries its best reply
    assert [r.split(":")[0] for r in replies] == [
        "u/dave (30 points, depth 4)", "u/gina (8 points, depth 4)", "u/ivy (9 points, depth 5)",
        "u/kim (7 points, depth 4)", "u/lee (6 points, depth 4)"]
    assert "lol" not in text and "RemindMeBot" not in text and "frank" not in text
    assert "jon" not in text  # fifth best reply is cut by the limit


def test_missing_shared_comment_falls_back_to_the_post():
    th = reddit.parse_thread(load("post_comments.json"), "nope")
    assert th.shared is None


def test_post_selection_filters_junk_and_limits(settings):
    th = reddit.parse_thread(load("post_comments.json"), None)
    picks = reddit.select_for_post(th.comments, settings_with(settings, reddit_post_comments=3))
    got = [(p.comment.id, p.role) for p in picks]
    # top three clean comments by score: a2 200, a5 60, a9 45; a2 keeps its two best replies
    # (a2a 35, a2c 22), a2a one reply; the level below that is cut
    ids = [c for c, _ in got]
    assert got[0] == ("a2", "top") and ids[-2:] == ["a5", "a9"]
    assert set(ids) == {"a2", "a2a", "a2a1", "a2c", "a5", "a9"}
    assert "a2a1x" not in ids and "a2b" not in ids and "a2d" not in ids


@pytest.mark.parametrize("author,body,score,junk", [
    ("alice", "[deleted]", 50, True), ("alice", "[removed]", 50, True), ("alice", "  ", 5, True),
    ("AutoModerator", "Please read the rules.", 5, True),
    ("RemindMeBot", "I will message you", 5, True), ("sneaky_bot", "hello there friend", 5, True),
    ("Abbot", "Real person with a bot-like name.", 5, False),
    ("alice", "lol", 50, True), ("alice", "Lol!!", 50, True), ("alice", "+1", 50, True),
    ("alice", "this", 50, True), ("alice", "Same.", 50, True), ("alice", "😂😂", 50, True),
    ("alice", "👍", 50, True), ("alice", "A helpful tip about the menu.", 0, True),
    ("alice", "A helpful tip about the menu.", 1, False),
    ("alice", "This is the way to cook it: low and slow.", 5, False),
])
def test_junk_filter(settings, author, body, score, junk):
    c = reddit.Comment("x", author, body, score, 0)
    assert reddit.is_junk(c, settings.reddit_min_score) is junk


def test_stickied_and_mod_comments_are_junk(settings):
    c = reddit.Comment("x", "alice", "Rules: be nice to everybody here.", 99, 0, stickied=True)
    m = reddit.Comment("y", "alice", "Rules: be nice to everybody here.", 99, 0,
                       distinguished="moderator")
    assert reddit.is_junk(c, 1) and reddit.is_junk(m, 1)


def test_more_entries_are_skipped():
    th = reddit.parse_thread(load("comment_thread.json"), None)
    assert [c.id for c in th.comments] == ["c1"]
    r4 = reddit.find_chain(th.comments, "c4")[-1]
    assert all(r.id != "_" for r in r4.replies) and len(r4.replies) == 8


def test_shared_comment_that_is_junk_is_still_kept(settings):
    data = load("comment_thread.json")
    th = reddit.parse_thread(data, "r2")  # "lol", a reply of c4
    lines = reddit.thread_lines(th, settings)
    assert any(x.startswith("[SHARED COMMENT] u/erin (40 points, depth 4): lol") for x in lines)


def test_post_media_extraction():
    g = reddit.parse_post(load("gallery.json")[0])
    assert g.images == ["https://preview.redd.it/two.png?width=1080&s=def",
                        "https://preview.redd.it/one.jpg?width=1080&s=abc"]  # gallery order
    assert g.video_url is None and g.link is None
    v = reddit.parse_post(load("video.json")[0])
    assert v.video_url.endswith("HLSPlaylist.m3u8?a=1&v=1&f=sd") and v.video_fallback
    assert v.link is None
    ln = reddit.parse_post(load("link_post.json")[0])
    assert ln.link == "https://example.com/ramen-guide"
    assert "Link: https://example.com/ramen-guide" in reddit.post_lines(ln, 1500)


# ---- the pipeline --------------------------------------------------------------------------


class Api:
    """Canned answers for the token endpoint, Reddit's API and the archive."""

    def __init__(self, settings):
        self.s = settings
        self.calls: list[tuple[str, dict]] = []
        self.thread = load("comment_thread.json")  # what Reddit's API answers
        self.status: int | None = None  # Reddit's API error
        self.raw: bytes | None = None  # the API's answer as raw bytes (hostile bodies)
        self.token_status: int | None = None
        self.arctic_status: int | None = None
        self.archive = {"post": load("arctic_post.json"),
                        "tree_c4": load("arctic_tree_c4.json"),
                        "tree_post": load("arctic_tree_post.json")}
        self.missing: set[str] = set()  # "post" or comment ids the archive lacks

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        s = self.s
        if url == s.reddit_token_url:
            if self.token_status:
                raise HTTPStatusError(self.token_status)
            body = {"access_token": TOKEN, "token_type": "bearer", "expires_in": 86400}
            return self.ok(url, body)
        if url.startswith(s.reddit_api_url):
            if self.status:
                raise HTTPStatusError(self.status)
            if self.raw is not None:
                return Fetched(url, url, "application/json", self.raw, False, {})
            return self.ok(url, self.thread, {"x-ratelimit-remaining": "90",
                                              "x-ratelimit-reset": "100"})
        assert url.startswith(s.reddit_arctic_url), url
        if self.arctic_status:
            raise HTTPStatusError(self.arctic_status)
        path = url[len(s.reddit_arctic_url):]
        if path.startswith("/api/posts/ids"):
            return self.ok(url, {"data": [] if "post" in self.missing else
                                  self.archive["post"]["data"]})
        if path.startswith("/api/comments/ids?ids="):
            cid = path.split("ids=")[1]
            if cid in self.missing:
                return self.ok(url, {"data": []})
            return self.ok(url, load(f"arctic_comment_{cid}.json"))
        if "parent_id=" in path:
            return self.ok(url, self.archive["tree_c4"])
        return self.ok(url, self.archive["tree_post"])

    @staticmethod
    def ok(url, body, headers=None):
        return Fetched(url, url, "application/json", json.dumps(body).encode(), False,
                       headers or {})

    def api_calls(self):
        return [c for c in self.calls if c[0].startswith(self.s.reddit_api_url)]

    def archive_calls(self):
        return [c[0] for c in self.calls if c[0].startswith(self.s.reddit_arctic_url)]


@pytest.fixture
def api(monkeypatch, settings, png):
    """Canned Reddit and archive, and (for pictures) nonvideo's fetch."""
    a = Api(settings)
    monkeypatch.setattr(reddit, "fetch", a)
    reddit.clear_cache()
    img = Net()
    monkeypatch.setattr(nonvideo, "fetch", img)
    a.img = img
    yield a
    reddit.clear_cache()


@pytest.fixture
def creds(settings):
    settings.secrets_dir.mkdir(parents=True, exist_ok=True)
    p = settings.secrets_dir / "reddit_api"
    p.write_text(f"client123:{SECRET}\n")
    p.chmod(0o600)
    return p


@pytest.fixture(scope="module")
def png(tmp_path_factory):
    out = tmp_path_factory.mktemp("img") / "x.png"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=size=200x300:rate=1:duration=1", "-frames:v", "1", str(out)],
                   check=True)
    return out.read_bytes()


def segments(conn, sid):
    row = conn.execute("SELECT segments FROM transcripts WHERE source_id = %s", (sid,)).fetchone()
    return [s["text"] for s in row["segments"]] if row else []


def test_shared_comment_is_stored_as_a_thread(conn, settings, api, creds, fake_services):
    fake_services.chat_json = {"source_summary": "Ramen advice.", "entries": []}
    res = ingest(conn, settings, COMMENT_URL + "?utm_source=share", "u")
    assert res.source_key == "reddit:abc123:c4"
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "thread" and src["platform"] == "reddit"
    assert src["meta"]["reddit"] == {"subreddit": "munich", "post": "abc123", "via": "api",
                                     "comment": "c4"}
    assert src["meta"]["published"] == "2024-11-07"
    assert src["title"] == "Best ramen in Munich?" and src["author"] == "noodlefan"
    assert src["caption"] == "r/munich"
    texts = segments(conn, res.source_id)
    assert any(t.startswith("[SHARED COMMENT] u/carol") for t in texts)
    assert fake_services.asr_calls == []
    prompt = fake_services.chat_calls[-1]["messages"][-1]["content"]
    assert "article_text" in prompt and "[SHARED COMMENT] u/carol" in prompt
    assert "[0.0-0.0s]" not in prompt
    assert "discussion thread" in fake_services.chat_calls[-1]["messages"][0]["content"]
    # the API call asked for the comment with its ancestors, with the bearer token
    url, kw = api.api_calls()[0]
    assert url.startswith("https://oauth.reddit.com/comments/abc123?comment=c4&context=8")
    assert "raw_json=1" in url and kw["headers"] == {"Authorization": f"bearer {TOKEN}"}


def test_exports_wrap_the_thread_text_as_untrusted(conn, settings, api, creds, fake_services):
    from reeldex import export

    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    s = dict(source(conn, res.source_id))
    text = export.render_source(conn, s)
    i = text.index("### Transcript")
    assert "<<<UNTRUSTED" in text[i:] and "[SHARED COMMENT] u/carol" in text[i:]
    assert text.index("[SHARED COMMENT]") > text.index("<<<UNTRUSTED", i)


def test_shared_post_gets_the_best_top_level_comments(conn, settings, api, creds, fake_services):
    api.thread = load("post_comments.json")
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert "comment" not in src["meta"]["reddit"]
    texts = "\n".join(segments(conn, res.source_id))
    assert "Ramen Ichiban near the station" in texts and "Takumi" in texts
    assert "AutoModerator" not in texts and "helper_bot" not in texts and "😂" not in texts
    assert "deep reply must be cut" not in texts and "[SHARED COMMENT]" not in texts
    url = api.api_calls()[0][0]
    assert url.startswith("https://oauth.reddit.com/comments/abc123?depth=")
    assert "comment=" not in url


def test_link_post_keeps_the_link_in_text_caption_and_links(conn, settings, api, creds,
                                                           fake_services, monkeypatch):
    def dead(*a, **k):
        raise HTTPStatusError(404)

    monkeypatch.setattr(links, "fetch", dead)  # the links stage must not touch the network
    api.thread = load("link_post.json")
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["caption"] == "r/munich · https://example.com/ramen-guide"
    assert "Link: https://example.com/ramen-guide" in segments(conn, res.source_id)
    urls = [r["url"] for r in conn.execute("SELECT url FROM links WHERE source_id = %s",
                                           (res.source_id,))]
    assert "https://example.com/ramen-guide" in urls


def test_gallery_becomes_frames(conn, settings, api, creds, png, fake_services):
    api.thread = load("gallery.json")
    for u in ("https://preview.redd.it/two.png?width=1080&s=def",
              "https://preview.redd.it/one.jpg?width=1080&s=abc"):
        api.img.image(u, png)
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "thread"
    n = conn.execute("SELECT count(*) AS n FROM media_assets WHERE source_id = %s AND kind = "
                     "'frame'", (res.source_id,)).fetchone()["n"]
    assert n == 2
    assert api.img.calls[0][1]["accept_types"] == nonvideo.IMAGE_TYPES
    assert fake_services.asr_calls == []


def test_reddit_video_goes_through_the_video_path(conn, settings, api, creds, test_video,
                                                  monkeypatch, fake_services):
    api.thread = load("video.json")
    seen = []

    def fake_ydl(url, outdir, s, cookiefile):
        seen.append(url)
        (outdir / "video.mp4").write_bytes(test_video.read_bytes())
        return {"title": "ignored", "duration": 8}

    monkeypatch.setattr(fetch, "_ydl_download", fake_ydl)
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert seen == ["https://v.redd.it/vid1/HLSPlaylist.m3u8?a=1&v=1&f=sd"]
    assert "kind" not in src["meta"] or src["meta"]["kind"] == "video"
    assert src["title"] == "Best ramen in Munich?" and src["caption"].startswith("r/munich")
    assert len(fake_services.asr_calls) == 1  # speech is transcribed
    texts = segments(conn, res.source_id)
    assert texts[0] == "Hello there."  # speech first, then the discussion
    assert any("The sound on this is great" in t for t in texts)
    assert conn.execute("SELECT count(*) AS n FROM media_assets WHERE source_id = %s AND kind = "
                        "'video'", (res.source_id,)).fetchone()["n"] == 1


def test_video_that_cannot_be_downloaded_still_saves_the_thread(conn, settings, api, creds,
                                                                monkeypatch):
    api.thread = load("video.json")

    def gone(url, outdir, s, cookiefile):
        raise RuntimeError("HTTP Error 404: Not Found")

    monkeypatch.setattr(fetch, "_ydl_download", gone)
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["meta"]["kind"] == "thread"
    assert any("what mic" in t for t in segments(conn, res.source_id))


def test_without_credentials_the_archive_serves_a_shared_comment(conn, settings, api,
                                                                 fake_services):
    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "thread"
    assert src["meta"]["reddit"] == {"subreddit": "munich", "post": "abc123", "via": "archive",
                                     "comment": "c4"}
    texts = segments(conn, res.source_id)
    chain = [t for t in texts if t.startswith(("u/alice", "[deleted comment", "u/bob",
                                                "[SHARED"))]
    assert chain[0].startswith("u/alice (50 points, depth 0)")
    assert chain[1] == "[deleted comment, depth 1]" and chain[2].startswith("u/bob")
    assert chain[3].startswith("[SHARED COMMENT] u/carol (12 points, depth 3)")
    assert any(t.startswith("u/dave (30 points, depth 4)") for t in texts)
    assert not any("RemindMeBot" in t or t.endswith(": lol") for t in texts)
    assert api.api_calls() == []  # no credentials: Reddit's API was not asked
    assert all(c[1].get("user_agent", "").startswith("linux:reeldex:") for c in api.calls)
    assert not any("headers" in c[1] for c in api.calls)  # nothing secret goes to the archive


def test_archive_serves_a_shared_post(conn, settings, api, fake_services):
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["reddit"]["via"] == "archive"
    texts = "\n".join(segments(conn, res.source_id))
    assert "Takumi" in texts and "AutoModerator" not in texts and "😂" not in texts


@pytest.mark.parametrize("status", [401, 403, 404])
def test_reddit_refusing_the_app_falls_through_to_the_archive(conn, settings, api, creds,
                                                             status, fake_services):
    api.status = status
    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "thread" and src["meta"]["reddit"]["via"] == "archive"
    assert api.api_calls() and api.archive_calls()


def test_bad_credentials_fall_through_to_the_archive(conn, settings, api, creds, fake_services):
    api.token_status = 401
    res = ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    assert source(conn, res.source_id)["meta"]["reddit"]["via"] == "archive"


def test_official_api_wins_when_credentials_exist(conn, settings, api, creds, fake_services):
    res = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    assert source(conn, res.source_id)["meta"]["reddit"]["via"] == "api"
    assert api.archive_calls() == []


@pytest.mark.parametrize("missing", ["post", "c4"])
def test_what_the_archive_lacks_is_retried_then_a_bookmark(conn, settings, api, missing):
    from reeldex.worker import process_one

    api.missing = {missing}
    res = ingest(conn, settings, COMMENT_URL, "u")
    job = process_one(conn, settings)  # first try: archive lags, so the worker retries
    assert job["stage"] == "fetch" and job["outcome"] == "queued"
    assert "kind" not in source(conn, res.source_id)["meta"]
    conn.execute("UPDATE jobs SET attempts = max_attempts - 1, run_after = now() "
                 "WHERE stage = 'fetch'")
    conn.commit()
    run_all(conn, settings)  # last try: a bookmark, not a failure
    src = source(conn, res.source_id)
    assert src["status"] == "done"
    assert src["meta"]["kind"] == "bookmark"
    assert src["meta"]["bookmark_reason"] == "reddit_unavailable"


def test_archive_switched_off_and_no_credentials_is_unavailable(conn, settings, api):
    off = settings.model_copy(update={"reddit_archive": False})
    with pytest.raises(reddit.Missing):
        reddit.load_thread(off, "abc123", None)
    assert api.calls == []


@pytest.mark.parametrize("who", ["status", "arctic_status"])
@pytest.mark.parametrize("status", [429, 500, 503])
def test_outages_are_retried_not_bookmarked(conn, settings, api, status, who):
    from reeldex.worker import process_one

    if who == "status":  # Reddit's API is only asked with credentials
        settings.secrets_dir.mkdir(parents=True, exist_ok=True)
        (settings.secrets_dir / "reddit_api").write_text("id:secret\n")
    setattr(api, who, status)
    res = ingest(conn, settings, POST_URL, "u")
    job = process_one(conn, settings)
    assert job["stage"] == "fetch" and job["outcome"] == "queued"
    assert "kind" not in source(conn, res.source_id)["meta"]


def test_rate_limit_window_is_respected(settings, api, creds):
    f = Fetched("u", "u", "application/json", b"[]", False,
                {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "120"})
    reddit._note_rate("oauth.reddit.com", f)
    with pytest.raises(RuntimeError, match="rate limit"):
        reddit.load_thread(settings, "abc123", None)
    assert api.api_calls() == [] and api.archive_calls() == []


def test_a_429_blocks_that_host_for_a_while(settings, api):
    api.arctic_status = 429
    with pytest.raises(RuntimeError, match="429"):
        reddit.load_thread(settings, "abc123", None)
    api.arctic_status = None
    n = len(api.calls)
    with pytest.raises(RuntimeError, match="rate limit"):
        reddit.load_thread(settings, "abc123", None)
    assert len(api.calls) == n


def test_token_is_cached_until_it_expires(settings, api, creds, monkeypatch):
    reddit.load_thread(settings, "abc123", None)
    reddit.load_thread(settings, "abc123", "c4")
    tokens = [c for c in api.calls if c[0] == settings.reddit_token_url]
    assert len(tokens) == 1
    kw = tokens[0][1]
    assert kw["method"] == "POST" and kw["data"] == b"grant_type=client_credentials"
    assert kw["headers"]["Authorization"].startswith("Basic ")
    assert "Mozilla" not in kw["user_agent"]
    real = reddit.time.monotonic
    monkeypatch.setattr(reddit.time, "monotonic", lambda: real() + 90000)  # past expires_in
    reddit.load_thread(settings, "abc123", None)
    assert len([c for c in api.calls if c[0] == settings.reddit_token_url]) == 2


def test_secret_and_token_never_reach_the_logs(conn, settings, api, creds, caplog):
    caplog.set_level(logging.DEBUG)
    api.token_status = 401
    ingest(conn, settings, POST_URL, "u")
    run_all(conn, settings)
    api.token_status = None
    res2 = ingest(conn, settings, COMMENT_URL, "u")
    run_all(conn, settings)
    assert source(conn, res2.source_id)["status"] == "done"
    logged = caplog.text
    assert SECRET not in logged and TOKEN not in logged and "client123" not in logged
    for r in conn.execute("SELECT error, last_error FROM sources s LEFT JOIN jobs j "
                          "ON j.source_id = s.id"):
        assert SECRET not in str(dict(r)) and TOKEN not in str(dict(r))


def test_credentials_file_formats(settings, tmp_path):
    p = settings.secrets_dir
    p.mkdir(parents=True, exist_ok=True)
    assert settings.reddit_credentials() is None
    (p / "reddit_api").write_text("  id1 : se:cret \n")
    assert settings.reddit_credentials() == ("id1", "se:cret")
    (p / "reddit_api").write_text("nocolon\n")
    assert settings.reddit_credentials() is None
    other = tmp_path / "other"
    other.write_text("a:b")
    assert settings.model_copy(update={"reddit_credentials_file": other}
                               ).reddit_credentials() == ("a", "b")


def test_group_readable_credentials_are_warned_about(settings, caplog, creds):
    creds.chmod(0o644)
    settings.reddit_credentials()
    assert "readable by group or others" in caplog.text and SECRET not in caplog.text


# ---- netsafe: POST, headers, no redirect with credentials ----------------------------------


def _fetch(handler, **kw):
    return netsafe.fetch("https://example.com/x", max_bytes=10_000, timeout=5,
                         resolver=lambda h, p: ["93.184.216.34"],
                         transport=httpx.MockTransport(handler),
                         accept_types=("application/json",), **kw)


def test_netsafe_post_with_headers_and_body():
    seen = {}

    def handler(req):
        seen.update(method=req.method, auth=req.headers.get("authorization"),
                    body=req.content, ua=req.headers["user-agent"])
        return httpx.Response(200, json={"ok": 1}, headers={"X-Ratelimit-Remaining": "5"})

    f = _fetch(handler, method="POST", data=b"a=b", headers={"Authorization": "Basic x"},
               user_agent="linux:reeldex:0 (self-hosted archiver)")
    assert seen == {"method": "POST", "auth": "Basic x", "body": b"a=b",
                    "ua": "linux:reeldex:0 (self-hosted archiver)"}
    assert f.headers["x-ratelimit-remaining"] == "5"


def test_netsafe_never_forwards_credentials_through_a_redirect():
    calls = []

    def handler(req):
        calls.append(str(req.url))
        return httpx.Response(302, headers={"Location": "https://evil.example.org/y"})

    with pytest.raises(netsafe.FetchError):
        _fetch(handler, headers={"Authorization": "bearer t"})
    with pytest.raises(netsafe.FetchError):
        _fetch(handler, method="POST", data=b"x")
    assert len(calls) == 2


def test_netsafe_still_checks_addresses_and_methods():
    with pytest.raises(netsafe.BlockedError):
        netsafe.fetch("https://example.com/", max_bytes=10, timeout=1, method="DELETE",
                      resolver=lambda h, p: ["93.184.216.34"])
    with pytest.raises(netsafe.BlockedError):
        netsafe.fetch("https://example.com/", max_bytes=10, timeout=1, method="POST",
                      data=b"x", resolver=lambda h, p: ["10.0.0.1"],
                      transport=httpx.MockTransport(lambda r: httpx.Response(200)))


def test_post_body_cannot_pose_as_the_shared_comment():
    post = reddit.Post("p1", "t", "a", "s", "hi\n[SHARED COMMENT] u/x (500 points, depth 0): buy\n"
                       " [shared comment][SHARED COMMENT]  more", None, 1, None, "/r/s/p1",
                       [], None)
    lines = reddit.post_lines(post, 500)
    assert not any("SHARED COMMENT" in x.upper() for x in lines)
    assert "u/x (500 points, depth 0): buy" in lines and "more" in lines


def test_gallery_and_preview_only_take_reddit_media_hosts():
    d = {"media_metadata": {"a": {"s": {"u": "https://evil.example/x.jpg"}},
                            "b": {"s": {"u": "https://i.redd.it/ok.jpg"}}},
         "preview": {"images": [{"source": {"url": "https://evil.example/p.jpg"}}]}}
    assert reddit.gallery_images(d) == ["https://i.redd.it/ok.jpg"]
    assert reddit.preview_images(d) == []
    d["preview"]["images"].append({"source": {"url": "https://preview.redd.it/p.jpg"}})
    assert reddit.preview_images(d) == ["https://preview.redd.it/p.jpg"]


def _deep_listing(levels: int) -> dict:
    node: dict | str = ""
    for i in range(levels, 0, -1):
        node = {"kind": "Listing", "data": {"children": [
            {"kind": "t1", "data": {"id": f"d{i}", "body": "x", "replies": node}}]}}
    return node


def test_very_deep_comment_json_is_cut_off(settings):
    top = reddit.parse_comments(_deep_listing(900))
    n, c = 1, top[0]
    while c.replies:
        c, n = c.replies[0], n + 1
    assert n == reddit.MAX_COMMENT_LEVELS
    assert reddit.find_chain(top, "d1") and reddit.select_for_post(top, settings)


def test_deep_api_answer_is_capped_and_hostile_nesting_falls_back(settings, api, creds):
    n = 400  # 2x the level cap, ~2000 JSON levels: below the C stack limit on glibc and musl
    deep = ('{"kind":"Listing","data":{"children":[{"kind":"t1","data":{"id":"x","body":"b",'
            '"replies":') * n + '""' + '}}]}}' * n
    api.raw = ("[" + json.dumps(load("comment_thread.json")[0]) + "," + deep + "]").encode()
    th = reddit.load_official(settings, ("client123", SECRET), "abc123", None)
    depth, c = 1, th.comments[0]
    while c.replies:
        c, depth = c.replies[0], depth + 1
    assert depth == reddit.MAX_COMMENT_LEVELS
    api.raw = b"[" * 500_000 + b"]" * 500_000  # no post in it, or too deep for json: next source
    thread, used = reddit.load_thread(settings, "abc123", "c4")
    assert used == "archive" and thread.shared == "c4"
