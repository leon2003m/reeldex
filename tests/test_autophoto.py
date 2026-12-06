"""Automatic picture for places without one: strict matching, storage, fail-soft, the web fallback.

No test talks to the internet: the services are an httpx.MockTransport behind netsafe.fetch, with a
resolver that hands out a public address.
"""

import io
import json
import random
from datetime import UTC
from types import SimpleNamespace

import httpx
import pytest
from conftest import SAME, jmerge
from PIL import Image
from psycopg.types.json import Jsonb
from test_entry_images import LEON, rows_of
from test_knowledge_stages import make_source

from reeldex import autophoto, db
from reeldex.autophoto import Web
from reeldex.stages import REGISTRY
from reeldex.websearch import SearchOutcome

pytestmark = pytest.mark.portable

EVE = {"X-Forwarded-User": "sub-eve"}
HERE = (48.1355795, 11.5804286)


def png(size=(1200, 800), color="teal") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def wd_entity(qid, label, pos=HERE, image="Superschmarrn.jpg", aliases=()):
    claims = {"P625": [{"mainsnak": {"datavalue": {"value": {
        "latitude": pos[0], "longitude": pos[1], "globe": "http://www.wikidata.org/entity/Q2"}}}}]}
    if image:
        claims["P18"] = [{"rank": "normal", "mainsnak": {"datavalue": {"value": image}}}]
    return {"id": qid, "claims": claims, "labels": {"de": {"value": label}},
            "aliases": {"de": [{"value": a} for a in aliases]}}


class Net:
    """The fake internet: Wikidata, Commons (imageinfo + geosearch), the image CDN and a website."""

    def __init__(self):
        self.entities = {"Q1": wd_entity("Q1", "Superschmarrn")}
        self.search_ids = ["Q1"]
        self.geosearch = []
        self.licence = "CC BY-SA 4.0"
        self.restrictions = ""
        self.image = png()
        self.status = 200
        self.pages = {}
        self.calls = []
        self.down = False
        self.limit_first = 0
        self.thumb = "https://upload.wikimedia.org/t/a.png"
        self.retry_after = {}
        self.photon = []  # Photon features for the entry's name
        self.osm = {}  # "node/1" -> tags of that OSM object
        self.osm_status = 200
        self.search_hits = []  # [{url, title}] from the web search
        self.image_hits = []  # image search hits

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        if self.down:
            raise httpx.ConnectError("offline")
        if self.limit_first:  # a 429 for the first N requests, with Retry-After when given
            self.limit_first -= 1
            return httpx.Response(429, json={}, headers=self.retry_after)
        if "forbidden" in request.url.path:
            return httpx.Response(403, text="no")
        if self.status != 200:
            return httpx.Response(self.status, json={}, headers=(
                self.retry_after if self.status == 429 else {}))
        q, host = dict(request.url.params), request.url.host
        if host == "api.openstreetmap.org":
            if self.osm_status != 200:
                return httpx.Response(self.osm_status, json={})
            tags = self.osm.get("/".join(request.url.path.split("/")[-2:]).removesuffix(".json"))
            if tags is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"elements": [{"tags": tags}]})
        if host == "searx.test":
            return httpx.Response(200, json={"results": self.search_hits})
        if host == "www.wikidata.org":
            if q["action"] == "wbsearchentities":
                return httpx.Response(200, json={"search": [{"id": i} for i in self.search_ids]})
            ids = q["ids"].split("|")
            return httpx.Response(
                200, json={"entities": {i: self.entities[i] for i in ids if i in self.entities}})
        if host == "commons.wikimedia.org":
            if q.get("list") == "geosearch":
                return httpx.Response(200, json={"query": {"geosearch": self.geosearch}})
            meta = {"LicenseShortName": {"value": self.licence},
                    "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"},
                    "Artist": {"value": '<a href="//x">Jane <b>Doe</b></a>'},
                    "Restrictions": {"value": self.restrictions}}
            info = {"mime": "image/png", "thumburl": self.thumb,
                    "descriptionurl": "https://commons.wikimedia.org/wiki/File:A.png",
                    "extmetadata": meta}
            return httpx.Response(200, json={"query": {"pages": [{"imageinfo": [info]}]}})
        if host in ("upload.wikimedia.org", "thumb.wikimedia.org") or (
                request.url.path.endswith(".png")):
            return httpx.Response(200, content=self.image, headers={"content-type": "image/png"})
        html = self.pages.get(str(request.url))
        if html is None:
            return httpx.Response(404, text="no")
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    def web(self, settings) -> Web:
        return Web(settings.model_copy(update={"auto_photo_interval_s": 0,
                                               "auto_photo_osm_interval_s": 0,
                                               "search_url": "http://searx.test"}),
                   resolver=lambda h, p: ["93.184.216.34"], transport=httpx.MockTransport(
                       self.handler), sleep=lambda s: None)  # fmt: skip


