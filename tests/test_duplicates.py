"""Duplicate review: which pairs are candidates, the page, merge and "not the same"."""

from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from conftest import SAME
from test_dedupe import add_place
from test_entry_merge import add_date, add_entry, add_evidence, add_note, rows
from test_similar import embed_at, vec

from reeldex import dedupe, duplicates, geocode, worker
from reeldex.db import get_or_create_user, new_id
from reeldex.merge import merge_entries
from reeldex.web import queries

pytestmark = pytest.mark.portable
LEON = {"X-Forwarded-User": "sub-leon", **SAME}


def add(conn, uid, key, title=None, type_="tool", at=None):
    eid = add_entry(conn, uid, key, {"title": title or key, "name": title or key}, type_)
    if at is not None:
        embed_at(conn, eid, vec(*at))
    return eid


def pairs(conn, uid):
    conn.rollback()
    return {frozenset(p) for p in duplicates.open_pairs(conn, uid)}


def post(client, action, ids, keep=None):
    form = [("id", str(i)) for i in ids] + ([("keep", str(keep))] if keep else [])
    return client.post(f"/duplicates/{action}", content=urlencode(form), follow_redirects=False,
                       headers={**LEON, "Content-Type": "application/x-www-form-urlencoded"})


def test_candidates_by_vector_and_name_same_type_and_user(conn, settings):
    uid, other = get_or_create_user(conn, "u"), get_or_create_user(conn, "v")
    a = add(conn, uid, "a", "Alpha", at=(0.0,))
    b = add(conn, uid, "b", "Bravo", at=(0.03,))
    add(conn, uid, "c", "Charlie", at=(0.3, 2))  # related, not the same
    add(conn, uid, "d", "Delta", "idea", at=(0.0,))  # another type
    add(conn, other, "e", "Alpha", at=(0.0,))  # another user
    n1 = add(conn, uid, "n1", "Kelmoor Sourdough Bread", "recipe")
    n2 = add(conn, uid, "n2", "kelmoor sour-dough bread!", "recipe")
    n3 = add(conn, uid, "n3", "Kelmoor Sourdough Breads", "recipe")
    add(conn, uid, "v1", "Widget 3.13", at=(0.5, 5))
    add(conn, uid, "v2", "Widget 3.14", at=(0.5, 5))  # other numbers: another thing
    assert duplicates.scan(conn, settings) == 10
    assert pairs(conn, uid) == {frozenset(p) for p in ((a, b), (n1, n2), (n1, n3), (n2, n3))}
    assert pairs(conn, other) == set()
    assert duplicates.count(conn, uid) == 4 and duplicates.partner(conn, uid, a) == b
    assert duplicates.scan(conn, settings) == 0  # nothing changed


def test_places_far_apart_are_no_candidates(conn, settings):
    uid = get_or_create_user(conn, "u")
    ids = [add(conn, uid, k, "Kelmoor Corner Bakery", "place") for k in ("a", "b", "c")]
    for eid, lat in zip(ids, (48.1, 48.1001, 52.5), strict=True):
        conn.execute("UPDATE entries SET lat = %s, lon = 11.5, geo_confidence = 'exact', "
                     "geo_source = 'photon' WHERE id = %s", (lat, eid))
    conn.commit()
    duplicates.scan(conn, settings)
    assert pairs(conn, uid) == {frozenset(ids[:2])}


def test_changed_entry_is_compared_again(conn, settings):
    uid = get_or_create_user(conn, "u")
    a, b = add(conn, uid, "a", "Alpha", at=(0.0,)), add(conn, uid, "b", "Bravo", at=(0.02,))
    duplicates.scan(conn, settings)
    assert pairs(conn, uid) == {frozenset((a, b))}
    embed_at(conn, b, vec(0.6))
    conn.execute("UPDATE entries SET updated_at = now() + interval '1 second' WHERE id = %s", (b,))
    conn.commit()
    assert duplicates.scan(conn, settings) == 1
    assert pairs(conn, uid) == set()


