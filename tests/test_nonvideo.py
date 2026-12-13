"""Links that are not videos: articles, photo posts, bookmarks. No test touches the network:
`nonvideo.fetch` (the netsafe fetch) is replaced by a table of canned answers."""

import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from conftest import link_web
from fastapi.testclient import TestClient

from reeldex.bot.format import format_done
from reeldex.netsafe import (
    BlockedError,
    DeadlineError,
    Fetched,
    FetchError,
    HTTPStatusError,
    TemporaryDNSError,
    WrongTypeError,
)
from reeldex.pipeline import ingest, reprocess
from reeldex.stages import fetch, nonvideo
from reeldex.web.app import create_app
from reeldex.worker import process_one

pytestmark = pytest.mark.portable

ARTICLE_URL = "https://blog.example.com/best-cafes"
LEON = {"X-Forwarded-User": "sub-leon"}

PARAGRAPH = (
    "Das kleine Café in der Müllerstraße röstet seinen Kaffee selbst und backt jeden Morgen "
    "frischen Kuchen. Am Wochenende ist es voll, unter der Woche findet man leicht einen Platz. "
)
HTML = f"""<html lang="de"><head><title>Die besten Cafés in München</title>
<meta property="og:image" content="/img/lead.png">
<meta property="og:description" content="Eine Liste mit Cafés.">
<meta name="author" content="Erika Muster"></head>
<body><nav>Menü Start Über uns</nav><article><h1>Die besten Cafés in München</h1>
<p>{PARAGRAPH * 2}</p><p>{PARAGRAPH * 2}</p></article></body></html>"""


def test_malformed_lead_image_url_saves_the_page_without_the_image():
    page = HTML.replace("/img/lead.png", "https://[x/a.jpg")
    got = nonvideo.parse_page(Fetched(ARTICLE_URL, ARTICLE_URL, "text/html", page.encode(), False),
                              5000)  # fmt: skip
    assert got.image_url is None
    assert got.paragraphs


def run_all(conn, settings):
    while process_one(conn, settings):
        pass


@pytest.fixture(scope="session")
def png(tmp_path_factory):
    out = tmp_path_factory.mktemp("img") / "lead.png"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc=size=200x300:rate=1:duration=1", "-frames:v", "1", str(out)],
        check=True,
    )  # fmt: skip
    return out.read_bytes()


