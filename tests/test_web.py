import re

import psycopg
import pytest
from conftest import link_web
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from reeldex import db
from reeldex.web.app import check_dev_user, create_app, safe_url, video_at

pytestmark = pytest.mark.portable

EVIL = "<script>alert(1)</script>"
LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


@pytest.fixture
def web_settings(settings, tmp_path):
    tiles = tmp_path / "basemap.pmtiles"
    tiles.write_bytes(bytes(range(256)) * 40)
    return settings.model_copy(update={
        "web_tiles_file": tiles,
    })  # fmt: skip


@pytest.fixture
def client(web_settings, data):
    return TestClient(create_app(web_settings))


@pytest.fixture
def data(settings, conn):
    """Two users; leon owns a rich YouTube source, eve a private one."""
    out = {}
    for name in ("leon", "eve"):
        out[name] = db.get_or_create_user(conn, name)

    def source(user, key, title, **kw):
        sid = db.new_id()
        conn.execute(
            "INSERT INTO sources (id, user_id, source_key, url, platform, title, author, status, "
            "summary, meta) VALUES (%s, %s, %s, %s, %s, %s, 'Auth', 'done', %s, %s)",
            (sid, out[user], key, kw.get("url", "https://www.youtube.com/watch?v=abc"),
             kw.get("platform", "youtube"), title, kw.get("summary", "A summary."),
             Jsonb(kw.get("meta", {}))),
        )  # fmt: skip
        return sid

    def entry(user, typ, key, payload, lat=None, lon=None, conf=None):
        eid = db.new_id()
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload, lat, lon, "
            "geo_confidence) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (eid, out[user], typ, key, Jsonb(payload), lat, lon, conf),
        )
        return eid

    def evidence(user, eid, sid, t=None, quote="q", frame=None):
        conn.execute(
            "INSERT INTO evidence (id, user_id, entry_id, source_id, t_start, t_end, quote, "
            "frame_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (db.new_id(), out[user], eid, sid, t, None if t is None else t + 5, quote, frame),
        )

    s1 = source("leon", "youtube:abc", f"Berlin trip {EVIL}",
                meta={"sponsor_segments": [{"start": 30, "end": 40, "category": "sponsor"}]},
                summary="Summary with <b>bold</b> text")  # fmt: skip
    s2 = source("leon", "youtube:two", "Second video", url="https://www.youtube.com/watch?v=two")
    s3 = source("eve", "youtube:eve", "Eve secret video")
    out.update(s1=s1, s2=s2, s3=s3)

    # frame on disk + row
    fid = db.new_id()
    fpath = settings.media_dir / "sources" / str(s1) / "frames" / "frame_0001.jpg"
    fpath.parent.mkdir(parents=True)
    fpath.write_bytes(JPEG)
    conn.execute(
        "INSERT INTO media_assets (id, user_id, source_id, kind, path, meta) "
        "VALUES (%s, %s, %s, 'frame', %s, %s)",
        (fid, out["leon"], s1, f"sources/{s1}/frames/frame_0001.jpg",
         Jsonb({"t": 3.0, "index": 1})),
    )
    out["frame"] = fid
    efid = db.new_id()
    epath = settings.media_dir / "sources" / str(s3) / "frames" / "f.jpg"
    epath.parent.mkdir(parents=True)
    epath.write_bytes(JPEG)
    conn.execute(
        "INSERT INTO media_assets (id, user_id, source_id, kind, path, meta) "
        "VALUES (%s, %s, %s, 'frame', %s, %s)",
        (efid, out["eve"], s3, f"sources/{s3}/frames/f.jpg", Jsonb({"t": 1.0, "index": 1})),
    )
    out["eve_frame"] = efid

    conn.execute(
        "INSERT INTO transcripts (source_id, user_id, language, segments) "
        "VALUES (%s, %s, 'en', %s)",
        (s1, out["leon"], Jsonb([{"start": 5.0, "end": 8.0, "text": "welcome to Berlin"},
                                 {"start": 35.0, "end": 38.0, "text": "buy my sponsor thing"}])),
    )  # fmt: skip
    conn.execute(
        "INSERT INTO source_notes (id, user_id, source_id, room_id, event_id, body) "
        "VALUES (%s, %s, %s, '!r', '$e1', 'remember the kebab place')",
        (db.new_id(), out["leon"], s1),
    )
    conn.execute(
        "INSERT INTO links (id, user_id, source_id, url, status) VALUES "
        "(%s, %s, %s, 'javascript:alert(1)', 'pending'), "
        "(%s, %s, %s, 'https://example.org/page', 'done')",
        (db.new_id(), out["leon"], s1, db.new_id(), out["leon"], s1),
    )
    conn.execute(
        "INSERT INTO jobs (id, user_id, source_id, stage, state, last_error) "
        "VALUES (%s, %s, %s, 'fetch', 'failed', 'boom <i>x</i>')",
        (db.new_id(), out["leon"], s1),
    )

    exact = entry("leon", "place", "kebab", {"title": f"Kebab {EVIL}", "summary": "Great kebab",
                                             "category": "restaurant", "city": "Berlin"},
                  52.5, 13.4, "exact")  # fmt: skip
    city = entry("leon", "place", "park", {"title": "Some park", "summary": "Green",
                                           "category": "park"}, 48.1, 11.5, "city")  # fmt: skip
    tool = entry("leon", "tool", "hammer",
                 {"title": "Hammer", "summary": "Hits nails", "category": "hardware",
                  "url": "javascript:alert(2)"})  # fmt: skip
    entry("leon", "place", "nowhere", {"title": "Unlocated", "category": "restaurant"})
    eve_entry = entry("eve", "place", "evespot", {"title": "Eve place", "category": "restaurant"},
                      50.0, 8.0, "exact")  # fmt: skip
    out.update(exact=exact, city=city, tool=tool, eve_entry=eve_entry)
    evidence("leon", exact, s1, t=12, quote="the kebab", frame=fid)
    evidence("leon", exact, s2, t=3, quote="again kebab")
    evidence("leon", city, s1, t=20)
    evidence("leon", tool, s1, t=25)
    evidence("eve", eve_entry, s3, t=1)
    link_web(conn, "leon", "eve")
    return out


