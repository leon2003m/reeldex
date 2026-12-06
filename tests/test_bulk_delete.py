"""Delete from select mode: videos and entries, through the web routes and the purge outbox."""

import pytest
from conftest import SAME
from psycopg.types.json import Jsonb

from reeldex import db, purge
from reeldex.stages.render import PROTECTED_HEADING

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}


def add_entry(conn, uid, sids, key):
    eid = db.new_id()
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload) VALUES (%s,%s,'idea',%s,%s)",
        (eid, uid, key, Jsonb({"title": key})),
    )
    for sid in sids:
        conn.execute(
            "INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s,%s,%s,%s)",
            (db.new_id(), uid, eid, sid),
        )
    conn.commit()
    return eid


def add_job(conn, uid, sid, stage, state):
    conn.execute(
        "INSERT INTO jobs (id, user_id, source_id, stage, state) VALUES (%s,%s,%s,%s,%s)",
        (db.new_id(), uid, sid, stage, state),
    )
    conn.commit()


def purge_set(conn):
    return {(r["kind"], r["target"]) for r in conn.execute("SELECT kind, target FROM purge_items")}


def post(client, path, ids, headers=LEON):
    return client.post(path, content="&".join(f"id={i}" for i in ids), headers={
        **headers, "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json"})


def test_delete_sources_removes_rows_and_queues_files(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    one, two = (s["id"] for s in acct_users["leon"]["sources"])
    own = add_entry(conn, uid, [one], "only-one")
    shared = add_entry(conn, uid, [one, two], "both")
    add_job(conn, uid, two, "render", "done")
    conn.execute(
        "INSERT INTO memory_sync (user_id, object_kind, object_id, sink, external_id) "
        "VALUES (%s, 'source', %s, 'supermemory', 'doc-1')", (uid, one))
    conn.commit()
    r = post(acct_client, "/sources/delete", [one])
    assert r.status_code == 200 and r.json()["removed"] == [str(one)]
    assert r.json()["entries"] == [str(own)]
    gone = conn.execute("SELECT 1 FROM sources WHERE id = %s", (one,)).fetchone()
    assert gone is None
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (own,)).fetchone() is None
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (shared,)).fetchone()  # kept
    assert conn.execute("SELECT 1 FROM sources WHERE id = %s", (two,)).fetchone()
    assert purge_set(conn) == {("media_dir", str(one)), ("vault_note_kept", str(one)),
                               ("vault_note_kept", str(own)), ("memory_doc", "doc-1")}
    job = conn.execute("SELECT state FROM jobs WHERE source_id = %s", (two,)).fetchone()
    assert job["state"] == "queued"  # the video that keeps the shared entry is rendered again
    assert conn.execute("SELECT count(*) AS n FROM memory_sync").fetchone()["n"] == 0


def test_delete_sources_skips_busy_and_foreign_ones(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    one, two = (s["id"] for s in acct_users["leon"]["sources"])
    eve = acct_users["eve"]["sources"][0]["id"]
    conn.execute("UPDATE sources SET status = 'processing' WHERE id = %s", (one,))
    add_job(conn, uid, two, "fetch", "running")
    done = db.new_id()
    conn.execute(
        "INSERT INTO sources (id, user_id, source_key, url, platform, status) "
        "VALUES (%s, %s, 'k:x', 'https://a.b/c', 'web', 'failed')", (done, uid))
    conn.commit()
    r = post(acct_client, "/sources/delete", [one, two, eve, done])
    body = r.json()
    assert body["removed"] == [str(done)]
    assert sorted(body["busy"]) == sorted([str(one), str(two)])  # eve's id is just ignored
    left = {x["id"] for x in conn.execute("SELECT id FROM sources")}
    assert left == {one, two, eve}


def test_delete_entries_defers_files_and_requeues_the_source(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    sid = acct_users["leon"]["sources"][0]["id"]
    a = add_entry(conn, uid, [sid], "a")
    b = add_entry(conn, uid, [sid], "b")
    other = add_entry(conn, acct_users["eve"]["id"], [acct_users["eve"]["sources"][0]["id"]], "e")
    for stage in ("render", "memory"):
        add_job(conn, uid, sid, stage, "done")
    r = post(acct_client, "/entries/delete", [a, other])
    assert r.status_code == 200 and r.json()["removed"] == [str(a)]
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (a,)).fetchone() is None
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (b,)).fetchone()
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (other,)).fetchone()
    assert purge_set(conn) == {("vault_note_kept", str(a))}
    states = {j["stage"]: j["state"] for j in conn.execute(
        "SELECT stage, state FROM jobs WHERE source_id = %s", (sid,))}
    assert states == {"render": "queued", "memory": "queued"}


def test_worker_drain_keeps_a_note_the_owner_wrote_in(acct_client, acct_users, conn, settings):
    uid = acct_users["leon"]["id"]
    sid = acct_users["leon"]["sources"][0]["id"]
    plain, mine = add_entry(conn, uid, [sid], "plain"), add_entry(conn, uid, [sid], "mine")
    folder = settings.vault_dir / "ideas"
    folder.mkdir(parents=True)
    for eid, extra in ((plain, ""), (mine, "my words")):
        (folder / f"{eid}.md").write_text(
            f'---\nreeldex_id: "{eid}"\n---\ngenerated\n\n{PROTECTED_HEADING}\n\n{extra}\n')
    assert post(acct_client, "/entries/delete", [plain, mine]).status_code == 200
    assert purge.drain(conn, settings) == 2
    assert not (folder / f"{plain}.md").exists()
    assert (folder / f"{mine}.md").exists()


def test_video_delete_keeps_entry_notes_the_owner_wrote_in(acct_client, acct_users, conn,
                                                           settings):
    uid = acct_users["leon"]["id"]
    sid = acct_users["leon"]["sources"][0]["id"]
    plain, mine = add_entry(conn, uid, [sid], "plain"), add_entry(conn, uid, [sid], "mine")
    folder = settings.vault_dir / "ideas"
    folder.mkdir(parents=True)
    for eid, extra in ((plain, ""), (mine, "my words")):
        (folder / f"{eid}.md").write_text(
            f'---\nreeldex_id: "{eid}"\n---\ngenerated\n\n{PROTECTED_HEADING}\n\n{extra}\n')
    r = post(acct_client, "/sources/delete", [sid])
    assert r.status_code == 200 and r.json()["removed"] == [str(sid)]
    purge.drain(conn, settings)
    assert not (folder / f"{plain}.md").exists()
    assert (folder / f"{mine}.md").exists()


def test_delete_rejects_empty_and_foreign_origin(acct_client, acct_users):
    assert post(acct_client, "/sources/delete", []).status_code == 400
    assert post(acct_client, "/entries/delete", ["nonsense"]).status_code == 400
    bad = {"X-Forwarded-User": "sub-leon", "Sec-Fetch-Site": "cross-site"}
    sid = acct_users["leon"]["sources"][0]["id"]
    assert post(acct_client, "/sources/delete", [sid], bad).status_code == 403


def test_list_pages_offer_select_and_delete(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    add_entry(conn, uid, [acct_users["leon"]["sources"][0]["id"]], "some entry")
    home = acct_client.get("/", headers=LEON).text
    assert "data-select-delete" in home and "data-confirm-dialog" in home
    assert 'data-pick="' in home
    entries = acct_client.get("/entries", headers=LEON).text
    assert "data-select-toggle" in entries and "data-select-delete" in entries
    assert "data-select-copy" not in entries and 'data-pick="' in entries
