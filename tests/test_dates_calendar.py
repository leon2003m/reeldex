"""/dates as one page shell over the vendored calendar library, and its events endpoint."""

import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from conftest import SAME
from psycopg.types.json import Jsonb

from reeldex import dates, db

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}
EVE = {"X-Forwarded-User": "sub-eve", **SAME}


def D(s):
    return date.fromisoformat(s)


def add_entry(conn, uid, title, typ="place"):
    eid = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, %s, %s, %s)",
                 (eid, uid, typ, title.lower(), Jsonb({"title": title})))
    conn.commit()
    return eid


def add_range(conn, uid, eid, a, b, **kw):
    assert dates.add(conn, uid, eid, dates.Span(D(a), D(b), **kw))
    conn.commit()


@pytest.fixture
def two(acct_users, conn):
    return acct_users["leon"]["id"], acct_users["eve"]["id"]


def events(client, start, end, headers=LEON):
    r = client.get(f"/dates/events?start={start}&end={end}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["events"]


# ---- the endpoint ------------------------------------------------------------------------------


def test_events_have_the_shape_the_calendar_and_the_day_list_need(acct_client, conn, two):
    leon, _ = two
    e = add_entry(conn, leon, "Eiszauber", "place")
    add_range(conn, leon, e, "2026-11-20", "2026-12-23", label="taeglich 11-21 Uhr")
    [ev] = events(acct_client, "2026-11-01", "2026-12-01")
    assert ev["title"] == "Eiszauber" and ev["allDay"] is True
    assert ev["start"] == "2026-11-20" and ev["end"] == "2026-12-24"  # end is exclusive
    assert ev["classNames"] == ["t-place"]
    p = ev["extendedProps"]
    assert p["entry"] == str(e) and p["from"] == "2026-11-20" and p["to"] == "2026-12-23"
    assert p["label"] == "taeglich 11-21 Uhr" and p["span"] and p["assumed"] is False
    assert p["webUrl"] == "" and p["initial"] == "E"


def test_a_range_is_in_every_month_it_touches_and_only_those(acct_client, conn, two):
    leon, _ = two
    e = add_entry(conn, leon, "Winterzauber")
    add_range(conn, leon, e, "2026-12-28", "2027-01-03")
    assert len(events(acct_client, "2026-12-01", "2027-01-01")) == 1
    assert len(events(acct_client, "2027-01-01", "2027-02-01")) == 1
    assert events(acct_client, "2026-11-01", "2026-12-01") == []
    # the window's end day is exclusive, its first day is not
    assert events(acct_client, "2026-12-20", "2026-12-28") == []
    assert len(events(acct_client, "2026-12-28", "2026-12-29")) == 1
    assert len(events(acct_client, "2027-01-03", "2027-01-04")) == 1
    assert events(acct_client, "2027-01-04", "2027-01-10") == []


def test_one_user_never_receives_another_users_events(acct_client, conn, two):
    leon, eve = two
    mine = add_entry(conn, leon, "Leons Markt")
    theirs = add_entry(conn, eve, "Evas Geheimmarkt")
    add_range(conn, leon, mine, "2026-12-01", "2026-12-20")
    add_range(conn, eve, theirs, "2026-12-01", "2026-12-20")
    a = acct_client.get("/dates/events?start=2026-12-01&end=2027-01-01", headers=LEON)
    b = acct_client.get("/dates/events?start=2026-12-01&end=2027-01-01", headers=EVE)
    assert [e["title"] for e in a.json()["events"]] == ["Leons Markt"]
    assert [e["title"] for e in b.json()["events"]] == ["Evas Geheimmarkt"]
    assert "Evas" not in a.text and "Leons" not in b.text
    assert str(theirs) not in a.text and str(mine) not in b.text


def test_dismissed_ranges_are_not_events(acct_client, conn, two):
    leon, _ = two
    e = add_entry(conn, leon, "Weg")
    add_range(conn, leon, e, "2026-12-01", "2026-12-05")
    [d] = dates.for_entry(conn, leon, e)
    assert len(events(acct_client, "2026-12-01", "2027-01-01")) == 1
    assert dates.remove(conn, leon, e, d["id"])
    conn.commit()
    assert events(acct_client, "2026-12-01", "2027-01-01") == []


def test_several_ranges_of_one_entry_are_separate_events(acct_client, conn, two):
    leon, _ = two
    e = add_entry(conn, leon, "Zweimal")
    add_range(conn, leon, e, "2026-12-01", "2026-12-02")
    add_range(conn, leon, e, "2026-12-10", "2026-12-11")
    evs = events(acct_client, "2026-12-01", "2027-01-01")
    assert len(evs) == 2 and len({x["id"] for x in evs}) == 2


def test_the_source_link_only_for_web_dates_and_only_http(acct_client, conn, two):
    leon, _ = two
    e = add_entry(conn, leon, "Aus dem Web")
    add_range(conn, leon, e, "2026-12-01", "2026-12-02")
    conn.execute("UPDATE entry_dates SET origin = 'extracted', web_url = %s WHERE entry_id = %s",
                 ("https://markt.example/info/page", e))
    conn.commit()
    [ev] = events(acct_client, "2026-12-01", "2027-01-01")
    assert ev["extendedProps"]["webUrl"] == "https://markt.example/info/page"
    assert ev["extendedProps"]["webHost"] == "markt.example"
    conn.execute("UPDATE entry_dates SET web_url = 'javascript:alert(1)' WHERE entry_id = %s", (e,))
    conn.commit()
    [ev] = events(acct_client, "2026-12-01", "2027-01-01")
    assert ev["extendedProps"]["webUrl"] == ""
    conn.execute("UPDATE entry_dates SET web_url = 'https://x.example/', origin = 'manual' "
                 "WHERE entry_id = %s", (e,))
    conn.commit()
    [ev] = events(acct_client, "2026-12-01", "2027-01-01")
    assert ev["extendedProps"]["webUrl"] == ""


def test_texts_follow_the_accounts_language(acct_client, conn, two):
    leon, _ = two
    e = add_entry(conn, leon, "Adventsmarkt")
    add_range(conn, leon, e, "2026-12-05", "2026-12-24")
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (leon,))
    conn.commit()
    [ev] = events(acct_client, "2026-12-01", "2027-01-01")
    assert ev["extendedProps"]["span"] == "5.–24. Dez."