PAGES = [
    "/", "/?platform=youtube&status=done", "/entries", "/entries?type=place&category=restaurant",
    "/entries?q=kebab", "/search?q=kebab", "/search?q=berlin", "/map",
]


def test_403_without_identity(client, data):
    for url in ["/", "/entries", "/map", "/search?q=x", f"/sources/{data['s1']}",
                "/map/places.json", "/tiles/basemap.pmtiles",
                f"/media/frame/{data['frame']}"]:  # fmt: skip
        r = client.get(url)
        assert r.status_code == 403, url
        assert "Content-Security-Policy" in r.headers
    # an email is not an identity, however well it matches a user's name
    assert client.get("/", headers={"X-Forwarded-Email": "leon@example.com"}).status_code == 403
    assert client.get("/", headers={"X-Forwarded-Preferred-Username": "leon"}).status_code == 403
    assert client.get("/", headers={"X-Forwarded-User": ""}).status_code == 403


def test_identity_header_is_the_subject_only(client, data, conn):
    assert client.get("/", headers=LEON).status_code == 200
    # a new subject gets its own empty account, never leon's, even claiming his name or email
    h = {"X-Forwarded-User": "sub-stranger", "X-Forwarded-Email": "leon@example.com",
         "X-Forwarded-Preferred-Username": "leon"}  # fmt: skip
    r = client.get("/", headers=h)
    assert r.status_code == 200 and "Berlin trip" not in r.text
    # a subject that looks like an email is refused outright
    assert client.get("/", headers={"X-Forwarded-User": "leon@example.com"}).status_code == 403
    # a user's name is not a subject either
    names = {"leon", "eve"}
    for n in names:
        row = conn.execute("SELECT 1 FROM user_identities WHERE identity = %s", (n,)).fetchone()
        assert row is None


def test_dev_user(web_settings, data):
    s = web_settings.model_copy(update={"web_dev_user": "leon"})
    assert TestClient(create_app(s)).get("/").status_code == 200
    with pytest.raises(RuntimeError):
        check_dev_user(s, "0.0.0.0")  # noqa: S104
    check_dev_user(s, "127.0.0.1")


@pytest.mark.parametrize("url", PAGES)
def test_pages_render(client, data, url):
    r = client.get(url, headers=LEON)
    assert r.status_code == 200, r.text[:300]
    assert "text/html" in r.headers["content-type"]


def test_detail_pages_render(client, data):
    r = client.get(f"/sources/{data['s1']}", headers=LEON)
    assert r.status_code == 200
    t = r.text
    assert "remember the kebab place" in t  # owner notes
    assert "welcome to Berlin" in t
    assert "https://www.youtube.com/watch?v=abc&amp;t=5s" in t  # timestamp deep link
    assert "sponsor" in t and "boom" in t
    assert f"/media/frame/{data['frame']}" in t
    r = client.get(f"/entries/{data['exact']}", headers=LEON)
    assert r.status_code == 200
    assert "again kebab" in r.text and "the kebab" in r.text  # evidence from both sources
    assert "data-points" in r.text  # small map on a place entry


def test_user_scoping(client, data):
    h = EVE
    assert client.get(f"/sources/{data['s1']}", headers=h).status_code == 404
    assert client.get(f"/entries/{data['exact']}", headers=h).status_code == 404
    assert client.get(f"/media/frame/{data['frame']}", headers=h).status_code == 404
    assert client.get(f"/media/frame/{data['eve_frame']}", headers=LEON).status_code == 404
    assert client.get(f"/media/frame/{data['frame']}", headers=LEON).content == JPEG
    # lists, search, map never leak the other user's rows
    for url in ["/", "/entries", "/search?q=berlin", "/search?q=kebab", "/entries?q=kebab"]:
        body = client.get(url, headers=h).text
        assert "Berlin trip" not in body and "Kebab" not in body, url
    assert "Eve secret video" in client.get("/", headers=h).text
    assert "Eve secret video" not in client.get("/", headers=LEON).text
    feats = client.get("/map/places.json", headers=h).json()["features"]
    assert [f["properties"]["title"] for f in feats] == ["Eve place"]


def test_unknown_frame_and_ids(client, data):
    assert client.get(f"/media/frame/{db.new_id()}", headers=LEON).status_code == 404
    assert client.get("/media/frame/../../etc/passwd", headers=LEON).status_code in (404, 422)
    assert client.get("/sources/not-a-uuid", headers=LEON).status_code == 422


def test_frame_path_traversal_is_blocked(client, data, conn, settings):
    fid = db.new_id()
    conn.execute(
        "INSERT INTO media_assets (id, user_id, source_id, kind, path) VALUES (%s, %s, %s, "
        "'frame', '../../../etc/passwd')", (fid, data["leon"], data["s1"]),
    )  # fmt: skip
    conn.commit()
    assert client.get(f"/media/frame/{fid}", headers=LEON).status_code == 404


def test_escaping_of_malicious_content(client, data):
    for url in ["/", f"/sources/{data['s1']}", "/entries", f"/entries/{data['exact']}",
                "/search?q=berlin", "/search?q=kebab"]:  # fmt: skip
        body = client.get(url, headers=LEON).text
        assert EVIL not in body, url
        assert "<b>bold</b>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in client.get("/", headers=LEON).text
    body = client.get(f"/sources/{data['s1']}", headers=LEON).text
    assert "boom &lt;i&gt;x&lt;/i&gt;" in body
    # map data comes through JSON, which the page inserts with textContent
    pts = client.get(f"/entries/{data['exact']}", headers=LEON).text
    assert "<script>alert" not in pts


