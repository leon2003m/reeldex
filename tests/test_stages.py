import wave

import pytest

from reeldex.pipeline import ingest
from reeldex.stages import fetch
from reeldex.stages.base import PermanentError
from reeldex.worker import process_one

pytestmark = pytest.mark.portable


def run_all(conn, settings):
    while process_one(conn, settings):
        pass


def test_local_file_end_to_end_media(conn, settings, test_video):
    res = ingest(conn, settings, str(test_video), "u")
    assert res.source_key.startswith("file:")
    assert not ingest(conn, settings, str(test_video), "u").created  # same content: dedup
    run_all(conn, settings)

    src = conn.execute("SELECT * FROM sources WHERE id = %s", (res.source_id,)).fetchone()
    assert src["status"] == "done", src["error"]
    assert src["title"] == "test" and 7 < src["duration_s"] < 9

    assets = conn.execute(
        "SELECT * FROM media_assets WHERE source_id = %s ORDER BY kind", (res.source_id,)
    ).fetchall()
    kinds = [a["kind"] for a in assets]
    assert kinds.count("audio") == 1 and kinds.count("video") == 1
    frames = [a for a in assets if a["kind"] == "frame"]
    assert 3 <= len(frames) <= settings.max_frames

    root = settings.media_dir.resolve()
    for a in assets:
        assert not a["path"].startswith("/") and ".." not in a["path"]
        assert (root / a["path"]).is_file()
    video = next(a for a in assets if a["kind"] == "video")
    days = (video["expires_at"] - src["created_at"]).days
    assert 89 <= days <= 90
    assert all(a["expires_at"] is None for a in assets if a["kind"] != "video")

    audio = next(a for a in assets if a["kind"] == "audio")
    with wave.open(str(root / audio["path"])) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert 7 < w.getnframes() / 16000 < 9
    ts = [f["meta"]["t"] for f in frames]
    assert ts == sorted(ts) and ts[0] < 0.5 and ts[-1] > 4  # covers the red scene after the cut

    # re-running the media stage is idempotent (no duplicate rows)
    conn.execute("UPDATE jobs SET state = 'queued' WHERE stage = 'media'")
    conn.commit()
    run_all(conn, settings)
    n = conn.execute(
        "SELECT count(*) AS n FROM media_assets WHERE source_id = %s", (res.source_id,)
    ).fetchone()["n"]
    assert n == len(assets)


def test_frame_cap_and_dedup(conn, settings, test_video):
    settings.max_frames = 4
    settings.frame_interval_s = 0.5
    res = ingest(conn, settings, str(test_video), "u")
    run_all(conn, settings)
    n = conn.execute(
        "SELECT count(*) AS n FROM media_assets WHERE source_id = %s AND kind = 'frame'",
        (res.source_id,),
    ).fetchone()["n"]
    assert 3 <= n <= 4


def test_expired_cookies_fail_visibly_and_file_untouched(conn, settings):
    settings.secrets_dir.mkdir(parents=True)
    ck = settings.secrets_dir / "instagram.cookies.txt"
    ck.write_text(
        "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t1000\tsessionid\tSECRET\n"
    )
    before = ck.read_bytes()
    res = ingest(conn, settings, "https://www.instagram.com/reel/C1a2B3c4D5e/", "u")
    job = process_one(conn, settings)
    assert job["outcome"] == "failed"  # permanent: no retries, no network
    src = conn.execute(
        "SELECT status, error FROM sources WHERE id = %s", (res.source_id,)
    ).fetchone()
    assert src["status"] == "failed"
    assert "cookies unusable" in src["error"] and "expired" in src["error"]
    assert "SECRET" not in src["error"]
    assert ck.read_bytes() == before


def test_missing_cookie_message_is_clear(monkeypatch, conn, settings):
    def fake(url, outdir, s, cookiefile):
        raise RuntimeError("ERROR: [Youtube] x: login required to view this content")

    monkeypatch.setattr(fetch, "_ydl_download", fake)
    ingest(conn, settings, "https://www.youtube.com/watch?v=jNQXAC9IVRw", "u")
    assert process_one(conn, settings)["outcome"] == "failed"
    err = conn.execute("SELECT last_error FROM jobs WHERE stage = 'fetch'").fetchone()["last_error"]
    assert "Youtube returned no video" in err and "doesn't exist" in err
    assert "youtube.cookies.txt" in err and "login required" in err


def test_cookie_check_helper(tmp_path):
    ok = tmp_path / "ok.txt"
    ok.write_text(".x.com\tTRUE\t/\tTRUE\t4102444800\ta\tb\n")
    assert fetch.check_cookie_file(ok) is None
    empty = tmp_path / "e.txt"
    empty.write_text("# Netscape HTTP Cookie File\n")
    assert fetch.check_cookie_file(empty) == "cookie file is empty"
    with pytest.raises(PermanentError):
        raise PermanentError("x")


def test_uploaded_file_keeps_original_filename(conn, settings, test_video, tmp_path):
    stored = tmp_path / "0123456789abcdef.mp4"  # bot inbox naming: uuid stem
    stored.write_bytes(test_video.read_bytes())
    res = ingest(conn, settings, str(stored), "u", filename="My Holiday Clip.final.MOV")
    run_all(conn, settings)
    src = conn.execute("SELECT title, status, error FROM sources WHERE id = %s",
                       (res.source_id,)).fetchone()  # fmt: skip
    assert src["status"] == "done", src["error"]
    assert src["title"] == "My Holiday Clip.final"
