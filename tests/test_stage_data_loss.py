"""Stages must not destroy good stored data when input is missing or a service fails."""

import pytest
from test_knowledge_stages import (
    add_frame,
    ctx_for,
    entry,
    make_source,
    run_stage,
    set_transcript,
)

from reeldex.stages import REGISTRY, fetch

pytestmark = pytest.mark.portable


def count(conn, table, source):
    return conn.execute(
        f"SELECT count(*) AS n FROM {table} WHERE source_id = %s",  # noqa: S608
        (source["id"],),
    ).fetchone()["n"]


def test_failed_redownload_keeps_the_old_video(monkeypatch, conn, settings):
    src = make_source(conn, settings)
    ctx = ctx_for(conn, settings, src)
    video = ctx.source_dir / "video.mp4"
    video.write_bytes(b"old video")
    ctx.add_asset("video", video)
    conn.commit()

    def boom(url, outdir, s, cookiefile):
        (outdir / "video.mp4").write_bytes(b"half")
        raise RuntimeError("network down")

    monkeypatch.setattr(fetch, "_ydl_download", boom)
    with pytest.raises(RuntimeError):
        REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.rollback()
    assert video.read_bytes() == b"old video"
    assert not (ctx.source_dir / ".old-video").exists()
    assert count(conn, "media_assets", src) == 1


def test_asr_missing_audio_file_keeps_the_transcript(conn, settings, fake_services):
    src = make_source(conn, settings)
    set_transcript(conn, src, [{"start": 0, "end": 5, "text": "hello"}])
    ctx = ctx_for(conn, settings, src)
    ctx.add_asset("audio", ctx.source_dir / "audio-gone.wav")  # row, no file
    conn.commit()
    run_stage(conn, settings, src, "asr")
    tr = conn.execute(
        "SELECT segments FROM transcripts WHERE source_id = %s", (src["id"],)
    ).fetchone()
    assert tr["segments"][0]["text"] == "hello"


def test_vision_without_server_keeps_descriptions(conn, settings, fake_services):
    src = make_source(conn, settings)
    add_frame(conn, settings, src, 1, 0.0)
    run_stage(conn, settings, src, "vision")
    assert count(conn, "frame_descriptions", src) == 1
    fake_services.has_vision = False
    run_stage(conn, settings, src, "vision")
    assert count(conn, "frame_descriptions", src) == 1
    # server answers 503: the stage fails and the rolled-back transaction keeps the rows
    fake_services.has_vision = True
    fake_services.chat_status = 503
    with pytest.raises(Exception):  # noqa: B017
        run_stage(conn, settings, src, "vision")
    conn.rollback()
    assert count(conn, "frame_descriptions", src) == 1


def test_vision_with_frame_files_gone_keeps_descriptions(conn, settings, fake_services):
    src = make_source(conn, settings)
    add_frame(conn, settings, src, 1, 0.0)
    run_stage(conn, settings, src, "vision")
    for f in ctx_for(conn, settings, src).source_dir.glob("frame_*.jpg"):
        f.unlink()
    run_stage(conn, settings, src, "vision")
    assert count(conn, "frame_descriptions", src) == 1


def test_ocr_with_frame_files_gone_keeps_texts(conn, settings):
    src = make_source(conn, settings)
    add_frame(conn, settings, src, 1, 0.0, "Visit Cafe Luna Berlin")
    run_stage(conn, settings, src, "ocr")
    assert count(conn, "ocr_texts", src) == 1
    for f in ctx_for(conn, settings, src).source_dir.glob("frame_*.jpg"):
        f.unlink()
    run_stage(conn, settings, src, "ocr")
    assert count(conn, "ocr_texts", src) == 1


def test_upsert_without_extraction_row_keeps_entries(conn, settings, fake_services):
    src = make_source(conn, settings)
    set_transcript(conn, src, [{"start": 0, "end": 5, "text": "hello"}])
    fake_services.chat_json = {"source_summary": "s", "entries": [entry(title="ripgrep")]}
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    assert count(conn, "evidence", src) == 1
    conn.execute("DELETE FROM extractions WHERE source_id = %s", (src["id"],))
    conn.commit()
    run_stage(conn, settings, src, "upsert")
    assert count(conn, "evidence", src) == 1
    assert conn.execute("SELECT count(*) AS n FROM entries").fetchone()["n"] == 1


def test_failed_redownload_restores_every_old_video_file(monkeypatch, conn, settings):
    src = make_source(conn, settings)
    ctx = ctx_for(conn, settings, src)
    (ctx.source_dir / "video.mp4").write_bytes(b"old mp4")
    (ctx.source_dir / "video.m4a").write_bytes(b"old m4a")

    def boom(url, outdir, s, cookiefile):
        (outdir / "video.webm").write_bytes(b"half")
        raise RuntimeError("network down")

    monkeypatch.setattr(fetch, "_ydl_download", boom)
    with pytest.raises(RuntimeError):
        REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.rollback()
    assert (ctx.source_dir / "video.mp4").read_bytes() == b"old mp4"
    assert (ctx.source_dir / "video.m4a").read_bytes() == b"old m4a"
    assert not (ctx.source_dir / "video.webm").exists()
    assert not (ctx.source_dir / ".old-video").exists()


def test_killed_run_leftovers_are_restored_before_the_next_fetch(monkeypatch, conn, settings):
    src = make_source(conn, settings)
    ctx = ctx_for(conn, settings, src)
    aside = ctx.source_dir / ".old-video"
    aside.mkdir()
    (aside / "video.mp4").write_bytes(b"only copy")  # previous run died after the set-aside

    def boom(url, outdir, s, cookiefile):
        raise RuntimeError("network down")

    monkeypatch.setattr(fetch, "_ydl_download", boom)
    with pytest.raises(RuntimeError):
        REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.rollback()
    assert (ctx.source_dir / "video.mp4").read_bytes() == b"only copy"
    assert not aside.exists()


