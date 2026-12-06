"""Owner-requested merges and permanent duplicate rejections through select mode."""

from urllib.parse import urlencode

import pytest
from conftest import SAME
from test_dedupe import add_place, shifted
from test_entry_merge import add_date, add_entry, add_evidence, add_note, rows, snapshot

from reeldex import db, dedupe

pytestmark = pytest.mark.portable
LEON = {"X-Forwarded-User": "sub-leon", **SAME}


def post(client, action, ids, keep=None, headers=LEON):
    form = [("id", str(i)) for i in ids]
    if keep is not None:
        form.append(("keep", str(keep)))
    return client.post(
        f"/entries/{action}",
        content=urlencode(form),
        headers={
            **headers,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )


@pytest.mark.parametrize("count", [2, 3])
def test_merge_moves_notes_dates_and_keys(acct_client, acct_users, conn, count):
    uid = acct_users["leon"]["id"]
    sid = acct_users["leon"]["sources"][0]["id"]
    ids = [add_entry(conn, uid, f"name {i}") for i in range(count)]
    for i, eid in enumerate(ids):
        add_evidence(conn, uid, eid, sid)
        add_note(conn, uid, eid, f"note {i}")
        add_date(conn, uid, eid, day=f"2026-12-0{i + 1}", key=str(i))
    # The kept entry need not be the first pick.
    keep = ids[-1]
    r = post(acct_client, "merge", ids, keep)
    assert r.status_code == 200 and r.json()["kept"] == str(keep)
    assert r.headers["cache-control"] == "no-store"
    assert {x["id"] for x in rows(conn, "SELECT id FROM entries")} == {keep}
    body = rows(conn, "SELECT body FROM entry_notes WHERE entry_id = %s", keep)[0]["body"]
    assert body.startswith(f"note {count - 1}")
    assert all(f"note {i}" in body for i in range(count))
    assert {
        str(x["starts_on"])
        for x in rows(conn, "SELECT starts_on FROM entry_dates WHERE entry_id = %s", keep)
    } == {f"2026-12-0{i + 1}" for i in range(count)}
    assert len(rows(conn, "SELECT 1 FROM evidence WHERE entry_id = %s", keep)) == count
    assert {
        (x["natural_key"], x["entry_id"]) for x in rows(conn, "SELECT * FROM entry_aliases")
    } == {(f"name {i}", keep) for i in range(count - 1)}
    assert {(x["kind"], x["target"]) for x in rows(conn, "SELECT * FROM purge_items")} == {
        ("vault_note_kept", str(eid)) for eid in ids[:-1]
    }


@pytest.mark.parametrize(
    "case",
    [
        "outside",
        "invalid",
        "missing-keep",
        "types",
        "foreign",
        "foreign-keep",
        "missing",
        "notes",
        "one",
        "empty",
    ],
)
def test_merge_refusals_change_nothing(acct_client, acct_users, conn, case):
    uid = acct_users["leon"]["id"]
    a = add_entry(conn, uid, "a")
    b = add_entry(conn, uid, "b")
    ids, keep = [a, b], a
    if case == "outside":
        keep = add_entry(conn, uid, "outside")
    elif case == "invalid":
        keep = "invalid"
    elif case == "missing-keep":
        keep = None
    elif case == "types":
        conn.execute("UPDATE entries SET type = 'tool' WHERE id = %s", (b,))
        conn.commit()
    elif case in ("foreign", "foreign-keep"):
        foreign = add_entry(conn, acct_users["eve"]["id"], "eve")
        ids.append(foreign)
        if case == "foreign-keep":
            keep = foreign
    elif case == "missing":
        ids.append(db.new_id())
    elif case == "notes":
        add_note(conn, uid, a, "a" * 1500)
        add_note(conn, uid, b, "b" * 1500)
    elif case == "one":
        ids = [a]
    elif case == "empty":
        ids = []
    before = snapshot(conn)
    r = post(acct_client, "merge", ids, keep)
    assert r.status_code == 400 and r.json()["error"]
    if case in ("foreign", "foreign-keep", "missing"):
        assert r.json()["error"] == "One or more entries were not found."
    assert snapshot(conn) == before
    assert rows(conn, "SELECT 1 FROM purge_items") == []


def test_keep_apart_prevents_dedupe(acct_client, acct_users, conn, settings):
    uid = acct_users["leon"]["id"]
    a = add_place(conn, uid, "Kelmoor Christmas Market", shifted(20))
    b = add_place(conn, uid, "Kelmoor Christkindlmarkt")
    r = post(acct_client, "keep-apart", [a, b])
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert r.headers["cache-control"] == "no-store"
    pair = rows(conn, "SELECT * FROM entry_pair_checks")[0]
    assert {pair["entry_a"], pair["entry_b"]} == {a, b} and pair["decision"] == "rejected"
    assert dedupe.run_user(conn, settings, uid)["merged"] == 0
    assert {x["id"] for x in rows(conn, "SELECT id FROM entries")} == {a, b}


@pytest.mark.parametrize("decision", ["undecided", "rejected"])
def test_manual_merge_overrides_pair_decision(acct_client, acct_users, conn, decision):
    uid = acct_users["leon"]["id"]
    a, b = sorted([add_entry(conn, uid, "a"), add_entry(conn, uid, "b")], key=str)
    conn.execute(
        "INSERT INTO entry_pair_checks (user_id, entry_a, entry_b, decision) VALUES (%s,%s,%s,%s)",
        (uid, a, b, decision),
    )
    conn.commit()
    assert post(acct_client, "merge", [a, b], a).status_code == 200
    assert rows(conn, "SELECT 1 FROM entry_pair_checks") == []
    assert [x["id"] for x in rows(conn, "SELECT id FROM entries")] == [a]


@pytest.mark.parametrize("case", ["empty", "one", "three", "foreign", "missing"])
def test_keep_apart_invalid_picks(acct_client, acct_users, conn, case):
    uid = acct_users["leon"]["id"]
    a, b = add_entry(conn, uid, "a"), add_entry(conn, uid, "b")
    ids = {
        "empty": [],
        "one": [a],
        "three": [a, b, add_entry(conn, uid, "c")],
        "foreign": [a, add_entry(conn, acct_users["eve"]["id"], "eve")],
        "missing": [a, db.new_id()],
    }[case]
    before = snapshot(conn)
    assert post(acct_client, "keep-apart", ids).status_code == 400
    assert snapshot(conn) == before
    assert rows(conn, "SELECT 1 FROM entry_pair_checks") == []


def test_list_renders_merge_controls_and_types(acct_client, acct_users, conn):
    add_entry(conn, acct_users["leon"]["id"], "some entry")
    text = acct_client.get("/entries", headers=LEON).text
    for attr in (
        "data-select-merge",
        "data-merge-choices",
        'data-entry-type="place"',
        'data-merge-url="/entries/merge"',
    ):
        assert attr in text


def test_dates_list_renders_merge_controls(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    eid = add_entry(conn, uid, "market")
    # Two date ranges give two rows; both carry the same pick id so select mode ticks them together.
    add_date(conn, uid, eid, day="2099-12-01", key="a")
    add_date(conn, uid, eid, day="2099-12-08", key="b")
    text = acct_client.get("/dates", headers=LEON).text
    assert text.count(f'data-pick="{eid}"') == 2
    for attr in (
        "data-select-toggle",
        "data-select-merge",
        "data-merge-choices",
        'data-merge-url="/entries/merge"',
        'data-after-url="/dates"',
    ):
        assert attr in text


def test_merge_errors_are_translated(acct_client, acct_users, conn):
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (acct_users["leon"]["id"],))
    conn.commit()
    r = post(acct_client, "merge", [])
    assert r.status_code == 400
    assert r.json()["error"] == "Wähle mindestens zwei Einträge zum Zusammenführen aus."