def test_decisions(conn, settings):
    uid = get_or_create_user(conn, "u")
    a, b, c, d = (add(conn, uid, k, "Kelmoor Night Market", "place") for k in "abcd")
    duplicates.scan(conn, settings)
    assert len(pairs(conn, uid)) == 6
    assert dedupe.reject_pair(conn, uid, b, a)
    dedupe._record(conn, uid, c, d, "different", "test", "s")
    conn.execute("DELETE FROM duplicate_candidates")
    dedupe._record(conn, uid, a, c, "undecided", "test", "s")  # shown without a candidate row
    conn.commit()
    assert pairs(conn, uid) == {frozenset((a, c))}
    conn.execute("UPDATE entries SET dup_scanned_at = NULL")
    conn.commit()
    duplicates.scan(conn, settings)  # found again, but the decisions still hold
    assert len(pairs(conn, uid)) == 4
    assert not {frozenset((a, b)), frozenset((c, d))} & pairs(conn, uid)


def test_page_merge_and_reject(acct_client, acct_users, conn, acct_settings):
    uid = acct_users["leon"]["id"]
    plain = add(conn, uid, "a", "Kelmoor Tool Box")
    rich = add(conn, uid, "b", "Kelmoor Toolbox")
    add_evidence(conn, uid, rich, acct_users["leon"]["sources"][0]["id"])
    assert "/duplicates" not in acct_client.get("/entries", headers=LEON).text
    duplicates.scan(conn, acct_settings)
    assert 'href="/duplicates"' in acct_client.get("/entries", headers=LEON).text
    assert "Possible duplicate of Kelmoor Toolbox" in acct_client.get(
        f"/entries/{plain}", headers=LEON).text
    page = acct_client.get("/duplicates", headers=LEON).text
    assert f'value="{rich}" checked' in page and f'value="{plain}" checked' not in page
    add_note(conn, uid, plain, "mine")  # what the owner wrote wins over more videos
    page = acct_client.get("/duplicates", headers=LEON).text
    assert f'value="{plain}" checked' in page

    r = post(acct_client, "merge", [plain, rich], plain)
    assert r.status_code == 303
    assert r.headers["location"] == f"/duplicates?forget={plain}&forget={rich}"
    done = acct_client.get(r.headers["location"], headers=LEON).text
    assert f'data-forget="{plain} {rich}"' in done  # app.js passes this to the service worker
    assert "data-forget" not in acct_client.get("/duplicates", headers=LEON).text
    assert "data-forget" in acct_client.get("/static/app.js").text
    assert [x["id"] for x in rows(conn, "SELECT id FROM entries")] == [plain]
    assert rows(conn, "SELECT 1 FROM duplicate_candidates") == []

    other = add(conn, uid, "c", "Kelmoor Tool Box")
    duplicates.scan(conn, acct_settings)
    r = post(acct_client, "reject", [plain, other])
    assert r.status_code == 303 and r.headers["location"] == "/duplicates"
    assert rows(conn, "SELECT decision FROM entry_pair_checks")[0]["decision"] == "rejected"
    assert "No possible duplicates." in acct_client.get("/duplicates", headers=LEON).text


def test_routes_are_scoped_to_the_user(acct_client, acct_users, conn, acct_settings):
    eve = acct_users["eve"]["id"]
    a, b = add(conn, eve, "a", "Eve Secret Gadget"), add(conn, eve, "b", "Eve Secret Gadget")
    duplicates.scan(conn, acct_settings)
    assert "Gadget" not in acct_client.get("/duplicates", headers=LEON).text
    for action, keep in (("merge", a), ("reject", None)):
        r = post(acct_client, action, [a, b], keep)
        assert r.headers["location"] == "/duplicates?error=missing"
    assert len(rows(conn, "SELECT 1 FROM entries")) == 2
    assert rows(conn, "SELECT 1 FROM entry_pair_checks") == []
    assert "not found" in acct_client.get("/duplicates?error=missing", headers=LEON).text


