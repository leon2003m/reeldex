"""Manual location of a place: it beats geocoding, survives re-runs, and is the owner's alone."""

import re

import httpx
import pytest
from conftest import SAME
from psycopg.types.json import Jsonb
from test_geocode import BERLIN, BRANDENBURGER, PHOTON, fc, feat
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import db, geocode

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}
SPOT = (52.4, 13.1)  # the owner's own idea of where it is
BERLIN_HIT = feat("Brandenburger Tor", *BRANDENBURGER, city="Berlin", street="Pariser Platz",
                  postcode="10117")  # fmt: skip


@pytest.fixture
def geo_settings(settings):
    settings.geocoder = "photon"
    settings.photon_url = PHOTON
    settings.photon_countries = "de"
    settings.geocode_retries = 0
    settings.geocode_retry_delay_s = 0
    return settings


@pytest.fixture
def photon(fake_services):
    return fake_services.router.get(f"{PHOTON}/api")


def place(conn, settings):
    src = make_source(conn, settings)
    extraction(conn, src, [entry("place", **BERLIN)])
    run_stage(conn, settings, src, "upsert")
    return conn.execute("SELECT * FROM entries WHERE type = 'place'").fetchone(), src


def row(conn, eid):
    return conn.execute("SELECT * FROM entries WHERE id = %s", (eid,)).fetchone()


def set_manual(conn, e, lat=SPOT[0], lon=SPOT[1], label="My spot"):
    assert geocode.set_manual(conn, e["user_id"], e["id"], lat, lon, label)
    conn.commit()


# ---- the pipeline never overwrites it -----------------------------------------------------


def test_manual_location_survives_geocode_force_and_the_stage(conn, geo_settings, photon):
    photon.mock(return_value=fc(BERLIN_HIT))
    e, src = place(conn, geo_settings)
    set_manual(conn, e)
    photon.calls.reset()
    res = geocode.geocode_entries(conn, geo_settings, [e["id"]], force=True)
    conn.commit()
    assert res["skipped"] == 1 and sum(v for k, v in res.items() if k != "skipped") == 0
    assert photon.call_count == 0  # not even asked
    run_stage(conn, geo_settings, src, "geocode")
    r = row(conn, e["id"])
    assert (r["lat"], r["lon"]) == SPOT
    assert r["geo_source"] == "manual" and r["geo_label"] == "My spot"
    assert r["geo_confidence"] == "exact" and r["geo_query"] is None


def test_manual_location_survives_reprocessing_and_a_changed_payload(conn, geo_settings, photon):
    photon.mock(return_value=fc(BERLIN_HIT))
    e, src = place(conn, geo_settings)
    set_manual(conn, e)
    # same place again, with a new address: payload merges, the query signature would change
    extraction(conn, src, [entry("place", **{**BERLIN, "city": "Potsdam", "address": ""})])
    run_stage(conn, geo_settings, src, "upsert")
    run_stage(conn, geo_settings, src, "geocode")
    assert (row(conn, e["id"])["lat"], row(conn, e["id"])["geo_source"]) == (SPOT[0], "manual")
    # a re-run that no longer finds the place: the entry (and with it the location) stays
    extraction(conn, src, [entry("tool", "ripgrep")])
    run_stage(conn, geo_settings, src, "upsert")
    kept = row(conn, e["id"])
    assert kept is not None and (kept["lat"], kept["lon"]) == SPOT
    # ... while an untouched automatic place is still dropped as before
    extraction(conn, src, [entry("place", **{**BERLIN, "title": "Other", "name": "Other"})])
    run_stage(conn, geo_settings, src, "upsert")
    other = conn.execute("SELECT id FROM entries WHERE natural_key = 'other'").fetchone()
    extraction(conn, src, [])
    run_stage(conn, geo_settings, src, "upsert")
    assert row(conn, other["id"]) is None


def test_removing_a_manual_location_lets_geocoding_run_again(conn, geo_settings, photon):
    photon.mock(return_value=fc(BERLIN_HIT))
    e, src = place(conn, geo_settings)
    run_stage(conn, geo_settings, src, "geocode")
    assert row(conn, e["id"])["geo_source"] == "photon"
    set_manual(conn, e)
    assert geocode.clear_location(conn, e["user_id"], e["id"])
    conn.commit()
    r = row(conn, e["id"])
    assert r["lat"] is None and r["geo_source"] is None and r["geo_query"] is None
    run_stage(conn, geo_settings, src, "geocode")  # not skipped as "query unchanged"
    r = row(conn, e["id"])
    assert (r["lat"], r["lon"]) == pytest.approx(BRANDENBURGER) and r["geo_source"] == "photon"