@pytest.fixture
def net(monkeypatch):
    n = Net()
    monkeypatch.setattr(autophoto, "search", lambda *a, **k: n.photon)  # the local Photon
    monkeypatch.setattr(autophoto, "searx_query", lambda s, q, **k: SearchOutcome(
        n.image_hits if k.get("images") else n.search_hits))
    return n


def place(conn, name="Superschmarrn", lat=HERE[0], lon=HERE[1], conf="exact", **payload):
    uid = db.get_or_create_user(conn, "u")
    eid = db.new_id()
    payload = {"name": name, "title": name, "city": "Munich", "country": "Germany", **payload}
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload, lat, lon, geo_confidence) "
        "VALUES (%s, %s, 'place', %s, %s, %s, %s, %s)",
        (eid, uid, f"place:{eid}", Jsonb(payload), lat, lon, conf))
    conn.commit()
    return eid


def auto_row(conn, eid):
    return conn.execute("SELECT * FROM entry_auto_photos WHERE entry_id = %s", (eid,)).fetchone()


def go(conn, settings, net, ids=None, **kw):
    res = autophoto.run(conn, settings, ids, web=net.web(settings), **kw)
    conn.commit()
    return res


# ---- name matching ---------------------------------------------------------------------------


def test_names_match_strictly():
    p = {"name": "Museum Villa Stuck", "city": "Munich"}
    assert autophoto.name_matches(p, ["Villa Stuck"])  # generic word dropped
    assert autophoto.name_matches({"name": "Fox Bar", "city": "Munich"}, ["Fox"]) is False  # <4
    assert not autophoto.name_matches(p, ["Villa Stuck Garden"])
    assert not autophoto.name_matches({"name": "Melrose", "city": "München"}, ["Melrose Abbey"])
    assert autophoto.name_matches({"name": "Frau im Mond"}, ["Frau im Mond"])
    assert autophoto.name_matches({"name": "x", "alias": ["Café Luitpold"]}, ["Cafe Luitpold"])


def test_file_title_must_hold_the_full_name():
    p = {"name": "Superschmarrn", "city": "Munich"}
    assert autophoto.name_in_title(p, "Superschmarrn Munich 2019.jpg")
    assert not autophoto.name_in_title(p, "Schmarrn.jpg")
    assert not autophoto.name_in_title({"name": "Bar", "city": "x"}, "Bar.jpg")


# ---- finding and storing -----------------------------------------------------------------------


def test_wikidata_picture_is_stored_with_credit(conn, settings, net):
    eid = place(conn)
    res = go(conn, settings, net)
    assert res["set"] == 1, (res, net.calls)
    row = auto_row(conn, eid)
    assert row["state"] == "set" and row["source"] == "wikidata"
    assert row["author"] == "Jane Doe" and row["licence"] == "CC BY-SA 4.0"
    assert row["page_url"] == "https://commons.wikimedia.org/wiki/File:A.png"
    assert (row["width"], row["height"]) == (1200, 800)
    d = settings.web_entry_image_dir / str(row["user_id"])
    assert sorted(p.name for p in d.iterdir()) == [f"{row['token']}-1600.webp",
                                                   f"{row['token']}-400.webp"]
    assert Image.open(d / f"{row['token']}-400.webp").format == "WEBP"
    assert all("wikimedia" in u or "wikidata" in u for u in net.calls)  # only the named services


@pytest.mark.parametrize("change", ["far", "other_name", "no_image", "no_match"])
def test_no_strict_match_means_no_picture(conn, settings, net, change):
    eid = place(conn)
    if change == "far":
        net.entities["Q1"] = wd_entity("Q1", "Superschmarrn", pos=(48.2, 11.7))
    elif change == "other_name":
        net.entities["Q1"] = wd_entity("Q1", "Schmarrn Palast")
    elif change == "no_image":
        net.entities["Q1"] = wd_entity("Q1", "Superschmarrn", image=None)
    else:
        net.search_ids = []
    res = go(conn, settings, net)
    assert res["set"] == 0 and res["none"] == 1
    row = auto_row(conn, eid)
    assert row["state"] == "none" and row["token"] is None
    assert not settings.web_entry_image_dir.exists()


def test_a_no_match_is_not_retried_until_due(conn, settings, net):
    eid = place(conn)
    net.search_ids = []
    go(conn, settings, net)
    n = len(net.calls)
    assert go(conn, settings, net)["none"] == 0 and len(net.calls) == n  # remembered
    net.search_ids = ["Q1"]
    assert go(conn, settings, net, retry=True)["set"] == 1  # an explicit retry looks again
    assert auto_row(conn, eid)["state"] == "set"
    conn.execute("UPDATE entry_auto_photos SET state = 'none', token = NULL WHERE entry_id = %s",
                 (eid,))
    conn.execute("UPDATE entry_auto_photos SET tried_at = now() - interval '40 days'")
    conn.commit()
    assert go(conn, settings, net)["set"] == 1  # old enough: looked up again