def test_an_unreachable_model_does_not_slow_the_scan(conn, settings, monkeypatch):
    uid = get_or_create_user(conn, "u")
    add(conn, uid, "a", "Alpha")
    conn.commit()
    clock, ran = [0.0], []

    class Stop(Exception):
        pass

    def sleep(s):
        clock[0] += 1000
        if clock[0] > 3000:
            raise Stop

    def down(*args, **kwargs):
        ran.append(("dedupe", clock[0]))
        return {"merged": 0, "different": 0, "undecided": 0, "deferred": 1}

    real = duplicates.scan

    def scan(*args, **kwargs):
        done = real(*args, **kwargs)
        ran.append(("scan", done))
        return done

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(dedupe, "tick", down)
    monkeypatch.setattr(duplicates, "scan", scan)
    quiet = {"auto_photo_sweep": False, "recipe_translate_batch": 0, "geocode_retry": False,
             "dates_verify": False, "event_types": False, "homepage_sweep": False,
             "retention_sweep_interval_s": 1e9, "caldav_url": "", "dedupe_interval_s": 900.0}
    with pytest.raises(Stop):
        worker.run_worker(settings.model_copy(update=quiet))
    assert [t for n, t in ran if n == "dedupe"] == [1000.0]  # backs off for 5 intervals
    assert [n for t, n in ran if t == "scan"] == [1, 0, 0, 0]  # the normal pace


def test_a_rejection_of_a_merged_entry_moves_to_the_kept_one(conn, settings):
    uid = get_or_create_user(conn, "u")
    a, b, c = (add(conn, uid, k, "Kelmoor Night Market", "place") for k in "abc")
    assert dedupe.reject_pair(conn, uid, a, b)
    dedupe._record(conn, uid, a, c, "different", "test", "s")  # "rejected" wins over this
    conn.commit()
    merge_entries(conn, settings, uid, c, [b])
    got = rows(conn, "SELECT entry_a, entry_b, decision FROM entry_pair_checks")
    assert [({r["entry_a"], r["entry_b"]}, r["decision"]) for r in got] == [({a, c}, "rejected")]
    duplicates.scan(conn, settings)
    assert pairs(conn, uid) == set()


def test_the_dedupe_worker_keeps_a_carried_rejection_in_the_same_pass(conn, settings):
    uid = get_or_create_user(conn, "u")
    conn.commit()
    b = add_place(conn, uid, "Kelmoor Christmas Market")
    c = add_place(conn, uid, "Kelmoor Christkindlmarkt", geo_source="manual")  # c is kept
    a = add_place(conn, uid, "Kelmoor Weihnachtsmarkt")
    assert dedupe.reject_pair(conn, uid, a, b)
    assert dedupe.run_user(conn, settings, uid)["merged"] == 1
    assert {r["id"] for r in rows(conn, "SELECT id FROM entries")} == {a, c}


@pytest.mark.parametrize("change", ["edit", "move"])
def test_a_change_during_the_scan_is_scanned_again(conn, settings, monkeypatch, change):
    uid = get_or_create_user(conn, "u")
    a = add(conn, uid, "a", "Alpha", "place")
    real = duplicates._close_vectors

    def meanwhile(*args):
        if change == "edit":
            conn.execute("UPDATE entries SET updated_at = now() + interval '1 second'")
        else:
            assert geocode.set_manual(conn, uid, a, 48.1, 11.5, None)
        return real(*args)

    monkeypatch.setattr(duplicates, "_close_vectors", meanwhile)
    assert duplicates.scan(conn, settings) == 1
    monkeypatch.setattr(duplicates, "_close_vectors", real)
    assert duplicates.scan(conn, settings) == 1
    assert duplicates.scan(conn, settings) == 0