def test_vision_with_no_frames_left_drops_stale_descriptions(conn, settings, fake_services):
    src = make_source(conn, settings)
    add_frame(conn, settings, src, 1, 0.0)
    run_stage(conn, settings, src, "vision")
    assert count(conn, "frame_descriptions", src) == 1
    conn.execute("DELETE FROM media_assets WHERE source_id = %s AND kind = 'frame'", (src["id"],))
    conn.commit()
    run_stage(conn, settings, src, "vision")
    assert count(conn, "frame_descriptions", src) == 0


def test_vision_disabled_drops_stale_descriptions(conn, settings, fake_services):
    src = make_source(conn, settings)
    add_frame(conn, settings, src, 1, 0.0)
    run_stage(conn, settings, src, "vision")
    assert count(conn, "frame_descriptions", src) == 1
    settings.vision_max_frames = 0
    run_stage(conn, settings, src, "vision")
    assert count(conn, "frame_descriptions", src) == 0


def test_killed_run_with_partial_download_still_restores_the_aside(monkeypatch, conn, settings):
    src = make_source(conn, settings)
    ctx = ctx_for(conn, settings, src)
    aside = ctx.source_dir / ".old-video"
    aside.mkdir()
    (aside / "video.mp4").write_bytes(b"good copy")
    (ctx.source_dir / "video.mp4.part").write_bytes(b"half")  # the killed download
    (ctx.source_dir / "video.mp4").write_bytes(b"truncated")

    def boom(url, outdir, s, cookiefile):
        raise RuntimeError("network down")

    monkeypatch.setattr(fetch, "_ydl_download", boom)
    with pytest.raises(RuntimeError):
        REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.rollback()
    assert (ctx.source_dir / "video.mp4").read_bytes() == b"good copy"
    assert not (ctx.source_dir / "video.mp4.part").exists()
    assert not aside.exists()


def _redownload_ok(monkeypatch):
    def ok(url, outdir, s, cookiefile):
        (outdir / "video.mp4").write_bytes(b"new video")
        return {"title": "t", "duration": 5}

    monkeypatch.setattr(fetch, "_ydl_download", ok)


def _source_with_old_video(conn, settings):
    src = make_source(conn, settings)
    ctx = ctx_for(conn, settings, src)
    (ctx.source_dir / "video.mp4").write_bytes(b"old video")
    ctx.add_asset("video", ctx.source_dir / "video.mp4", meta={"bytes": 9})
    conn.commit()
    return src, ctx.source_dir


def _fail_download(monkeypatch):
    def boom(url, outdir, s, cookiefile):
        raise RuntimeError("network down")

    monkeypatch.setattr(fetch, "_ydl_download", boom)


def test_rollback_after_successful_redownload_keeps_the_old_video(monkeypatch, conn, settings):
    src, outdir = _source_with_old_video(conn, settings)
    _redownload_ok(monkeypatch)
    REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.rollback()  # the job did not commit (stale claim, kill, commit error)
    assert (outdir / ".old-video" / "video.mp4").read_bytes() == b"old video"
    # the retry puts the old copy back before it downloads again
    _fail_download(monkeypatch)
    with pytest.raises(RuntimeError):
        REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.rollback()
    assert (outdir / "video.mp4").read_bytes() == b"old video"


def test_committed_but_unflushed_aside_is_not_restored_over_the_new_video(
    monkeypatch, conn, settings
):
    src, outdir = _source_with_old_video(conn, settings)
    _redownload_ok(monkeypatch)
    REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.commit()  # committed, then the process died before flush_discards
    assert (outdir / ".old-video" / "video.mp4").exists()
    _fail_download(monkeypatch)
    with pytest.raises(RuntimeError):
        REGISTRY["fetch"](ctx_for(conn, settings, src))
    conn.rollback()
    assert (outdir / "video.mp4").read_bytes() == b"new video"  # the stale copy did not return


def test_successful_redownload_drops_the_old_video_only_after_flush(monkeypatch, conn, settings):
    src, outdir = _source_with_old_video(conn, settings)
    _redownload_ok(monkeypatch)
    ctx = ctx_for(conn, settings, src)
    REGISTRY["fetch"](ctx)
    conn.commit()
    ctx.flush_discards()
    assert (outdir / "video.mp4").read_bytes() == b"new video"
    assert not any((outdir / ".old-video").iterdir())


def test_snapshot_success_keeps_the_old_video_a_media_row_points_at(conn, settings):
    src, outdir = _source_with_old_video(conn, settings)
    ctx = ctx_for(conn, settings, src)
    with fetch._Snapshot(ctx):
        assert not (outdir / "video.mp4").exists()  # moved aside, the row still names it
    conn.commit()
    ctx.flush_discards()
    assert (outdir / "video.mp4").read_bytes() == b"old video"


def test_flush_discards_keeps_a_file_a_media_row_points_at(conn, settings):
    src = make_source(conn, settings)
    ctx = ctx_for(conn, settings, src)
    kept, gone = ctx.source_dir / "audio.wav", ctx.source_dir / "other.wav"
    kept.write_bytes(b"x")
    gone.write_bytes(b"y")
    ctx.add_asset("audio", kept)
    ctx.discard(kept)
    ctx.discard(gone)
    conn.commit()
    ctx.flush_discards()
    assert kept.exists()
    assert not gone.exists()


def test_cookie_file_with_only_httponly_session_cookies_is_not_empty(tmp_path):
    f = tmp_path / "youtube.cookies.txt"
    f.write_text("# Netscape HTTP Cookie File\n#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n")
    assert fetch.check_cookie_file(f) is None
