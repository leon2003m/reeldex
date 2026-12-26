"""Merging entries: everything moves, collisions never lose the owner's work, refusals change
nothing, and a re-run of a video that extracts an old name lands on the kept entry."""

import uuid
from datetime import UTC, datetime

import pytest
from psycopg.types.json import Jsonb
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import removal
from reeldex.db import get_or_create_user, new_id
from reeldex.merge import MergeError, merge_entries

pytestmark = pytest.mark.portable


def add_entry(conn, uid, key, payload=None, type_="place", confidence=0.5):
    eid = new_id()
    payload = payload if payload is not None else {"title": key, "summary": f"about {key}"}
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload, confidence) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        (eid, uid, type_, key, Jsonb(payload), confidence),
    )
    conn.commit()
    return eid


def add_evidence(conn, uid, eid, sid):
    conn.execute("INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s,%s,%s,%s)",
                 (new_id(), uid, eid, sid))  # fmt: skip
    conn.commit()


def add_image(conn, uid, eid):
    iid = new_id()
    conn.execute(
        "INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
        "VALUES (%s,%s,%s,%s,8,8)", (iid, uid, eid, uuid.uuid4().hex))  # fmt: skip
    conn.commit()
    return iid


def add_date(conn, uid, eid, day="2026-12-01", origin="extracted", key="same"):
    did = new_id()
    conn.execute(
        "INSERT INTO entry_dates (id, user_id, entry_id, starts_on, ends_on, origin, "
        "extracted_key) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (did, uid, eid, day, day, origin, key),
    )
    conn.commit()
    return did


def add_note(conn, uid, eid, body):
    conn.execute("INSERT INTO entry_notes (user_id, entry_id, body) VALUES (%s,%s,%s)",
                 (uid, eid, body))  # fmt: skip
    conn.commit()


def rows(conn, sql, *args):
    conn.rollback()
    return conn.execute(sql, args).fetchall()


def snapshot(conn):
    return {t: rows(conn, f"SELECT * FROM {t} ORDER BY 1, 2")  # noqa: S608
            for t in ("entries", "evidence", "entry_images", "entry_dates", "entry_notes",
                      "entry_aliases", "removed_entries")}  # fmt: skip


@pytest.fixture
def two(conn, settings):
    """Source A found "Tollwood World", source B found "Tollwood Winterfestival"."""
    a = make_source(conn, settings, key="aaaaaaaaaaa")
    b = make_source(conn, settings, key="bbbbbbbbbbb")
    uid = a["user_id"]
    keep = add_entry(conn, uid, "tollwood world")
    gone = add_entry(conn, uid, "tollwood winterfestival")
    add_evidence(conn, uid, keep, a["id"])
    add_evidence(conn, uid, gone, b["id"])
    return {"uid": uid, "a": a, "b": b, "keep": keep, "gone": gone}