def test_a_moved_place_is_compared_again(conn, settings):
    uid = get_or_create_user(conn, "u")
    a, b, c = (add(conn, uid, k, "Kelmoor Corner Bakery", "place") for k in "abc")
    for eid in (a, b, c):
        assert geocode.set_manual(conn, uid, eid, 48.1, 11.5, None)
    dedupe._record(conn, uid, a, b, "undecided", "test", "s")
    conn.commit()
    duplicates.scan(conn, settings)
    assert len(pairs(conn, uid)) == 3
    assert geocode.set_manual(conn, uid, b, 52.5, 13.4, None)
    conn.commit()
    assert duplicates.scan(conn, settings) == 1
    assert pairs(conn, uid) == {frozenset((a, c))}
    assert geocode.clear_location(conn, uid, b)  # no position: the name counts again
    conn.commit()
    assert duplicates.scan(conn, settings) == 1
    assert len(pairs(conn, uid)) == 3


def test_geocoding_asks_for_a_new_scan(conn, settings, monkeypatch):
    uid = get_or_create_user(conn, "u")
    a = add(conn, uid, "a", "Alpha", "place")
    duplicates.scan(conn, settings)
    monkeypatch.setattr(geocode, "locate_entry", lambda *args: None)
    geocode.geocode_entries(conn, settings.model_copy(update={"geocoder": "photon"}), [a])
    conn.commit()
    assert duplicates.scan(conn, settings) == 1


def test_the_name_rule_does_not_depend_on_which_side_is_scanned(conn, settings):
    uid = get_or_create_user(conn, "u")
    base = "kelmoorsourdoughbreadbakery"
    a = add(conn, uid, "a", base, "recipe")
    for n in range(11):  # more near names than any top-n list holds
        add(conn, uid, f"x{n}", base + chr(ord("a") + n), "recipe")
    duplicates.scan(conn, settings)
    def every():
        conn.rollback()
        return set(duplicates.open_pairs(conn, uid, 100))  # more than one page

    before = every()
    assert len(before) == 66
    for eid in {e for p in before for e in p} - {a}:
        conn.execute("UPDATE entries SET dup_scanned_at = NULL WHERE id = %s", (eid,))
        conn.commit()
        duplicates.scan(conn, settings)
        assert every() == before
    assert duplicates._near_name("abcdbcdbcdxyz", "abcdbcdxyz") == duplicates._near_name(
        "abcdbcdxyz", "abcdbcdbcdxyz")


def test_a_pair_that_lost_an_entry_is_skipped(acct_client, acct_users, conn, acct_settings,
                                              monkeypatch):
    uid = acct_users["leon"]["id"]
    a = add(conn, uid, "a", "Kelmoor Tool Box")
    monkeypatch.setattr(duplicates, "open_pairs", lambda *args: [(a, new_id())])
    r = acct_client.get("/duplicates", headers=LEON)
    assert r.status_code == 200 and 'action="/duplicates/merge"' not in r.text


def test_entry_link_and_paging(acct_client, acct_users, conn, acct_settings, monkeypatch):
    uid = acct_users["leon"]["id"]
    a, b = add(conn, uid, "a", "Kelmoor Tool Box"), add(conn, uid, "b", "Kelmoor Tool Box")
    c, d = add(conn, uid, "c", "Garnok Night Lamp"), add(conn, uid, "d", "Garnok Night Lamp")
    for n, eid in enumerate((a, b, c, d)):  # SQLite may give equal timestamps
        conn.execute("UPDATE entries SET created_at = %s WHERE id = %s",
                     (datetime(2026, 1, 1 + n, tzinfo=UTC), eid))
    conn.commit()
    duplicates.scan(conn, acct_settings)
    monkeypatch.setattr(duplicates, "PAGE_SIZE", 1)
    first = acct_client.get("/duplicates", headers=LEON).text
    assert f'value="{c}"' in first and f'value="{a}"' not in first  # newest first
    assert 'href="/duplicates?page=2"' in first
    second = acct_client.get("/duplicates?page=2", headers=LEON).text
    assert f'value="{a}"' in second and 'href="/duplicates?page=1"' in second
    assert f'href="/duplicates?entry={a}"' in acct_client.get(f"/entries/{a}", headers=LEON).text
    only = acct_client.get(f"/duplicates?entry={a}", headers=LEON).text
    assert f'value="{b}"' in only and f'value="{c}"' not in only and f'value="{d}"' not in only
    assert "page=2" not in only
    eve = {"X-Forwarded-User": "sub-eve", **SAME}
    assert f'value="{a}"' not in acct_client.get(f"/duplicates?entry={a}", headers=eve).text