def test_unsafe_links_not_rendered(client, data):
    body = client.get(f"/sources/{data['s1']}", headers=LEON).text
    assert 'href="javascript:' not in body.lower()
    assert 'href="https://example.org/page"' in body
    assert 'rel="noopener noreferrer nofollow"' in body
    body = client.get(f"/entries/{data['tool']}", headers=LEON).text
    assert 'href="javascript:' not in body.lower()


def test_safe_url_and_video_at():
    assert safe_url("https://a.org/x?y=1") == "https://a.org/x?y=1"
    for bad in ["javascript:alert(1)", "data:text/html,x", "//a.org", "ftp://a.org", "https://",
                "https://a.org/\"onmouseover=x", None, 5, " vbscript:x"]:  # fmt: skip
        assert safe_url(bad) is None, bad
    assert video_at("https://www.youtube.com/watch?v=a", "youtube", 61.9).endswith("&t=61s")
    assert video_at("https://youtu.be/a", "youtube", 5) == "https://youtu.be/a?t=5s"
    assert video_at("https://www.tiktok.com/@a/video/1", "tiktok", 5) is None
    assert video_at("https://evil.org/", "youtube", 5) is None


def test_security_headers_and_no_inline_script(client, data):
    r = client.get("/", headers=LEON)
    csp = r.headers["content-security-policy"]
    for part in ["default-src 'self'", "frame-ancestors 'none'", "img-src 'self' data: blob:",
                 "worker-src 'self' blob:"]:  # fmt: skip
        assert part in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
    for url in ["/map", f"/sources/{data['s1']}", f"/entries/{data['exact']}", "/"]:
        html = client.get(url, headers=LEON).text
        for m in re.finditer(r"<script\b([^>]*)>", html):
            assert "src=" in m.group(1), url  # no inline scripts
        assert not re.search(r"\son[a-z]+\s*=", html), url  # no inline handlers
        assert not re.search(r'(src|href)="https?://(?!www\.youtube|example\.org|www\.openstreetmap|www\.google\.com\/maps)',
                             html), url


def test_read_only_no_post(client, data):
    for method in ("post", "put", "delete", "patch"):
        assert getattr(client, method)("/", headers=LEON).status_code == 405


def test_tiles_range(client, data, web_settings):
    r = client.get("/tiles/basemap.pmtiles", headers={**LEON, "Range": "bytes=10-19"})
    assert r.status_code == 206
    assert r.content == bytes(range(10, 20))
    assert r.headers["content-range"].startswith("bytes 10-19/")
    assert client.get("/tiles/basemap.pmtiles", headers=LEON).status_code == 200


def test_tiles_missing_map_still_works(web_settings, data):
    s = web_settings.model_copy(update={"web_tiles_file": web_settings.web_tiles_file.parent / "x"})
    c = TestClient(create_app(s))
    assert c.get("/tiles/basemap.pmtiles", headers=LEON).status_code == 404
    r = c.get("/map", headers=LEON)
    assert r.status_code == 200 and "not installed" in r.text and 'data-tiles="0"' in r.text
    assert c.get("/map/places.json", headers=LEON).status_code == 200


def test_map_places_json(client, data):
    j = client.get("/map/places.json", headers=LEON).json()
    by = {f["properties"]["title"]: f for f in j["features"]}
    assert len(by) == 1  # unlocated place excluded, and the city-level one is no pin
    assert by[f"Kebab {EVIL}"]["properties"]["conf"] == "exact"
    assert "Some park" not in by  # known only by its city: the city centre is not its position
    j = client.get("/map/places.json?category=park", headers=LEON).json()
    assert j["features"] == []


def test_a_city_entry_is_its_own_pin_and_city_pages_keep_the_city(client, data, conn):
    _add_entry(conn, data["leon"], "place", "berlin", {"name": "Berlin", "city": "Berlin",
                                                       "kind": "city"}, 52.52, 13.4, "city")
    j = client.get("/map/places.json", headers=LEON).json()
    assert {f["properties"]["title"] for f in j["features"]} == {f"Kebab {EVIL}", "Berlin"}
    m = client.get("/map", headers=LEON).text
    assert "1 place has no exact position and is not shown." in m  # the park only
    t = client.get(f"/entries/{data['city']}", headers=LEON).text  # its own page keeps the city
    assert "City centre only" in t


def test_search_and_filters(client, data):
    t = client.get("/search?q=kebab", headers=LEON).text
    assert "remember the" in t and "<mark>kebab</mark>" in t  # note hit, escaped highlight
    t = client.get("/search?q=welcome", headers=LEON).text  # transcript hit
    assert "<mark>welcome</mark> to Berlin" in t
    t = client.get("/entries?type=tool", headers=LEON).text
    assert "Hammer" in t and "Some park" not in t
    t = client.get("/entries?category=park", headers=LEON).text
    assert "Some park" in t and "Hammer" not in t
    t = client.get("/?status=failed", headers=LEON).text
    assert "Second video" not in t
    assert "Berlin trip" in client.get("/?platform=youtube", headers=LEON).text


def test_semantic_search_degrades(client, data, fake_services):
    t = client.get("/search?q=kebab", headers=LEON).text
    assert "unavailable" not in t
    assert fake_services.embed_calls == [["kebab"]]


def test_semantic_search_embed_down(client, data, monkeypatch):
    from reeldex.llm import LLMError
    from reeldex.web import queries

    def down(settings, texts):
        raise LLMError("embedding request failed: ConnectError")

    monkeypatch.setattr(queries, "embed", down)
    resp = client.get("/search?q=kebab", headers=LEON)
    assert resp.status_code == 200
    assert "Semantic search is unavailable" in resp.text
    assert "remember the" in resp.text  # text results still there


