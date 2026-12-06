"""Deferred places (web search was denied at the time) are retried by the worker on its own."""

import pytest
from conftest import jmerge
from test_geo_resolve import (  # noqa: F401 - fixtures
    SUSPENDED,
    after_search,
    geocoded,
    gs,
    make_place,
    mk,
    net,
)

from reeldex import geocode, websearch, worker
from reeldex.db import new_id

pytestmark = pytest.mark.portable


def deferred_place(conn, gs, net, fake_services, name="Pink Christmas"):  # noqa: F811
    net.searx_json = SUSPENDED
    fake_services.chat_json = {"site": "", "reason": "unclear"}
    row, src = make_place(conn, gs, name)
    e = geocoded(conn, gs, src)
    assert e["geo_confidence"] == "city" and e["geo_query"] is None  # deferred
    websearch.reset_limits()  # the cool-down is over, search works again
    net.searx_json = {"results": []}
    return row["id"], src


def row_of(conn, eid):
    return conn.execute("SELECT * FROM entries WHERE id = %s", (eid,)).fetchone()


def test_the_worker_tick_retries_a_deferred_place(conn, gs, net, fake_services):  # noqa: F811
    eid, _ = deferred_place(conn, gs, net, fake_services)
    net.places["Stephansplatz"] = [mk("Stephansplatz", 48.131, 11.5666)]
    net.searx_json = {"results": [{"title": "Pink Christmas am Stephansplatz", "content": "",
                                   "url": "https://p.test"}]}  # fmt: skip
    after_search(net, fake_services, {"site": "Stephansplatz", "reason": "web"})
    gs.geocode_retry_interval_s = 0
    res = worker.geocode_retry_tick(conn, gs)
    assert res["exact"] == 1 and res["deferred"] == 0
    e = row_of(conn, eid)
    assert e["geo_confidence"] == "exact" and e["geo_source"] == "site"
    assert e["geo_query"] is not None  # now a final answer
    again = worker.geocode_retry_tick(conn, gs)
    assert again["exact"] == 0 and again["skipped"] == 0  # nothing left to retry


def test_a_young_deferral_is_not_retried_yet(conn, gs, net, fake_services):  # noqa: F811
    eid, _ = deferred_place(conn, gs, net, fake_services)
    gs.geocode_retry_interval_s = 600
    net.photon_calls.clear()
    assert geocode.deferred_ids(conn, 600, 5) == []
    res = worker.geocode_retry_tick(conn, gs)
    assert res["exact"] == res["city"] == res["none"] == 0 and net.photon_calls == []
    assert geocode.deferred_ids(conn, 0, 5) == [eid]


def test_retry_skips_owner_removed_manual_and_exact_places(conn, gs, net, fake_services):  # noqa: F811
    eid, _ = deferred_place(conn, gs, net, fake_services)
    conn.execute("UPDATE entries SET lat = NULL, lon = NULL, geo_label = NULL, "
                 "geo_confidence = NULL, geocoded_at = NULL, geo_source = NULL")  # clear_location
    conn.commit()
    assert geocode.deferred_ids(conn, 0, 5) == []
    conn.execute("UPDATE entries SET lat = 1.5, lon = 2.5, geo_source = 'manual', "
                 "geo_confidence = 'exact', geocoded_at = now(), geo_query = NULL")
    conn.commit()
    assert geocode.deferred_ids(conn, 0, 5) == []
    conn.execute("UPDATE entries SET geo_source = 'photon', geo_confidence = 'exact'")
    conn.commit()
    assert geocode.deferred_ids(conn, 0, 5) == []
    assert row_of(conn, eid)["lat"] == 1.5  # never touched


def test_retry_is_bounded_and_does_not_hammer_search(conn, gs, net, fake_services):  # noqa: F811
    eid, _ = deferred_place(conn, gs, net, fake_services)
    for i in range(4):  # more deferred places of the same user
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload, lat, lon, "
            "geo_confidence, geo_source, geocoded_at, geo_query) SELECT %s, user_id, 'place', "
            f"%s, {jmerge(conn)}, lat, lon, 'city', 'photon', now(), NULL FROM entries "
            "WHERE id = %s",
            (new_id(), f"place:x{i}", f'{{"name": "Other {i}"}}', eid))
    conn.commit()
    assert len(geocode.deferred_ids(conn, 0, 3)) == 3  # a batch, not the whole backlog
    net.searx_json = SUSPENDED  # still unavailable
    net.searx_calls.clear()
    res = geocode.retry_deferred(conn, gs, 5, 0)
    conn.commit()
    assert res["deferred"] == 5 and len(net.searx_calls) == 1  # one refusal, then none asked
    assert all(r["geo_query"] is None for r in conn.execute("SELECT geo_query FROM entries"))


def test_the_retry_tick_never_raises(conn, gs, monkeypatch):  # noqa: F811
    monkeypatch.setattr(geocode, "retry_deferred", lambda *a, **k: 1 / 0)
    assert worker.geocode_retry_tick(conn, gs) is None
    off = gs.model_copy(update={"geocoder": "none"})
    assert worker.geocode_retry_tick(conn, off) is None
