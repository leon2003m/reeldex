"""Re-index: the owner's "run these through the current pipeline again" (select bar, both lists).

Routes, caps, silence, the "a done source never gets worse" rules, remembered deletions and the
owner's work. Stages that matter are real; the rest are recorders (see test_reprocess)."""

import uuid

import pytest
from conftest import seed_account
from psycopg.types.json import Jsonb
from test_bulk_delete import LEON, add_entry, add_job, post
from test_knowledge_stages import (
    ctx_for,
    entry,
    extraction,
    make_source,
    run_stage,
    set_transcript,
)
from test_nonvideo import TT_URL, net, png, tiktok_page  # noqa: F401  (fixtures)
from test_reprocess import drain, fake_stages, new_done_source  # noqa: F401  (fixtures)

from reeldex import accounts, autophoto, db, removal
from reeldex.pipeline import (
    REINDEX_IN_FLIGHT,
    REINDEX_PER_PRESS,
    ingest,
    reindex_sources,
    reprocess,
)
from reeldex.stages import REGISTRY, STAGE_ORDER, PermanentError, fetch

pytestmark = pytest.mark.portable


def src_row(conn, sid):
    conn.rollback()
    return conn.execute("SELECT * FROM sources WHERE id = %s", (sid,)).fetchone()


def n_notifications(conn):
    conn.rollback()
    return conn.execute("SELECT count(*) AS n FROM notifications").fetchone()["n"]


def jobs_of(conn, sid):
    conn.rollback()
    return {j["stage"]: j["state"] for j in conn.execute(
        "SELECT stage, state FROM jobs WHERE source_id = %s", (sid,))}  # fmt: skip


def reindex(conn, settings, src):
    return reindex_sources(conn, settings, src["user_id"], [src["id"]])


def add_sources(conn, uid, n, status="done"):
    ids = []
    for i in range(n):
        sid = db.new_id()
        conn.execute(
            "INSERT INTO sources (id, user_id, source_key, url, platform, title, status) "
            "VALUES (%s, %s, %s, 'https://a.b/c', 'web', 'bulk', %s)",
            (sid, uid, f"bulk:{uuid.uuid4().hex[:8]}{i}", status),
        )
        ids.append(sid)
    conn.commit()
    return ids


def boom(ctx):
    raise PermanentError("nope")


# ---- the routes ---------------------------------------------------------------------------


def test_sources_route_queues_own_sources_and_ignores_foreign_ids(acct_client, acct_users, conn):
    one, two = (s["id"] for s in acct_users["leon"]["sources"])
    eve = acct_users["eve"]["sources"][0]["id"]
    r = post(acct_client, "/sources/reindex", [one, eve, "not-a-uuid"])
    assert r.status_code == 200
    assert r.json() == {"ok": True, "queued": 1, "busy": 0, "over_limit": 0, "failed": 0,
                        "skipped": 0}  # fmt: skip
    assert jobs_of(conn, one) == {"fetch": "queued"}
    assert src_row(conn, one)["status"] == "done"  # nothing visible changes
    assert src_row(conn, one)["reindex"] == "keep"
    assert jobs_of(conn, eve) == {} and src_row(conn, eve)["reindex"] is None
    assert jobs_of(conn, two) == {}
    assert post(acct_client, "/sources/reindex", []).status_code == 400