def test_pagination(client, data, conn, web_settings):
    for i in range(30):
        conn.execute(
            "INSERT INTO sources (id, user_id, source_key, url, platform, title) "
            "VALUES (%s, %s, %s, 'https://x.org/', 'tiktok', %s)",
            (db.new_id(), data["leon"], f"tiktok:{i}", f"Page video {i}"),
        )
    conn.commit()
    p1 = client.get("/?platform=tiktok", headers=LEON).text
    assert "1 / 2" in p1 and "page=2" in p1
    p2 = client.get("/?platform=tiktok&page=2", headers=LEON).text
    assert "2 / 2" in p2


@pytest.mark.pg_only  # re-runs the Postgres migration file itself
def test_migration_0007_idempotent(settings):
    assert db.migrate(settings) == []
    sql = (
        db.resources.files("reeldex") / "migrations" / "0007_web_search.sql"
    ).read_text(encoding="utf-8")
    with psycopg.connect(settings.database_url) as c:
        c.execute(sql)
        c.execute(sql)


def _add_entry(conn, uid, typ, key, payload, lat=None, lon=None, conf=None):
    eid = db.new_id()
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload, lat, lon, geo_confidence) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (eid, uid, typ, key, Jsonb(payload), lat, lon, conf),
    )
    conn.commit()
    return eid


def test_places_json_new_fields_and_fallback(client, data, conn):
    rich = _add_entry(conn, data["leon"], "place", "rich", {
        "name": "Bar Zum <b>Hund</b>", "kind": "bar", "summary": "Cosy", "address": "Str. 1",
        "city": "Berlin", "highlights": ["negroni", "vinyl"],
        "maps_url": "https://maps.google.com/?q=x", "photo_frame_id": str(data["frame"]),
    }, 52.0, 13.0, "exact")  # fmt: skip
    _add_entry(conn, data["leon"], "place", "evilurl", {
        "name": "Cafe Eins", "address": "Weg 2, Berlin", "maps_url": "javascript:alert(1)",
        "photo_frame_id": "not-a-uuid",
    }, 52.1, 13.1, "exact")  # fmt: skip
    conn.execute("UPDATE entries SET geo_confidence = 'exact' WHERE id = %s", (data["city"],))
    conn.commit()  # an old row without the new fields, drawn as a pin
    j = client.get("/map/places.json", headers=LEON).json()
    by = {f["properties"]["id"]: f["properties"] for f in j["features"]}
    r = by[str(rich)]
    assert r["kind"] == "bar" and r["highlights"] == ["negroni", "vinyl"]
    assert r["address"] == "Str. 1" and r["summary"] == "Cosy"
    assert r["maps_url"] == "https://maps.google.com/?q=x"
    assert r["photo"] == f"/media/frame/{data['frame']}"
    cafe = next(p for p in by.values() if p["title"] == "Cafe Eins")
    assert cafe["maps_url"] == (
        "https://www.google.com/maps/search/?api=1&query=Cafe+Eins%2C+Weg+2%2C+Berlin")
    assert cafe["photo"] == "" and cafe["kind"] == "" and cafe["highlights"] == []
    old = next(p for p in by.values() if p["title"] == "Some park")  # old row, no new fields
    assert old["kind"] == "" and old["photo"] == "" and old["maps_url"]


def test_place_entry_page_new_fields(client, data, conn):
    eid = _add_entry(conn, data["leon"], "place", "rich2", {
        "name": "Bar X", "kind": "bar", "summary": "Cosy", "highlights": ["negroni"],
        "city": "Berlin", "photo_frame_id": str(data["frame"]),
    }, 52.0, 13.0, "exact")  # fmt: skip
    t = client.get(f"/entries/{eid}", headers=LEON).text
    assert "negroni" in t and "Google Maps" in t and f"/media/frame/{data['frame']}" in t
    assert "google.com/maps/search/?api=1&amp;query=Bar+X%2C+Berlin" in t


@pytest.fixture
def recipe_type(conn):
    """Allow type 'recipe' (the pipeline branch adds it to the CHECK via its own migration)."""
    conn.execute("ALTER TABLE entries DROP CONSTRAINT IF EXISTS entries_type_check")
    conn.execute(
        "ALTER TABLE entries ADD CONSTRAINT entries_type_check "
        "CHECK (type IN ('tool', 'place', 'idea', 'recipe'))"
    )
    conn.commit()


@pytest.mark.pg_only  # the fixture rewrites a Postgres CHECK constraint (ALTER TABLE)
def test_recipe_entry_page_and_list(client, data, conn, recipe_type):
    eid = _add_entry(conn, data["leon"], "recipe", "pasta", {
        "title": f"Pasta {EVIL}", "summary": "Quick", "servings": "2",
        "ingredients": [{"item": "spaghetti", "amount": "200 g"}, {"item": "salt"}],
        "steps": ["Boil water", f"Cook {EVIL}"], "photo_frame_id": str(data["frame"]),
    })  # fmt: skip
    t = client.get(f"/entries/{eid}", headers=LEON).text
    assert "200 g" in t and "spaghetti" in t and "<ol" in t and "Boil water" in t
    assert "Serves 2" in t and f"/media/frame/{data['frame']}" in t
    assert EVIL not in t
    lst = client.get("/entries?type=recipe", headers=LEON).text
    assert "Pasta" in lst and 'data-type="recipe"' in lst and "Hammer" not in lst
    assert 'href="/entries?type=recipe"' in client.get("/entries", headers=LEON).text