def test_everything_moves_and_aliases_are_recorded(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    img = add_image(conn, uid, gone)
    add_date(conn, uid, gone, day="2026-12-05", key="x")
    add_note(conn, uid, gone, "my words")
    conn.execute("INSERT INTO entry_auto_photos (entry_id, user_id, state, token, width, height, "
                 "source) VALUES (%s,%s,'set',%s,8,8,'wikidata')",
                 (gone, uid, uuid.uuid4().hex))  # fmt: skip
    conn.execute("INSERT INTO entry_aliases (user_id, type, natural_key, entry_id) "
                 "VALUES (%s,'place','older name',%s)", (uid, gone))  # fmt: skip
    conn.execute("UPDATE entries SET cover_image_id = %s WHERE id = %s", (img, gone))
    conn.execute("UPDATE entries SET payload = %s, confidence = 0.9 WHERE id = %s",
                 (Jsonb({"title": "Tollwood Winter", "summary": "x", "city": "Munich",
                         "highlights": ["Markt"]}), gone))  # fmt: skip
    conn.commit()
    merge_entries(conn, settings, uid, keep, [gone])

    assert [r["id"] for r in rows(conn, "SELECT id FROM entries")] == [keep]
    assert len(rows(conn, "SELECT 1 FROM evidence WHERE entry_id = %s", keep)) == 2
    assert [r["id"] for r in rows(conn, "SELECT id FROM entry_images WHERE entry_id = %s", keep)
            ] == [img]
    assert len(rows(conn, "SELECT 1 FROM entry_dates WHERE entry_id = %s", keep)) == 1
    assert rows(conn, "SELECT body FROM entry_notes WHERE entry_id = %s", keep)[0]["body"] == (
        "my words")
    assert len(rows(conn, "SELECT 1 FROM entry_auto_photos WHERE entry_id = %s", keep)) == 1
    e = rows(conn, "SELECT * FROM entries WHERE id = %s", keep)[0]
    assert e["cover_image_id"] == img and e["confidence"] == 0.9
    assert e["payload"]["title"] == "tollwood world" and e["payload"]["city"] == "Munich"
    assert e["payload"]["highlights"] == ["Markt"]
    assert {r["natural_key"] for r in rows(conn, "SELECT natural_key FROM entry_aliases")} == {
        "tollwood winterfestival", "older name"}
    assert rows(conn, "SELECT 1 FROM removed_entries") == []


def test_embedding_is_recomputed_from_merged_payload(conn, settings, two, fake_services):
    conn.execute("UPDATE entries SET payload = %s WHERE id = %s",
                 (Jsonb({"title": "Tollwood Winter", "summary": "s", "city": "Munich"}),
                  two["gone"]))  # fmt: skip
    conn.commit()
    merge_entries(conn, settings, two["uid"], two["keep"], [two["gone"]])
    assert any("Munich" in t for call in fake_services.embed_calls for t in call)
    assert rows(conn, "SELECT embedding IS NOT NULL AS h FROM entries")[0]["h"]


def test_exact_location_replaces_city_one(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    conn.execute("UPDATE entries SET lat=48.1, lon=11.5, geo_source='photon', "
                 "geo_confidence='city' WHERE id = %s", (keep,))  # fmt: skip
    conn.execute("UPDATE entries SET lat=48.13, lon=11.55, geo_source='photon', "
                 "geo_confidence='exact', geo_label='Theresienwiese' WHERE id = %s",
                 (gone,))  # fmt: skip
    conn.commit()
    merge_entries(conn, settings, uid, keep, [gone])
    e = rows(conn, "SELECT * FROM entries WHERE id = %s", keep)[0]
    assert (e["lat"], e["geo_confidence"], e["geo_label"]) == (48.13, "exact", "Theresienwiese")


def test_manual_location_of_kept_wins(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    conn.execute("UPDATE entries SET lat=1, lon=2, geo_source='manual' WHERE id = %s", (keep,))
    conn.execute("UPDATE entries SET lat=48.13, lon=11.55, geo_source='photon', "
                 "geo_confidence='exact' WHERE id = %s", (gone,))  # fmt: skip
    conn.commit()
    merge_entries(conn, settings, uid, keep, [gone])
    assert rows(conn, "SELECT lat FROM entries")[0]["lat"] == 1


def test_manual_location_of_merged_wins_over_automatic(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    pinned = add_entry(conn, uid, "tollwood pinned")
    for eid, lat, source in ((keep, 48.1, "photon"), (gone, 48.2, "photon"),
                             (pinned, 48.3, "manual")):
        conn.execute("UPDATE entries SET lat = %s, lon = 11.5, geo_source = %s, "
                     "geo_confidence = 'exact' WHERE id = %s", (lat, source, eid))  # fmt: skip
    conn.commit()
    merge_entries(conn, settings, uid, keep, [gone, pinned])
    e = rows(conn, "SELECT lat, geo_source FROM entries")[0]
    assert (e["lat"], e["geo_source"]) == (48.3, "manual")


def test_owner_note_and_manual_date_survive_collisions(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    add_note(conn, uid, keep, "kept note")
    add_note(conn, uid, gone, "merged note")
    add_date(conn, uid, keep, key="same", origin="extracted")
    manual = add_date(conn, uid, gone, key="same", origin="manual")
    add_date(conn, uid, keep, day="2026-12-09", key="dup", origin="extracted")
    add_date(conn, uid, gone, day="2026-12-09", key="dup", origin="extracted")
    merge_entries(conn, settings, uid, keep, [gone])
    body = rows(conn, "SELECT body FROM entry_notes")[0]["body"]
    assert "kept note" in body and "merged note" in body
    d = rows(conn, "SELECT id, origin, extracted_key FROM entry_dates ORDER BY starts_on")
    assert len(d) == 2 and d[0]["id"] == manual and d[0]["origin"] == "manual"
    assert d[1]["extracted_key"] == "dup"  # the identical extracted one collapsed


def test_an_owner_removed_day_of_the_merged_entry_stays_removed(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    kept_row = add_date(conn, uid, keep, key="same", origin="extracted")
    tomb = add_date(conn, uid, gone, key="same", origin="extracted")
    conn.execute("UPDATE entry_dates SET dismissed_at = now() WHERE id = %s", (tomb,))
    conn.commit()
    merge_entries(conn, settings, uid, keep, [gone])
    d = rows(conn, "SELECT id, entry_id, dismissed_at FROM entry_dates")
    assert len(d) == 1 and d[0]["id"] == kept_row and d[0]["entry_id"] == keep
    assert d[0]["dismissed_at"] is not None


def test_a_web_dismissal_of_the_merged_entry_keeps_its_origin(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    kept_row = add_date(conn, uid, keep, key="same", origin="extracted")
    tomb = add_date(conn, uid, gone, key="same", origin="extracted")
    conn.execute("UPDATE entry_dates SET dismissed_at = now(), dismissed_by = 'web' "
                 "WHERE id = %s", (tomb,))
    conn.commit()
    merge_entries(conn, settings, uid, keep, [gone])
    d = rows(conn, "SELECT id, dismissed_at, dismissed_by FROM entry_dates")
    assert len(d) == 1 and d[0]["id"] == kept_row
    assert d[0]["dismissed_at"] is not None and d[0]["dismissed_by"] == "web"


def test_both_manual_dates_are_kept(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    add_date(conn, uid, keep, key="same", origin="manual")
    add_date(conn, uid, gone, key="same", origin="manual")
    merge_entries(conn, settings, uid, keep, [gone])
    assert len(rows(conn, "SELECT 1 FROM entry_dates")) == 2


def test_notes_too_long_to_combine_are_refused(conn, settings, two):
    uid = two["uid"]
    add_note(conn, uid, two["keep"], "a" * 1500)
    add_note(conn, uid, two["gone"], "b" * 1500)
    before = snapshot(conn)
    with pytest.raises(MergeError):
        merge_entries(conn, settings, uid, two["keep"], [two["gone"]])
    assert snapshot(conn) == before


def test_refusals_change_nothing(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    other_type = add_entry(conn, uid, "ripgrep", type_="tool")
    eve = get_or_create_user(conn, "eve")
    foreign = add_entry(conn, eve, "tollwood eve")
    before = snapshot(conn)
    for kept, merged in ((keep, [uuid.uuid4()]), (keep, [keep, gone]), (keep, [other_type]),
                         (keep, [foreign]), (foreign, [gone]), (keep, [])):
        with pytest.raises(MergeError):
            merge_entries(conn, settings, uid, kept, merged)
    assert snapshot(conn) == before


def test_rerun_of_old_name_lands_on_kept_entry(conn, settings, two):
    merge_entries(conn, settings, two["uid"], two["keep"], [two["gone"]])
    extraction(conn, two["b"], [entry("place", "Tollwood Winterfestival", summary="Markt",
                                      confidence=0.95)])  # fmt: skip
    run_stage(conn, settings, two["b"], "upsert")
    es = rows(conn, "SELECT id, confidence FROM entries")
    assert [e["id"] for e in es] == [two["keep"]] and es[0]["confidence"] == 0.95
    assert len(rows(conn, "SELECT 1 FROM evidence WHERE entry_id = %s AND source_id = %s",
                    two["keep"], two["b"]["id"])) == 1  # fmt: skip


def test_deleting_kept_entry_blocks_alias_names_on_rerun(conn, settings, two):
    merge_entries(conn, settings, two["uid"], two["keep"], [two["gone"]])
    removal.remove_entries(conn, settings, two["uid"], [two["keep"]])
    assert {(r["source_id"], r["natural_key"]) for r in rows(
        conn, "SELECT source_id, natural_key FROM removed_entries")} == {
        (two["a"]["id"], "tollwood world"), (two["a"]["id"], "tollwood winterfestival"),
        (two["b"]["id"], "tollwood world"), (two["b"]["id"], "tollwood winterfestival")}
    extraction(conn, two["b"], [entry("place", "Tollwood Winterfestival")])
    run_stage(conn, settings, two["b"], "upsert")
    assert rows(conn, "SELECT 1 FROM entries") == []


def test_real_row_wins_over_alias(conn, settings, two):
    uid = two["uid"]
    merge_entries(conn, settings, uid, two["keep"], [two["gone"]])
    real = add_entry(conn, uid, "tollwood winterfestival")  # a real row with the aliased key
    extraction(conn, two["b"], [entry("place", "Tollwood Winterfestival")])
    run_stage(conn, settings, two["b"], "upsert")
    assert len(rows(conn, "SELECT 1 FROM evidence WHERE entry_id = %s", real)) == 1
    assert len(rows(conn, "SELECT 1 FROM evidence WHERE entry_id = %s", two["keep"])) == 1


def test_merge_keeps_collection_membership(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    both, only_gone = new_id(), new_id()
    for cid, name in ((both, "Both"), (only_gone, "Only gone")):
        conn.execute("INSERT INTO collections (id, user_id, name) VALUES (%s,%s,%s)",
                     (cid, uid, name))
    early, late = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC)
    for cid, eid, added in ((both, keep, late), (both, gone, early), (only_gone, gone, late)):
        conn.execute("INSERT INTO collection_entries (collection_id, entry_id, user_id, added_at) "
                     "VALUES (%s,%s,%s,%s)", (cid, eid, uid, added))
    conn.commit()
    merge_entries(conn, settings, uid, keep, [gone])
    got = rows(conn, "SELECT collection_id, entry_id, added_at FROM collection_entries")
    assert sorted((r["collection_id"], r["entry_id"], r["added_at"]) for r in got) == sorted(
        [(both, keep, early), (only_gone, keep, late)])


def add_website(conn, uid, eid, url=None, menu=None):
    conn.execute(
        "INSERT INTO entry_websites (entry_id, user_id, state, url, food) "
        "VALUES (%s,%s,%s,%s,%s)", (eid, uid, "set" if url else "none", url, False))
    if menu:
        conn.execute(
            "UPDATE entry_websites SET food = %s, menu_state = 'set', menu_url = %s, "
            "menu_kind = 'pdf', menu_text = %s, menu_pdf = %s WHERE entry_id = %s",
            (True, f"https://{menu}.example/m.pdf", menu, menu.encode(), eid))
    conn.commit()


def websites(conn):
    return [(r["entry_id"], r["url"], r["menu_text"], bytes(r["menu_pdf"] or b""))
            for r in rows(conn, "SELECT * FROM entry_websites")]


@pytest.mark.parametrize(("kept", "merged", "want"), [
    (None, {"url": "https://m.example", "menu": "old"}, ("https://m.example", "old")),
    ({"url": "https://k.example", "menu": "new"}, {"url": "https://m.example", "menu": "old"},
     ("https://k.example", "new")),
    ({"url": "https://k.example"}, {"menu": "old"}, ("https://k.example", "old")),
    ({}, {"url": "https://m.example"}, (None, None)),
])  # fmt: skip
def test_the_menu_copy_survives_a_merge(conn, settings, two, kept, merged, want):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    if kept is not None:
        add_website(conn, uid, keep, **kept)
    add_website(conn, uid, gone, **merged)
    merge_entries(conn, settings, uid, keep, [gone])
    url, menu = want
    assert websites(conn) == [(keep, url, menu, (menu or "").encode())]


def test_the_merged_row_with_a_menu_wins(conn, settings, two):
    uid, keep, gone = two["uid"], two["keep"], two["gone"]
    third = add_entry(conn, uid, "tollwood market")
    add_website(conn, uid, third, url="https://t.example")
    add_website(conn, uid, gone, menu="old")
    merge_entries(conn, settings, uid, keep, [third, gone])
    assert websites(conn) == [(keep, None, "old", b"old")]