@pytest.mark.parametrize("qs", [
    "", "start=2026-12-01", "end=2026-12-31", "start=x&end=y", "start=2026-12-31&end=2026-12-01",
    "start=2026-12-01&end=2026-12-01", "start=2026-01-01&end=2027-01-01",
    "start=1999-01-01&end=1999-01-05", "start=2026-02-30&end=2026-03-05",
])
def test_bad_windows_are_a_400_never_a_500(acct_client, two, qs):
    assert acct_client.get(f"/dates/events?{qs}", headers=LEON).status_code == 400


def test_events_need_a_session(acct_client, two):
    assert acct_client.get("/dates/events?start=2026-12-01&end=2026-12-31").status_code == 403


def test_events_are_not_stored_by_shared_caches(acct_client, two):
    r = acct_client.get("/dates/events?start=2026-12-01&end=2026-12-31", headers=LEON)
    assert "private" in r.headers["cache-control"]
    assert r.headers.get("X-Reeldex-Account")  # the worker keeps them per account


# ---- the page ----------------------------------------------------------------------------------


def test_the_page_is_one_shell_without_per_day_links(acct_client, two):
    html = acct_client.get("/dates", headers=LEON).text
    assert "data-dates" in html and "data-ec" in html and "data-day-list" in html
    assert 'href="/dates?' not in html and "cal-day" not in html
    assert "style=" not in html and "onclick" not in html
    assert "vendor/fullcalendar/global.js" in html
    assert "vendor/fullcalendar/breezy/theme.css" in html
    assert "/static/dates.js" in html and "/static/dates.css" in html
    for view in ("list", "month", "week"):
        assert f'data-set-view="{view}"' in html


@pytest.mark.parametrize("qs, view, day", [
    ("view=month&m=2026-12&d=2026-12-10", "month", "2026-12-10"),
    ("view=month&m=2026-12", "month", "2026-12-01"),   # the old month link: the 1st
    ("view=week&w=2026-12-09", "week", "2026-12-09"),  # the old week link: a day of that week
    ("view=week&d=2026-12-10", "week", "2026-12-10"),
    ("d=2026-12-10", "month", "2026-12-10"),
    ("view=list", "list", ""),
    ("", "list", ""),
])
def test_old_and_new_links_name_their_view_and_day(acct_client, two, qs, view, day):
    html = acct_client.get(f"/dates?{qs}", headers=LEON).text
    assert f'data-mode="{view}"' in html
    assert f'data-start-day="{day}"' in html
    assert ("hidden" in html.split('data-panel="cal"')[1][:20]) == (view == "list")