@pytest.mark.pg_only  # same fixture: Postgres ALTER TABLE ... CONSTRAINT
def test_recipe_old_shape_renders(client, data, conn, recipe_type):
    eid = _add_entry(conn, data["leon"], "recipe", "bare", {"title": "Bare recipe"})
    assert client.get(f"/entries/{eid}", headers=LEON).status_code == 200
    eid = _add_entry(conn, data["leon"], "recipe", "weird", {
        "title": "Weird", "ingredients": ["flour", 3, None], "steps": "not a list",
    })  # fmt: skip
    assert client.get(f"/entries/{eid}", headers=LEON).status_code == 200


def test_map_page_has_list_and_filters(client, data):
    t = client.get("/map", headers=LEON).text
    assert 'id="map-list"' in t and 'id="map-text"' in t
    assert f'data-id="{data["exact"]}"' in t and "Exact" in t and "City only" in t  # no-JS list


# ---- live search fragment -----------------------------------------------------------------


def test_search_fragment_returns_results(client, data):
    r = client.get("/search/fragment?q=kebab", headers=LEON)
    assert r.status_code == 200
    assert "<html" not in r.text and "Kebab" in r.text
    assert 'href="/entries/' in r.text
    r = client.get("/search/fragment?q=kebab&compact=1", headers=LEON)
    assert "All results for" in r.text and "Kebab" in r.text


def test_search_fragment_is_user_scoped(client, data):
    for q in ("berlin", "kebab"):
        for qs in ("", "&compact=1"):
            body = client.get(f"/search/fragment?q={q}{qs}", headers=EVE).text
            assert "Berlin trip" not in body and "Kebab" not in body
    assert "Eve secret" in client.get("/search/fragment?q=secret", headers=EVE).text
    assert "Eve secret" not in client.get("/search/fragment?q=secret", headers=LEON).text


def test_search_fragment_forbidden_without_identity(client, data):
    assert client.get("/search/fragment?q=kebab").status_code == 403
    r = client.get("/search/fragment?q=kebab", headers={"X-Forwarded-Email": "leon@example.com"})
    assert r.status_code == 403
    # a stranger gets a fresh account and sees none of leon's rows
    r = client.get("/search/fragment?q=kebab", headers={"X-Forwarded-User": "sub-nobody"})
    assert r.status_code == 200 and "Kebab" not in r.text


def test_search_fragment_escapes_html(client, data):
    for qs in ("", "&compact=1"):
        body = client.get(f"/search/fragment?q=kebab{qs}", headers=LEON).text
        assert EVIL not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    body = client.get("/search/fragment?q=%3Cscript%3E%20berlin&compact=1", headers=LEON).text
    assert "<script>" not in body


def test_search_fragment_short_query_is_empty(client, data):
    for q in ("", "k", "%20k%20", "%20%20"):
        r = client.get(f"/search/fragment?q={q}", headers=LEON)
        assert r.status_code == 200 and r.text == ""


def test_shell_account_and_live_assets(client, data):
    t = client.get("/", headers=LEON).text
    assert '<span class="who" title="Signed in as leon">leon</span>' in t
    assert '<span class="avatar a28" aria-hidden="true">L</span>' in t
    # Log out keeps the existing link target (styled as the menu item), in popover and sheet
    assert t.count('href="/oauth2/sign_out?rd=%2F"') == 2
    assert "/static/app.js?v=" in t and "/static/theme.js?v=" in t and "data-live-list" in t
    assert client.get("/static/app.js").status_code == 200


def test_appearance_markup_and_no_theme_system(client, data):
    t = client.get("/entries", headers=LEON).text
    assert 'role="radiogroup" aria-label="Appearance"' in t
    for opt in ("system", "light", "dark"):
        assert f'data-theme-option="{opt}"' in t
    assert "/theme/" not in t and "reeldex_theme" not in t and "data-basemap" not in t
    assert client.get("/theme/kontakt", headers=LEON).status_code == 404
    assert client.get("/static/themes/kontakt.css").status_code == 404
    # the Ask tab, and the account menu with the photo and language controls
    assert "Change photo" in t and 'name="language"' in t
    assert t.count('<a class="tab"') == 5  # Sources, Entries, Map, Dates, Ask


def test_no_inline_styles_anywhere(client, data):
    for url in ["/", "/entries", f"/entries/{data['exact']}", f"/sources/{data['s1']}", "/map",
                "/search?q=kebab", "/entries/00000000-0000-0000-0000-000000000000"]:
        html = client.get(url, headers=LEON).text
        assert "style=" not in html and "<style" not in html, url


def test_entry_row_photo_and_placeholder(client, data, conn):
    _add_entry(conn, data["leon"], "place", "withphoto", {
        "name": "Photo Place", "photo_frame_id": str(data["frame"]),
    })  # fmt: skip
    _add_entry(conn, data["leon"], "place", "nophoto", {"name": "Bare Place"})
    t = client.get("/entries?q=Place", headers=LEON).text
    rows = re.findall(r'<a class="row[^"]*"[^>]*>.*?</a>', t, re.S)
    photo = next(r for r in rows if "Photo Place" in r)
    bare = next(r for r in rows if "Bare Place" in r)
    assert f'<img class="lead " src="/media/frame/{data["frame"]}"' in photo
    assert 'data-has-photo="true"' in photo and 'data-type="place"' in photo
    # no photo: a type tile with the first character, not a broken image or stripes
    assert 'class="lead tile t-place' in bare and ">B</span>" in bare and "<img" not in bare
    assert 'data-has-photo="false"' in bare


def test_data_hooks_on_sources_and_pages(client, data):
    t = client.get("/", headers=LEON).text
    assert 'data-platform="youtube"' in t and 'data-status="done"' in t
    assert "data-type=" in client.get("/entries", headers=LEON).text
    assert 'class="group-head"' in client.get("/search?q=Hammer", headers=LEON).text


