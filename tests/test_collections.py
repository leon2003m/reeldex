"""Collections: named lists of entries (data layer and web), the cover mosaic, account isolation."""

import re
import uuid

import pytest
from conftest import SAME
from psycopg.types.json import Jsonb

from reeldex import db
from reeldex.web import collection_store as cs

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}
EVE = {"X-Forwarded-User": "sub-eve", **SAME}
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def add_entry(conn, uid, title, frame=None):
    eid = db.new_id()
    payload = {"title": title, "name": title}
    if frame:
        payload["photo_frame_id"] = str(frame)
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'place', %s, %s)", (eid, uid, title.lower(), Jsonb(payload)))
    conn.commit()
    return eid


@pytest.fixture
def two(acct_users, conn):
    leon, eve = acct_users["leon"]["id"], acct_users["eve"]["id"]
    return leon, eve


def ids(rows):
    return [r["id"] for r in rows]


# ---- data layer ------------------------------------------------------------------------------


def test_create_rename_delete(conn, two):
    leon, _ = two
    cid = cs.create(conn, leon, "  Rome   trip ")
    assert cid
    assert [c["name"] for c in cs.list_collections(conn, leon)] == ["Rome trip"]
    assert cs.create(conn, leon, "rome TRIP") is None  # same name without regard to case
    assert cs.create(conn, leon, "   ") is None
    assert cs.rename(conn, leon, cid, "Rome 2026") == "ok"
    other = cs.create(conn, leon, "Dinners")
    assert cs.rename(conn, leon, other, "rome 2026") == "taken"
    assert cs.rename(conn, leon, cid, "") == "invalid"
    assert cs.rename(conn, leon, uuid.uuid4(), "x") == "missing"
    assert [c["name"] for c in cs.list_collections(conn, leon)] == ["Dinners", "Rome 2026"]
    assert cs.delete(conn, leon, cid)
    assert not cs.delete(conn, leon, cid)
    assert [c["name"] for c in cs.list_collections(conn, leon)] == ["Dinners"]


def test_add_remove_entries_and_counts(conn, two):
    leon, _ = two
    a, b = add_entry(conn, leon, "A"), add_entry(conn, leon, "B")
    c1, c2 = cs.create(conn, leon, "One"), cs.create(conn, leon, "Two")
    assert cs.add_entry(conn, leon, c1, a) and cs.add_entry(conn, leon, c1, a)  # twice: once
    assert cs.add_entry(conn, leon, c1, b) and cs.add_entry(conn, leon, c2, a)
    counts = {c["name"]: c["n"] for c in cs.list_collections(conn, leon)}
    assert counts == {"One": 2, "Two": 1}
    assert {c["name"]: c["member"] for c in cs.for_entry(conn, leon, a)} == \
        {"One": True, "Two": True}
    assert cs.remove_entry(conn, leon, c1, a)
    assert {c["name"]: bool(c["member"]) for c in cs.for_entry(conn, leon, a)} == \
        {"One": False, "Two": True}
    assert cs.set_for_entry(conn, leon, b, {c2})
    rows, total = cs.list_entries(conn, leon, c2, 10, 0)
    assert total == 2 and set(ids(rows)) == {a, b}
    assert cs.delete(conn, leon, c2)  # the entries stay
    assert conn.execute("SELECT count(*) AS n FROM entries WHERE user_id = %s",
                        (leon,)).fetchone()["n"] == 2


def test_cover_data_for_the_mosaic(conn, two):
    leon, _ = two
    cid = cs.create(conn, leon, "Mosaic")
    frames = [uuid.uuid4() for _ in range(5)]
    for i, f in enumerate(frames):
        cs.add_entry(conn, leon, cid, add_entry(conn, leon, f"E{i}", f))
    cs.add_entry(conn, leon, cid, add_entry(conn, leon, "No picture"))
    (c,) = cs.list_collections(conn, leon)
    assert c["n"] == 6 and len(c["covers"]) == 6
    assert sum(1 for p in c["covers"] if p["payload"].get("photo_frame_id")) == 5


def test_names_are_unique_per_user_only(conn, two):
    leon, eve = two
    assert cs.create(conn, leon, "Trip") and cs.create(conn, eve, "Trip")


# ---- cross-user isolation (data layer) --------------------------------------------------------


def test_cannot_touch_another_users_collection_or_entry(conn, two):
    leon, eve = two
    leon_entry, eve_entry = add_entry(conn, leon, "Mine"), add_entry(conn, eve, "Hers")
    leon_c, eve_c = cs.create(conn, leon, "Mine"), cs.create(conn, eve, "Hers")
    assert cs.add_entry(conn, leon, leon_c, leon_entry)
    assert not cs.add_entry(conn, leon, leon_c, eve_entry)  # someone else's entry
    assert not cs.add_entry(conn, leon, eve_c, leon_entry)  # someone else's collection
    assert not cs.add_entry(conn, eve, leon_c, eve_entry)
    assert not cs.remove_entry(conn, eve, leon_c, leon_entry)
    assert cs.get_collection(conn, eve, leon_c) is None
    assert cs.rename(conn, eve, leon_c, "Stolen") == "missing"
    assert not cs.delete(conn, eve, leon_c)
    assert not cs.set_for_entry(conn, leon, eve_entry, {leon_c})
    assert cs.set_for_entry(conn, leon, leon_entry, {leon_c, eve_c})  # foreign id ignored
    assert [c["name"] for c in cs.for_entry(conn, leon, leon_entry)] == ["Mine"]
    assert cs.list_entries(conn, eve, leon_c, 10, 0) == ([], 0)
    assert cs.cover_payloads(conn, eve, leon_c) == []
    assert [c["name"] for c in cs.list_collections(conn, eve)] == ["Hers"]
    assert cs.list_collections(conn, eve)[0]["n"] == 0
    assert cs.get_collection(conn, leon, leon_c)["name"] == "Mine"
    assert cs.get_collection(conn, leon, leon_c)["n"] == 1
    # the same name as another user's is not a clash and does not reach their collection
    assert cs.create_or_get(conn, eve, "Mine") not in (None, leon_c)