def test_commons_nearby_file_with_the_name(conn, settings, net):
    eid = place(conn)
    net.search_ids = []
    net.geosearch = [{"title": "File:Other building.jpg", "dist": 5},
                     {"title": "File:Superschmarrn Munich.jpg", "dist": 20}]
    assert go(conn, settings, net)["set"] == 1
    assert auto_row(conn, eid)["source"] == "commons"


def test_licence_and_restrictions_are_checked(conn, settings, net):
    place(conn)
    net.licence = "Fair use"
    assert go(conn, settings, net)["set"] == 0
    conn.execute("DELETE FROM entry_auto_photos")
    conn.commit()
    net.licence, net.restrictions = "CC BY 4.0", "trademarked"
    assert go(conn, settings, net)["set"] == 0


def test_tiny_or_extreme_images_are_not_pictures(conn, settings, net):
    place(conn)
    net.image = png((120, 120))
    assert go(conn, settings, net)["set"] == 0
    conn.execute("DELETE FROM entry_auto_photos")
    conn.commit()
    net.image = png((3000, 300))
    assert go(conn, settings, net)["set"] == 0


def test_not_an_image_is_dropped(conn, settings, net):
    place(conn)
    net.image = b"<html>not an image</html>"
    assert go(conn, settings, net)["set"] == 0


def test_city_level_coordinates_do_not_verify_a_wikidata_match(conn, settings, net):
    place(conn, conf="city")
    assert go(conn, settings, net)["set"] == 0
    assert not [u for u in net.calls if "wikidata" in u]


def test_website_preview_image_of_the_places_own_page(conn, settings, net):
    eid = place(conn, name="Luna Rossa", lat=None, lon=None, conf=None)
    src = make_source(conn, settings)
    conn.execute("INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s,%s,%s,%s)",
                 (db.new_id(), src["user_id"], eid, src["id"]))
    for url, title in (("https://example.org/best-bars", "Best bars in Munich"),
                       ("https://www.lunarossa.example/", "Luna Rossa - Munich")):
        conn.execute("INSERT INTO links (id, user_id, source_id, url, status, title) "
                     "VALUES (%s,%s,%s,%s,'fetched',%s)",
                     (db.new_id(), src["user_id"], src["id"], url, title))
    conn.commit()
    net.pages["https://example.org/best-bars"] = '<meta property="og:image" content="/wrong.png">'
    net.pages["https://www.lunarossa.example/"] = (
        '<html><head><meta property="og:image" content="/img/hero.png"></head></html>')
    net.image = photo_png()
    assert go(conn, settings, net)["set"] == 1
    row = auto_row(conn, eid)
    assert row["source"] == "website" and row["author"] == "lunarossa.example"
    assert row["page_url"] == "https://www.lunarossa.example/"
    assert not any("wrong.png" in u for u in net.calls)  # the listicle is not the place's page


def test_pages_that_only_resolve_to_private_addresses_are_refused(conn, settings, net):
    place(conn, name="Luna Rossa", lat=None, lon=None, conf=None)
    w = Web(settings, resolver=lambda h, p: ["10.0.0.5"], transport=httpx.MockTransport(
        net.handler))  # fmt: skip
    with pytest.raises(autophoto.Unavailable):
        w.api("https://www.wikidata.org/w/api.php", {"action": "x"})
    assert net.calls == []


# ---- never over anything of the owner's --------------------------------------------------------