def test_unfinished_and_failed_sources_are_marked_for_the_placeholder_look(client, data, conn):
    for key, status in (("q1", "queued"), ("p1", "processing"), ("f1", "failed")):
        conn.execute(
            "INSERT INTO sources (id, user_id, source_key, url, platform, status) "
            "VALUES (%s, %s, %s, %s, 'web', %s)",
            (db.new_id(), data["leon"], key, f"https://example.com/{key}", status),
        )  # fmt: skip
    conn.commit()
    for url in ("/", "/sources/fragment"):
        t = client.get(url, headers=LEON).text
        items = re.findall(r'<div class="src-item([^"]*)">.*?data-status="(\w+)"', t, re.S)
        marks = {st: cls.strip() for cls, st in items}
        assert marks["queued"] == marks["processing"] == "is-pending", url
        assert marks["failed"] == "is-failed" and marks["done"] == "", url


# ---- split view: shell, counts, lists, errors ---------------------------------------------------


def test_sidebar_counts_are_user_scoped(client, data):
    t = client.get("/entries", headers=LEON).text
    # leon: 2 sources, 4 entries (3 places incl. one unlocated + 1 tool), 2 located places
    nav = re.search(r'<nav class="nav".*?</nav>', t, re.S).group(0)
    counts = re.findall(r'<span class="lbl">(\w+)</span><span class="n">(\d+)</span>', nav)
    assert counts == [("Sources", "2"), ("Entries", "4"), ("Map", "1")]  # city-only: no pin
    ctx = re.search(r'<div class="ctx">.*?</aside>', t, re.S).group(0)
    assert re.search(r"Places</span><span class=\"n\">3<", ctx)
    assert re.search(r"Tools</span><span class=\"n\">1<", ctx)
    assert re.search(r"Recipes</span><span class=\"n\">0<", ctx) and 'class="ctx-row zero"' in ctx
    e = client.get("/entries", headers=EVE).text
    nav = re.search(r'<nav class="nav".*?</nav>', e, re.S).group(0)
    assert re.findall(r'<span class="n">(\d+)</span>', nav) == ["1", "1", "1"]
    assert "Berlin" not in e and "Kebab" not in e


def test_sidebar_context_per_page(client, data):
    t = client.get("/entries?type=place", headers=LEON).text
    assert 'href="/entries?type=place&amp;category=restaurant"' in t  # nested categories
    assert ">Restaurants</span>" in t
    m = client.get("/map", headers=LEON).text
    assert "Exact address &middot; 1" in m and "No exact position &middot; 1" in m
    assert "1 place has no exact position and is not shown." in m
    assert 'href="/map?category=park"' not in m  # its only place is city-level: nothing to show
    s = client.get("/", headers=LEON).text
    assert "Platforms" in s and "YouTube" in s


def test_empty_type_state(client, data):
    t = client.get("/entries?type=recipe", headers=LEON).text
    assert "No recipes yet" in t
    assert "Send a cooking video to the bot and its recipe will show up here." in t
    t = client.get("/entries?q=zzzzqq", headers=LEON).text
    assert "No entries match" in t and "zzzzqq" in t
    assert "No results" in client.get("/search?q=zzzzqq", headers=LEON).text


def test_entries_group_headers_and_sort(client, data, conn):
    t = client.get("/entries", headers=LEON).text
    assert t.index("Places &middot; 3") < t.index("Tools &middot; 1")
    assert "Places &middot;" not in client.get("/entries?type=place", headers=LEON).text
    assert "Oldest first" in client.get("/entries?sort=oldest", headers=LEON).text
    assert client.get("/sources/fragment?sort=oldest", headers=LEON).status_code == 200


def test_entries_filter_and_fragment(client, data):
    f = client.get("/entries/fragment?q=ham", headers=LEON)  # substring, not only whole words
    assert f.status_code == 200 and "Hammer" in f.text and "<html" not in f.text
    assert "Kebab" not in f.text
    assert "Kebab" in client.get("/entries/fragment?q=kebab&type=place", headers=LEON).text
    sel = client.get(f"/entries/fragment?sel={data['tool']}", headers=LEON).text
    assert 'aria-current="page"' in sel
    # `%` and `_` are plain characters, not wildcards
    assert "Hammer" not in client.get("/entries/fragment?q=%25", headers=LEON).text
    assert client.get("/entries/fragment", headers=EVE).text.count(">Eve place</span>") == 1
    assert "Eve place" not in client.get("/entries/fragment", headers=LEON).text
    s = client.get("/sources/fragment?q=second", headers=LEON).text
    assert "Second video" in s and "Berlin trip" not in s
    assert client.get("/entries/fragment").status_code == 403


def test_detail_page_renders_list_with_selection(client, data):
    t = client.get(f"/entries/{data['tool']}?type=tool", headers=LEON).text
    assert re.search(r'<a class="row"[^>]*aria-current="page"', t)
    assert 'data-view="detail"' in t and "Hammer" in t
    assert f'href="/entries/{data["tool"]}?type=tool"' in t  # list context is kept in row links


def test_map_focus_param(client, data):
    t = client.get(f"/map?focus={data['exact']}", headers=LEON).text
    assert f'data-focus="{data["exact"]}"' in t
    assert re.search(rf'data-id="{data["exact"]}"[^>]*aria-current="true"', t)
    for bad in ("nope", "../x", '"><script>', ""):
        r = client.get("/map", params={"focus": bad}, headers=LEON)
        assert r.status_code == 200 and 'data-focus=""' in r.text and "<script>alert" not in r.text
    # a place that is not leon's never gets marked
    assert 'aria-current="true"' not in client.get(f"/map?focus={data['eve_entry']}",
                                                   headers=LEON).text.split('id="map-list"')[1]
    place = client.get(f"/entries/{data['exact']}", headers=LEON).text
    assert f'href="/map?focus={data["exact"]}"' in place


