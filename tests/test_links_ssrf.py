"""SSRF protection and the links stage."""

import http.server
import inspect
import threading

import httpx
import pytest
from test_knowledge_stages import make_source, run_stage

from reeldex import netsafe
from reeldex.knowledge import find_urls
from reeldex.netsafe import BlockedError, FetchError, check_url, fetch, ip_is_public

pytestmark = pytest.mark.portable

PUBLIC = "93.184.216.34"


def resolver_for(mapping: dict[str, list[str]]):
    def resolve(host: str, port: int) -> list[str]:
        if host not in mapping:
            raise BlockedError(f"cannot resolve {host}")
        return mapping[host]

    return resolve


def text_transport(body: bytes, ctype: str = "text/plain", status: int = 200):
    return httpx.MockTransport(
        lambda r: httpx.Response(status, headers={"content-type": ctype}, content=body)
    )


@pytest.mark.parametrize(
    "addr",
    [
        "127.0.0.1", "127.1.2.3", "10.0.0.5", "172.16.0.1", "172.31.255.255", "192.168.1.1",
        "169.254.169.254", "100.64.0.1", "100.127.255.255", "0.0.0.0", "224.0.0.1",
        "255.255.255.255", "192.0.0.1", "198.18.0.1", "::1", "::", "fe80::1", "fc00::1",
        "fd12:3456::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "64:ff9b::7f00:1",
        "2002:7f00:1::1", "not-an-ip", "2001::1", "64:ff9b:1::1", "192.88.99.1", "100::1",
        "fec0::1",
    ],
)  # fmt: skip
def test_non_public_addresses_blocked(addr):
    assert not ip_is_public(addr)


@pytest.mark.parametrize("addr", [PUBLIC, "1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses_allowed(addr):
    assert ip_is_public(addr)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/", "http://localhost/", "http://[::1]/", "http://10.1.2.3/x",
        "http://169.254.169.254/latest/meta-data", "http://100.64.0.1/",
        "ftp://example.org/", "file:///etc/passwd", "http://user:pw@example.org/",
        "http://example.org:22/", "http://example.org:6379/", "gopher://example.org/",
    ],
)  # fmt: skip
def test_urls_rejected(url):
    res = resolver_for({"example.org": [PUBLIC], "localhost": ["127.0.0.1"]})
    with pytest.raises(BlockedError):
        check_url(url, res)


def test_dns_rebinding_style_name_to_private_ip_rejected():
    res = resolver_for({"evil.example": ["127.0.0.1"], "mixed.example": [PUBLIC, "10.0.0.1"]})
    for host in ("evil.example", "mixed.example"):  # any private answer rejects the name
        with pytest.raises(BlockedError, match="non-public"):
            check_url(f"http://{host}/", res)


def test_redirect_to_loopback_is_blocked():
    res = resolver_for({"good.example": [PUBLIC]})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8080/admin"})

    with pytest.raises(BlockedError):
        fetch("http://good.example/", max_bytes=1000, timeout=5, resolver=res,
              transport=httpx.MockTransport(handler))  # fmt: skip


def test_redirect_to_name_resolving_private_is_blocked_and_hops_are_rechecked():
    res = resolver_for({"good.example": [PUBLIC], "internal.example": ["192.168.0.10"]})
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(301, headers={"location": "http://internal.example/secret"})

    with pytest.raises(BlockedError, match="192.168.0.10"):
        fetch("http://good.example/", max_bytes=1000, timeout=5, resolver=res,
              transport=httpx.MockTransport(handler))  # fmt: skip
    assert seen == ["http://good.example/"]  # the private hop was never requested


