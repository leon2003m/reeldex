import pytest

from reeldex.urls import ResolveError, resolve_input

pytestmark = pytest.mark.portable

VID = "jNQXAC9IVRw"


@pytest.mark.parametrize(
    "raw",
    [
        f"https://www.youtube.com/watch?v={VID}",
        f"http://youtube.com/watch?v={VID}&t=5s&list=PLx&feature=share",
        f"https://m.youtube.com/watch?feature=share&v={VID}",
        f"https://youtu.be/{VID}",
        f"https://youtu.be/{VID}?si=abc123",
        f"https://www.youtube.com/shorts/{VID}",
        f"https://youtube.com/shorts/{VID}?feature=share",
        f"https://www.youtube.com/live/{VID}",
        f"https://www.youtube.com/embed/{VID}",
        f"  https://WWW.YouTube.com/watch?v={VID}#t=3  ",
        f"look at this https://youtu.be/{VID}, wow",
    ],
)
def test_youtube_variants_share_one_key(raw):
    r = resolve_input(raw)
    assert r.source_key == f"youtube:{VID}"
    assert r.url == f"https://www.youtube.com/watch?v={VID}"


def test_tiktok_canonical():
    r = resolve_input(
        "https://www.tiktok.com/@some.user/video/6718335390845095173?is_from_webapp=1"
    )
    assert r.source_key == "tiktok:6718335390845095173"
    assert r.url == "https://www.tiktok.com/@some.user/video/6718335390845095173"
    assert resolve_input("https://m.tiktok.com/v/6718335390845095173.html").source_key == (
        "tiktok:6718335390845095173"
    )


def test_tiktok_short_link_uses_resolver_and_stays_on_allowlist():
    target = "https://www.tiktok.com/@a/video/6718335390845095173?x=1"
    seen = []

    def fake(url):
        seen.append(url)
        return target

    r = resolve_input("https://vm.tiktok.com/ZMabc123/", fake)
    assert r.source_key == "tiktok:6718335390845095173"
    assert seen == ["https://vm.tiktok.com/ZMabc123/"]


@pytest.mark.parametrize(
    "path",
    [
        "/reel/C1a2B3c4D5e/",
        "/reels/C1a2B3c4D5e",
        "/p/C1a2B3c4D5e/?igsh=x",
        "/someuser/reel/C1a2B3c4D5e/",
    ],
)
def test_instagram_variants(path):
    r = resolve_input(f"https://www.instagram.com{path}")
    assert r.source_key == "instagram:C1a2B3c4D5e"
    assert r.url == "https://www.instagram.com/reel/C1a2B3c4D5e/"


def test_instagram_share_link_follows():
    r = resolve_input(
        "https://www.instagram.com/share/reel/BAbc123/",
        lambda u: "https://www.instagram.com/reel/C1a2B3c4D5e/",
    )
    assert r.source_key == "instagram:C1a2B3c4D5e"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not a url",
        "ftp://youtube.com/watch?v=jNQXAC9IVRw",
        "file:///etc/passwd",
        "javascript://youtube.com/watch?v=jNQXAC9IVRw",
        "https://youtube.com@evil.example/watch?v=jNQXAC9IVRw",
        "https://www.youtube.com/watch?v=short",
        "https://www.tiktok.com/@u/video/abc",
        "/nonexistent/path/video.mp4",
    ],
)
def test_rejected(raw):
    with pytest.raises(ResolveError):
        resolve_input(raw)


def test_local_file_key_is_content_hash(tmp_path):
    a = tmp_path / "a.mp4"
    b = tmp_path / "b.mp4"
    a.write_bytes(b"same-bytes")
    b.write_bytes(b"same-bytes")
    ra, rb = resolve_input(str(a)), resolve_input(str(b))
    assert ra.platform == "file"
    assert ra.source_key == rb.source_key
    b.write_bytes(b"other")
    assert resolve_input(str(b)).source_key != ra.source_key


def test_other_links_become_web_sources():
    a = resolve_input("https://Example.com/a/b?id=3&utm_source=x&fbclid=y#frag")
    b = resolve_input("https://example.com:443/a/b?id=3")
    assert a.platform == "web" and a.url == "https://example.com/a/b?id=3"
    assert a.source_key == b.source_key and a.source_key.startswith("web:")
    assert resolve_input("https://example.com/a/b?id=4").source_key != a.source_key


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.youtube.com/",
        "https://www.tiktok.com/@someone",
        "https://www.instagram.com/explore/",
        "https://evil.example/watch?v=jNQXAC9IVRw",
    ],
)
def test_unrecognized_platform_pages_are_web_bookmarks(raw):
    assert resolve_input(raw).platform == "web"


def test_web_url_without_dotted_host_is_rejected():
    with pytest.raises(ResolveError):
        resolve_input("https://localhost/x")


def test_tiktok_t_link_is_followed():
    target = "https://www.tiktok.com/@a/video/6718335390845095173"
    seen = []

    def fake(url):
        seen.append(url)
        return target

    r = resolve_input("https://www.tiktok.com/t/ZTabc123/", fake)
    assert r.source_key == "tiktok:6718335390845095173"
    assert seen == ["https://www.tiktok.com/t/ZTabc123/"]


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.tiktok.com/t/ZTabc123/",
        "https://vm.tiktok.com/ZMabc123/",
        "https://www.instagram.com/share/reel/BAbc123/",
    ],
)
def test_share_link_that_does_not_redirect_raises_resolve_error(raw):
    with pytest.raises(ResolveError):
        resolve_input(raw, lambda u: u)


def test_share_link_redirect_loop_is_bounded():
    pingpong = {
        "https://www.tiktok.com/t/A/": "https://vm.tiktok.com/B/",
        "https://vm.tiktok.com/B/": "https://www.tiktok.com/t/A/",
    }
    with pytest.raises(ResolveError):
        resolve_input("https://www.tiktok.com/t/A/", lambda u: pingpong[u])


def test_follow_short_link_requests_tiktok_t_links(monkeypatch):
    import urllib.error
    from email.message import Message

    from reeldex import urls

    calls = []

    class FakeOpener:
        def open(self, req, timeout=None):
            calls.append(req.full_url)
            h = Message()
            h["Location"] = "https://www.tiktok.com/@a/video/6718335390845095173"
            raise urllib.error.HTTPError(req.full_url, 302, "Found", h, None)

    monkeypatch.setattr(urls.urllib.request, "build_opener", lambda *a: FakeOpener())
    out = urls.follow_short_link("https://www.tiktok.com/t/ZTabc123/", urls.TT_HOSTS)
    assert calls == ["https://www.tiktok.com/t/ZTabc123/"]
    assert out == "https://www.tiktok.com/@a/video/6718335390845095173"


def test_malformed_url_is_a_resolve_error():
    with pytest.raises(ResolveError):
        resolve_input("https://[x")
    with pytest.raises(ResolveError):
        resolve_input("look at https://[x ok")


def test_follow_short_link_malformed_urls_are_resolve_errors(monkeypatch):
    import urllib.error
    from email.message import Message

    from reeldex import urls

    class FakeOpener:
        def open(self, req, timeout=None):
            h = Message()
            h["Location"] = "http://[x"
            raise urllib.error.HTTPError(req.full_url, 302, "Found", h, None)

    monkeypatch.setattr(urls.urllib.request, "build_opener", lambda *a: FakeOpener())
    with pytest.raises(ResolveError):
        urls.follow_short_link("https://www.tiktok.com/t/ZTabc123/", urls.TT_HOSTS)
    with pytest.raises(ResolveError):
        urls.follow_short_link("https://[x", urls.TT_HOSTS)
