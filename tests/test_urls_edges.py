"""Edge cases of URL normalisation: text extraction, canonical web form, Reddit/TikTok variants."""

import pytest

from reeldex.urls import ResolveError, extract_url, follow_short_link, resolve_input


def no_follow(url):  # a resolver that must never be needed
    raise AssertionError(f"unexpected follow of {url}")


@pytest.mark.parametrize("text,want", [
    ("look https://example.com/a. nice", "https://example.com/a"),
    ("(see https://example.com/a)", "https://example.com/a"),
    ("[https://example.com/a];", "https://example.com/a"),
    ("a, https://example.com/a?x=1,", "https://example.com/a?x=1"),
    ("two https://a.example/x https://b.example/y", "https://a.example/x"),
    ('say "https://example.com/q" now', "https://example.com/q"),
    ("HTTPS://EXAMPLE.COM/Up", "HTTPS://EXAMPLE.COM/Up"),
    ("no link here", None),
    ("", None),
    ("ftp://example.com/x", None),
])
def test_extract_url(text, want):
    assert extract_url(text) == want


def test_text_around_a_url_is_resolved():
    r = resolve_input("Check this out!! https://youtu.be/jNQXAC9IVRw?si=abc thanks")
    assert (r.platform, r.post_id) == ("youtube", "jNQXAC9IVRw")


def test_web_canonical_drops_tracking_fragment_and_default_port():
    a = resolve_input("https://Example.com:443/Page?id=3&utm_source=x&fbclid=y#frag")
    b = resolve_input("https://example.com/Page?id=3")
    assert a.platform == "web"
    assert a.url == "https://example.com/Page?id=3"
    assert a.source_key == b.source_key


def test_web_keeps_nondefault_port_and_real_params():
    r = resolve_input("http://example.com:8080/x?a=1&gclid=z&b=2")
    assert r.url == "http://example.com:8080/x?a=1&b=2"
    assert resolve_input("http://example.com:80/x").url == "http://example.com/x"
    assert resolve_input("https://example.com").url == "https://example.com/"


def test_web_http_and_https_are_different_sources():
    assert (resolve_input("http://example.com/x").source_key
            != resolve_input("https://example.com/x").source_key)


def test_web_trailing_dot_host_and_case():
    assert (resolve_input("https://EXAMPLE.com./x").url == "https://example.com/x")


def test_web_ipv6_literal_is_bracketed():
    r = resolve_input("http://[2001:db8::1]:8080/x")
    assert r.url == "http://[2001:db8::1]:8080/x"


@pytest.mark.parametrize("raw", [
    "https://localhost/x",
    "https://intranet/x",
    "https://example.com:99999/x",
    "https://example.com:abc/x",
    "https://user:pw@example.com/x",
    "https:///x",
])
def test_web_rejections(raw):
    with pytest.raises(ResolveError):
        resolve_input(raw)


@pytest.mark.parametrize("raw,key,canon", [
    ("https://redd.it/1AbC23", "1abc23", "https://www.reddit.com/comments/1abc23/"),
    ("https://www.reddit.com/r/Cooking/comments/1AbC23/some_title/",
     "1abc23", "https://www.reddit.com/r/cooking/comments/1abc23/"),
    ("https://old.reddit.com/comments/1abc23/", "1abc23",
     "https://www.reddit.com/comments/1abc23/"),
    ("https://www.reddit.com/r/Cooking/comments/1abc23/title/k9x8y7z/",
     "1abc23:k9x8y7z", "https://www.reddit.com/r/cooking/comments/1abc23/_/k9x8y7z/"),
    # a trailing word that is not a comment id (too short / bad chars) is dropped
    ("https://www.reddit.com/r/Cooking/comments/1abc23/title/x/", "1abc23",
     "https://www.reddit.com/r/cooking/comments/1abc23/"),
])
def test_reddit_variants(raw, key, canon):
    r = resolve_input(raw, no_follow)
    assert (r.platform, r.post_id, r.url) == ("reddit", key, canon)


def test_reddit_bad_sub_name_is_dropped_not_trusted():
    r = resolve_input("https://www.reddit.com/r/bad-sub!/comments/1abc23/t/", no_follow)
    assert r.url == "https://www.reddit.com/comments/1abc23/"


def test_reddit_non_post_pages_are_web_and_bad_ids_rejected():
    assert resolve_input("https://www.reddit.com/r/cooking/", no_follow).platform == "web"
    with pytest.raises(ResolveError):
        resolve_input("https://redd.it/", no_follow)
    with pytest.raises(ResolveError):
        resolve_input("https://redd.it/a", no_follow)  # one char: not an id


def test_reddit_share_link_is_followed_to_the_post():
    seen = []

    def follow(url):
        seen.append(url)
        return "https://www.reddit.com/r/cooking/comments/1abc23/t/"

    r = resolve_input("https://www.reddit.com/r/cooking/s/AbCdEf", follow)
    assert seen == ["https://www.reddit.com/r/cooking/s/AbCdEf"]
    assert r.post_id == "1abc23"