def test_redirect_limit_and_successful_redirect_chain():
    res = resolver_for({"a.example": [PUBLIC]})
    hops = []

    def loop(request: httpx.Request) -> httpx.Response:
        hops.append(1)
        return httpx.Response(302, headers={"location": "/next"})

    with pytest.raises(FetchError, match="too many redirects"):
        fetch("http://a.example/", max_bytes=1000, timeout=5, max_redirects=3, resolver=res,
              transport=httpx.MockTransport(loop))  # fmt: skip
    assert len(hops) == 4  # initial request + 3 redirects

    def chain(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(302, headers={"location": "/final"})
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                              content=b"<html><body><p>hello</p></body></html>")

    f = fetch("http://a.example/", max_bytes=1000, timeout=5, resolver=res,
              transport=httpx.MockTransport(chain))  # fmt: skip
    assert f.final_url == "http://a.example/final" and b"hello" in f.body


def test_size_cap_and_content_type():
    res = resolver_for({"a.example": [PUBLIC]})
    f = fetch("http://a.example/", max_bytes=1000, timeout=5, resolver=res,
              transport=text_transport(b"x" * 10_000))  # fmt: skip
    assert f.truncated and len(f.body) == 1000
    with pytest.raises(FetchError, match="content type"):
        fetch("http://a.example/", max_bytes=1000, timeout=5, resolver=res,
              transport=text_transport(b"\x00", "application/octet-stream"))  # fmt: skip
    with pytest.raises(FetchError, match="404"):
        fetch("http://a.example/", max_bytes=1000, timeout=5, resolver=res,
              transport=text_transport(b"", status=404))  # fmt: skip


def test_real_transport_refuses_to_connect_to_loopback_even_if_check_passed(
    monkeypatch, fake_services
):
    """The connection itself is pinned: a name that resolves private at connect time fails."""
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("content-type", "text/plain")
            self.end_headers()
            self.wfile.write(b"secret")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        monkeypatch.setattr(netsafe, "ALLOWED_PORTS", {port})
        fake_services.router.route(host="rebind.example").pass_through()  # a real socket
        calls = {"n": 0}

        def flip(host: str, p: int) -> list[str]:  # public for the pre-check, private after
            calls["n"] += 1
            return [PUBLIC] if calls["n"] == 1 else ["127.0.0.1"]

        with pytest.raises((httpx.ConnectError, BlockedError)):
            fetch(f"http://rebind.example:{port}/", max_bytes=100, timeout=3, resolver=flip)
        assert hits == []
        assert calls["n"] == 2  # the pre-check and the connect-time check both ran
        # a literal loopback URL is refused before any connection
        with pytest.raises(BlockedError):
            fetch(f"http://127.0.0.1:{port}/", max_bytes=100, timeout=3)
        assert hits == []
    finally:
        srv.shutdown()


def test_system_resolver_is_used_not_hardcoded_dns():
    src = inspect.getsource(netsafe)
    assert "getaddrinfo" in src
    for dns in ("8.8.8.8", "1.1.1.1", "9.9.9.9"):
        assert dns not in src


def test_find_urls_only_explicit_http():
    text = "see https://a.example/x, and (http://b.example/y). also www.c.example and ftp://d/e"
    assert find_urls(text) == ["https://a.example/x", "http://b.example/y"]


def test_links_stage_stores_blocked_and_fetched(conn, settings, monkeypatch):
    res = resolver_for({"good.example": [PUBLIC], "evil.example": ["10.0.0.1"]})
    html = (
        b"<html><head><title>Good page</title></head><body><article><p>"
        + b"Real content about a tool. " * 20
        + b"</p></article></body></html>"
    )
    transport = text_transport(html, "text/html")
    real_fetch = netsafe.fetch
    monkeypatch.setattr(
        "reeldex.stages.links.fetch",
        lambda url, **kw: real_fetch(url, resolver=res, transport=transport, **kw),
    )
    src = make_source(
        conn, settings,
        caption="a http://good.example/p b http://evil.example/admin c http://127.0.0.1:8086/props",
    )  # fmt: skip
    run_stage(conn, settings, src, "links")
    rows = {r["url"]: r for r in conn.execute("SELECT * FROM links ORDER BY url")}
    assert rows["http://good.example/p"]["status"] == "fetched"
    assert "Real content" in rows["http://good.example/p"]["fetched_text"]
    assert rows["http://good.example/p"]["title"] == "Good page"
    assert rows["http://evil.example/admin"]["status"] == "blocked"
    assert rows["http://127.0.0.1:8086/props"]["status"] == "blocked"
    assert rows["http://127.0.0.1:8086/props"]["fetched_text"] is None