def test_removing_an_automatic_location_is_not_silently_redone(conn, geo_settings, photon):
    photon.mock(return_value=fc(BERLIN_HIT))
    e, src = place(conn, geo_settings)
    run_stage(conn, geo_settings, src, "geocode")
    assert geocode.clear_location(conn, e["user_id"], e["id"])
    conn.commit()
    run_stage(conn, geo_settings, src, "geocode")
    assert row(conn, e["id"])["lat"] is None  # only `geocode --force` tries again
    geocode.geocode_entries(conn, geo_settings, [e["id"]], force=True)
    assert row(conn, e["id"])["lat"] is not None


def test_coordinates_are_validated():
    assert geocode.valid_coords("52.5", "13.4") == (52.5, 13.4)
    for bad in (("91", "0"), ("0", "181"), ("nan", "1"), ("x", "1"), ("", ""), ("inf", "1")):
        assert geocode.valid_coords(*bad) is None


# ---- web ----------------------------------------------------------------------------------


@pytest.fixture
def web(acct_client, acct_users, acct_settings, conn):
    """leon owns a place and a tool, eve owns a place."""
    acct_settings.geocoder = "photon"
    acct_settings.photon_url = PHOTON
    acct_settings.geocode_retries = 0
    ids = {}
    for name, typ in (("leon", "place"), ("leon", "tool"), ("eve", "place")):
        eid = db.new_id()
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload) "
            "VALUES (%s, %s, %s, %s, %s)",
            (eid, acct_users[name]["id"], typ, f"{typ}:{name}",
             Jsonb({"title": f"{name} {typ}", "name": f"{name} {typ}"})),
        )
        ids[f"{name}_{typ}"] = eid
    conn.commit()
    return acct_client, ids


def post(client, path, data=None, who=LEON):
    return client.post(path, data=data or {}, headers={**who, **SAME}, follow_redirects=False)


def test_owner_sets_changes_and_removes_the_location(web, conn):
    client, ids = web
    eid = ids["leon_place"]
    r = post(client, f"/entries/{eid}/location",
             {"lat": "52,5163", "lon": "13.3777", "label": "  Tor <b>x</b>  "})
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#location"
    e = row(conn, eid)
    assert (e["lat"], e["lon"]) == (52.5163, 13.3777)
    assert e["geo_source"] == "manual" and e["geo_confidence"] == "exact"
    assert e["geo_label"] == "Tor <b>x</b>"
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert "Location set by you" in page and "Tor &lt;b&gt;x&lt;/b&gt;" in page  # escaped
    post(client, f"/entries/{eid}/location", {"lat": "1", "lon": "2"})  # change
    assert (row(conn, eid)["lat"], row(conn, eid)["geo_label"]) == (1.0, None)
    r = post(client, f"/entries/{eid}/location/remove")
    assert r.status_code == 303
    assert row(conn, eid)["lat"] is None and row(conn, eid)["geo_source"] is None


def test_invalid_coordinates_are_refused_and_change_nothing(web, conn):
    client, ids = web
    eid = ids["leon_place"]
    for lat, lon in (("91", "0"), ("0", "-181"), ("abc", "1"), ("", ""), ("nan", "nan")):
        r = post(client, f"/entries/{eid}/location", {"lat": lat, "lon": lon})
        assert r.status_code == 303 and r.headers["location"].endswith("?loc=invalid#location")
    assert row(conn, eid)["lat"] is None
    assert "Those coordinates are not valid" in client.get(
        f"/entries/{eid}?loc=invalid", headers=LEON).text


def test_it_shows_on_the_map_like_any_other_with_the_same_visibility(web):
    client, ids = web
    post(client, f"/entries/{ids['leon_place']}/location", {"lat": "52.4", "lon": "13.1"})
    mine = client.get("/map/places.json", headers=LEON).json()["features"]
    assert [f["properties"]["id"] for f in mine] == [str(ids["leon_place"])]
    assert mine[0]["geometry"]["coordinates"] == [13.1, 52.4]
    assert mine[0]["properties"]["conf"] == "exact"
    assert client.get("/map/places.json", headers=EVE).json()["features"] == []  # not eve's