@pytest.mark.parametrize("raw,key,canon", [
    ("https://www.tiktok.com/@chef/video/7234567890123456789", "7234567890123456789",
     "https://www.tiktok.com/@chef/video/7234567890123456789"),
    ("https://www.tiktok.com/@chef/photo/7234567890123456789?is_from_webapp=1",
     "7234567890123456789", "https://www.tiktok.com/@chef/photo/7234567890123456789"),
    ("https://m.tiktok.com/v/7234567890123456789.html", "7234567890123456789",
     "https://www.tiktok.com/@_/video/7234567890123456789"),
])
def test_tiktok_variants(raw, key, canon):
    r = resolve_input(raw, no_follow)
    assert (r.platform, r.post_id, r.url) == ("tiktok", key, canon)


def test_tiktok_profile_page_is_web():
    assert resolve_input("https://www.tiktok.com/@chef", no_follow).platform == "web"


@pytest.mark.parametrize("raw,vid", [
    ("https://www.youtube.com/shorts/jNQXAC9IVRw", "jNQXAC9IVRw"),
    ("https://www.youtube.com/live/jNQXAC9IVRw?feature=share", "jNQXAC9IVRw"),
    ("https://www.youtube.com/embed/jNQXAC9IVRw", "jNQXAC9IVRw"),
    ("https://music.youtube.com/watch?v=jNQXAC9IVRw&list=x", "jNQXAC9IVRw"),
    ("https://youtu.be/jNQXAC9IVRw/", "jNQXAC9IVRw"),
])
def test_youtube_forms(raw, vid):
    r = resolve_input(raw, no_follow)
    assert r.post_id == vid
    assert r.url == f"https://www.youtube.com/watch?v={vid}"


@pytest.mark.parametrize("raw", [
    "https://youtu.be/",
    "https://www.youtube.com/watch",
    "https://www.youtube.com/watch?v=",
    "https://www.youtube.com/shorts/tooShort",
])
def test_youtube_without_valid_id_is_rejected(raw):
    with pytest.raises(ResolveError):
        resolve_input(raw, no_follow)


def test_youtube_channel_page_is_web():
    assert resolve_input("https://www.youtube.com/@somebody", no_follow).platform == "web"


def test_instagram_non_post_and_bad_code():
    assert resolve_input("https://www.instagram.com/someuser/", no_follow).platform == "web"
    # a "code" with characters outside the alphabet falls through to web
    assert resolve_input("https://www.instagram.com/p/ab/", no_follow).platform == "web"


def test_follow_depth_is_bounded_for_a_resolver_that_always_redirects():
    n = {"i": 0}

    def follow(url):
        n["i"] += 1
        return f"https://vm.tiktok.com/loop{n['i']}/"

    with pytest.raises(ResolveError, match="nested|redirect"):
        resolve_input("https://vm.tiktok.com/start/", follow)
    assert n["i"] <= 4


def test_follow_short_link_refuses_hosts_outside_the_allowlist():
    with pytest.raises(ResolveError, match="allowed hosts"):
        follow_short_link("https://evil.example/x", {"vm.tiktok.com"})


def test_follow_short_link_returns_non_share_urls_without_a_request(monkeypatch):
    import urllib.request

    def boom(*a, **k):
        raise AssertionError("no network for a plain post url")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", boom)
    u = "https://www.tiktok.com/@chef/video/7234567890123456789"
    assert follow_short_link(u, {"www.tiktok.com"}) == u


def test_follow_short_link_hop_limit(monkeypatch):
    import email.message
    import urllib.error
    import urllib.request

    def open_(self, req, timeout=None):
        h = email.message.Message()
        h["Location"] = "https://vm.tiktok.com/next/"
        raise urllib.error.HTTPError(req.full_url, 302, "Found", h, None)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_)
    with pytest.raises(ResolveError, match="too many redirects"):
        follow_short_link("https://vm.tiktok.com/a/", {"vm.tiktok.com"}, max_hops=3)


def test_follow_short_link_http_error_and_unreachable(monkeypatch):
    import email.message
    import urllib.error
    import urllib.request

    def gone(self, req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "nope", email.message.Message(), None)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", gone)
    with pytest.raises(ResolveError, match="HTTP 404"):
        follow_short_link("https://vm.tiktok.com/a/", {"vm.tiktok.com"})

    def down(self, req, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", down)
    with pytest.raises(ResolveError, match="unreachable"):
        follow_short_link("https://vm.tiktok.com/a/", {"vm.tiktok.com"})


def test_follow_short_link_redirect_must_stay_on_allowlist(monkeypatch):
    import email.message
    import urllib.error
    import urllib.request

    def open_(self, req, timeout=None):
        h = email.message.Message()
        h["Location"] = "https://evil.example/steal"
        raise urllib.error.HTTPError(req.full_url, 301, "Moved", h, None)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_)
    with pytest.raises(ResolveError, match="allowed hosts"):
        follow_short_link("https://vm.tiktok.com/a/", {"vm.tiktok.com"})


def test_local_file_missing_vs_directory(tmp_path):
    with pytest.raises(ResolveError):
        resolve_input(str(tmp_path))  # a directory is not a file
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"")
    assert resolve_input(str(f)).platform == "file"  # empty file still hashes
