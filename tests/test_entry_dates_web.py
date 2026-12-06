"""Dates in the web app: the entry page editor, the what-is-on page, navigation, offline reading."""

import shutil
import subprocess
from datetime import timedelta

import pytest
from conftest import SAME
from psycopg.types.json import Jsonb

from reeldex import dates, db

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}
EVE = {"X-Forwarded-User": "sub-eve", **SAME}
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def today(settings):
    return dates.today_for(settings)


def add_entry(conn, uid, title, typ="place"):
    eid = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, %s, %s, %s)",
                 (eid, uid, typ, title.lower(), Jsonb({"title": title, "name": title,
                                                       "city": "Berlin"})))
    conn.commit()
    return eid


def add_range(conn, uid, eid, a, b, label="", **kw):
    s = dates.Span(a, b, label=label, **kw)
    assert dates.add(conn, uid, eid, s)
    conn.commit()


@pytest.fixture
def market(acct_users, conn):
    uid = acct_users["leon"]["id"]
    return uid, add_entry(conn, uid, "Weihnachtsmarkt Mitte")


def form(**kw):
    return "&".join(f"{k}={v}" for k, v in kw.items())


def test_entry_page_shows_ranges_with_the_assumed_year_note(acct_client, acct_settings, conn,
                                                            market):
    uid, eid = market
    t = today(acct_settings)
    conn.execute(
        "INSERT INTO entry_dates (id, entry_id, user_id, starts_on, ends_on, label, "
        "year_assumed, origin) VALUES (%s, %s, %s, %s, %s, %s, true, 'extracted')",
        (db.new_id(), eid, uid, t + timedelta(days=3), t + timedelta(days=30), "11-21 Uhr"))
    conn.commit()
    html = acct_client.get(f"/entries/{eid}", headers=LEON).text
    assert 'id="dates"' in html and "11-21 Uhr" in html
    assert "The video named no year" in html
    assert f'action="/entries/{eid}/dates"' in html
    assert "style=" not in html and "onclick" not in html


def test_every_entry_type_can_carry_dates(acct_client, conn, market):
    uid, _ = market
    for typ in ("tool", "idea", "recipe"):
        eid = add_entry(conn, uid, f"x {typ}", typ)
        assert 'id="dates"' in acct_client.get(f"/entries/{eid}", headers=LEON).text


def test_owner_adds_changes_and_removes_ranges(acct_client, conn, market):
    uid, eid = market
    r = acct_client.post(f"/entries/{eid}/dates", headers={**LEON, **FORM}, follow_redirects=False,
                         content=form(start="2026-11-24", end="2026-12-23", start_time="11%3A00",
                                      end_time="21%3A00", label="Mo-So"))
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#dates"
    [d] = dates.for_entry(conn, uid, eid)
    assert (d["starts_on"].isoformat(), d["ends_on"].isoformat(), d["label"], d["origin"]) == (
        "2026-11-24", "2026-12-23", "Mo-So", "manual")
    html = acct_client.get(f"/entries/{eid}", headers=LEON).text
    assert "Mo-So" in html and "11:00" in html and "21:00" in html
    r = acct_client.post(f"/entries/{eid}/dates/{d['id']}", headers={**LEON, **FORM},
                         follow_redirects=False, content=form(start="2026-11-25", end="",
                                                              label="nur ein Tag"))
    assert r.status_code == 303
    [d2] = dates.for_entry(conn, uid, eid)
    assert d2["id"] == d["id"] and d2["starts_on"] == d2["ends_on"]
    r = acct_client.post(f"/entries/{eid}/dates/{d['id']}/remove", headers=LEON,
                         follow_redirects=False)
    assert r.status_code == 303 and dates.for_entry(conn, uid, eid) == []
    assert "No dates yet." in acct_client.get(f"/entries/{eid}", headers=LEON).text


def test_invalid_input_goes_back_with_a_message_and_stores_nothing(acct_client, conn, market):
    uid, eid = market
    r = acct_client.post(f"/entries/{eid}/dates", headers={**LEON, **FORM},
                         follow_redirects=False, content=form(start="2026-12-24",
                                                              end="2026-12-01"))
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}?dates=invalid#dates"
    assert dates.for_entry(conn, uid, eid) == []
    assert "not valid" in acct_client.get(f"/entries/{eid}?dates=invalid", headers=LEON).text


def test_another_users_entry_and_ranges_answer_404_and_stay_untouched(
        acct_client, conn, acct_users, market):
    uid, eid = market
    add_range(conn, uid, eid, today_d := dates.parse_date("2030-01-01"), today_d, "mine")
    [d] = dates.for_entry(conn, uid, eid)
    body = form(start="2031-01-01")
    assert acct_client.post(f"/entries/{eid}/dates", headers={**EVE, **FORM},
                            content=body).status_code == 404
    assert acct_client.post(f"/entries/{eid}/dates/{d['id']}", headers={**EVE, **FORM},
                            content=body).status_code == 404
    assert acct_client.post(f"/entries/{eid}/dates/{d['id']}/remove",
                            headers=EVE).status_code == 404
    assert acct_client.get(f"/entries/{eid}", headers=EVE).status_code == 404
    assert [x["label"] for x in dates.for_entry(conn, uid, eid)] == ["mine"]


