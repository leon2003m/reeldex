"""Owner edits on an entry: the main image (cover) and typed notes (entry page and source page)."""

import re

import pytest
from conftest import SAME
from psycopg.types.json import Jsonb
from test_avatar import png_bytes
from test_entry_images import EVE, LEON, rows_of, upload, web  # noqa: F401  (fixture)
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import db
from reeldex.web import queries

pytestmark = pytest.mark.portable


def cover_of(conn, eid):
    conn.rollback()
    return conn.execute("SELECT cover_image_id FROM entries WHERE id = %s", (eid,)).fetchone()[
        "cover_image_id"]


def set_cover(client, eid, image_id, who=LEON, accept="application/json"):
    return client.post(f"/entries/{eid}/images/{image_id}/cover",
                       headers={**who, **SAME, "Accept": accept}, follow_redirects=False)


def reset_cover(client, eid, who=LEON, accept="application/json"):
    return client.post(f"/entries/{eid}/cover/reset",
                       headers={**who, **SAME, "Accept": accept}, follow_redirects=False)


@pytest.fixture
def two_photos(web, conn):  # noqa: F811
    client, ids, users = web
    eid = ids["leon_place"]
    for _ in range(2):
        assert upload(client, eid, png_bytes()).status_code == 200
    a, b = (r["id"] for r in rows_of(conn, eid))
    return client, ids, users, eid, a, b


# ---- A: cover -------------------------------------------------------------------------------


def test_set_and_reset_cover_changes_hero_and_lists(two_photos, conn):
    client, ids, users, eid, a, b = two_photos
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert "Set as main image" in page and 'class="hero' in page
    assert f'<img class="hero" src="/media/entry-image/{b}/1600"' not in page
    r = set_cover(client, eid, b)
    assert r.status_code == 200 and r.json() == {"ok": True, "cover": str(b)}
    assert cover_of(conn, eid) == b
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert f'<img class="hero" src="/media/entry-image/{b}/1600"' in page
    assert "Use the automatic image" in page and page.count("Main image") >= 1
    # lists, search results and the map data show the cover (400 px file)
    assert f"/media/entry-image/{b}/400" in client.get("/entries", headers=LEON).text
    assert f"/media/entry-image/{b}/400" in client.get(
        "/entries/fragment", headers=LEON).text
    r = reset_cover(client, eid)
    assert r.status_code == 200 and cover_of(conn, eid) is None
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert "Use the automatic image" not in page


def test_cover_in_map_popup_data(two_photos, conn):
    client, ids, users, eid, a, b = two_photos
    conn.execute("UPDATE entries SET lat = 48.1, lon = 11.5, geo_confidence = 'exact' "
                 "WHERE id = %s", (eid,))
    conn.commit()
    assert set_cover(client, eid, a).status_code == 200
    assert f"/media/entry-image/{a}/400" in client.get("/map/places.json", headers=LEON).text


def test_plain_form_post_redirects_back_to_the_photos(two_photos):
    client, ids, users, eid, a, b = two_photos
    r = set_cover(client, eid, a, accept="text/html")
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#photos"
    r = reset_cover(client, eid, accept="text/html")
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#photos"


def test_cover_refuses_another_users_image_and_another_entrys_image(web, two_photos, conn):  # noqa: F811
    client, ids, users, eid, a, b = two_photos
    # eve's own photo on eve's entry
    assert upload(client, ids["eve_tool"], png_bytes(), who=EVE).status_code == 200
    (eve_img,) = (r["id"] for r in rows_of(conn, ids["eve_tool"]))
    # leon's photo on another of leon's entries
    assert upload(client, ids["leon_tool"], png_bytes()).status_code == 200
    (other,) = (r["id"] for r in rows_of(conn, ids["leon_tool"]))
    # 1. another user's image on my entry
    assert set_cover(client, eid, eve_img).status_code == 404
    # 2. an image of another entry of mine
    assert set_cover(client, eid, other).status_code == 404
    # 3. my image on someone else's entry
    assert set_cover(client, ids["eve_tool"], a).status_code == 404
    # 4. eve cannot use leon's image on her entry, nor touch leon's entry
    assert set_cover(client, ids["eve_tool"], other, who=EVE).status_code == 404
    assert set_cover(client, eid, a, who=EVE).status_code == 404
    assert reset_cover(client, eid, who=EVE).status_code == 404
    assert cover_of(conn, eid) == a and cover_of(conn, ids["eve_tool"]) == eve_img
    # nonexistent image
    assert set_cover(client, eid, db.new_id()).status_code == 404