def test_search_lists_photon_hits(web, photon):
    client, ids = web
    photon.mock(return_value=fc(BERLIN_HIT, feat("Nowhere", 200, 5)))  # second: invalid point
    r = client.get(f"/entries/{ids['leon_place']}/location/search?q=Brandenburger", headers=LEON)
    j = r.json()
    assert j["ok"] is True and len(j["results"]) == 1
    assert j["results"][0]["lat"] == pytest.approx(52.5163)
    assert "Brandenburger Tor" in j["results"][0]["label"]
    assert photon.calls.last.request.url.params["q"] == "Brandenburger"
    assert client.get(f"/entries/{ids['leon_place']}/location/search?q=a",
                      headers=LEON).json() == {"ok": True, "results": []}  # too short: no call


def test_photon_down_search_says_so_and_coordinates_still_work(web, photon, conn):
    client, ids = web
    eid = ids["leon_place"]
    photon.mock(side_effect=httpx.ConnectError("down"))
    r = client.get(f"/entries/{eid}/location/search?q=Berlin", headers=LEON)
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["unavailable"] is True
    photon.mock(return_value=httpx.Response(503))
    assert client.get(f"/entries/{eid}/location/search?q=Berlin",
                      headers=LEON).json()["unavailable"] is True
    page = client.get(f"/entries/{eid}", headers=LEON)  # the page does not call Photon at all
    assert page.status_code == 200 and 'name="lat"' in page.text
    assert post(client, f"/entries/{eid}/location", {"lat": "10", "lon": "20"}).status_code == 303
    assert row(conn, eid)["lat"] == 10.0


def test_without_a_geocoder_the_page_has_only_the_coordinate_form(web, acct_settings):
    client, ids = web
    acct_settings.geocoder = "none"
    page = client.get(f"/entries/{ids['leon_place']}", headers=LEON).text
    assert "data-loc-search" not in page and 'name="lat"' in page
    r = client.get(f"/entries/{ids['leon_place']}/location/search?q=Berlin", headers=LEON)
    assert r.json()["unavailable"] is True


def test_another_user_gets_the_same_answer_as_for_a_missing_entry(web, conn):
    client, ids = web
    foreign = ids["leon_place"]
    form = {"lat": "1", "lon": "2"}

    def attempt(eid):
        return [
            post(client, f"/entries/{eid}/location", form, EVE),
            post(client, f"/entries/{eid}/location/remove", None, EVE),
            client.get(f"/entries/{eid}/location/search?q=Berlin", headers=EVE),
        ]

    for a, b in zip(attempt(foreign), attempt(db.new_id()), strict=True):
        assert a.status_code == b.status_code == 404
        assert a.text == b.text
    assert row(conn, foreign)["lat"] is None  # untouched


def test_only_places_have_a_location(web, conn):
    client, ids = web
    r = post(client, f"/entries/{ids['leon_tool']}/location", {"lat": "1", "lon": "2"})
    assert r.status_code == 404
    assert row(conn, ids["leon_tool"])["lat"] is None
    assert "data-loc" not in client.get(f"/entries/{ids['leon_tool']}", headers=LEON).text


def test_cross_site_post_is_blocked(web, conn):
    client, ids = web
    r = client.post(f"/entries/{ids['leon_place']}/location", data={"lat": "1", "lon": "2"},
                    headers={**LEON, "Sec-Fetch-Site": "cross-site"}, follow_redirects=False)
    assert r.status_code == 403 and row(conn, ids["leon_place"])["lat"] is None


def test_search_markup_is_an_accessible_combobox_and_hidden_without_js(web):
    client, ids = web
    page = client.get(f"/entries/{ids['leon_place']}", headers=LEON).text
    assert 'role="combobox"' in page and 'aria-controls="loc-list"' in page
    assert 'id="loc-list" role="listbox"' in page and "data-loc-spin" in page
    assert "data-t-none" in page and "data-t-down" in page and "data-t-busy" in page
    assert re.search(r"data-loc-search hidden", page)  # JS reveals it; without JS only the form
    assert "style=" not in page and "<script>" not in page