def test_writes_need_a_same_origin_request(acct_client, market):
    _, eid = market
    r = acct_client.post(f"/entries/{eid}/dates", headers={**{"X-Forwarded-User": "sub-leon"},
                                                           **FORM, "Sec-Fetch-Site": "cross-site"},
                         content=form(start="2026-12-24"))
    assert r.status_code == 403


# ---- the what-is-on page ----------------------------------------------------------------------


def seed_agenda(conn, uid, t):
    a = add_entry(conn, uid, "Weihnachtsmarkt Alt")
    b = add_entry(conn, uid, "Eisbahn Neu")
    c = add_entry(conn, uid, "Sommerfest Vorbei")
    d = timedelta
    add_range(conn, uid, a, t - d(days=5), t + d(days=20), "bis Weihnachten")  # ongoing
    add_range(conn, uid, b, t + d(days=3), t + d(days=4), "Wochenende")
    add_range(conn, uid, b, t + d(days=45), t + d(days=46))
    add_range(conn, uid, c, t - d(days=40), t - d(days=38))
    return a, b, c


def test_page_lists_ongoing_then_upcoming_by_month_and_past_apart(acct_client, acct_settings,
                                                                  conn, market):
    uid, _ = market
    t = today(acct_settings)
    a, b, c = seed_agenda(conn, uid, t)
    html = acct_client.get("/dates", headers=LEON).text
    on, up, past = (html.index(x) for x in ("On now", "Wochenende", "Sommerfest Vorbei"))
    assert on < html.index("Weihnachtsmarkt Alt") < up < past
    assert f'href="/entries/{a}"' in html and f'href="/entries/{b}"' in html
    assert "<details class=\"dates-past\">" in html
    assert html.index("Sommerfest Vorbei") > html.index('class="dates-past"')
    assert "year assumed" not in html.split('data-panel="list"')[1]  # (the script has the text)
    assert "Until" in html and "In 3 days" in html
    assert 'aria-current="page"' in html and 'href="/dates"' in html  # in the navigation
    assert html.count('class="group-head"') >= 2  # a heading per month
    assert "style=" not in html and "onclick" not in html


def test_page_is_german_for_a_german_account(acct_client, acct_settings, conn, market):
    uid, _ = market
    seed_agenda(conn, uid, today(acct_settings))
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (uid,))
    conn.commit()
    html = acct_client.get("/dates", headers=LEON).text
    assert "Läuft gerade" in html and "Termine" in html and "In 3 Tagen" in html


def test_page_shows_only_the_owners_dates(acct_client, acct_settings, conn, acct_users, market):
    uid, _ = market
    t = today(acct_settings)
    seed_agenda(conn, uid, t)
    eve = acct_users["eve"]["id"]
    ev = add_entry(conn, eve, "Evas Geheimmarkt")
    add_range(conn, eve, ev, t, t + timedelta(days=9))
    mine = acct_client.get("/dates", headers=LEON).text
    theirs = acct_client.get("/dates", headers=EVE).text
    assert "Evas Geheimmarkt" not in mine and "Weihnachtsmarkt Alt" not in theirs
    assert "Evas Geheimmarkt" in theirs


def test_removed_ranges_are_not_listed(acct_client, acct_settings, conn, market):
    uid, eid = market
    t = today(acct_settings)
    add_range(conn, uid, eid, t, t + timedelta(days=9))
    [d] = dates.for_entry(conn, uid, eid)
    assert "Weihnachtsmarkt Mitte" in acct_client.get("/dates", headers=LEON).text
    dates.remove(conn, uid, eid, d["id"])
    conn.commit()
    assert "Weihnachtsmarkt Mitte" not in acct_client.get("/dates", headers=LEON).text


def test_empty_page_explains_itself(acct_client, acct_users):
    html = acct_client.get("/dates", headers=LEON).text
    assert "No dates yet" in html and "Christmas market" in html