def test_entries_route_maps_to_sources_dedupes_and_counts_skipped(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    one, two = (s["id"] for s in acct_users["leon"]["sources"])
    a = add_entry(conn, uid, [one], "a")
    b = add_entry(conn, uid, [one, two], "b")
    lonely = add_entry(conn, uid, [], "lonely")
    eve_src = acct_users["eve"]["sources"][0]["id"]
    eve_entry = add_entry(conn, acct_users["eve"]["id"], [eve_src], "e")
    r = post(acct_client, "/entries/reindex", [a, b, lonely, eve_entry])
    assert r.status_code == 200
    body = r.json()
    assert (body["queued"], body["skipped"], body["busy"]) == (2, 1, 0)
    assert jobs_of(conn, one) == {"fetch": "queued"} and jobs_of(conn, two) == {"fetch": "queued"}
    assert jobs_of(conn, eve_src) == {}  # another user's entry is simply ignored


def test_busy_sources_are_reported_and_a_double_press_makes_no_duplicates(
        acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    one, two = (s["id"] for s in acct_users["leon"]["sources"])
    add_job(conn, uid, two, "media", "running")
    first = post(acct_client, "/sources/reindex", [one, two]).json()
    assert (first["queued"], first["busy"]) == (1, 1)
    again = post(acct_client, "/sources/reindex", [one, two]).json()
    assert (again["queued"], again["busy"]) == (0, 2)
    n = conn.execute("SELECT count(*) AS n FROM jobs WHERE source_id = %s", (one,)).fetchone()["n"]
    assert n == 1
    assert src_row(conn, two)["reindex"] is None  # the busy one was left completely alone


def test_per_press_and_in_flight_caps_are_enforced_on_the_server(
        acct_client, acct_users, acct_settings, conn):
    uid = acct_users["leon"]["id"]
    ids = add_sources(conn, uid, 55)
    r = post(acct_client, "/sources/reindex", ids[:25]).json()
    assert (r["queued"], r["over_limit"]) == (REINDEX_PER_PRESS, 5)
    r = post(acct_client, "/sources/reindex", ids[25:45]).json()
    assert (r["queued"], r["over_limit"]) == (REINDEX_IN_FLIGHT - REINDEX_PER_PRESS, 10)
    r = post(acct_client, "/sources/reindex", ids[45:]).json()
    assert (r["queued"], r["over_limit"]) == (0, 10)  # 30 runs in flight: no room left
    n = conn.execute("SELECT count(*) AS n FROM sources WHERE reindex IS NOT NULL").fetchone()["n"]
    assert n == REINDEX_IN_FLIGHT
    # the cap is per user: eve is not held up by leon's runs
    eve = acct_users["eve"]["sources"][0]["id"]
    res = reindex_sources(conn, acct_settings, acct_users["eve"]["id"], [eve])
    assert res.queued == [eve]


def test_in_flight_slot_is_freed_when_the_run_ends(conn, settings, fake_stages):  # noqa: F811
    src = new_done_source(conn, settings, fake_stages)
    assert reindex(conn, settings, src).queued == [src["id"]]
    assert src_row(conn, src["id"])["reindex"] == "keep"
    drain(conn, settings)
    assert src_row(conn, src["id"])["reindex"] is None
    assert reindex(conn, settings, src_row(conn, src["id"])).queued == [src["id"]]


def test_one_problem_source_does_not_stop_the_others(conn, settings, monkeypatch):
    import reeldex.pipeline as pipeline

    uid = db.get_or_create_user(conn, "u")
    a, b, c = add_sources(conn, uid, 3)
    real = pipeline.reprocess

    def flaky(conn_, settings_, source, *args, **kw):
        if source["id"] == b:
            conn_.execute("SELECT * FROM no_such_table_xyz")  # a database error mid-unit
        return real(conn_, settings_, source, *args, **kw)

    monkeypatch.setattr(pipeline, "reprocess", flaky)
    res = reindex_sources(conn, settings, uid, [a, b, c])
    assert res.queued == [a, c] and res.failed == [b]
    assert src_row(conn, b)["reindex"] is None


# ---- silent, and a done source never gets worse -------------------------------------------


def test_done_source_stays_done_and_no_message_is_sent(conn, settings, fake_stages):  # noqa: F811
    from reeldex.worker import process_one

    src = new_done_source(conn, settings, fake_stages)
    assert n_notifications(conn) == 1  # the original done-reply
    reindex(conn, settings, src)
    seen = set()
    while process_one(conn, settings):
        row = src_row(conn, src["id"])
        seen.add((row["status"], row["error"]))
    assert seen == {("done", None)}  # never processing, never failed
    assert fake_stages == ["fetch", "media", "upsert"]  # a full run from the first stage
    row = src_row(conn, src["id"])
    assert row["reindex"] is None and n_notifications(conn) == 1


def test_failure_after_retries_ends_as_done_without_error_or_message(
        conn, settings, fake_stages):  # noqa: F811
    from reeldex.worker import process_one

    src = new_done_source(conn, settings, fake_stages)
    stages_before = jobs_of(conn, src["id"])

    def outage(ctx):
        raise RuntimeError("llm down")

    REGISTRY["media"] = outage
    reindex(conn, settings, src)
    outcomes = []
    for _ in range(40):
        job = process_one(conn, settings)
        if job is None:
            conn.execute("UPDATE jobs SET run_after = now()")  # skip the backoff waits
            conn.commit()
            if not conn.execute("SELECT 1 FROM jobs WHERE state = 'queued'").fetchone():
                break
            continue
        outcomes.append(job["outcome"])
        row = src_row(conn, src["id"])
        assert (row["status"], row["error"]) == ("done", None)
    assert outcomes[-1] == "failed" and outcomes.count("queued") == 2  # 3 tries, then given up
    row = src_row(conn, src["id"])
    assert (row["status"], row["error"], row["reindex"]) == ("done", None, None)
    assert n_notifications(conn) == 1
    assert jobs_of(conn, src["id"]) == stages_before  # job rows whole again, none failed/queued
    # it can be re-indexed later, and then it works
    REGISTRY["media"] = lambda ctx: fake_stages.append("media")
    assert reindex(conn, settings, row).queued == [src["id"]]
    drain(conn, settings)
    assert src_row(conn, src["id"])["status"] == "done" and "upsert" in fake_stages


def test_kept_failure_leaves_delete_working(conn, settings, fake_stages):  # noqa: F811
    src = new_done_source(conn, settings, fake_stages)
    REGISTRY["media"] = boom
    reindex(conn, settings, src)
    drain(conn, settings)
    assert not conn.execute(
        "SELECT 1 FROM jobs WHERE source_id = %s AND state <> 'done'", (src["id"],)).fetchone()
    res = removal.remove_sources(conn, src["user_id"], [src["id"]])
    assert res.sources == [src["id"]] and res.busy == []


def test_failed_source_goes_the_normal_way_and_failing_again_stays_failed(
        conn, settings, fake_stages):  # noqa: F811
    from reeldex.queue import enqueue

    src = make_source(conn, settings)
    REGISTRY["media"] = boom
    enqueue(conn, src["user_id"], src["id"], "fetch", settings)
    conn.commit()
    drain(conn, settings)
    row = src_row(conn, src["id"])
    assert row["status"] == "failed" and n_notifications(conn) == 1  # the one failure notice
    assert reindex(conn, settings, row).queued == [src["id"]]
    now = src_row(conn, src["id"])
    assert (now["status"], now["reindex"]) == ("processing", "failed")  # the normal look
    drain(conn, settings)
    row = src_row(conn, src["id"])
    assert row["status"] == "failed" and "media" in row["error"] and row["reindex"] is None
    assert n_notifications(conn) == 1  # silent: no second notice
    # and fixed: it becomes done, silently
    REGISTRY["media"] = lambda ctx: fake_stages.append("media")
    assert reindex(conn, settings, row).queued == [src["id"]]
    drain(conn, settings)
    row = src_row(conn, src["id"])
    assert (row["status"], row["error"], row["reindex"]) == ("done", None, None)
    assert n_notifications(conn) == 1


def test_cli_reprocess_keeps_its_own_behaviour(conn, settings, fake_stages):  # noqa: F811
    src = new_done_source(conn, settings, fake_stages)
    reprocess(conn, settings, src)
    conn.commit()
    row = src_row(conn, src["id"])
    assert row["status"] == "processing" and row["meta"]["reprocess"] is True
    assert row["reindex"] is None


# ---- the original is gone ------------------------------------------------------------------

IG = "https://www.instagram.com/p/C1a2B3c4D5e/"
LOGIN_WALL = ("ERROR: [Instagram] x: Instagram sent an empty media response. "
              "Use --cookies for the authentication.")


def finished_video(conn, settings, url, status="done"):
    """A source that went through the pipeline: transcript, a video file and asset, all jobs."""
    res = ingest(conn, settings, url, "u")
    sid = res.source_id
    uid = conn.execute("SELECT user_id FROM sources WHERE id = %s", (sid,)).fetchone()["user_id"]
    conn.execute("UPDATE sources SET status = %s, title = 'Old title', summary = 'Old summary', "
                 "error = %s WHERE id = %s",
                 (status, "fetch: boom" if status == "failed" else None, sid))  # fmt: skip
    conn.execute("DELETE FROM jobs WHERE source_id = %s", (sid,))
    for st in STAGE_ORDER:
        if st not in REGISTRY:
            continue
        if status == "failed" and st != "fetch" and STAGE_ORDER.index(st) > 1:
            continue
        state = "failed" if status == "failed" and st == "fetch" else "done"
        conn.execute("INSERT INTO jobs (id, user_id, source_id, stage, state) "
                     "VALUES (%s, %s, %s, %s, %s)", (db.new_id(), uid, sid, st, state))
    conn.execute("INSERT INTO transcripts (source_id, user_id, segments) VALUES (%s, %s, %s)",
                 (sid, uid, Jsonb([{"id": 0, "start": 0.0, "end": 1.0, "text": "old words"}])))
    vdir = settings.media_dir / "sources" / str(sid)
    vdir.mkdir(parents=True)
    (vdir / "video.mp4").write_bytes(b"old video")
    conn.execute("INSERT INTO media_assets (id, user_id, source_id, kind, path) "
                 "VALUES (%s, %s, %s, 'video', %s)",
                 (db.new_id(), uid, sid, f"sources/{sid}/video.mp4"))
    conn.commit()
    return src_row(conn, sid), vdir


def assert_untouched(conn, sid, vdir):
    row = src_row(conn, sid)
    assert (row["status"], row["error"], row["reindex"]) == ("done", None, None)
    assert "kind" not in row["meta"] and "bookmark_reason" not in row["meta"]
    assert (row["title"], row["summary"]) == ("Old title", "Old summary")
    seg = conn.execute("SELECT segments FROM transcripts WHERE source_id = %s", (sid,)).fetchone()
    assert seg["segments"][0]["text"] == "old words"
    assert (vdir / "video.mp4").read_bytes() == b"old video"
    assert conn.execute("SELECT 1 FROM media_assets WHERE source_id = %s AND kind = 'video'",
                        (sid,)).fetchone()
    assert n_notifications(conn) == 0
    assert all(s == "done" for s in jobs_of(conn, sid).values())


def test_done_video_behind_a_login_wall_is_not_turned_into_a_bookmark(
        conn, settings, monkeypatch):
    def wall(url, outdir, s, cookiefile):
        raise RuntimeError(LOGIN_WALL)

    monkeypatch.setattr(fetch, "_ydl_download", wall)
    src, vdir = finished_video(conn, settings, IG)
    assert reindex(conn, settings, src).queued == [src["id"]]
    drain(conn, settings)
    assert_untouched(conn, src["id"], vdir)


def test_done_tiktok_video_that_is_gone_does_not_become_a_photo_post(
        conn, settings, monkeypatch, net, png):  # noqa: F811
    def gone(url, outdir, s, cookiefile):
        raise RuntimeError("ERROR: Unsupported URL: https://www.tiktok.com/@maria/video/7686")

    monkeypatch.setattr(fetch, "_ydl_download", gone)
    net.page("https://www.tiktok.com/@maria/photo/7686143183641742625",
             tiktok_page(["https://p16.tiktokcdn.example/x.png"]))
    net.image("https://p16.tiktokcdn.example/x.png", png)
    src, vdir = finished_video(
        conn, settings, "https://www.tiktok.com/@maria/video/7686143183641742625")
    reindex(conn, settings, src)
    drain(conn, settings)
    assert_untouched(conn, src["id"], vdir)


def test_failed_source_gets_the_normal_non_video_handling(conn, settings, monkeypatch):
    def wall(url, outdir, s, cookiefile):
        raise RuntimeError(LOGIN_WALL)

    monkeypatch.setattr(fetch, "_ydl_download", wall)
    src, _ = finished_video(conn, settings, IG, status="failed")
    assert reindex(conn, settings, src).queued == [src["id"]]
    drain(conn, settings)
    row = src_row(conn, src["id"])
    assert row["status"] == "done" and row["error"] is None
    assert row["meta"]["kind"] == "bookmark" and row["meta"]["bookmark_reason"] == "login"
    assert n_notifications(conn) == 0


def test_old_failed_tiktok_photo_link_becomes_a_photo_post(conn, settings, net, png):  # noqa: F811
    res = ingest(conn, settings, TT_URL, "u")
    conn.execute("UPDATE sources SET status = 'failed', error = 'fetch: old' WHERE id = %s",
                 (res.source_id,))
    conn.execute("DELETE FROM jobs WHERE source_id = %s", (res.source_id,))
    conn.commit()
    net.page(TT_URL, tiktok_page(["https://p16.tiktokcdn.example/x.png"]))
    net.image("https://p16.tiktokcdn.example/x.png", png)
    assert reindex(conn, settings, src_row(conn, res.source_id)).queued == [res.source_id]
    drain(conn, settings)
    row = src_row(conn, res.source_id)
    assert row["status"] == "done" and row["meta"]["kind"] == "photos"


def test_done_article_keeps_its_text_when_the_page_goes_away(conn, settings, net):  # noqa: F811
    from test_nonvideo import ARTICLE_URL, HTML

    net.page(ARTICLE_URL, HTML)
    res = ingest(conn, settings, ARTICLE_URL, "u")
    drain(conn, settings)
    before = conn.execute("SELECT segments FROM transcripts WHERE source_id = %s",
                          (res.source_id,)).fetchone()["segments"]
    frames = conn.execute("SELECT path FROM media_assets WHERE source_id = %s AND kind = 'frame'",
                          (res.source_id,)).fetchall()
    assert before and frames
    net.routes.clear()  # the page is gone now
    assert reindex(conn, settings, src_row(conn, res.source_id)).queued == [res.source_id]
    drain(conn, settings)
    row = src_row(conn, res.source_id)
    assert (row["status"], row["error"]) == ("done", None) and row["meta"]["kind"] == "article"
    after = conn.execute("SELECT segments FROM transcripts WHERE source_id = %s",
                         (res.source_id,)).fetchone()["segments"]
    assert after == before
    for f in frames:  # the lead image is still on disk and still listed
        assert (settings.media_dir / f["path"]).is_file()
    assert n_notifications(conn) == 1  # only the original done-reply


def test_fetch_keeps_what_the_owner_added_to_the_source(conn, settings, monkeypatch):
    src = make_source(conn, settings)
    conn.execute("UPDATE sources SET meta = %s, reindex = 'keep' WHERE id = %s",
                 (Jsonb({"custom": "mine", "poi": {"name": "Old"}, "sponsor_segments": []}),
                  src["id"]))
    conn.execute("INSERT INTO source_notes (id, user_id, source_id, room_id, event_id, body) "
                 "VALUES (%s, %s, %s, '!r', '$e', 'shared with this note')",
                 (db.new_id(), src["user_id"], src["id"]))
    conn.commit()

    def download(ctx, outdir):
        video = outdir / "video.mp4"
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"new")
        return video, {"title": "New title", "author": "A", "caption": "c", "duration": 3.0}

    monkeypatch.setattr(fetch, "_download", download)
    run_stage(conn, settings, src, "fetch")
    row = src_row(conn, src["id"])
    assert row["title"] == "New title"  # automatic text can change
    assert row["meta"]["custom"] == "mine"
    assert conn.execute("SELECT body FROM source_notes WHERE source_id = %s",
                        (src["id"],)).fetchone()["body"] == "shared with this note"


# ---- deleted entries do not come back ------------------------------------------------------


def extract_upsert(conn, settings, fake_services, src, entries):
    fake_services.chat_json = {"source_summary": "s", "entries": entries}
    set_transcript(conn, src, [{"start": 0, "end": 5, "text": "hello"}])
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    rows = conn.execute("SELECT type, natural_key FROM entries").fetchall()
    return {(r["type"], r["natural_key"]) for r in rows}


def test_a_deleted_entry_stays_gone_from_the_same_source_only(conn, settings, fake_services):
    src = make_source(conn, settings)
    other = make_source(conn, settings, key="otherVid123")
    both = [entry(title="ripgrep"), entry(title="fd")]
    keys = extract_upsert(conn, settings, fake_services, src, both)
    assert keys == {("tool", "ripgrep"), ("tool", "fd")}
    rg = conn.execute("SELECT id FROM entries WHERE natural_key = 'ripgrep'").fetchone()["id"]
    removal.remove_entries(conn, settings, src["user_id"], [rg], defer_files=True)
    assert conn.execute("SELECT natural_key FROM removed_entries WHERE source_id = %s",
                        (src["id"],)).fetchone()["natural_key"] == "ripgrep"
    # a re-run of the same video does not recreate it
    assert extract_upsert(conn, settings, fake_services, src, both) == {("tool", "fd")}
    # a different video naming it creates it normally
    keys = extract_upsert(conn, settings, fake_services, other, [entry(title="ripgrep")])
    assert ("tool", "ripgrep") in keys
    # and once it exists again, the first video supports it as before (the memory is dropped)
    assert ("tool", "ripgrep") in extract_upsert(conn, settings, fake_services, src, both)
    n = conn.execute("SELECT count(*) AS n FROM evidence v JOIN entries e ON e.id = v.entry_id "
                     "WHERE e.natural_key = 'ripgrep' AND v.source_id = %s",
                     (src["id"],)).fetchone()["n"]
    assert n == 1
    assert conn.execute("SELECT count(*) AS n FROM removed_entries").fetchone()["n"] == 0


def test_a_deleted_entry_is_remembered_for_every_supporting_source(
        acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    one, two = (s["id"] for s in acct_users["leon"]["sources"])
    shared = add_entry(conn, uid, [one, two], "both")
    assert post(acct_client, "/entries/delete", [shared]).status_code == 200
    rows = conn.execute("SELECT source_id FROM removed_entries").fetchall()
    assert {r["source_id"] for r in rows} == {one, two}


def test_remembered_deletions_go_with_the_source_and_the_account(conn, settings):
    a = seed_account(conn, "ann", settings)
    b = seed_account(conn, "bob", settings)
    assert conn.execute("SELECT count(*) AS n FROM removed_entries").fetchone()["n"] == 2
    res = removal.remove_sources(conn, a["id"], [a["source"]])
    assert res.sources == [a["source"]]
    left = conn.execute("SELECT user_id FROM removed_entries").fetchall()
    assert [r["user_id"] for r in left] == [b["id"]]
    assert accounts.delete_account(conn, b["id"])
    conn.commit()
    assert conn.execute("SELECT count(*) AS n FROM removed_entries").fetchone()["n"] == 0


# ---- the owner's work survives -------------------------------------------------------------


def test_owner_work_survives_a_re_extraction_that_finds_nothing(conn, settings):
    from reeldex import geocode

    src = make_source(conn, settings)
    extraction(conn, src, [entry("place", title="Cafe Luft", name="Cafe Luft", city="Berlin",
                                 address="Hauptstr. 1")])
    run_stage(conn, settings, src, "upsert")
    e = conn.execute("SELECT id, user_id FROM entries WHERE type = 'place'").fetchone()
    eid, uid = e["id"], e["user_id"]
    assert geocode.set_manual(conn, uid, eid, 52.5, 13.4, "My spot")
    img = db.new_id()
    conn.execute("INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                 "VALUES (%s, %s, %s, %s, 8, 8)", (img, uid, eid, uuid.uuid4().hex))
    conn.execute("UPDATE entries SET cover_image_id = %s WHERE id = %s", (img, eid))
    conn.execute("INSERT INTO entry_notes (user_id, entry_id, body) VALUES (%s, %s, 'mine')",
                 (uid, eid))
    conn.execute("INSERT INTO entry_auto_photos (entry_id, user_id, state) "
                 "VALUES (%s, %s, 'dismissed')", (eid, uid))
    conn.execute("INSERT INTO source_notes (id, user_id, source_id, room_id, event_id, body) "
                 "VALUES (%s, %s, %s, '!r', '$e', 'shared note')", (db.new_id(), uid, src["id"]))
    conn.commit()
    extraction(conn, src, [])  # the re-run no longer finds the place
    run_stage(conn, settings, src, "upsert")
    row = conn.execute("SELECT * FROM entries WHERE id = %s", (eid,)).fetchone()
    assert row is not None
    assert (row["geo_source"], row["lat"], row["lon"]) == ("manual", 52.5, 13.4)
    assert row["cover_image_id"] == img
    assert conn.execute("SELECT 1 FROM entry_images WHERE id = %s", (img,)).fetchone()
    assert conn.execute("SELECT body FROM entry_notes WHERE entry_id = %s",
                        (eid,)).fetchone()["body"] == "mine"
    assert conn.execute("SELECT state FROM entry_auto_photos WHERE entry_id = %s",
                        (eid,)).fetchone()["state"] == "dismissed"
    assert conn.execute("SELECT body FROM source_notes WHERE source_id = %s",
                        (src["id"],)).fetchone()["body"] == "shared note"


# ---- automatic pictures --------------------------------------------------------------------


def test_none_is_retried_on_reindex_only_and_dismissed_never(conn, settings):
    src = make_source(conn, settings)
    extraction(conn, src, [entry("place", title="A", name="A"),
                           entry("place", title="B", name="B")])
    run_stage(conn, settings, src, "upsert")
    a, b = (r["id"] for r in conn.execute("SELECT id FROM entries ORDER BY natural_key"))
    uid = src["user_id"]
    conn.execute("INSERT INTO entry_auto_photos (entry_id, user_id, state) "
                 "VALUES (%s, %s, 'none')", (a, uid))
    conn.execute("INSERT INTO entry_auto_photos (entry_id, user_id, state) "
                 "VALUES (%s, %s, 'dismissed')", (b, uid))
    conn.commit()
    ids = [a, b]
    assert [r["id"] for r in autophoto.candidates(conn, settings, ids)] == []  # fresh "none"
    assert [r["id"] for r in autophoto.candidates(conn, settings, ids, retry=True)] == [a]


def test_the_stage_asks_for_a_retry_only_during_a_reindex(conn, settings, monkeypatch):
    seen = []

    def fake_run(conn_, settings_, ids, **kw):
        seen.append(kw.get("retry"))
        return {"set": 0, "none": 0, "unavailable": 0, "skipped": 0}

    monkeypatch.setattr(autophoto, "run", fake_run)
    s = settings.model_copy(update={"auto_photo": True})
    src = make_source(conn, s)
    extraction(conn, src, [entry("place", title="A", name="A")])
    run_stage(conn, s, src, "upsert")
    run_stage(conn, s, src, "autophoto")  # a normal new share
    conn.execute("UPDATE sources SET reindex = 'keep' WHERE id = %s", (src["id"],))
    conn.commit()
    run_stage(conn, s, src, "autophoto")
    assert seen == [False, True]


# ---- the interface -------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "url"), [("/", "/sources/reindex"),
                                           ("/entries", "/entries/reindex")])
def test_both_lists_carry_the_reindex_button_url_and_texts(acct_client, acct_users, path, url):
    html = acct_client.get(path, headers=LEON).text
    assert "data-select-reindex" in html and f'data-reindex-url="{url}"' in html
    noun = "video" if path == "/" else "entry"
    assert f'data-t-reindex-title-one="Re-index this {noun}?"' in html
    assert 'data-t-reindex-ok="Re-index"' in html


def test_cross_site_posts_are_refused(acct_client, acct_users):
    r = acct_client.post("/sources/reindex", content="id=x",
                         headers={**LEON, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code in (400, 403)


# ---- a re-run that fails later must not cost the frames -------------------------------------


def _fake_ffmpeg(monkeypatch, frames, fail=False):
    from reeldex.stages import media

    def candidates(video, tmp, settings):
        if fail:
            raise RuntimeError("ffmpeg failed")
        out = []
        for i in range(frames):
            (tmp / f"c{i}.jpg").write_bytes(b"new")
            out.append((tmp / f"c{i}.jpg", float(i)))
        return out

    monkeypatch.setattr(media, "has_video", lambda v: True)
    monkeypatch.setattr(media, "has_audio", lambda v: True)
    monkeypatch.setattr(media, "extract_audio", lambda v, out, s: out.write_bytes(b"new audio"))
    monkeypatch.setattr(media, "extract_candidate_frames", candidates)
    monkeypatch.setattr(media, "select_frames", lambda c, s: c)


def _media_source(conn, settings):
    src = make_source(conn, settings)
    ctx = ctx_for(conn, settings, src)
    video = ctx.source_dir / "video.mp4"
    video.write_bytes(b"v" * 200)
    ctx.add_asset("video", video)
    conn.commit()
    return src, ctx


def _frames(conn, sid):
    conn.rollback()
    return [r["id"] for r in conn.execute(
        "SELECT id FROM media_assets WHERE source_id = %s AND kind = 'frame' "
        "ORDER BY (meta->>'index')::int", (sid,))]  # fmt: skip


def test_re_running_media_keeps_frame_ids_so_ocr_stays_linked(conn, settings, monkeypatch):
    src, ctx = _media_source(conn, settings)
    _fake_ffmpeg(monkeypatch, 3)
    run_stage(conn, settings, src, "media")
    first = _frames(conn, src["id"])
    assert len(first) == 3
    for fid in first:
        conn.execute("INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) "
                     "VALUES (%s, %s, %s, %s, 'sign')",
                     (db.new_id(), src["user_id"], src["id"], fid))  # fmt: skip
    conn.commit()
    _fake_ffmpeg(monkeypatch, 2)
    run_stage(conn, settings, src, "media")
    assert _frames(conn, src["id"]) == first[:2]  # same rows, the third is gone
    n = conn.execute("SELECT count(*) AS n FROM ocr_texts WHERE source_id = %s", (src["id"],))
    assert n.fetchone()["n"] == 2
    assert sorted(p.name for p in (ctx.source_dir / "frames").iterdir()) == [
        "frame_0001.jpg", "frame_0002.jpg"]  # fmt: skip


def test_failed_frame_extraction_leaves_the_old_audio_and_frames(conn, settings, monkeypatch):
    src, ctx = _media_source(conn, settings)
    _fake_ffmpeg(monkeypatch, 2)
    run_stage(conn, settings, src, "media")
    first = _frames(conn, src["id"])
    _fake_ffmpeg(monkeypatch, 2, fail=True)
    with pytest.raises(RuntimeError):
        REGISTRY["media"](ctx_for(conn, settings, src))
    conn.rollback()
    assert _frames(conn, src["id"]) == first
    assert (ctx.source_dir / "audio.wav").read_bytes() == b"new audio"
    assert len(list((ctx.source_dir / "frames").iterdir())) == 2