def test_places_with_a_picture_of_any_kind_are_left_alone(conn, settings, net):
    uid = db.get_or_create_user(conn, "u")
    src = make_source(conn, settings)
    fid = db.new_id()
    conn.execute("INSERT INTO media_assets (id, user_id, source_id, kind, path) "
                 "VALUES (%s,%s,%s,'frame','x.jpg')", (fid, uid, src["id"]))
    framed = place(conn, name="Framed Place", photo_frame_id=str(fid))
    uploaded = place(conn, name="Uploaded Place")
    conn.execute("INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                 "VALUES (%s,%s,%s,%s,8,8)", (db.new_id(), uid, uploaded, "a" * 32))
    covered = place(conn, name="Covered Place")
    cid = db.new_id()
    conn.execute("INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                 "VALUES (%s,%s,%s,%s,8,8)", (cid, uid, covered, "b" * 32))
    conn.execute("UPDATE entries SET cover_image_id = %s WHERE id = %s", (cid, covered))
    conn.commit()
    assert go(conn, settings, net) == {"set": 0, "none": 0, "unavailable": 0, "skipped": 0}
    assert net.calls == []
    for eid in (framed, uploaded, covered):
        assert auto_row(conn, eid) is None


def test_a_dangling_frame_id_does_not_count_as_a_picture(conn, settings, net):
    eid = place(conn, photo_frame_id=str(db.new_id()))
    assert go(conn, settings, net)["set"] == 1 and auto_row(conn, eid)["state"] == "set"


def test_a_late_upload_wins_over_the_lookup(conn, settings, net, monkeypatch):
    eid = place(conn)
    uid = db.get_or_create_user(conn, "u")
    real = autophoto.find_photo

    def find_then_upload(*a, **k):
        out = real(*a, **k)
        conn.execute("INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                     "VALUES (%s,%s,%s,%s,8,8)", (db.new_id(), uid, eid, "c" * 32))
        return out

    monkeypatch.setattr(autophoto, "find_photo", find_then_upload)
    assert go(conn, settings, net)["set"] == 0
    assert auto_row(conn, eid) is None
    assert not settings.web_entry_image_dir.exists() or not list(
        settings.web_entry_image_dir.rglob("*.webp"))  # fmt: skip


# ---- fail-soft ---------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["offline", "rate_limit", "server_error"])
def test_outages_leave_no_row_and_no_error(conn, settings, net, how):
    eid = place(conn)
    if how == "offline":
        net.down = True
    else:
        net.status = 429 if how == "rate_limit" else 503
    res = go(conn, settings, net)
    assert res["set"] == 0 and res["unavailable"] == 1
    assert auto_row(conn, eid) is None  # not remembered as 'no match': tried again next time
    net.down, net.status = False, 200
    assert go(conn, settings, net)["set"] == 1


def test_a_rate_limit_stops_the_rest_of_the_run(conn, settings, net):
    place(conn, name="Aaaaaa Place")
    place(conn, name="Bbbbbb Place")
    net.status = 429
    res = go(conn, settings, net)
    assert res["unavailable"] == 1 and res["skipped"] == 1
    assert len([u for u in net.calls if "wikidata" in u]) == Web.MAX_RETRIES + 1


def test_commons_thumbnails_from_the_thumb_host_are_fetched(conn, settings, net):
    net.thumb = "https://thumb.wikimedia.org/wikipedia/commons/thumb/2/21/A.JPG/1920px-A.JPG"
    place(conn)
    assert go(conn, settings, net)["set"] == 1


def timed_web(settings, net, interval=1.5):
    sleeps, now = [], [100.0]

    def sleep(x):
        sleeps.append(x)
        now[0] += x

    s = settings.model_copy(update={"auto_photo_interval_s": interval})
    w = Web(s, resolver=lambda h, p: ["93.184.216.34"], transport=httpx.MockTransport(net.handler),
            sleep=sleep, clock=lambda: now[0])
    return w, sleeps


def test_retry_after_is_honoured_and_the_request_then_succeeds(conn, settings, net):
    eid = place(conn)
    net.limit_first, net.retry_after = 1, {"Retry-After": "7"}
    w, sleeps = timed_web(settings, net)
    res = autophoto.run(conn, settings, None, web=w)
    conn.commit()
    assert res["set"] == 1 and auto_row(conn, eid)["state"] == "set"
    assert any(x >= 7 for x in sleeps)  # waited at least what the server asked
    assert w.throttled == 1 and not w.limited
    assert w.interval > 1.5  # and slowed down for the rest of the run


def test_a_long_retry_after_is_try_later_never_no_match(conn, settings, net):
    eid = place(conn)
    place(conn, name="Other Place")
    net.status, net.retry_after = 429, {"Retry-After": "3600"}
    w, sleeps = timed_web(settings, net)
    res = autophoto.run(conn, settings, None, web=w)
    conn.commit()
    assert res["unavailable"] == 1 and res["none"] == 0 and res["skipped"] == 1
    assert auto_row(conn, eid) is None and len(net.calls) == 1  # one request, no hammering
    assert max(sleeps, default=0) < 60 and w.limited


def test_a_persistent_429_gives_up_after_a_few_polite_retries(conn, settings, net):
    eid = place(conn)
    net.status = 429  # no Retry-After header at all
    w, sleeps = timed_web(settings, net)
    res = autophoto.run(conn, settings, None, web=w)
    conn.commit()
    assert res["unavailable"] == 1 and auto_row(conn, eid) is None
    assert len(net.calls) == Web.MAX_RETRIES + 1 and w.limited
    assert sleeps == sorted(sleeps) and sleeps[-1] > sleeps[0]  # the waits grow


def test_a_limited_run_can_be_repeated_later(conn, settings, net):
    eid = place(conn)
    net.status = 429
    w, _ = timed_web(settings, net)
    autophoto.run(conn, settings, None, web=w)
    conn.commit()
    net.status = 200
    assert go(conn, settings, net)["set"] == 1 and auto_row(conn, eid)["state"] == "set"


def test_a_website_saying_slow_down_does_not_stop_wikimedia_lookups(conn, settings, net):
    w, _ = timed_web(settings, net)
    net.status = 429
    with pytest.raises(autophoto.Unavailable):
        w.get("https://example.org/", types=("text/html",))
    assert not w.limited and w.throttled == 0


def test_retry_after_parsing():
    from datetime import datetime, timedelta
    from email.utils import format_datetime

    from reeldex.netsafe import parse_retry_after

    assert parse_retry_after("3") == 3 and parse_retry_after(None) is None
    assert parse_retry_after("soon") is None and parse_retry_after("-5") == 0
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    assert 25 < parse_retry_after(when) <= 30


def test_requests_are_spaced(settings, net):
    sleeps, now = [], [100.0]
    s = settings.model_copy(update={"auto_photo_interval_s": 1.5})

    def sleep(x):
        sleeps.append(x)
        now[0] += x

    w = Web(s, resolver=lambda h, p: ["93.184.216.34"], transport=httpx.MockTransport(net.handler),
            sleep=sleep, clock=lambda: now[0])
    w.api("https://www.wikidata.org/w/api.php", {"action": "wbsearchentities"})
    w.api("https://commons.wikimedia.org/w/api.php", {"action": "query"})
    assert sleeps == [pytest.approx(1.5)]


def test_the_client_name_is_generic(settings, net):
    seen = []
    w = Web(settings, resolver=lambda h, p: ["93.184.216.34"], transport=httpx.MockTransport(
        lambda r: (seen.append(r.headers["user-agent"]), net.handler(r))[1]))  # fmt: skip
    w.api("https://www.wikidata.org/w/api.php", {"action": "wbsearchentities"})
    assert seen == [autophoto.USER_AGENT] and "@" not in seen[0] and "http" not in seen[0]


def test_stage_never_fails_the_job(conn, settings, net, monkeypatch):
    from test_knowledge_stages import ctx_for, entry, extraction

    src = make_source(conn, settings)
    extraction(conn, src, [entry("place", "Superschmarrn", city="Munich")])
    REGISTRY["upsert"](ctx_for(conn, settings, src))
    conn.commit()
    eid = conn.execute("SELECT id FROM entries WHERE type = 'place'").fetchone()["id"]
    conn.execute("UPDATE entries SET lat = %s, lon = %s, geo_confidence = 'exact' WHERE id = %s",
                 (*HERE, eid))
    conn.commit()
    monkeypatch.setattr(autophoto, "Web", lambda s: net.web(s))
    net.down = True
    REGISTRY["autophoto"](ctx_for(conn, settings, src))  # offline: no exception
    assert auto_row(conn, eid) is None
    net.down = False
    REGISTRY["autophoto"](ctx_for(conn, settings, src))
    conn.commit()
    assert auto_row(conn, eid)["state"] == "set"
    monkeypatch.setattr(autophoto, "run", lambda *a, **k: 1 / 0)
    REGISTRY["autophoto"](ctx_for(conn, settings, src))  # a bug in the lookup is swallowed too


def test_stage_runs_after_geocode_and_before_render():
    from reeldex.stages import STAGE_ORDER

    assert STAGE_ORDER.index("geocode") < STAGE_ORDER.index("autophoto") < STAGE_ORDER.index(
        "render")  # fmt: skip


def test_switched_off(conn, settings, net):
    place(conn)
    off = settings.model_copy(update={"auto_photo": False})
    assert autophoto.run(conn, off, None, web=net.web(off))["set"] == 0 and net.calls == []


# ---- backfill CLI ------------------------------------------------------------------------------


def test_cli_backfill(conn, settings, net, monkeypatch, capsys):
    from reeldex import cli

    eid = place(conn)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(autophoto, "Web", lambda s: net.web(s))

    def args(**kw):
        return SimpleNamespace(**{"refs": [], "all": False, "retry": False, "limit": 50,
                                  "dry_run": False, **kw})

    assert cli.cmd_autophoto(args()) == 2  # needs --all or a ref
    assert cli.cmd_autophoto(args(all=True, dry_run=True)) == 0
    assert "places due: 1" in capsys.readouterr().out
    assert net.calls == [] and not auto_row(conn, eid)
    assert cli.cmd_autophoto(args(all=True)) == 0
    assert "set 1" in capsys.readouterr().out
    conn.rollback()
    assert auto_row(conn, eid)["state"] == "set"
    assert cli.cmd_autophoto(args(all=True)) == 0 and "set 0" in capsys.readouterr().out


# ---- web: fallback order, credit, serving, removal ---------------------------------------------


@pytest.fixture
def owned(acct_client, acct_users, conn):
    """leon owns a place and eve a tool."""
    ids = {}
    for name, typ in (("leon", "place"), ("eve", "tool")):
        eid = db.new_id()
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                     "VALUES (%s, %s, %s, %s, %s)",
                     (eid, acct_users[name]["id"], typ, f"{typ}:{name}", Jsonb({"title": name})))
        ids[f"{name}_{typ}"] = eid
    conn.commit()
    return acct_client, ids, acct_users


def store_auto(conn, settings, eid, uid, **kw):
    files, (w, h) = autophoto.entry_images.process(png())
    token = autophoto.entry_images.write_files(settings.web_entry_image_dir, uid, files)
    cols = {"source": "commons", "page_url": "https://commons.wikimedia.org/wiki/File:A.png",
            "author": "Jane Doe", "licence": "CC BY 4.0",
            "licence_url": "https://creativecommons.org/licenses/by/4.0/", **kw}
    conn.execute(
        "INSERT INTO entry_auto_photos (entry_id, user_id, state, token, width, height, source, "
        "page_url, author, licence, licence_url) VALUES (%s,%s,'set',%s,%s,%s,%s,%s,%s,%s,%s)",
        (eid, uid, token, w, h, cols["source"], cols["page_url"], cols["author"], cols["licence"],
         cols["licence_url"]))
    conn.commit()
    return token


def test_web_shows_credit_serves_privately_and_removal_sticks(owned, acct_settings, conn, net):
    client, ids, users = owned
    eid, uid = ids["leon_place"], users["leon"]["id"]
    token = store_auto(conn, acct_settings, eid, uid)
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert f"/media/entry-auto/{token}/1600" in page
    assert "Picture found online." in page and "Jane Doe" in page and "CC BY 4.0" in page
    assert "https://commons.wikimedia.org/wiki/File:A.png" in page
    assert "/auto-photo/remove" in page
    listing = client.get("/entries", headers=LEON).text
    assert f"/media/entry-auto/{token}/400" in listing
    got = client.get(f"/media/entry-auto/{token}/400", headers=LEON)
    assert got.status_code == 200 and got.headers["content-type"] == "image/webp"
    assert "private" in got.headers["cache-control"]
    assert client.get(f"/media/entry-auto/{token}/400", headers=EVE).status_code == 404
    assert client.get(f"/media/entry-auto/{token}/999", headers=LEON).status_code == 404
    assert client.get(f"/media/entry-auto/{'f' * 32}/400", headers=LEON).status_code == 404
    # another user cannot remove it; the owner can, and it stays gone after a re-run
    assert client.post(f"/entries/{eid}/auto-photo/remove", headers={**EVE, **SAME}
                       ).status_code == 404
    r = client.post(f"/entries/{eid}/auto-photo/remove", headers={**LEON, **SAME},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#photos"
    row = auto_row(conn, eid)
    assert row["state"] == "dismissed" and row["token"] is None and row["author"] is None
    assert not list((acct_settings.web_entry_image_dir / str(uid)).glob("*")) if (
        acct_settings.web_entry_image_dir / str(uid)).exists() else True
    assert client.get(f"/media/entry-auto/{token}/400", headers=LEON).status_code == 404
    assert f"/media/entry-auto/{token}" not in client.get(f"/entries/{eid}", headers=LEON).text
    conn.execute("UPDATE entries SET lat = %s, lon = %s, geo_confidence = 'exact' WHERE id = %s",
                 (*HERE, eid))
    conn.execute(f"UPDATE entries SET payload = {jmerge(conn)} WHERE id = %s",
                 (Jsonb({"name": "Superschmarrn", "city": "Munich"}), eid))
    conn.commit()
    s = acct_settings
    assert autophoto.run(conn, s, None, retry=True, web=net.web(s))["set"] == 0  # not again
    assert autophoto.run(conn, s, [eid], retry=True, web=net.web(s))["set"] == 0
    assert net.calls == []


def test_removal_answers_json_and_a_missing_picture_is_a_404(owned, acct_settings, conn):
    client, ids, users = owned
    eid = ids["leon_place"]
    store_auto(conn, acct_settings, eid, users["leon"]["id"])
    h = {**LEON, **SAME, "Accept": "application/json"}
    assert client.post(f"/entries/{eid}/auto-photo/remove", headers=h).json()["ok"] is True
    assert client.post(f"/entries/{eid}/auto-photo/remove", headers=h).status_code == 404


def test_frame_upload_and_cover_outrank_the_auto_picture(owned, acct_settings, conn):
    client, ids, users = owned
    eid, uid = ids["leon_place"], users["leon"]["id"]
    token = store_auto(conn, acct_settings, eid, uid)
    frame = db.new_id()
    conn.execute(f"UPDATE entries SET payload = {jmerge(conn)} WHERE id = %s",
                 (Jsonb({"photo_frame_id": str(frame)}), eid))
    conn.commit()
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert f"/media/frame/{frame}" in page and token not in page  # the frame wins; no credit
    assert "Picture found online." not in page
    iid = db.new_id()
    conn.execute("INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                 "VALUES (%s,%s,%s,%s,8,8)", (iid, uid, eid, "d" * 32))
    conn.execute("UPDATE entries SET cover_image_id = %s WHERE id = %s", (iid, eid))
    conn.commit()
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert f"/media/entry-image/{iid}/1600" in page and token not in page


def test_the_row_and_files_go_with_the_entry(owned, acct_settings, conn):
    from reeldex import purge

    _client, ids, users = owned
    eid, uid = ids["leon_place"], users["leon"]["id"]
    token = store_auto(conn, acct_settings, eid, uid)
    conn.execute("DELETE FROM entries WHERE id = %s", (eid,))
    conn.commit()
    assert conn.execute("SELECT target FROM purge_items WHERE kind = 'entry_image'").fetchall() == [
        {"target": f"{uid}/{token}"}]
    assert purge.drain(conn, acct_settings) == 1
    assert not list(acct_settings.web_entry_image_dir.rglob("*.webp"))


def test_payload_json_is_not_polluted(owned, acct_settings, conn):
    client, ids, users = owned
    eid = ids["leon_place"]
    store_auto(conn, acct_settings, eid, users["leon"]["id"])
    assert "_auto" not in json.dumps(conn.execute(
        "SELECT payload FROM entries WHERE id = %s", (eid,)).fetchone()["payload"])
    assert rows_of(conn, eid) == []


# ---- OpenStreetMap, official websites, logos --------------------------------------------------


def photon_hit(osm_id, name, pos=HERE, kind="N"):
    return {"geometry": {"coordinates": [pos[1], pos[0]]},
            "properties": {"osm_type": kind, "osm_id": osm_id, "name": name}}


def hero(path="/img/hero.png"):
    return f'<html><body>Fox in Munich<meta property="og:image" content="{path}"></body></html>'


def photo_png():  # noisy enough not to look like a logo
    rnd = random.Random(1)
    im = Image.new("RGB", (800, 600))
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                for _ in range(800 * 600)])
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def osm_net(net):
    net.entities, net.search_ids = {}, []
    net.photon = [photon_hit(7, "Fox Bar")]
    net.image = photo_png()
    return net


def test_osm_commons_tag_gives_a_licensed_picture(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar")
    osm_net.osm["node/7"] = {"name": "Fox Bar", "wikimedia_commons": "File:Fox Bar.jpg"}
    assert go(conn, settings, osm_net)["set"] == 1
    row = auto_row(conn, eid)
    assert row["source"] == "commons" and row["licence"] == "CC BY-SA 4.0"
    assert not any("wbsearchentities" in u for u in osm_net.calls)  # cheaper than a name search


def test_osm_website_gives_the_preview_picture(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar")
    osm_net.osm["node/7"] = {"name": "Fox Bar", "website": "https://www.fox.example/"}
    osm_net.pages["https://www.fox.example/"] = hero()
    assert go(conn, settings, osm_net)["set"] == 1
    row = auto_row(conn, eid)
    assert row["source"] == "website" and row["author"] == "fox.example"


def test_osm_poi_must_match_name_and_lie_close(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar")
    osm_net.photon = [photon_hit(7, "Fox Bar", pos=(HERE[0] + 0.01, HERE[1])),  # 1 km away
                      photon_hit(8, "Fox Burger")]
    osm_net.osm["node/7"] = osm_net.osm["node/8"] = {"name": "Fox Bar",
                                                       "website": "https://fox.example/"}
    osm_net.pages["https://fox.example/"] = hero()
    assert go(conn, settings, osm_net)["none"] == 1
    assert auto_row(conn, eid)["state"] == "none"
    assert not any("openstreetmap" in u for u in osm_net.calls)


def test_osm_outage_is_try_later_not_none(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar")
    osm_net.osm_status = 503
    res = go(conn, settings, osm_net)
    assert res["unavailable"] == 1 and res["none"] == 0 and auto_row(conn, eid) is None


def test_payload_url_is_tried_when_the_page_names_the_city(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar", url="https://fox.example/")
    osm_net.photon = []
    osm_net.pages["https://fox.example/"] = hero()
    assert go(conn, settings, osm_net)["set"] == 1
    assert auto_row(conn, eid)["page_url"] == "https://fox.example/"


def test_search_hit_needs_own_host_and_the_city(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar")
    osm_net.photon = []
    osm_net.search_hits = [
        {"url": "https://www.instagram.com/fox_munich/", "title": "Fox Bar Munich"},
        {"url": "https://blog.example/fox-bar", "title": "Fox Bar Munich"},  # a review, not own
        {"url": "https://fox-bar.example/", "title": "Fox"},  # no city on the page
        {"url": "https://www.foxbar-munich.example/", "title": "Fox"}]
    osm_net.pages["https://fox-bar.example/"] = hero().replace("Munich", "elsewhere")
    osm_net.pages["https://www.foxbar-munich.example/"] = hero()
    assert go(conn, settings, osm_net)["set"] == 1
    assert auto_row(conn, eid)["author"] == "foxbar-munich.example"
    assert not any("instagram" in u or "blog.example" in u for u in osm_net.calls)


def test_logos_and_placeholders_are_refused(conn, settings, osm_net):
    place(conn, name="Fox Bar", url="https://fox.example/")
    osm_net.photon = []
    osm_net.pages["https://fox.example/"] = (
        '<html>Munich<meta property="og:image" content="/img/logo.png">'
        '<meta name="twitter:image" content="/img/flat.png"></html>')  # name hint, then flat
    osm_net.image = png()  # one flat colour
    assert go(conn, settings, osm_net)["none"] == 1
    assert not any(u.endswith("logo.png") for u in osm_net.calls)


def test_json_ld_image_is_used(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar", url="https://fox.example/")
    osm_net.photon = []
    osm_net.pages["https://fox.example/"] = (
        'Munich <script type="application/ld+json">'
        '{"@graph": [{"@type": "Restaurant", "image": ["/img/room.png"]}]}</script>')
    assert go(conn, settings, osm_net)["set"] == 1
    assert any(u.endswith("/img/room.png") for u in osm_net.calls)
    assert auto_row(conn, eid)["source"] == "website"


def test_looks_flat():
    assert autophoto.looks_flat(Image.new("RGB", (300, 300), "white"))
    assert autophoto.looks_flat(Image.new("RGBA", (300, 300), (0, 0, 0, 0)))
    assert not autophoto.looks_flat(Image.open(io.BytesIO(photo_png())))


def test_page_images_are_a_last_resort_and_skip_logos_and_badges(conn, settings, osm_net):
    eid = place(conn, name="Fox Bar", url="https://fox.example/")
    osm_net.photon = []
    osm_net.pages["https://fox.example/"] = (
        'Munich <img src="/img/logo.png"><img src="/img/opentable-badge.png">'
        '<img src="/img/room.png"><img src="/img/other.png">')
    assert go(conn, settings, osm_net)["set"] == 1
    assert [u for u in osm_net.calls if u.endswith(".png")] == ["https://fox.example/img/room.png"]
    assert auto_row(conn, eid)["source"] == "website"


def test_host_match_levels():
    p = {"name": "Maneki", "city": "Munich", "country": "Germany"}
    hm = autophoto.host_match
    assert hm(p, "https://restaurant-maneki.de/speisekarte") == "strict"
    assert hm(p, "https://www.maneki-muenchen.de/") == "strict"
    assert hm(p, "https://manekicoffee.de/") == "loose"  # contains the name: a brand, not proof
    assert hm(p, "https://www.tripadvisor.de/Restaurant_Review-maneki") is None
    assert hm(p, "https://blog.example/maneki") is None
    jbar = {"name": "J-Bar", "city": "Munich", "country": "Germany"}
    assert hm(jbar, "https://www.j-bar.de/") == "strict"
    assert hm(jbar, "https://www.jbar28.com/") is None
    rare = {"name": "Superschmarrn", "country": "Germany"}
    assert autophoto.distinctive(rare, "https://superschmarrn.de/")
    assert not autophoto.distinctive(p, "https://maneki.de/")  # 6 letters: too common
    assert not autophoto.distinctive(rare, "https://superschmarrn.com/")


def test_location_hints_and_mentions():
    p = {"name": "Maneki", "city": "Munich", "address": "Boschetsrieder Str. 72"}
    cities, streets = autophoto.location_hints(p, [])
    assert {"munich", "muenchen"} <= cities and "boschetsrieder" in streets
    assert autophoto.mentions("<p>Boschetsrieder Straße 72, 81379 München</p>", cities | streets)
    assert not autophoto.mentions("<p>Hamburg Reeperbahn</p>", cities | streets)


def test_search_not_possible_now_is_try_later(settings, monkeypatch):
    monkeypatch.setattr(autophoto, "searx_query", lambda s, q: SearchOutcome(temporary=True))
    with pytest.raises(autophoto.Unavailable):
        Web(settings).search("Fox Bar München")


def test_malformed_urls_do_not_raise():
    assert autophoto.urlsplit("https://[x").hostname is None
    assert autophoto.urlsplit("https://[x").scheme == ""
    assert autophoto._urljoin("https://a.example/", "https://[x") == ""