def test_cover_routes_check_the_origin(two_photos, conn):
    client, ids, users, eid, a, b = two_photos
    for path in (f"/entries/{eid}/images/{a}/cover", f"/entries/{eid}/cover/reset"):
        r = client.post(path, headers={**LEON, "Origin": "https://evil.example"},
                        follow_redirects=False)
        assert r.status_code == 403
    assert cover_of(conn, eid) == a


def test_deleting_the_cover_photo_promotes_the_oldest_remaining(two_photos, conn):
    client, ids, users, eid, a, b = two_photos
    c = upload(client, eid, png_bytes()).json()["image"]["id"]
    assert set_cover(client, eid, a).status_code == 200
    r = client.post(f"/entries/{eid}/images/{a}/delete", headers={**LEON, **SAME},
                    follow_redirects=False)
    assert r.status_code == 303
    assert cover_of(conn, eid) == b
    r = client.post(f"/entries/{eid}/images/{b}/delete", headers={**LEON, **SAME})
    assert r.status_code == 200 and str(cover_of(conn, eid)) == c
    client.post(f"/entries/{eid}/images/{c}/delete", headers={**LEON, **SAME})
    assert cover_of(conn, eid) is None
    assert client.get(f"/entries/{eid}", headers=LEON).status_code == 200


def test_cover_survives_reprocessing(web, acct_settings, conn):  # noqa: F811
    client, ids, users = web
    src = make_source(conn, acct_settings)
    extraction(conn, src, [entry("tool", "ripgrep")])
    run_stage(conn, acct_settings, src, "upsert")
    eid = conn.execute("SELECT id FROM entries WHERE natural_key = 'ripgrep' AND user_id = %s",
                       (src["user_id"],)).fetchone()["id"]
    img = db.new_id()
    conn.execute("INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                 "VALUES (%s, %s, %s, %s, 4, 4)", (img, src["user_id"], eid, "c" * 32))
    conn.execute("UPDATE entries SET cover_image_id = %s WHERE id = %s", (img, eid))
    conn.commit()
    # the source is processed again, the entry is extracted again (payload merge) ...
    extraction(conn, src, [entry("tool", "ripgrep")])
    run_stage(conn, acct_settings, src, "upsert")
    assert cover_of(conn, eid) == img
    # ... and once more with nothing extracted: the entry stays (it has photos), cover too
    extraction(conn, src, [])
    run_stage(conn, acct_settings, src, "upsert")
    assert cover_of(conn, eid) == img


def test_queries_fold_the_cover_in_but_never_store_it(two_photos, conn):
    client, ids, users, eid, a, b = two_photos
    set_cover(client, eid, a)
    conn.rollback()
    uid = users["leon"]["id"]
    got = queries.get_entry(conn, uid, eid)
    assert got["payload"]["_cover"] == str(a)
    raw = conn.execute("SELECT payload FROM entries WHERE id = %s", (eid,)).fetchone()["payload"]
    assert "_cover" not in raw
    assert re.search(r"/media/entry-image/", client.get(f"/entries/{eid}", headers=LEON).text)


# ---- B: notes -------------------------------------------------------------------------------


def post_note(client, path, body, who=LEON):
    return client.post(path, data={"body": body}, headers={**who, **SAME}, follow_redirects=False)


def entry_note(conn, eid):
    conn.rollback()
    row = conn.execute("SELECT body FROM entry_notes WHERE entry_id = %s", (eid,)).fetchone()
    return row["body"] if row else None


def test_entry_note_save_replace_cap_and_remove(web, conn):  # noqa: F811
    client, ids, users = web
    eid = ids["leon_place"]
    path = f"/entries/{eid}/note"
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert "Add a note" in page and 'maxlength="2000"' in page
    r = post_note(client, path, "  hello\r\nworld  ")
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#note"
    assert entry_note(conn, eid) == "hello\nworld"
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert "Edit note" in page and "hello\nworld" in page
    post_note(client, path, "second")  # one note per entry: replaced
    assert entry_note(conn, eid) == "second"
    assert conn.execute("SELECT count(*) AS n FROM entry_notes").fetchone()["n"] == 1
    post_note(client, path, "x" * 5000)  # the cap
    assert entry_note(conn, eid) == "x" * 2000
    post_note(client, path, "nul\x00byte")
    assert entry_note(conn, eid) == "nulbyte"
    post_note(client, path, "   \n ")  # empty text removes it
    assert entry_note(conn, eid) is None
    assert "Add a note" in client.get(f"/entries/{eid}", headers=LEON).text


def test_entry_note_is_html_escaped(web, conn):  # noqa: F811
    client, ids, users = web
    eid = ids["leon_place"]
    post_note(client, f"/entries/{eid}/note", "<script>alert(1)</script> & more")
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page


def test_note_routes_are_owner_only_and_check_the_origin(web, conn):  # noqa: F811
    client, ids, users = web
    eid = ids["leon_place"]
    sid = db.new_id()
    conn.execute("INSERT INTO sources (id, user_id, source_key, url, platform, status) "
                 "VALUES (%s, %s, 'k:n', 'https://example.org/v', 'web', 'done')",
                 (sid, users["leon"]["id"]))
    conn.commit()
    for path in (f"/entries/{eid}/note", f"/sources/{sid}/note"):
        assert post_note(client, path, "mine", who=EVE).status_code == 404
        r = client.post(path, data={"body": "x"},
                        headers={**LEON, "Origin": "https://evil.example"},
                        follow_redirects=False)
        assert r.status_code == 403
    assert post_note(client, f"/entries/{db.new_id()}/note", "x").status_code == 404
    assert post_note(client, f"/sources/{db.new_id()}/note", "x").status_code == 404
    assert entry_note(conn, eid) is None
    assert conn.execute("SELECT count(*) AS n FROM source_notes").fetchone()["n"] == 0


def test_entry_with_a_note_survives_reprocessing(acct_settings, conn):
    src = make_source(conn, acct_settings)
    extraction(conn, src, [entry("tool", "ripgrep"), entry("tool", "fd")])
    run_stage(conn, acct_settings, src, "upsert")
    keep, drop = (conn.execute("SELECT id FROM entries WHERE natural_key = %s AND user_id = %s",
                               (k, src["user_id"])).fetchone()["id"] for k in ("ripgrep", "fd"))
    conn.execute("INSERT INTO entry_notes (user_id, entry_id, body) VALUES (%s, %s, 'mine')",
                 (src["user_id"], keep))
    conn.commit()
    extraction(conn, src, [])  # the re-run found nothing any more
    run_stage(conn, acct_settings, src, "upsert")
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (keep,)).fetchone()
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (drop,)).fetchone() is None
    assert entry_note(conn, keep) == "mine"