def test_navigation_back_button_and_worker_know_the_page(acct_client):
    html = acct_client.get("/entries", headers=LEON).text
    assert html.count('href="/dates"') == 2  # sidebar and phone tab bar
    assert '"/dates": 1' in acct_client.get("/static/back.js").text
    sw = acct_client.get("/sw.js").text
    assert 'path === "/dates"' in sw


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the worker")
def test_worker_saves_the_page_for_offline_reading_and_forgets_it_on_delete(acct_client):
    script = r"""
const vm = require("node:vm");
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(0, "utf8");
const handlers = {};
const stores = {};
let offline = false;
function cacheFor(name) {
  const m = stores[name] || (stores[name] = new Map());
  return {
    match: async k => m.get(typeof k === "string" ? k : k.url || String(k)),
    put: async (k, v) => { m.set(typeof k === "string" ? k : k.url || String(k), v); },
    delete: async k => m.delete(typeof k === "string" ? k : k.url || String(k)),
    keys: async () => [...m.keys()].map(u => ({url: u})),
  };
}
const page = () => {
  const r = new Response("<body class=\"p-dates\"><p data-saved-note hidden></p></body>",
    {status: 200, headers: {"Content-Type": "text/html", "X-Reeldex-Account": "acct1"}});
  Object.defineProperty(r, "type", {value: "basic"});
  return r;
};
const ctx = {
  URL, Response, Headers, Promise, setTimeout,
  self: {location: {origin: "http://testserver"},
         addEventListener: (n, h) => { handlers[n] = h; }},
  fetch: async () => { if (offline) throw new Error("offline"); return page(); },
  caches: {open: async n => cacheFor(n), delete: async n => delete stores[n]},
};
vm.runInNewContext(source, ctx);
const tick = () => new Promise(r => setTimeout(r, 30));
async function navigate(path) {
  let result;
  handlers.fetch({request: {url: "http://testserver" + path, method: "GET", mode: "navigate"},
                  preloadResponse: Promise.resolve(undefined),
                  respondWith: v => { result = v; }});
  return result;
}
(async () => {
  const live = await navigate("/dates");
  assert.equal(live.status, 200);
  await tick();
  assert(stores["reeldex-reading"].has("http://testserver/dates"), "page was saved");
  offline = true;
  const saved = await navigate("/dates");
  assert.match(await saved.text(), /is-saved/);
  // the shell is one page whatever the query (the page reads view and day from the address)
  offline = false; await navigate("/dates?view=week&d=2026-12-07"); await tick();
  offline = true;
  assert.match(await (await navigate("/dates?view=month&d=2026-11-02")).text(), /is-saved/);
  // the calendar's events: kept per request while online, answered from the copy offline
  const ev = path => {
    let result;
    handlers.fetch({request: {url: "http://testserver" + path, method: "GET", mode: "cors",
                              headers: new Headers()},
                    respondWith: v => { result = v; }});
    return result;
  };
  offline = false;
  await ev("/dates/events?start=2026-11-01&end=2026-12-01"); await tick();
  assert(stores["reeldex-reading"].has("http://testserver/dates/events?start=2026-11-01&end=2026-12-01"));
  offline = true;
  assert.equal((await ev("/dates/events?start=2026-11-01&end=2026-12-01")).status, 200);
  await assert.rejects(async () => await ev("/dates/events?start=2026-10-01&end=2026-11-01"));
  // deleting entries drops the saved events (they still list them), the shell stays
  let done;
  handlers.message({data: {forget: ["00000000-0000-4000-8000-000000000000"]},
                    waitUntil: p => { done = p; }});
  await done;
  assert(!stores["reeldex-reading"].has("http://testserver/dates/events?start=2026-11-01&end=2026-12-01"));
  assert(stores["reeldex-reading"].has("http://testserver/dates"));
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    r = subprocess.run([shutil.which("node"), "-e", script], input=acct_client.get("/sw.js").text,
                       text=True, capture_output=True)
    assert r.returncode == 0, r.stderr


def test_entry_page_says_a_range_is_from_the_web_and_links_the_page(acct_client, acct_settings,
                                                                    conn, market):
    uid, eid = market
    t = today(acct_settings)
    conn.execute(
        "INSERT INTO entry_dates (id, entry_id, user_id, starts_on, ends_on, origin, web_url) "
        "VALUES (%s, %s, %s, %s, %s, 'web', %s)",
        (db.new_id(), eid, uid, t + timedelta(days=3), t + timedelta(days=30),
         "https://markt.example/info?a=1&b=2"))
    conn.commit()
    html = acct_client.get(f"/entries/{eid}", headers=LEON).text
    assert "From the web" in html
    assert 'href="https://markt.example/info?a=1&amp;b=2"' in html
    assert "markt.example</a>" in html and 'rel="noopener noreferrer nofollow"' in html
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (uid,))
    conn.commit()
    assert "Aus dem Web" in acct_client.get(f"/entries/{eid}", headers=LEON).text
    # the owner changing the range makes it theirs: the web note goes
    [row] = dates.for_entry(conn, uid, eid)
    assert dates.update(conn, uid, eid, row["id"], dates.Span(t + timedelta(days=4),
                                                              t + timedelta(days=30)))
    conn.commit()
    html = acct_client.get(f"/entries/{eid}", headers=LEON).text
    assert "Aus dem Web" not in html and "markt.example</a>" not in html