# ---- web --------------------------------------------------------------------------------------


def post(client, path, headers, **fields):
    from urllib.parse import urlencode

    body = urlencode([(k, v) for k, vs in fields.items()
                      for v in (vs if isinstance(vs, list) else [vs])])
    return client.post(path, content=body, headers={**headers, **FORM}, follow_redirects=False)


def test_web_crud_from_forms(acct_client, conn, two):
    leon, _ = two
    eid = add_entry(conn, leon, "Colosseum")
    r = post(acct_client, "/collections", LEON, name="Rome trip")
    assert r.status_code == 303
    cid = r.headers["location"].rsplit("/", 1)[1]
    assert "Rome trip" in acct_client.get("/collections", headers=LEON).text
    # entry page control: tick the new collection, and make another by name
    page = acct_client.get(f"/entries/{eid}", headers=LEON).text
    assert f'action="/entries/{eid}/collections"' in page and "Rome trip" in page
    assert "style=" not in page and "onclick" not in page
    r = post(acct_client, f"/entries/{eid}/collections", LEON, c=[cid], new="Dinners")
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#collections"
    assert {c["name"] for c in cs.for_entry(conn, leon, eid) if c["member"]} == \
        {"Rome trip", "Dinners"}
    html = acct_client.get(f"/collections/{cid}", headers=LEON).text
    assert "Colosseum" in html and f"/entries/{eid}" in html
    assert "1 entry" in acct_client.get("/collections", headers=LEON).text
    r = post(acct_client, f"/collections/{cid}/rename", LEON, name="Rome 2026")
    assert r.status_code == 303
    assert "Rome 2026" in acct_client.get(f"/collections/{cid}", headers=LEON).text
    # unticking everything removes the entry from all
    post(acct_client, f"/entries/{eid}/collections", LEON)
    assert not [c for c in cs.for_entry(conn, leon, eid) if c["member"]]
    assert post(acct_client, f"/collections/{cid}/delete", LEON).status_code == 303
    assert acct_client.get(f"/collections/{cid}", headers=LEON).status_code == 404


def test_web_mosaic_cover_uses_entry_pictures(acct_client, conn, two):
    leon, _ = two
    cid = cs.create(conn, leon, "Pics")
    frames = [uuid.uuid4() for _ in range(5)]
    for i, f in enumerate(frames):
        cs.add_entry(conn, leon, cid, add_entry(conn, leon, f"P{i}", f))
    html = acct_client.get("/collections", headers=LEON).text
    cover = re.search(r'<span class="coll-cover".*?</span>\s*<span class="coll-name"', html, re.S)
    assert cover and cover.group(0).count("<img ") == 4
    assert cover.group(0).count("/media/frame/") == 4
    # fewer than four: placeholders fill the rest
    c2 = cs.create(conn, leon, "Few")
    cs.add_entry(conn, leon, c2, add_entry(conn, leon, "Solo", uuid.uuid4()))
    html = acct_client.get("/collections", headers=LEON).text
    few = next(li for li in html.split("<li>") if ">Few<" in li)
    assert few.count("<img ") == 1 and few.count('class="ph"') == 3


def test_web_requires_same_origin(acct_client, conn, two):
    r = acct_client.post("/collections", content="name=X", headers={
        "X-Forwarded-User": "sub-leon", "Sec-Fetch-Site": "cross-site", **FORM})
    assert r.status_code == 403
    assert cs.list_collections(conn, two[0]) == []


def test_web_cross_user_isolation(acct_client, conn, two):
    leon, eve = two
    leon_c, eve_c = cs.create(conn, leon, "Leon list"), cs.create(conn, eve, "Eve list")
    leon_e, eve_e = add_entry(conn, leon, "Leon place"), add_entry(conn, eve, "Eve place")
    cs.add_entry(conn, eve, eve_c, eve_e)
    # eve cannot open, rename, delete or fill leon's collection
    assert acct_client.get(f"/collections/{leon_c}", headers=EVE).status_code == 404
    assert post(acct_client, f"/collections/{leon_c}/rename", EVE, name="x").status_code == 404
    assert post(acct_client, f"/collections/{leon_c}/delete", EVE).status_code == 404
    assert cs.get_collection(conn, leon, leon_c)["name"] == "Leon list"
    # leon cannot see eve's list on his pages, nor add eve's entry or use her collection
    assert "Eve list" not in acct_client.get("/collections", headers=LEON).text
    assert "Eve list" not in acct_client.get(f"/entries/{leon_e}", headers=LEON).text
    assert acct_client.get(f"/collections/{eve_c}", headers=LEON).status_code == 404
    assert post(acct_client, f"/entries/{eve_e}/collections", LEON, c=[leon_c]).status_code == 404
    assert cs.list_entries(conn, leon, leon_c, 10, 0) == ([], 0)
    post(acct_client, f"/entries/{leon_e}/collections", LEON, c=[eve_c])  # foreign id ignored
    assert [c["name"] for c in cs.for_entry(conn, leon, leon_e)] == ["Leon list"]
    assert not [c for c in cs.for_entry(conn, leon, leon_e) if c["member"]]
    assert ids(cs.list_entries(conn, eve, eve_c, 10, 0)[0]) == [eve_e]