def test_map_category_filters_list(client, data):
    t = client.get("/map?category=park", headers=LEON).text.split('id="map-list"')[1]
    assert "Some park" not in t  # the park is city-level: not on the map
    assert re.search(r"<li hidden><a[^>]*>(?s:.)*?Kebab", t)  # sent anyway, hidden for the filter
    assert 'data-category="park"' in client.get("/map?category=park", headers=LEON).text


def test_source_timestamp_link_and_param(client, data):
    t = client.get(f"/entries/{data['exact']}", headers=LEON).text
    assert f'href="/sources/{data["s1"]}?t=12#seg-on"' in t
    s = client.get(f"/sources/{data['s1']}?t=36", headers=LEON).text
    assert re.search(r'class="quote sponsor on" id="seg-on"', s)  # segment playing at 36s
    assert "<details class=\"transcript-box\" open>" in s
    s = client.get(f"/sources/{data['s1']}?t=6", headers=LEON).text
    assert re.search(r'class="quote on" id="seg-on"[^>]*>\s*<span class="when">.*?welcome', s, re.S)
    assert 'id="seg-on"' not in client.get(f"/sources/{data['s1']}", headers=LEON).text
    assert client.get(f"/sources/{data['s1']}?t=abc", headers=LEON).status_code == 422


def test_place_highlights_are_deduped(client, data, conn):
    eid = _add_entry(conn, data["leon"], "place", "dedupe", {
        "name": "Dedupe Bar", "kind": "bar", "city": "Munich",
        "highlights": ["Coffias (Coffee)", "Coffee", "Kicker", "Kicker (foosball)", "beer", "Beer"],
    }, 48.0, 11.0, "exact")  # fmt: skip
    t = client.get(f"/entries/{eid}", headers=LEON).text
    block = t.split('class="hl-grid"')[1].split("</ul>")[0]
    assert re.findall(r"<li>(.*?)</li>", block) == ["Coffee", "Kicker (foosball)", "beer"]
    row = client.get("/entries?type=place&q=Dedupe", headers=LEON).text
    assert "Coffee, Kicker (foosball), beer" in row


def test_source_titles_are_cleaned(client, data, conn):
    for key, title, author in [
        ("a", "Anzeige | Great   deal \U0001f37a", "shop"),
        ("b", "Video by itstunde", "Tunde Alao"),
    ]:
        conn.execute(
            "INSERT INTO sources (id, user_id, source_key, url, platform, title, author, "
            "status) VALUES (%s, %s, %s, 'https://x.org/', 'instagram', %s, %s, 'failed')",
            (db.new_id(), data["leon"], key, title, author),
        )
    conn.commit()
    t = client.get("/", headers=LEON).text
    assert '<span class="ad">AD</span> Great deal \U0001f37a' in t
    assert "Anzeige" not in t
    assert '<span class="name">Tunde Alao</span>' in t  # author as the title ...
    assert "Video by itstunde \u00b7 Instagram" in t  # ... raw caption as meta
    assert 'class="st failed">Failed</span>' in t and "#processing" in t


def test_error_pages_keep_the_shell(client, data):
    r = client.get("/entries/00000000-0000-0000-0000-000000000000", headers=LEON)
    assert r.status_code == 404
    assert "Nothing saved here" in r.text and 'class="sidebar"' in r.text
    assert "Back to entries" in r.text and 'title="Signed in as leon"' in r.text
    assert 'class="n">4<' in r.text  # counts, scoped
    assert "Content-Security-Policy" in r.headers
    r = client.get("/", headers=None)
    assert r.status_code == 403 and "This isn&#39;t yours to see" in r.text
    assert 'class="sidebar"' in r.text and "Signed in as" not in r.text
    assert "Back to entries" not in r.text
    r = client.get(f"/entries/{data['exact']}", headers=EVE)
    assert r.status_code == 404 and "Nothing saved here" in r.text and "Kebab" not in r.text


def test_server_error_page(web_settings, data, monkeypatch):
    from reeldex.web import queries

    def boom(*a, **k):
        raise RuntimeError("boom")

    c = TestClient(create_app(web_settings), raise_server_exceptions=False)
    monkeypatch.setattr(queries, "list_entries", boom)
    r = c.get("/entries", headers=LEON)
    assert r.status_code == 500
    assert "Something broke on our side" in r.text and 'class="sidebar"' in r.text
    assert "boom" not in r.text and "Content-Security-Policy" in r.headers


# ---- installable app (PWA) ----------------------------------------------------------------------


