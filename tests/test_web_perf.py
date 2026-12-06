"""Web performance plumbing: connection pool, cache headers, compression."""

import concurrent.futures as cf
import re
import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import StreamingResponse
from starlette.routing import Route
from test_web import LEON, client, data, web_settings  # noqa: F401  (fixtures)

from reeldex import db
from reeldex.web import app as web_app
from reeldex.web.app import create_app
from reeldex.web.compress import CompressMiddleware

pytestmark = pytest.mark.portable

GZ = {"Accept-Encoding": "gzip"}


def test_static_cache_headers(client, data):  # noqa: F811
    versioned = client.get("/static/app.css?v=abc123", headers=LEON)
    assert versioned.status_code == 200
    assert "immutable" in versioned.headers["cache-control"]
    assert "max-age=31536000" in versioned.headers["cache-control"]
    plain = client.get("/static/app.css", headers=LEON)
    assert "immutable" not in plain.headers.get("cache-control", "")
    missing = client.get("/static/nope.css?v=1", headers=LEON)
    assert "immutable" not in missing.headers.get("cache-control", "")


def test_frame_cache_is_private_immutable(client, data):  # noqa: F811
    r = client.get(f"/media/frame/{data['frame']}", headers=LEON)
    cc = r.headers["cache-control"]
    assert "private" in cc and "immutable" in cc and "public" not in cc