class Net:
    """Canned answers for the netsafe fetch, keyed by URL; an exception value is raised."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.calls: list[tuple[str, dict]] = []

    def page(self, url, html, ctype="text/html"):
        self.routes[url] = Fetched(url, url, ctype, html.encode(), False)

    def image(self, url, data):
        self.routes[url] = Fetched(url, url, "image/png", data, False)

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        r = self.routes.get(url)
        if r is None:
            raise HTTPStatusError(404)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def net(monkeypatch, png):
    n = Net()
    monkeypatch.setattr(nonvideo, "fetch", n)
    n.image("https://blog.example.com/img/lead.png", png)
    return n


def source(conn, sid):
    return conn.execute("SELECT * FROM sources WHERE id = %s", (sid,)).fetchone()


def test_article_is_saved_with_text_and_lead_image(conn, settings, net, fake_services):
    net.page(ARTICLE_URL, HTML)
    fake_services.chat_json = {"source_summary": "Eine Liste von Cafés.", "entries": []}
    res = ingest(conn, settings, ARTICLE_URL + "?utm_source=share", "u")
    assert res.source_key.startswith("web:")
    run_all(conn, settings)

    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "article"
    assert src["title"] == "Die besten Cafés in München" and src["author"] == "Erika Muster"
    assert src["caption"] == "Eine Liste mit Cafés." and src["duration_s"] is None
    assert src["summary"] == "Eine Liste von Cafés."
    tr = conn.execute("SELECT segments FROM transcripts WHERE source_id = %s",
                      (res.source_id,)).fetchone()
    texts = [seg["text"] for seg in tr["segments"]]
    assert len(texts) >= 2 and any("Müllerstraße" in t for t in texts)
    assert "Menü" not in json.dumps(tr["segments"])  # navigation is not article text
    frames = conn.execute("SELECT path FROM media_assets WHERE source_id = %s AND kind = 'frame'",
                          (res.source_id,)).fetchall()
    assert len(frames) == 1 and (settings.media_dir / frames[0]["path"]).is_file()
    assert conn.execute("SELECT count(*) AS n FROM media_assets WHERE source_id = %s AND kind IN "
                        "('video', 'audio')", (res.source_id,)).fetchone()["n"] == 0
    assert fake_services.asr_calls == []  # no audio, no transcription
    # one model call: the extraction, with the page text where the transcript would be
    assert len(fake_services.chat_calls) == 1
    prompt = fake_services.chat_calls[0]["messages"][-1]["content"]
    assert "article_text" in prompt and "Müllerstraße" in prompt and "[0.0-0.0s]" not in prompt
    # the page was fetched without the tracking parameter
    assert net.calls[0][0] == ARTICLE_URL


def test_page_without_text_is_a_bookmark_and_asks_no_model(conn, settings, net, fake_services):
    net.page("https://shop.example.com/", "<html><head><title>Shop</title></head>"
             "<body><p>Hi</p></body></html>")
    res = ingest(conn, settings, "https://shop.example.com/", "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done" and src["error"] is None
    assert src["meta"]["kind"] == "bookmark" and src["meta"]["bookmark_reason"] == "no_text"
    assert src["title"] == "Shop"
    assert fake_services.chat_calls == [] and fake_services.asr_calls == []
    assert conn.execute("SELECT count(*) AS n FROM transcripts WHERE source_id = %s",
                        (res.source_id,)).fetchone()["n"] == 0
    jobs = {j["stage"]: j["state"] for j in
            conn.execute("SELECT stage, state FROM jobs WHERE source_id = %s", (res.source_id,))}
    assert set(jobs.values()) == {"done"} and "notify" in jobs


@pytest.mark.parametrize("answer", [
    HTTPStatusError(404), HTTPStatusError(403), HTTPStatusError(410),
    WrongTypeError("content type not accepted: application/pdf"),
    BlockedError("host resolves to a non-public address (10.0.0.1)"),
])
def test_permanent_problems_end_as_a_bookmark(conn, settings, net, answer):
    net.routes["https://gone.example.com/x"] = answer
    res = ingest(conn, settings, "https://gone.example.com/x", "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "bookmark"
    assert src["title"] is None and src["author"] == "gone.example.com"


@pytest.mark.parametrize("answer", [
    HTTPStatusError(503), HTTPStatusError(429), httpx.ConnectTimeout("slow"),
    httpx.ConnectError("down"), TemporaryDNSError("cannot resolve x right now"),
])
def test_outages_stay_retriable_failures(conn, settings, net, answer):
    net.routes["https://flaky.example.com/x"] = answer
    res = ingest(conn, settings, "https://flaky.example.com/x", "u")
    job = process_one(conn, settings)
    assert job["stage"] == "fetch" and job["outcome"] == "queued"  # backs off, tries again
    src = source(conn, res.source_id)
    assert "kind" not in src["meta"] and src["status"] != "done"
    # when the tries run out it is a failure that can be reprocessed, never a bookmark
    conn.execute("UPDATE jobs SET attempts = max_attempts - 1, run_after = now() "
                 "WHERE stage = 'fetch'")
    conn.commit()
    assert process_one(conn, settings)["outcome"] == "failed"
    assert source(conn, res.source_id)["status"] == "failed"


def test_llm_outage_does_not_turn_an_article_into_a_bookmark(conn, settings, net, fake_services):
    net.page(ARTICLE_URL, HTML)
    fake_services.chat_status = 500
    fake_services.chat_json = "not json"
    res = ingest(conn, settings, ARTICLE_URL, "u")
    while (j := process_one(conn, settings)) and j["stage"] != "extract":
        pass
    assert j["stage"] == "extract" and j["outcome"] == "queued"
    assert source(conn, res.source_id)["meta"]["kind"] == "article"


def test_bookmark_can_be_reprocessed_when_the_page_comes_back(conn, settings, net):
    net.routes[ARTICLE_URL] = HTTPStatusError(404)
    res = ingest(conn, settings, ARTICLE_URL, "u")
    run_all(conn, settings)
    assert source(conn, res.source_id)["meta"]["kind"] == "bookmark"
    net.page(ARTICLE_URL, HTML)
    reprocess(conn, settings, source(conn, res.source_id))
    conn.commit()
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done" and src["meta"]["kind"] == "article"
    assert "bookmark_reason" not in src["meta"]


TT_URL = "https://www.tiktok.com/@maria/photo/7686143183641742625"


def tiktok_page(images, desc="Best bars #munich"):
    item = {"id": "7686143183641742625", "desc": desc, "author": {"uniqueId": "maria"},
            "poi": {"id": "1", "name": "Munich", "address": "Munich, Bavaria, Germany"},
            "imagePost": {"images": [{"imageURL": {"urlList": [u]}} for u in images]}}
    detail = {"itemInfo": {"itemStruct": item}}
    state = {"__DEFAULT_SCOPE__": {"webapp.reflow.video.detail": detail}}
    return ('<html><head><title>TikTok - Make Your Day</title></head><body>'
            f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            f'{json.dumps(state)}</script></body></html>')


def test_tiktok_photo_post_pictures_take_the_frames_place(conn, settings, net, png, fake_services):
    imgs = [f"https://p16.tiktokcdn.example/{i}.png" for i in range(3)]
    net.page(TT_URL, tiktok_page(imgs))
    for u in imgs:
        net.image(u, png)
    fake_services.chat_json = {"source_summary": "Bars in Munich.", "entries": []}
    res = ingest(conn, settings, TT_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done", src["error"]
    assert src["meta"]["kind"] == "photos" and src["author"] == "maria"
    assert src["title"] == "Best bars #munich" and src["meta"]["poi"]["name"] == "Munich"
    n = conn.execute("SELECT count(*) AS n FROM media_assets WHERE source_id = %s AND kind = "
                     "'frame'", (res.source_id,)).fetchone()["n"]
    assert n == 3
    assert conn.execute("SELECT count(*) AS n FROM frame_descriptions WHERE source_id = %s",
                        (res.source_id,)).fetchone()["n"] == 3  # the vision stage looked at them
    assert fake_services.asr_calls == []
    prompt = fake_services.chat_calls[-1]["messages"][-1]["content"]
    assert "frame_descriptions" in prompt and "photo post" in (
        fake_services.chat_calls[-1]["messages"][0]["content"])
    # the page is fetched like a phone browser would, the pictures as images
    assert "Android" in net.calls[0][1]["user_agent"]
    assert net.calls[1][1]["accept_types"] == nonvideo.IMAGE_TYPES


def test_photo_post_whose_pictures_are_gone_is_a_bookmark(conn, settings, net):
    net.page(TT_URL, tiktok_page(["https://p16.tiktokcdn.example/x.png"]))  # image: 404
    res = ingest(conn, settings, TT_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done" and src["meta"]["kind"] == "bookmark"
    assert src["meta"]["bookmark_reason"] == "no_images" and src["title"] == "Best bars #munich"


def test_instagram_login_wall_is_a_bookmark_without_cookies(monkeypatch, conn, settings):
    def fake(url, outdir, s, cookiefile):
        raise RuntimeError("ERROR: [Instagram] x: Instagram sent an empty media response. "
                           "Use --cookies for the authentication.")

    monkeypatch.setattr(fetch, "_ydl_download", fake)
    res = ingest(conn, settings, "https://www.instagram.com/p/C1a2B3c4D5e/", "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done" and src["error"] is None
    assert src["meta"]["kind"] == "bookmark" and src["meta"]["bookmark_reason"] == "login"


def test_youtube_login_wall_stays_a_failure(monkeypatch, conn, settings):
    def fake(url, outdir, s, cookiefile):
        raise RuntimeError("ERROR: Sign in to confirm you're not a bot")

    monkeypatch.setattr(fetch, "_ydl_download", fake)
    res = ingest(conn, settings, "https://www.youtube.com/watch?v=jNQXAC9IVRw", "u")
    assert process_one(conn, settings)["outcome"] == "failed"
    assert source(conn, res.source_id)["status"] == "failed"


def test_ytdlp_rate_limit_is_retried_not_bookmarked(monkeypatch, conn, settings):
    def fake(url, outdir, s, cookiefile):
        raise RuntimeError("ERROR: [Instagram] rate-limit reached, login required")

    monkeypatch.setattr(fetch, "_ydl_download", fake)
    ingest(conn, settings, "https://www.instagram.com/reel/C1a2B3c4D5e/", "u")
    assert process_one(conn, settings)["outcome"] == "queued"


def test_tiktok_video_that_is_gone_falls_back_to_a_bookmark(monkeypatch, conn, settings, net):
    def fake(url, outdir, s, cookiefile):
        raise RuntimeError("ERROR: Unsupported URL: https://www.tiktok.com/@maria/video/76861")

    monkeypatch.setattr(fetch, "_ydl_download", fake)
    net.page("https://www.tiktok.com/@maria/photo/7686143183641742625",
             "<html><body>Something went wrong</body></html>")
    res = ingest(conn, settings, "https://www.tiktok.com/@maria/video/7686143183641742625", "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done" and src["meta"]["kind"] == "bookmark"
    assert src["author"] is None or src["author"] == "tiktok.com"


def test_local_video_is_still_a_video(conn, settings, test_video):
    res = ingest(conn, settings, str(test_video), "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done" and "kind" not in src["meta"]


def test_done_message_names_a_bookmark():
    msg = format_done({"title": "Shop", "url": "https://shop.example.com/", "ref": "rx-abc123",
                       "platform": "web", "meta": {"kind": "bookmark"}}, [])
    assert "saved as a bookmark" in msg and "no entries extracted" not in msg


# ---- how they look ---------------------------------------------------------------------------


@pytest.fixture
def client(settings):
    return TestClient(create_app(settings))


def test_bookmark_pages_have_no_empty_sections_and_no_failure(conn, settings, net, client):
    net.routes["https://gone.example.com/x"] = HTTPStatusError(404)
    res = ingest(conn, settings, "https://gone.example.com/x", "leon")
    run_all(conn, settings)
    link_web(conn, "leon")
    page = client.get(f"/sources/{res.source_id}", headers=LEON).text
    assert "Bookmark" in page and "Only the link was saved" in page
    for absent in ("Transcript", "Keyframes", "Failed", "err-box"):
        assert absent not in page
    listing = client.get("/", headers=LEON).text
    assert "gone.example.com" in listing and "Bookmark" in listing and "Failed" not in listing


def test_article_page_shows_the_text_and_image(conn, settings, net, client):
    net.page(ARTICLE_URL, HTML)
    res = ingest(conn, settings, ARTICLE_URL, "leon")
    run_all(conn, settings)
    link_web(conn, "leon")
    page = client.get(f"/sources/{res.source_id}", headers=LEON).text
    assert "Müllerstraße" in page and 'class="transcript article-text"' in page
    assert "Article" in page and "Transcript" not in page and "Keyframes" not in page
    assert "/media/frame/" in page and "Images" in page


def test_total_deadline_is_an_outage_not_a_bookmark(conn, settings, net):
    net.routes["https://slow.example.com/x"] = DeadlineError("download took too long")
    ctx = SimpleNamespace(settings=settings)
    with pytest.raises(RuntimeError):
        nonvideo.get(ctx, "https://slow.example.com/x")
    # a plain FetchError stays permanent
    net.routes["https://odd.example.com/x"] = FetchError("too many redirects (> 5)")
    with pytest.raises(nonvideo.Unreadable):
        nonvideo.get(ctx, "https://odd.example.com/x")


def test_malformed_url_is_unreadable_not_a_crash(settings):
    with pytest.raises(nonvideo.Unreadable):
        nonvideo.get(SimpleNamespace(settings=settings), "https://[x")


def test_photo_post_skips_one_malformed_picture_url(conn, settings, net, png, fake_services):
    net.page(TT_URL, tiktok_page(["https://[x/a.png", "https://p16.tiktokcdn.example/y.png"]))
    net.image("https://p16.tiktokcdn.example/y.png", png)
    res = ingest(conn, settings, TT_URL, "u")
    run_all(conn, settings)
    src = source(conn, res.source_id)
    assert src["status"] == "done" and src["meta"]["kind"] == "photos"


def test_download_limit_filter(settings):
    s = settings.model_copy(update={"max_video_duration_s": 100})
    assert fetch.limit_problem({"is_live": True}, s)
    assert fetch.limit_problem({"live_status": "is_live"}, s)
    assert fetch.limit_problem({"duration": 101}, s)
    assert fetch.limit_problem({"duration": 100}, s) is None
    assert fetch.limit_problem({}, s) is None  # unknown duration is allowed
    assert fetch.limit_problem({"duration": None}, s) is None


def test_too_long_video_fails_permanently(monkeypatch, conn, settings):
    def fake(url, outdir, s, cookiefile):
        # what yt-dlp does: the match_filter raises inside extract_info
        fetch._match_filter(s)({"duration": s.max_video_duration_s + 1})

    monkeypatch.setattr(fetch, "_ydl_download", fake)
    res = ingest(conn, settings, "https://www.instagram.com/reel/C1a2B3c4D5e/", "u")
    assert process_one(conn, settings)["outcome"] == "failed"
    src = source(conn, res.source_id)
    assert src["status"] == "failed" and "too long" in src["error"]


def test_too_large_video_fails_permanently(monkeypatch, conn, settings):
    def fake(url, outdir, s, cookiefile):
        return {"requested_formats": [{"filesize": s.max_download_bytes + 1}]}

    monkeypatch.setattr(fetch, "_ydl_download", fake)
    res = ingest(conn, settings, "https://www.instagram.com/reel/C1a2B3c4D5e/", "u")
    assert process_one(conn, settings)["outcome"] == "failed"
    assert "too large" in source(conn, res.source_id)["error"]


def test_uploaded_file_over_duration_limit_is_rejected(monkeypatch, tmp_path, settings):
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x")
    monkeypatch.setattr(fetch, "ffprobe_duration", lambda p: settings.max_video_duration_s + 5)
    with pytest.raises(fetch.PermanentError, match="too long"):
        ctx = SimpleNamespace(source={"url": str(f)}, settings=settings)
        fetch._import_file(ctx, tmp_path / "out")