def test_a_rejection_during_the_scan_is_not_deleted(conn, settings, monkeypatch):
    uid = get_or_create_user(conn, "u")
    a, b = (add(conn, uid, k, "Kelmoor Corner Bakery", "place") for k in "ab")
    dedupe._record(conn, uid, a, b, "undecided", "test", "s")
    conn.commit()

    def reject_then_far(x, y):  # the owner's click between the SELECT and the DELETE
        assert dedupe.reject_pair(conn, uid, a, b)
        return True

    monkeypatch.setattr(duplicates, "_may_be_one", lambda x, y: False)
    monkeypatch.setattr(duplicates, "_far", reject_then_far)
    duplicates.scan(conn, settings)
    got = rows(conn, "SELECT decision FROM entry_pair_checks")
    assert [r["decision"] for r in got] == ["rejected"]


def test_an_entry_deleted_during_the_scan_is_skipped(conn, settings, monkeypatch):
    uid = get_or_create_user(conn, "u")
    a, b, c = (add(conn, uid, k, "Kelmoor Night Market", "place") for k in "abc")
    real = duplicates._close_vectors

    def meanwhile(*args):  # after the entries were read
        conn.execute("DELETE FROM entries WHERE id = %s", (b,))
        conn.commit()
        return real(*args)

    monkeypatch.setattr(duplicates, "_close_vectors", meanwhile)
    assert duplicates.scan(conn, settings) == 3
    assert pairs(conn, uid) == {frozenset((a, c))}


def test_only_manual_dates_count_as_owner_input(conn):
    uid = get_or_create_user(conn, "u")
    a, b, c = (add(conn, uid, k, type_="place") for k in "abc")
    for eid, origin in ((a, "extracted"), (b, "web"), (c, "manual")):
        add_date(conn, uid, eid, origin=origin)
    got = duplicates.facts(conn, uid, [a, b, c])
    assert [got[i]["owner"] for i in (a, b, c)] == [0, 0, 1]


def test_similar_entries_stop_early_without_an_embedding(conn, monkeypatch):
    uid = get_or_create_user(conn, "u")
    a = add(conn, uid, "a", "Alpha")
    add(conn, uid, "b", "Bravo", at=(0.0,))
    seen, real = [], conn.execute

    def execute(sql, *args):
        seen.append(sql)
        return real(sql, *args)

    monkeypatch.setattr(conn, "execute", execute)
    assert queries.similar_entries(conn, uid, a, 1.0) == []
    assert len(seen) == 1  # only the look at the own embedding


def test_only_full_pages_count_the_duplicates(acct_client, acct_users, conn, monkeypatch):
    a = add(conn, acct_users["leon"]["id"], "a", "Alpha")
    calls = []
    monkeypatch.setattr(duplicates, "count", lambda *args: calls.append(1) or 0)
    assert acct_client.get("/entries/fragment", headers=LEON).status_code == 200
    assert calls == []
    for url in ("/entries", f"/entries/{a}"):
        assert acct_client.get(url, headers=LEON).status_code == 200
    assert len(calls) == 2