def test_links_stage_strips_nul_bytes_and_keeps_other_links(conn, settings, monkeypatch):
    res = resolver_for({"a.example": [PUBLIC], "b.example": [PUBLIC]})
    transport = text_transport(b"before\x00after")
    real_fetch = netsafe.fetch
    monkeypatch.setattr(
        "reeldex.stages.links.fetch",
        lambda url, **kw: real_fetch(url, resolver=res, transport=transport, **kw),
    )
    src = make_source(conn, settings, caption="http://a.example/x http://b.example/y")
    run_stage(conn, settings, src, "links")
    rows = conn.execute("SELECT * FROM links").fetchall()
    assert len(rows) == 2
    for r in rows:
        assert r["fetched_text"] == "beforeafter"
        assert "\x00" not in (r["final_url"] or "") + (r["title"] or "")


@pytest.mark.parametrize(
    "url",
    ["http://www..example.com/x", f"http://{'a' * 70}.example.com/", "http://[x/y"],
)
def test_malformed_hosts_are_blocked_not_crashes(url):
    with pytest.raises(BlockedError):
        check_url(url)  # the real system resolver: IDNA fails before any lookup


def test_malformed_redirect_location_is_blocked():
    res = resolver_for({"good.example": [PUBLIC]})
    transport = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "http://[x"}))
    with pytest.raises(BlockedError):
        fetch("http://good.example/", max_bytes=1000, timeout=5, resolver=res, transport=transport)


def test_links_stage_survives_a_malformed_link(conn, settings):
    src = make_source(conn, settings, caption="see http://www..example.com/x for more")
    run_stage(conn, settings, src, "links")
    row = conn.execute("SELECT status FROM links").fetchone()
    assert row["status"] == "blocked"


def test_a_server_dripping_its_headers_is_cut_at_the_deadline(monkeypatch, fake_services):
    import socket
    import time

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    done = threading.Event()

    def drip():
        conn, _ = srv.accept()
        conn.recv(4096)
        try:
            for b in b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n" + b"X-Pad: 1\r\n" * 100:
                if done.is_set():
                    break
                conn.send(bytes([b]))
                time.sleep(0.2)  # every gap is far under the per-read timeout
        except OSError:
            pass
        conn.close()

    threading.Thread(target=drip, daemon=True).start()
    fake_services.router.route(host="slow.example").pass_through()  # a real socket
    monkeypatch.setattr(netsafe, "ip_is_public", lambda a: True)
    monkeypatch.setattr(netsafe, "ALLOWED_PORTS", {port})
    res = resolver_for({"slow.example": ["127.0.0.1"]})
    t0 = time.monotonic()
    try:
        with pytest.raises(FetchError, match="too long"):
            fetch(f"http://slow.example:{port}/", max_bytes=1000, timeout=5, deadline=1.5,
                  resolver=res)  # fmt: skip
    finally:
        done.set()
        srv.close()
    assert time.monotonic() - t0 < 4


def test_fetch_asks_for_no_compression_and_stops_a_slow_drip(monkeypatch):
    res = resolver_for({"a.example": [PUBLIC]})
    seen = {}

    def slow(request):
        seen["enc"] = request.headers.get("accept-encoding")
        return httpx.Response(200, headers={"content-type": "text/plain"},
                              content=iter([b"x"] * 50))

    clock = iter(range(0, 1000, 10))  # every read takes 10 s
    monkeypatch.setattr(netsafe.time, "monotonic", lambda: next(clock))
    with pytest.raises(FetchError, match="too long"):
        fetch("http://a.example/", max_bytes=1000, timeout=5, deadline=30, resolver=res,
              transport=httpx.MockTransport(slow))  # fmt: skip
    assert seen["enc"] == "identity"
