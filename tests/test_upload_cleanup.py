"""Uploads (Matrix/Telegram) are saved to media_dir/inbox and imported into the source's media
dir: the inbox original must not stay behind, reprocess must still work, and deleting a source
or account removes every copy (also an inbox original left by an older import)."""

import shutil

import pytest
from test_audio import run_all, voice_ogg  # noqa: F401, F811  (fixture)

from reeldex import accounts, purge, removal
from reeldex.pipeline import ingest, reprocess

pytestmark = pytest.mark.portable


def upload(conn, settings, voice_ogg, name="0123abcd.ogg"):  # noqa: F811
    inbox = settings.media_dir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    stored = inbox / name
    shutil.copyfile(voice_ogg, stored)
    res = ingest(conn, settings, str(stored), "u", filename="Memo.ogg")
    return res.source_id, stored


def test_import_leaves_no_inbox_file(conn, settings, voice_ogg, fake_services):  # noqa: F811
    sid, stored = upload(conn, settings, voice_ogg)
    assert stored.exists()  # until the job is committed
    run_all(conn, settings)
    assert conn.execute("SELECT status FROM sources WHERE id = %s", (sid,)).fetchone()[
        "status"
    ] == "done"
    assert not stored.exists()
    assert list((settings.media_dir / "inbox").iterdir()) == []
    assert (settings.media_dir / "sources" / str(sid) / "video.ogg").is_file()


def test_reprocess_of_an_upload_still_works(conn, settings, voice_ogg, fake_services):  # noqa: F811
    sid, stored = upload(conn, settings, voice_ogg)
    run_all(conn, settings)
    assert not stored.exists()
    src = conn.execute("SELECT * FROM sources WHERE id = %s", (sid,)).fetchone()
    reprocess(conn, settings, src, "fetch")
    run_all(conn, settings)
    row = conn.execute("SELECT status, error FROM sources WHERE id = %s", (sid,)).fetchone()
    assert row["status"] == "done", row["error"]
    assert (settings.media_dir / "sources" / str(sid) / "video.ogg").is_file()
    assert list((settings.media_dir / "inbox").iterdir()) == []
    assert not (settings.media_dir / "sources" / str(sid) / ".old-video").exists() or not any(
        (settings.media_dir / "sources" / str(sid) / ".old-video").iterdir()
    )


def old_import(conn, settings, voice_ogg):  # noqa: F811
    """An upload imported before the fix: the inbox original is still there."""
    sid, stored = upload(conn, settings, voice_ogg)
    run_all(conn, settings)
    shutil.copyfile(voice_ogg, stored)
    return sid, stored


def test_source_delete_removes_an_old_inbox_original(conn, settings, voice_ogg, fake_services):  # noqa: F811
    sid, stored = old_import(conn, settings, voice_ogg)
    uid = conn.execute("SELECT user_id FROM sources WHERE id = %s", (sid,)).fetchone()["user_id"]
    removal.remove_sources(conn, uid, [sid])
    conn.commit()
    purge.drain(conn, settings)
    assert not stored.exists()
    assert not (settings.media_dir / "sources" / str(sid)).exists()


def test_account_delete_removes_an_old_inbox_original(conn, settings, voice_ogg, fake_services):  # noqa: F811
    sid, stored = old_import(conn, settings, voice_ogg)
    uid = conn.execute("SELECT user_id FROM sources WHERE id = %s", (sid,)).fetchone()["user_id"]
    assert accounts.delete_account(conn, uid)
    conn.commit()
    purge.drain(conn, settings)
    assert not stored.exists()
    assert not (settings.media_dir / "sources" / str(sid)).exists()


@pytest.mark.parametrize("where", ["outside", "symlink"])
def test_purge_never_follows_a_url_outside_the_inbox(conn, settings, tmp_path, where):
    victim = tmp_path / "keep.txt"
    victim.write_text("x")
    url = victim
    if where == "symlink":
        (settings.media_dir / "inbox").mkdir(parents=True, exist_ok=True)
        url = settings.media_dir / "inbox" / "link.ogg"
        url.symlink_to(victim)
    purge.enqueue(conn, "media_dir", purge.UPLOAD_PREFIX + str(url))
    conn.commit()
    purge.drain(conn, settings)
    assert victim.exists()