def test_manifest(client, data):
    from pathlib import Path

    import reeldex.web.app as webapp

    r = client.get("/manifest.webmanifest")  # carries no user data, needs no identity
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    m = r.json()
    assert m["name"] == "reeldex" and m["start_url"] == "/" and m["scope"] == "/"
    assert m["display"] == "standalone"
    # dark splash by default (a light splash flashes white on a dark phone); light variant below
    assert m["background_color"] == m["theme_color"] == "#191816"
    css = (Path(webapp.__file__).parent / "static/tokens.css").read_text()
    assert "#191816" in css and "#FAF9F7" in css  # --bg in tokens.css, dark and light
    cs = m["user_preferences"]["color_scheme"]
    assert cs["dark"] == {"background_color": "#191816", "theme_color": "#191816"}
    assert cs["light"] == {"background_color": "#FAF9F7", "theme_color": "#FAF9F7"}
    assert "interactive-widget=resizes-content" in client.get("/").text
    sizes = {(i["sizes"], i["purpose"]) for i in m["icons"]}
    assert sizes == {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")}
    for icon in m["icons"]:
        f = client.get(icon["src"])
        assert f.status_code == 200 and f.headers["content-type"] == "image/png"
        w, h = (int(x) for x in icon["sizes"].split("x"))
        assert f.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert int.from_bytes(f.content[16:20], "big") == w
        assert int.from_bytes(f.content[20:24], "big") == h
    a = client.get("/static/pwa/apple-touch-icon.png").content
    assert int.from_bytes(a[16:20], "big") == 180 == int.from_bytes(a[20:24], "big")


def test_page_head_links_manifest_and_ios_tags(client, data):
    t = client.get("/entries", headers=LEON).text
    assert '<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">' in t
    assert 'rel="apple-touch-icon" href="/static/pwa/apple-touch-icon.png?v=' in t
    assert '<meta name="apple-mobile-web-app-capable" content="yes">' in t
    assert 'name="apple-mobile-web-app-title" content="reeldex"' in t
    assert "viewport-fit=cover" in t
    assert t.count('name="theme-color"') == 2


def test_service_worker_route(client, data):
    r = client.get("/sw.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/javascript")
    assert r.headers["service-worker-allowed"] == "/"
    assert r.headers["cache-control"] == "no-cache"
    assert "__VERSION__" not in r.text and "__PRECACHE__" not in r.text
    assert re.search(r'var CACHE = "reeldex-static-" \+ VERSION', r.text)
    assert "/static/app.css?v=" in r.text  # precache list is the versioned URL
    # the CSS masks load the icons unversioned: those exact URLs are stored, or the nav is blank
    css_icons = set(re.findall(r'url\("(icons/[\w-]+\.svg)"\)', client.get("/static/app.css").text))
    assert css_icons and all(f'"/static/{u}"' in r.text for u in css_icons)
    # offline reading is limited to the list, entry pages and their images; the reading cache
    # (like the tile cache) survives worker versions
    assert "navigate" in r.text and "cacheable" in r.text
    assert 'var READ_CACHE = "reeldex-reading"' in r.text and "/media/(frame/" in r.text
    assert 'indexOf("reeldex-static-") === 0' in r.text and '"/map/places.json"' not in r.text
    # registration is plain external script code under the existing CSP
    assert "register(\"/sw.js\"" in client.get("/static/app.js").text


def test_offline_page(client, data):
    r = client.get("/offline")
    assert r.status_code == 200 and "You're offline" in r.text
    assert "style=" not in r.text and "Content-Security-Policy" in r.headers
    assert "Try again" in r.text


def test_back_guard_script_on_shell_and_share_pages(client, data):
    for url in ("/", "/share?url=https://www.youtube.com/watch?v=vcVoiceTes1"):
        t = client.get(url, headers=LEON).text
        assert "/static/back.js?v=" in t
        assert "Press back again to close" in t
    assert client.get("/static/back.js").status_code == 200
    from reeldex.web import i18n

    with i18n.use_lang("de"):
        assert i18n.gettext("Press back again to close").startswith("Zum Schließen")


def test_card_page_and_json(client, data, conn):
    eid = _add_entry(conn, data["leon"], "recipe", "cardpasta", {
        "title": f"Pasta {EVIL}", "summary": "Quick dinner", "servings": "2",
        "ingredients": [{"item": "spaghetti", "amount": "200 g"}],
        "steps": ["Boil water"], "highlights": ["fast"], "photo_frame_id": str(data["frame"]),
    })  # fmt: skip
    r = client.get(f"/entries/{eid}/card", headers=LEON)
    assert r.status_code == 200
    t = r.text
    assert "Quick dinner" in t and "200 g" in t and "Boil water" in t and "Servings" in t
    assert f"/media/frame/{data['frame']}" in t and "Print / Save as PDF" in t
    assert EVIL not in t and "card.js" in t and "card.css" in t
    assert "<style" not in t and " style=" not in t
    j = client.get(f"/entries/{eid}/card.json", headers=LEON).json()
    assert j["type"] == "Recipe" and j["ingredients"][0]["amount"] == "200 g"
    assert j["photo"] == f"/media/frame/{data['frame']}" and j["steps"] == ["Boil water"]
    assert f"/entries/{eid}/card" in client.get(f"/entries/{eid}", headers=LEON).text


def test_card_place(client, data):
    t = client.get(f"/entries/{data['exact']}/card", headers=LEON).text
    assert "reeldex" in t and "xcard" in t
    assert client.get(f"/entries/{data['exact']}/card.json", headers=LEON).json()["type"]


def test_card_user_isolation(client, data):
    for suffix in ("/card", "/card.json"):
        assert client.get(f"/entries/{data['exact']}{suffix}", headers=EVE).status_code == 404
    missing = "00000000-0000-4000-8000-000000000001"
    assert client.get(f"/entries/{missing}/card", headers=LEON).status_code == 404


def test_times_show_in_the_owner_time_zone():
    """The DB returns UTC; pages show the owner's local time (settings.timezone)."""
    from datetime import UTC, datetime

    from reeldex.web.app import build_templates, fmt_date, fmt_dt

    winter = datetime(2026, 1, 15, 23, 30, tzinfo=UTC)
    assert fmt_dt(winter, "Europe/Berlin") == "2026-01-16 00:30"
    assert fmt_date(winter, "Europe/Berlin") == "2026-01-16"
    assert fmt_dt(datetime(2026, 7, 1, 10, 0, tzinfo=UTC), "Europe/Berlin") == "2026-07-01 12:00"
    assert fmt_dt(datetime(2026, 7, 1, 10, 0), "Europe/Berlin") == "2026-07-01 10:00"  # naive
    assert fmt_dt(winter, "No/Such_Zone") == "2026-01-15 23:30"
    env = build_templates("Europe/Berlin").env
    assert env.from_string("{{ d | dt }}").render(d=winter) == "2026-01-16 00:30"
    assert "16" in env.from_string("{{ d | short_date }}").render(d=winter)