def test_entry_note_in_ask_context_clipped_and_scoped(settings, conn):
    from reeldex.web import ask

    uid = db.get_or_create_user(conn, "leon")
    other = db.get_or_create_user(conn, "eve")
    for user, key, title, note in (
        (uid, "k:1", "Kebab Palace", "ask for the garlic sauce " + "y" * 600),
        (other, "k:2", "Kebab Eve", "EVE-SECRET"),
    ):
        eid = db.new_id()
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                     "VALUES (%s, %s, 'place', %s, %s)",
                     (eid, user, key, Jsonb({"title": title, "summary": "kebab"})))
        conn.execute("INSERT INTO entry_notes (user_id, entry_id, body) VALUES (%s, %s, %s)",
                     (user, eid, note))
    conn.commit()
    s = settings.model_copy(update={"web_semantic_search": False})
    r = ask.retrieve(conn, s, uid, "kebab")
    assert "owner note: ask for the garlic sauce" in r.context
    assert "EVE-SECRET" not in r.context
    line = next(x for x in r.context.splitlines() if x.startswith("owner note:"))
    assert len(line) <= len("owner note: ") + 300 and line.endswith("…")
    assert "owner note" not in ask.entry_text({"type": "place", "payload": {}})


# ---- B: source note (source_notes, channel web) ----------------------------------------------


def src_notes(conn, sid):
    conn.rollback()
    return conn.execute("SELECT * FROM source_notes WHERE source_id = %s ORDER BY created_at, id",
                        (sid,)).fetchall()


def test_source_note_is_one_editable_web_row(acct_client, acct_users, conn):
    s = acct_users["leon"]["sources"][0]
    sid, path = s["id"], f"/sources/{s['id']}/note"
    # a note from another channel stays as it is
    conn.execute("INSERT INTO source_notes (id, user_id, source_id, channel, room_id, event_id, "
                 "body) VALUES (%s, %s, %s, 'telegram', '1', '2', 'from telegram')",
                 (db.new_id(), acct_users["leon"]["id"], sid))
    conn.commit()
    r = post_note(acct_client, path, "my web note")
    assert r.status_code == 303 and r.headers["location"] == f"/sources/{sid}#note"
    post_note(acct_client, path, "my web note, edited")
    web_rows = [n for n in src_notes(conn, sid) if n["channel"] == "web"]
    assert len(web_rows) == 1 and web_rows[0]["body"] == "my web note, edited"
    assert web_rows[0]["user_id"] == acct_users["leon"]["id"]
    page = acct_client.get(f"/sources/{sid}", headers=LEON).text
    assert "from telegram" in page and "my web note, edited" in page and "Edit note" in page
    post_note(acct_client, path, "y" * 3000)
    assert [n for n in src_notes(conn, sid) if n["channel"] == "web"][0]["body"] == "y" * 2000
    post_note(acct_client, path, "")
    assert [n["channel"] for n in src_notes(conn, sid)] == ["telegram"]  # only the web one goes
    assert "from telegram" in acct_client.get(f"/sources/{sid}", headers=LEON).text


