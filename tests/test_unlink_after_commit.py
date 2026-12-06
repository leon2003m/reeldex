"""Files go only after the database change that stops referencing them is committed."""

import pytest
from test_entry_merge import two  # noqa: F401 - fixture
from test_knowledge_stages import ctx_for, make_source

from reeldex import removal
from reeldex.merge import merge_entries
from reeldex.stages.render import Vault

pytestmark = pytest.mark.portable


@pytest.fixture
def failing_commit(conn, monkeypatch):
    """The next commit fails, as a dropped database would."""

    def boom(self):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(type(conn), "commit", boom)
    return lambda: monkeypatch.undo()


def note(settings, e):
    vault = Vault(settings.vault_dir)
    rel = vault.name_for(e["type"], e["id"], e["payload"].get("title") or e["natural_key"])
    vault.write(rel, f"---\nreeldex_id: {e['id']}\n---\n# x\n")
    return vault.root / f"{rel}.md"


def entry_row(conn, eid):
    return conn.execute("SELECT * FROM entries WHERE id = %s", (eid,)).fetchone()


def test_removal_keeps_the_note_when_the_commit_fails(conn, settings, two, failing_commit):  # noqa: F811
    path = note(settings, entry_row(conn, two["gone"]))
    with pytest.raises(RuntimeError):
        removal.remove_entries(conn, settings, two["uid"], [two["gone"]])
    assert path.is_file()
    failing_commit()
    conn.rollback()
    removal.remove_entries(conn, settings, two["uid"], [two["gone"]])
    assert not path.exists()


def test_merge_keeps_the_note_when_the_commit_fails(conn, settings, two, failing_commit):  # noqa: F811
    path = note(settings, entry_row(conn, two["gone"]))
    with pytest.raises(RuntimeError):
        merge_entries(conn, settings, two["uid"], two["keep"], [two["gone"]])
    assert path.is_file()
    failing_commit()
    conn.rollback()
    merge_entries(conn, settings, two["uid"], two["keep"], [two["gone"]])
    assert not path.exists()


def frame(ctx, name="frame_0001.jpg"):
    d = ctx.source_dir / "frames"
    d.mkdir(exist_ok=True)
    f = d / name
    f.write_bytes(b"x" * 200)
    ctx.add_asset("frame", f, meta={"index": 1})
    ctx.conn.commit()
    return f


def test_cleared_asset_file_is_deleted_only_after_the_commit(conn, settings):
    ctx = ctx_for(conn, settings, make_source(conn, settings))
    f = frame(ctx)
    ctx.clear_assets("frame")
    assert f.is_file()  # the stage can still fail and roll the row back
    conn.commit()
    ctx.flush_discards()
    assert not f.exists()


def test_rolled_back_clear_keeps_the_file(conn, settings):
    ctx = ctx_for(conn, settings, make_source(conn, settings))
    f = frame(ctx)
    ctx.clear_assets("frame")
    conn.rollback()  # the job failed: the row is back
    ctx.flush_discards()  # even if flushed, the row that points at the file protects it
    assert f.is_file()


def test_file_the_rerun_wrote_again_survives_the_flush(conn, settings):
    ctx = ctx_for(conn, settings, make_source(conn, settings))
    f = frame(ctx)
    ctx.clear_assets("frame")
    ctx.add_asset("frame", f, meta={"index": 1})  # same name, new row
    conn.commit()
    ctx.flush_discards()
    assert f.is_file()


def test_bad_picture_does_not_clobber_the_earlier_frame(conn, settings):
    from reeldex.stages import nonvideo

    ctx = ctx_for(conn, settings, make_source(conn, settings))
    f = frame(ctx)
    assert not nonvideo._add_image(ctx, b"not an image" * 20, 1)
    assert f.read_bytes() == b"x" * 200
    assert [p.name for p in f.parent.iterdir()] == [f.name]


def test_failed_job_that_cleared_frames_keeps_the_files(conn, settings, monkeypatch):
    from reeldex import queue
    from reeldex.stages import REGISTRY
    from reeldex.stages.nonvideo import _clear_frames
    from reeldex.worker import process_one

    src = make_source(conn, settings)
    f = frame(ctx_for(conn, settings, src))
    queue.enqueue(conn, src["user_id"], src["id"], "fetch", settings)
    conn.commit()

    def stage(ctx):
        _clear_frames(ctx)
        raise RuntimeError("download failed")

    monkeypatch.setitem(REGISTRY, "fetch", stage)
    process_one(conn, settings)
    assert f.is_file()
    assert conn.execute("SELECT count(*) AS n FROM media_assets WHERE source_id = %s",
                        (src["id"],)).fetchone()["n"] == 1