def test_html_css_are_gzipped(client, data):  # noqa: F811
    r = client.get("/", headers={**LEON, **GZ})
    assert r.status_code == 200 and r.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in r.headers["vary"]
    assert "<html" in r.text
    css = client.get("/static/app.css?v=1", headers=GZ)
    assert css.headers["content-encoding"] == "gzip" and css.headers["etag"].startswith("W/")
    # not asked for: stays plain
    plain = client.get("/", headers={**LEON, "Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers


def test_tiles_and_ranges_are_never_compressed(client, data):  # noqa: F811
    r = client.get("/tiles/basemap.pmtiles", headers={**LEON, **GZ, "Range": "bytes=10-19"})
    assert r.status_code == 206 and "content-encoding" not in r.headers
    assert r.content == bytes(range(10, 20))
    full = client.get("/tiles/basemap.pmtiles", headers={**LEON, **GZ})
    assert full.status_code == 200 and "content-encoding" not in full.headers
    css = client.get("/static/app.css", headers={**GZ, "Range": "bytes=0-9"})
    assert css.status_code == 206 and "content-encoding" not in css.headers
    assert len(css.content) == 10


def test_streaming_response_is_not_buffered_or_compressed():
    async def stream(request):
        async def gen():
            for _ in range(3):
                yield b"x" * 600

        return StreamingResponse(gen(), media_type="text/html")

    app = CompressMiddleware(Starlette(routes=[Route("/s", stream)]))
    r = TestClient(app).get("/s", headers=GZ)
    assert "content-encoding" not in r.headers and r.content == b"x" * 1800


@pytest.mark.pg_only  # pg_terminate_backend: about the psycopg pool
def test_pool_survives_killed_connections(web_settings, data, settings):  # noqa: F811
    c = TestClient(create_app(web_settings))
    assert c.get("/", headers=LEON).status_code == 200
    with psycopg.connect(settings.database_url, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                      "WHERE datname = current_database() AND pid <> pg_backend_pid()")
    for _ in range(3):  # dead connections are detected and replaced: no 500
        assert c.get("/", headers=LEON).status_code == 200


@pytest.mark.pg_only  # psycopg transaction_status
def test_pool_clean_state_between_requests(web_settings, data):  # noqa: F811
    c = TestClient(create_app(web_settings))
    for _ in range(5):
        assert c.get("/", headers=LEON).status_code == 200
    with c.app.state.pool.connection() as conn:
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def test_sqlite_pool_hands_out_clean_read_only_connections(web_settings, data):  # noqa: F811
    if not db.is_sqlite_url(web_settings.database_url):
        pytest.skip("SQLite pool")
    c = TestClient(create_app(web_settings))
    for _ in range(5):
        assert c.get("/", headers=LEON).status_code == 200
    pool = c.app.state.pool
    conn = pool.getconn()
    assert not conn.in_transaction and not conn.read_only
    conn.read_only = True
    with pytest.raises(db.DB_ERROR):
        conn.execute("DELETE FROM users")
    pool.putconn(conn)
    again = pool.getconn()  # the same connection, reset
    assert again is conn and not again.read_only
    pool.putconn(again)


def test_many_concurrent_frames_do_not_exhaust_pool(web_settings, data):  # noqa: F811
    c = TestClient(create_app(web_settings))
    url = f"/media/frame/{data['frame']}"
    with cf.ThreadPoolExecutor(32) as ex:
        codes = list(ex.map(lambda _: c.get(url, headers=LEON).status_code, range(64)))
    assert set(codes) == {200}


def _forward(port: int, target: tuple[str, int], stop: threading.Event):
    srv = socket.create_server(("127.0.0.1", port))
    srv.settimeout(0.2)

    def pipe(a, b):
        try:
            while chunk := a.recv(65536):
                b.sendall(chunk)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def run():
        while not stop.is_set():
            try:
                cl, _ = srv.accept()
            except (TimeoutError, OSError):
                continue
            up = socket.create_connection(target)
            threading.Thread(target=pipe, args=(cl, up), daemon=True).start()
            threading.Thread(target=pipe, args=(up, cl), daemon=True).start()
        srv.close()

    threading.Thread(target=run, daemon=True).start()


@pytest.mark.pg_only  # a Postgres that is down: psycopg pool timeout
def test_pool_failsoft_then_recovers(web_settings, data, settings):  # noqa: F811
    real = urlsplit(settings.database_url)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cred = real.netloc.rsplit("@", 1)[0]
    url = urlunsplit(real._replace(netloc=f"{cred}@127.0.0.1:{port}"))
    app = create_app(web_settings.model_copy(update={"database_url": url}))
    app.state.pool = db.make_pool(app.state.settings, timeout=0.5)
    web_app._POOLS.append(app.state.pool)
    c = TestClient(app, raise_server_exceptions=False)

    t0 = time.monotonic()
    r = c.get("/", headers=LEON)  # Postgres "down": an error page, quickly, no hang
    assert r.status_code == 500 and time.monotonic() - t0 < 5

    stop = threading.Event()
    _forward(port, (real.hostname, real.port or 5432), stop)  # Postgres "comes back"
    try:
        deadline = time.monotonic() + 25
        code = 500
        while code != 200 and time.monotonic() < deadline:
            code = c.get("/", headers=LEON).status_code
            time.sleep(0.5)
        assert code == 200
    finally:
        stop.set()


def test_vendor_files_cached_a_week_and_worker_filled(client, data):  # noqa: F811
    r = client.get("/static/vendor/sprites/light.json")
    assert r.headers["cache-control"] == "public, max-age=604800"
    sw = client.get("/sw.js").text
    assert "__WARM__" not in sw and "maplibre-gl-csp.js?v=" in sw


def test_map_page_embeds_places_and_versions_worker(client, data):  # noqa: F811
    t = client.get("/map", headers=LEON).text
    # the places ride in the page: no preload, no fetch before the map can start
    assert 'as="fetch"' not in t and 'data-places=\'{"features"' in t
    assert 'data-worker-url="/static/vendor/maplibre-gl-csp-worker.js?v=' in t
    assert "/static/mapsnap.js?v=" in t and "mapsnap.js" in client.get("/sw.js").text


def test_map_category_is_a_start_state_not_a_data_filter(client, data):  # noqa: F811
    """?category= only picks what starts visible: every place is in the page, so the category
    switch can happen in place; rows outside the category are hidden, not missing."""
    every = client.get("/map", headers=LEON).text
    cat = client.get("/map?category=park", headers=LEON).text
    assert 'data-category="park"' in cat and 'data-category=""' in every
    kebab = "Kebab"
    assert kebab in cat.split("data-places=")[1].split("data-worker")[0]
    row = cat.split('id="map-list"')[1]
    assert re.search(r"<li hidden><a class=\"row map-row\"[^>]*>(?s:.)*?Kebab", row)
    assert "<li hidden>" not in every.split('id="map-list"')[1].split("</ul>")[0]
    # menu links carry the category and label the script needs, and stay plain links
    assert 'href="/map" data-cat="" data-label="All"' in every


def test_map_unpinned_note_follows_the_category(client, data):  # noqa: F811
    t = client.get("/map", headers=LEON).text
    assert re.search(r'<p class="map-unpinned" data-cat="">1 place has no exact', t)
    assert re.search(r'<p class="map-unpinned" data-cat="park" hidden>', t)
    t = client.get("/map?category=park", headers=LEON).text
    assert re.search(r'<p class="map-unpinned" data-cat="" hidden>', t)
    assert re.search(r'<p class="map-unpinned" data-cat="park">1 place has no exact', t)