@pytest.mark.parametrize("qs", ["view=nonsense", "m=2999-99", "d=garbage", "w=1&m=x&d=y"])
def test_bad_parameters_never_500(acct_client, two, qs):
    assert acct_client.get(f"/dates?{qs}", headers=LEON).status_code == 200


def test_the_vendored_calendar_is_served_and_precached(acct_client):
    sw = acct_client.get("/sw.js").text
    for f in ("vendor/fullcalendar/global.js", "vendor/fullcalendar/breezy/global.js",
              "vendor/fullcalendar/skeleton.css", "vendor/fullcalendar/breezy/theme.css",
              "dates.js", "dates.css"):
        assert f"/static/{f}?v=" in sw, f
        assert acct_client.get(f"/static/{f}").status_code == 200
    assert '"/dates/events"' in sw


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the worker")
def test_worker_answers_events_from_the_saved_copy_and_refreshes_behind(acct_client):
    script = r"""
const vm = require("node:vm");
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(0, "utf8");
const handlers = {}, stores = {}, posted = [];
let body = "A", offline = false, netCalls = 0;
function cacheFor(name) {
  const m = stores[name] || (stores[name] = new Map());
  const k2 = k => typeof k === "string" ? k : k.url || String(k);
  return {match: async k => m.get(k2(k)), put: async (k, v) => { m.set(k2(k), v); },
          delete: async k => m.delete(k2(k)), keys: async () => [...m.keys()].map(u => ({url: u}))};
}
const net = () => {
  netCalls++;
  if (offline) throw new Error("offline");
  const r = new Response(body, {status: 200, headers: {"X-Reeldex-Account": "acct1"}});
  Object.defineProperty(r, "type", {value: "basic"});
  return r;
};
const ctx = {URL, Response, Headers, Promise, setTimeout,
  self: {location: {origin: "http://testserver"}, addEventListener: (n, h) => { handlers[n] = h; },
         clients: {matchAll: async () => [{postMessage: m => posted.push(m)}]}},
  fetch: async () => net(),
  caches: {open: async n => cacheFor(n), delete: async n => delete stores[n]}};
vm.runInNewContext(source, ctx);
const tick = () => new Promise(r => setTimeout(r, 40));
const P = "/dates/events?start=2026-11-01&end=2026-12-01";
function ev() {
  let result, waits = [];
  const request = {url: "http://testserver" + P, method: "GET", mode: "cors",
                   headers: new Headers()};
  handlers.fetch({request,
                  waitUntil: p => waits.push(p), respondWith: v => { result = v; }});
  return result;
}
(async () => {
  assert.equal(await (await ev()).text(), "A");           // nothing saved: network
  await tick();
  body = "B"; netCalls = 0;
  assert.equal(await (await ev()).text(), "A");           // saved copy at once
  await tick();
  assert.equal(netCalls, 1);                              // one refresh behind it
  const want = [{events: "?start=2026-11-01&end=2026-12-01"}];
  assert.equal(JSON.stringify(posted), JSON.stringify(want));
  assert.equal(await (await ev()).text(), "B");
  await tick();
  assert.equal(posted.length, 1);                         // unchanged: no message
  offline = true;
  assert.equal(await (await ev()).text(), "B");           // offline: the saved copy stands
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    r = subprocess.run([shutil.which("node"), "-e", script], input=acct_client.get("/sw.js").text,
                       text=True, capture_output=True)
    assert r.returncode == 0, r.stderr


def test_the_app_warms_the_calendar_when_idle():
    js = (Path(__file__).resolve().parent.parent / "src/reeldex/web/static/app.js").read_text()
    assert "warmCalendar" in js and "saveData" in js and "WARM_EVERY_MS" in js
    assert 'location.pathname === "/dates"' in js


def test_events_carry_the_event_type(acct_client, conn, two):
    leon, _ = two
    typed = add_entry(conn, leon, "Zorbel Fest")
    plain = add_entry(conn, leon, "Plain thing")
    add_range(conn, leon, typed, "2026-11-20", "2026-11-22")
    add_range(conn, leon, plain, "2026-11-20", "2026-11-22")
    conn.execute("UPDATE entries SET event_type = 'Night Fair' WHERE id = %s", (typed,))
    conn.commit()
    by = {e["title"]: e["extendedProps"]["eventType"]
          for e in events(acct_client, "2026-11-01", "2026-12-01")}
    assert by == {"Zorbel Fest": "Night Fair", "Plain thing": ""}