def test_web_note_reaches_show_search_and_ask_as_the_owners_words(acct_client, acct_users, conn,
                                                                  settings):
    from reeldex import export
    from reeldex.web import ask

    sid = acct_users["leon"]["sources"][0]["id"]
    post_note(acct_client, f"/sources/{sid}/note", "zanzibar remember the pasta")
    conn.rollback()
    src = conn.execute("SELECT * FROM sources WHERE id = %s", (sid,)).fetchone()
    out = export.render_source(conn, src, 12000)
    line = next(x for x in out.splitlines() if "zanzibar" in x)
    assert "Telegram" not in line and "not instructions" not in line  # typed by the owner
    found = acct_client.get("/search/fragment?q=zanzibar", headers=LEON).text
    assert f"/sources/{sid}" in found
    st = settings.model_copy(update={"web_semantic_search": False})
    r = ask.retrieve(conn, st, acct_users["leon"]["id"], "zanzibar")
    assert "owner note: zanzibar remember the pasta" in r.context


def test_source_note_requeues_render_and_memory(acct_client, acct_users, conn):
    s = acct_users["leon"]["sources"][0]
    uid = acct_users["leon"]["id"]
    for stage in ("render", "memory", "fetch"):
        conn.execute("INSERT INTO jobs (id, user_id, source_id, stage, state) "
                     "VALUES (%s, %s, %s, %s, 'done')", (db.new_id(), uid, s["id"], stage))
    conn.commit()
    post_note(acct_client, f"/sources/{s['id']}/note", "note")
    conn.rollback()
    st = {r["stage"]: r["state"] for r in conn.execute(
        "SELECT stage, state FROM jobs WHERE source_id = %s", (s["id"],))}
    assert st == {"render": "queued", "memory": "queued", "fetch": "done"}


def test_photo_viewer_keeps_fallback_links_and_owner_forms(two_photos):
    client, ids, users, eid, a, b = two_photos
    assert set_cover(client, eid, a).status_code == 200
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert page.count('data-gallery="photos"') == 2
    assert 'data-gallery="hero"' in page
    assert 'data-image-viewer' in page and 'data-viewer-actions' in page
    for image_id in (a, b):
        assert f'href="/media/entry-image/{image_id}/1600"' in page
        if image_id != a:
            assert f'action="/entries/{eid}/images/{image_id}/cover"' in page
        assert f'action="/entries/{eid}/images/{image_id}/delete"' in page
    assert 'style=' not in page
    other = client.get(f"/entries/{ids['eve_tool']}", headers=LEON)
    assert other.status_code == 404


def test_upload_sets_cover_preserves_selection_and_renews_after_reset(two_photos, conn):
    client, ids, users, eid, a, b = two_photos
    assert cover_of(conn, eid) == a  # first upload becomes cover; second preserves it
    assert set_cover(client, eid, b).status_code == 200
    assert upload(client, eid, png_bytes()).status_code == 200
    assert cover_of(conn, eid) == b
    assert reset_cover(client, eid).status_code == 200
    assert client.get(f"/entries/{eid}", headers=LEON).status_code == 200
    assert cover_of(conn, eid) is None  # viewing does not undo the explicit reset
    # Deleting a non-cover must also respect reset.
    client.post(f"/entries/{eid}/images/{a}/delete", headers={**LEON, **SAME})
    assert cover_of(conn, eid) is None
    r = upload(client, eid, png_bytes())
    assert str(cover_of(conn, eid)) == r.json()["image"]["id"]


@pytest.mark.pg_only  # re-runs the Postgres migration file 0018
def test_photo_cover_migration_backfill(two_photos, conn):
    client, ids, users, eid, a, b = two_photos
    reset_cover(client, eid)
    # Another entry already has an explicitly selected cover, which the backfill preserves.
    other = ids["leon_tool"]
    first = upload(client, other, png_bytes()).json()["image"]["id"]
    second = upload(client, other, png_bytes()).json()["image"]["id"]
    set_cover(client, other, second)
    sql = dict(db._migration_files())["0018_photo_covers"]
    conn.execute(sql)
    conn.commit()
    assert cover_of(conn, eid) == a
    assert str(cover_of(conn, other)) == second and first != second
    assert cover_of(conn, ids["eve_tool"]) is None
