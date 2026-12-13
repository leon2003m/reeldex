"""Media lifecycle: play (Range), keep, expire (sweep), reprocess after expiry, disk use."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import link_web
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_knowledge_stages import ctx_for, make_source

from reeldex import db, pipeline, queue, retention
from reeldex.pipeline import ReprocessError
from reeldex.stages import REGISTRY, PermanentError
from reeldex.web import media
from reeldex.web.app import create_app
from reeldex.web.present import filesize
from reeldex.worker import retention_tick

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}
SAME = {"Origin": "http://testserver"}
VIDEO = bytes(range(256)) * 8  # 2048 bytes
PAST = datetime.now(UTC) - timedelta(days=1)
FUTURE = datetime.now(UTC) + timedelta(days=30)


def add_asset(
    conn,
    settings,
    uid,
    sid,
    kind,
    name,
    expires=None,
    keep=False,
    data=b"x" * 10,
    meta=None,
    write=True,
):
    rel = f"sources/{sid}/{name}"
    path = settings.media_dir / rel
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    aid = db.new_id()
    conn.execute(
        "INSERT INTO media_assets (id, user_id, source_id, kind, path, expires_at, keep, meta) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (aid, uid, sid, kind, rel, expires, keep, Jsonb(meta or {})),
    )
    conn.commit()
    return aid, path


def row(conn, aid):
    r = conn.execute("SELECT * FROM media_assets WHERE id = %s", (aid,)).fetchone()
    conn.rollback()
    return r


@pytest.fixture
def src(conn, settings):
    s = make_source(conn, settings)
    return s


# ---- sweep ----------------------------------------------------------------------------------


def test_sweep_deletes_only_expired_unkept_video(conn, settings, src):
    uid, sid = src["user_id"], src["id"]
    old, old_p = add_asset(conn, settings, uid, sid, "video", "video.mp4", PAST)
    kept, kept_p = add_asset(conn, settings, uid, sid, "video", "kept.mp4", PAST, keep=True)
    fresh, fresh_p = add_asset(conn, settings, uid, sid, "video", "fresh.mp4", FUTURE)
    forever, forever_p = add_asset(conn, settings, uid, sid, "video", "forever.mp4", None)
    frame, frame_p = add_asset(conn, settings, uid, sid, "frame", "frames/frame_0001.jpg", PAST)
    audio, audio_p = add_asset(conn, settings, uid, sid, "audio", "audio.wav", PAST)

    res = retention.sweep(conn, settings)

    assert res == {"deleted": 1, "missing": 0, "skipped": 0}
    assert not old_p.exists()
    assert row(conn, old)["deleted_at"] is not None
    for aid, p in [
        (kept, kept_p),
        (fresh, fresh_p),
        (forever, forever_p),
        (frame, frame_p),
        (audio, audio_p),
    ]:
        assert p.exists()
        assert row(conn, aid)["deleted_at"] is None
    assert retention.sweep(conn, settings)["deleted"] == 0  # nothing left to do


def test_sweep_stamps_row_whose_file_is_already_gone(conn, settings, src):
    aid, _ = add_asset(
        conn, settings, src["user_id"], src["id"], "video", "video.mp4", PAST, write=False
    )
    assert retention.sweep(conn, settings) == {"deleted": 0, "missing": 1, "skipped": 0}
    assert row(conn, aid)["deleted_at"] is not None


def test_sweep_never_leaves_the_media_dir(conn, settings, src, tmp_path):
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"precious")
    aid = db.new_id()
    conn.execute(
        "INSERT INTO media_assets (id, user_id, source_id, kind, path, expires_at) "
        "VALUES (%s, %s, %s, 'video', '../outside.mp4', %s)",
        (aid, src["user_id"], src["id"], PAST),
    )
    conn.commit()
    assert retention.sweep(conn, settings)["skipped"] == 1
    assert outside.read_bytes() == b"precious"
    assert row(conn, aid)["deleted_at"] is None


@pytest.mark.parametrize("state", ["queued", "running"])
def test_sweep_waits_for_a_job_of_the_source(conn, settings, src, state):
    uid, sid = src["user_id"], src["id"]
    aid, p = add_asset(conn, settings, uid, sid, "video", "video.mp4", PAST)
    queue.enqueue(conn, uid, sid, "media", settings)
    conn.execute("UPDATE jobs SET state = %s WHERE source_id = %s", (state, sid))
    conn.commit()

    assert retention.sweep(conn, settings)["deleted"] == 0
    assert p.exists() and row(conn, aid)["deleted_at"] is None

    conn.execute("UPDATE jobs SET state = 'done' WHERE source_id = %s", (sid,))
    conn.commit()
    assert retention.sweep(conn, settings)["deleted"] == 1
    assert not p.exists()


def test_sweep_checks_jobs_again_under_the_lock(conn, settings, src, monkeypatch):
    """A job queued between the list and the delete must stop the delete."""
    uid, sid = src["user_id"], src["id"]
    aid, p = add_asset(conn, settings, uid, sid, "video", "video.mp4", PAST)
    real = retention._expire

    def late_job(c, store, r, res):
        queue.enqueue(c, uid, sid, "media", settings)
        c.commit()
        return real(c, store, r, res)

    monkeypatch.setattr(retention, "_expire", late_job)
    assert retention.sweep(conn, settings) == {"deleted": 0, "missing": 0, "skipped": 1}
    assert p.exists()


def test_sweep_batch_limit_and_other_users(conn, settings, src):
    other = db.get_or_create_user(conn, "other")
    conn.commit()
    s2 = conn.execute(
        "INSERT INTO sources (id, user_id, source_key, url, platform) "
        "VALUES (%s, %s, 'k', 'u', 'youtube') RETURNING id",
        (db.new_id(), other),
    ).fetchone()["id"]
    conn.commit()
    add_asset(conn, settings, src["user_id"], src["id"], "video", "video.mp4", PAST)
    add_asset(conn, settings, other, s2, "video", "video.mp4", PAST)
    assert retention.sweep(conn, settings, limit=1)["deleted"] == 1  # all users, one per limit
    assert retention.sweep(conn, settings, limit=1)["deleted"] == 1


def test_worker_tick_reports_counts(conn, settings, src):
    add_asset(conn, settings, src["user_id"], src["id"], "video", "video.mp4", PAST)
    assert retention_tick(conn, settings)["deleted"] == 1
    assert retention_tick(conn, settings)["deleted"] == 0


# ---- grace period (migration) -----------------------------------------------------------------


def test_migration_gives_existing_videos_a_grace_period(conn, settings, src):
    uid, sid = src["user_id"], src["id"]
    long_ago = datetime.now(UTC) - timedelta(days=200)
    far = datetime.now(UTC) + timedelta(days=60)
    expired, _ = add_asset(conn, settings, uid, sid, "video", "a.mp4", long_ago)
    kept, _ = add_asset(conn, settings, uid, sid, "video", "b.mp4", long_ago, keep=True)
    later, _ = add_asset(conn, settings, uid, sid, "video", "c.mp4", far)
    never, _ = add_asset(conn, settings, uid, sid, "video", "d.mp4", None)
    frame, _ = add_asset(conn, settings, uid, sid, "frame", "frames/f.jpg", long_ago)
    before_later = row(conn, later)["expires_at"]

    name = (
        "0012_media_lifecycle.sql"
        if db.is_sqlite_url(settings.database_url)
        else "0039_media_lifecycle.sql"
    )
    folder = "migrations_sqlite" if db.is_sqlite_url(settings.database_url) else "migrations"
    text = (Path(retention.__file__).parent / folder / name).read_text()
    updates = text[text.index("UPDATE media_assets") :]
    # SQLite runs one statement per execute, and the migration has more than one UPDATE.
    for statement in updates.split(";"):
        if statement.strip():
            conn.execute(statement)
    conn.commit()

    soon = datetime.now(UTC) + timedelta(days=13)
    got = row(conn, expired)["expires_at"]
    got = got if got.tzinfo else got.replace(tzinfo=UTC)
    assert got > soon  # at least ~14 days from the update
    assert row(conn, kept)["expires_at"].replace(tzinfo=UTC) < datetime.now(UTC)  # not touched
    assert row(conn, later)["expires_at"] == before_later  # a later date stays
    assert row(conn, never)["expires_at"] is None
    assert row(conn, frame)["expires_at"].replace(tzinfo=UTC) < datetime.now(UTC)
    assert retention.sweep(conn, settings)["deleted"] == 0  # the first run deletes no backlog


# ---- web: play, keep, account ---------------------------------------------------------------


@pytest.fixture
def web(settings, conn):
    uids = {n: db.get_or_create_user(conn, n) for n in ("leon", "eve")}
    link_web(conn, "leon", "eve")
    sids = {}
    for n in ("leon", "eve"):
        sid = db.new_id()
        conn.execute(
            "INSERT INTO sources (id, user_id, source_key, url, platform, title, status) "
            "VALUES (%s, %s, %s, 'https://www.youtube.com/watch?v=abc', 'youtube', %s, 'done')",
            (sid, uids[n], f"youtube:{n}", f"{n} video"),
        )
        sids[n] = sid
    conn.execute(
        "INSERT INTO transcripts (source_id, user_id, language, segments) "
        "VALUES (%s, %s, 'en', %s)",
        (sids["leon"], uids["leon"], Jsonb([{"start": 5.0, "end": 8.0, "text": "hi"}])),
    )
    conn.commit()
    vid, vpath = add_asset(
        conn,
        settings,
        uids["leon"],
        sids["leon"],
        "video",
        "video.mp4",
        FUTURE,
        data=VIDEO,
        meta={"bytes": len(VIDEO)},
    )
    evid, _ = add_asset(
        conn,
        settings,
        uids["eve"],
        sids["eve"],
        "video",
        "video.mp4",
        FUTURE,
        data=b"eve-secret",
        meta={"bytes": 10_000_000},
    )
    return {
        "uids": uids,
        "sids": sids,
        "vid": vid,
        "evid": evid,
        "vpath": vpath,
        "client": TestClient(create_app(settings)),
    }


def test_video_route_streams_and_supports_range(web):
    c, sid = web["client"], web["sids"]["leon"]
    r = c.get(f"/media/video/{sid}", headers=LEON)
    assert r.status_code == 200 and r.content == VIDEO
    assert r.headers["content-type"] == "video/mp4"
    assert r.headers["accept-ranges"] == "bytes"
    r = c.get(f"/media/video/{sid}", headers={**LEON, "Range": "bytes=10-19"})
    assert r.status_code == 206
    assert r.content == VIDEO[10:20]
    assert r.headers["content-range"] == f"bytes 10-19/{len(VIDEO)}"
    r = c.get(f"/media/video/{sid}", headers={**LEON, "Range": "bytes=2000-"})
    assert r.status_code == 206 and r.content == VIDEO[2000:]


def test_video_route_needs_login_and_owner(web):
    c = web["client"]
    assert c.get(f"/media/video/{web['sids']['leon']}").status_code == 403  # no identity
    assert c.get(f"/media/video/{web['sids']['leon']}", headers=EVE).status_code == 404
    assert c.get(f"/media/video/{web['sids']['eve']}", headers=LEON).status_code == 404
    assert c.get(f"/media/video/{web['sids']['eve']}", headers=EVE).content == b"eve-secret"


def test_video_route_404_for_missing_and_expired(web, conn):
    c, sid = web["client"], web["sids"]["leon"]
    url = f"/media/video/{sid}"
    conn.execute("UPDATE media_assets SET expires_at = %s WHERE id = %s", (PAST, web["vid"]))
    conn.commit()
    assert c.get(url, headers=LEON).status_code == 404  # past its date, sweep not yet run
    conn.execute("UPDATE media_assets SET keep = true WHERE id = %s", (web["vid"],))
    conn.commit()
    assert c.get(url, headers=LEON).status_code == 200  # kept: plays whatever the date says
    web["vpath"].unlink()
    assert c.get(url, headers=LEON).status_code == 404  # file gone
    web["vpath"].write_bytes(VIDEO)
    conn.execute("UPDATE media_assets SET deleted_at = %s WHERE id = %s", (PAST, web["vid"]))
    conn.commit()
    assert c.get(url, headers=LEON).status_code == 404  # swept


def test_csp_allows_media_from_self_only(web):
    csp = web["client"].get("/", headers=LEON).headers["content-security-policy"]
    assert "media-src 'self';" in csp


def test_source_page_has_player_and_seek_chips(web):
    c, sid = web["client"], web["sids"]["leon"]
    t = c.get(f"/sources/{sid}", headers=LEON).text
    assert f'src="/media/video/{sid}"' in t and "data-player" in t
    assert 'data-seek="5.0"' in t
    assert "player.js" in t
    assert "Open original" in t  # the link to the original stays as fallback
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", t)  # no inline scripts


def test_source_page_without_video_has_no_player(web, conn):
    conn.execute("UPDATE media_assets SET deleted_at = %s WHERE id = %s", (PAST, web["vid"]))
    conn.commit()
    t = web["client"].get(f"/sources/{web['sids']['leon']}", headers=LEON).text
    assert "<video" not in t and "data-seek" not in t and "player.js" not in t


def test_keep_route_same_origin_and_scope(web, conn):
    c, sid = web["client"], web["sids"]["leon"]
    url = f"/sources/{sid}/keep"
    # foreign or missing origin: blocked, nothing changes
    for headers in ({**LEON, "Origin": "https://evil.example"}, {**LEON, "Origin": "null"}, LEON):
        assert c.post(url, data={"keep": "1"}, headers=headers).status_code == 403
    assert row(conn, web["vid"])["keep"] in (False, 0)
    # same origin: keeps
    r = c.post(url, data={"keep": "1"}, headers={**LEON, **SAME}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/sources/{sid}#video"
    assert row(conn, web["vid"])["keep"] in (True, 1)
    assert row(conn, web["evid"])["keep"] in (False, 0)
    assert "Video kept" in c.get(f"/sources/{sid}", headers=LEON).text
    # switch off again
    c.post(url, data={"keep": "0"}, headers={**LEON, **SAME})
    assert row(conn, web["vid"])["keep"] in (False, 0)
    # another user cannot touch it
    assert c.post(url, data={"keep": "1"}, headers={**EVE, **SAME}).status_code == 404
    assert row(conn, web["vid"])["keep"] in (False, 0)


def test_kept_video_survives_sweep(web, conn, settings):
    c, sid = web["client"], web["sids"]["leon"]
    conn.execute("UPDATE media_assets SET expires_at = %s WHERE id = %s", (PAST, web["vid"]))
    conn.commit()
    c.post(f"/sources/{sid}/keep", data={"keep": "1"}, headers={**LEON, **SAME})
    assert retention.sweep(conn, settings)["deleted"] == 0
    assert web["vpath"].exists()


def test_set_keep_ignores_swept_video(web, conn):
    conn.execute("UPDATE media_assets SET deleted_at = %s WHERE id = %s", (PAST, web["vid"]))
    conn.commit()
    assert media.set_keep(conn, web["uids"]["leon"], web["sids"]["leon"], True)
    conn.commit()
    assert row(conn, web["vid"])["keep"] in (False, 0)


def test_account_page_shows_own_disk_use(web, conn):
    c = web["client"]
    t = c.get("/account", headers=LEON).text
    assert "1 stored video uses 2.0 KB" in t
    assert "10" not in re.findall(r"uses ([\d.]+ \w+)", t)  # not eve's 10 MB
    assert "90 days" in t
    usage = media.disk_usage(conn, web["uids"]["eve"])
    assert usage == {"videos": 1, "bytes": 10_000_000, "kept": 0}
    conn.rollback()
    conn.execute("UPDATE media_assets SET deleted_at = %s WHERE id = %s", (PAST, web["vid"]))
    conn.commit()
    assert "0 stored videos use 0 B" in c.get("/account", headers=LEON).text


def test_filesize():
    assert [filesize(n) for n in (0, 1023, 2048, 5 * 1024**2, 3 * 1024**3)] == [
        "0 B",
        "1023 B",
        "2.0 KB",
        "5.0 MB",
        "3.0 GB",
    ]


# ---- reprocess after expiry -------------------------------------------------------------------


def expired_source(conn, settings, src):
    aid, p = add_asset(conn, settings, src["user_id"], src["id"], "video", "video.mp4", PAST)
    assert retention.sweep(conn, settings)["deleted"] == 1
    assert not p.exists()
    return aid


def test_reprocess_from_fetch_after_expiry_refetches(conn, settings, src):
    expired_source(conn, settings, src)
    assert pipeline.reprocess(conn, settings, src, "fetch") == "fetch"  # fetch downloads it again
    conn.commit()


def test_reprocess_from_media_after_expiry_says_why(conn, settings, src):
    expired_source(conn, settings, src)
    with pytest.raises(ReprocessError, match="expired.*reprocess from 'fetch'"):
        pipeline.reprocess(conn, settings, src, "media")
    conn.rollback()
    pipeline.reprocess(conn, settings, src, "asr")  # later stages use audio and frames: fine
    conn.rollback()


def test_media_stage_after_expiry_fails_with_clear_message(conn, settings, src):
    expired_source(conn, settings, src)
    with pytest.raises(PermanentError, match="retention time ended.*'fetch'"):
        REGISTRY["media"](ctx_for(conn, settings, src))


# ---- fix round: keep across re-fetch, uploads never expire, un-keep grace ---------------------


def refetch(conn, settings, src, monkeypatch, platform_fn="_download"):
    from reeldex.stages import fetch

    def fake(ctx, outdir, *a, **k):
        p = outdir / "video.mp4"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"new-video")
        return p, {"title": "t", "author": None, "caption": None, "duration": 5.0}

    monkeypatch.setattr(fetch, platform_fn, fake)
    monkeypatch.setattr(fetch, "lookup_segments", lambda *a, **k: [])
    ctx = ctx_for(conn, settings, src)
    fetch._fetch_new(ctx)
    conn.commit()
    return ctx


def test_refetch_keeps_the_keep_flag(conn, settings, src, monkeypatch):
    add_asset(conn, settings, src["user_id"], src["id"], "video", "video.mp4", PAST, keep=True)
    refetch(conn, settings, src, monkeypatch)
    r = conn.execute(
        "SELECT keep, expires_at FROM media_assets WHERE source_id = %s AND kind = 'video'",
        (src["id"],),
    ).fetchall()
    assert len(r) == 1 and r[0]["keep"] in (True, 1) and r[0]["expires_at"] is not None
    assert retention.sweep(conn, settings)["deleted"] == 0
    assert (settings.media_dir / f"sources/{src['id']}/video.mp4").exists()


def test_refetch_of_unkept_video_gets_a_fresh_date(conn, settings, src, monkeypatch):
    add_asset(conn, settings, src["user_id"], src["id"], "video", "video.mp4", PAST)
    refetch(conn, settings, src, monkeypatch)
    r = conn.execute(
        "SELECT keep, expires_at FROM media_assets WHERE source_id = %s AND kind = 'video'",
        (src["id"],),
    ).fetchone()
    assert r["keep"] in (False, 0) and r["expires_at"] is not None


@pytest.fixture
def upload(conn, settings):
    return make_source(conn, settings, key="up1", platform="file")


def test_upload_import_sets_no_expiry_and_is_never_swept(conn, settings, upload, monkeypatch):
    refetch(conn, settings, upload, monkeypatch, "_import_file")
    r = conn.execute(
        "SELECT expires_at FROM media_assets WHERE source_id = %s AND kind = 'video'",
        (upload["id"],),
    ).fetchone()
    assert r["expires_at"] is None
    assert retention.sweep(conn, settings)["deleted"] == 0


def test_due_sql_skips_uploads_even_with_a_date(conn, settings, upload):
    aid, p = add_asset(conn, settings, upload["user_id"], upload["id"], "video", "v.mp4", PAST)
    assert retention.sweep(conn, settings) == {"deleted": 0, "missing": 0, "skipped": 0}
    assert p.exists() and row(conn, aid)["deleted_at"] is None


def test_migration_clears_expiry_of_uploads(conn, settings, upload):
    aid, _ = add_asset(conn, settings, upload["user_id"], upload["id"], "video", "v.mp4", PAST)
    name = (
        "0012_media_lifecycle.sql"
        if db.is_sqlite_url(settings.database_url)
        else "0039_media_lifecycle.sql"
    )
    folder = "migrations_sqlite" if db.is_sqlite_url(settings.database_url) else "migrations"
    text = (Path(retention.__file__).parent / folder / name).read_text()
    for stmt in text[text.index("UPDATE media_assets") :].split(";"):
        if stmt.strip():
            conn.execute(stmt)
    conn.commit()
    assert row(conn, aid)["expires_at"] is None


def test_deleted_upload_message_says_upload_again(conn, settings, upload):
    add_asset(conn, settings, upload["user_id"], upload["id"], "video", "v.mp4", None, write=False)
    conn.execute("UPDATE media_assets SET deleted_at = now() WHERE source_id = %s", (upload["id"],))
    conn.commit()
    with pytest.raises(ReprocessError, match="upload the file again"):
        pipeline.reprocess(conn, settings, upload, "media")
    conn.rollback()
    with pytest.raises(PermanentError, match="upload the file again"):
        REGISTRY["media"](ctx_for(conn, settings, upload))


def test_unkeep_gives_a_grace_period(web, conn):
    uid, sid = web["uids"]["leon"], web["sids"]["leon"]
    conn.execute(
        "UPDATE media_assets SET expires_at = %s, keep = true WHERE id = %s", (PAST, web["vid"])
    )
    conn.commit()
    assert media.set_keep(conn, uid, sid, False)
    conn.commit()
    got = row(conn, web["vid"])
    got_exp = (
        got["expires_at"] if got["expires_at"].tzinfo else got["expires_at"].replace(tzinfo=UTC)
    )
    assert got["keep"] in (False, 0)
    assert got_exp > datetime.now(UTC) + timedelta(days=retention.GRACE_DAYS - 1)
    # a date further away stays
    far = datetime.now(UTC) + timedelta(days=80)
    conn.execute(
        "UPDATE media_assets SET expires_at = %s, keep = true WHERE id = %s", (far, web["vid"])
    )
    conn.commit()
    media.set_keep(conn, uid, sid, False)
    conn.commit()
    got_exp = row(conn, web["vid"])["expires_at"]
    got_exp = got_exp if got_exp.tzinfo else got_exp.replace(tzinfo=UTC)
    assert abs((got_exp - far).total_seconds()) < 1


def test_playable_video_needs_the_file(web, conn, settings):
    from reeldex.storage import MediaStore

    store = MediaStore(settings.media_dir)
    uid, sid = web["uids"]["leon"], web["sids"]["leon"]
    assert media.playable_video(conn, uid, sid, store)
    web["vpath"].unlink()
    assert media.playable_video(conn, uid, sid, store) is None
    r = web["client"].get(f"/sources/{sid}", headers=LEON)
    assert r.status_code == 200 and "<video" not in r.text


def test_video_route_odd_ranges(web):
    c, sid = web["client"], web["sids"]["leon"]
    r = c.get(f"/media/video/{sid}", headers={**LEON, "Range": "bytes=-100"})
    assert r.status_code == 206 and r.content == VIDEO[-100:]
    r = c.get(f"/media/video/{sid}", headers={**LEON, "Range": "bytes=5000-6000"})
    assert r.status_code == 416
    assert r.headers["content-range"] == f"bytes */{len(VIDEO)}"
    r = c.get(f"/media/video/{sid}", headers={**LEON, "Range": "bytes=abc"})
    assert r.status_code == 400


def test_refetched_kept_video_expires_again_after_unkeep(conn, settings, src, monkeypatch):
    add_asset(conn, settings, src["user_id"], src["id"], "video", "video.mp4", PAST, keep=True)
    refetch(conn, settings, src, monkeypatch)
    assert media.set_keep(conn, src["user_id"], src["id"], False)
    conn.commit()
    r = conn.execute(
        "SELECT keep, expires_at FROM media_assets WHERE source_id = %s AND kind = 'video'",
        (src["id"],),
    ).fetchone()
    assert r["keep"] in (False, 0) and r["expires_at"] is not None
