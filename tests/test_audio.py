"""Voice messages and audio uploads: bot routing (note vs capture) and the audio-only pipeline."""

import shutil
import subprocess
from types import SimpleNamespace

import pytest
import test_bot as test_bot_module
from nio import RoomMessageAudio
from test_bot import (
    CROSS,
    HOURGLASS,
    LEON,
    NOTE,
    ROOM,
    YT,
    count,
    notes,
    reactions,
    replies,
    run_event,
    text_event,
)
from test_knowledge_stages import ctx_for, make_source

from reeldex.bot.core import check_upload, is_voice
from reeldex.pipeline import ingest
from reeldex.stages import ocr, vision
from reeldex.stages.fetch import upload_title
from reeldex.stages.media import has_video
from reeldex.worker import process_one

pytestmark = pytest.mark.portable

MB = 2**20
bot = pytest.fixture(test_bot_module.bot.__wrapped__)


@pytest.fixture(scope="session")
def voice_ogg(tmp_path_factory):
    out = tmp_path_factory.mktemp("aud") / "voice.ogg"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
         "sine=frequency=300:sample_rate=48000:duration=2", "-c:a", "libopus", str(out)],
        check=True,
    )  # fmt: skip
    return out


def audio_event(
    src, *, voice=True, event_id="$v1", reply_to=None, mime="audio/ogg", body="Voice message"
):
    content = {"msgtype": "m.audio", "body": body, "url": "mxc://hs/abc",
               "info": {"mimetype": mime, "size": src.stat().st_size}}  # fmt: skip
    if voice:
        content["org.matrix.msc3245.voice"] = {}
    if reply_to:
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    return RoomMessageAudio.from_dict(
        {"type": "m.room.message", "event_id": event_id, "sender": LEON,
         "origin_server_ts": 1, "content": content}
    )  # fmt: skip


def give_downloads(bot, src):
    async def download(mxc, save_to):
        shutil.copyfile(src, save_to)
        return SimpleNamespace(body=b"x")

    bot.client.download = download


def inbox_files(bot):
    d = bot.settings.media_dir / "inbox"
    return list(d.iterdir()) if d.exists() else []


def run_all(conn, settings):
    while process_one(conn, settings):
        pass


def test_check_upload_audio():
    assert check_upload("a.mp3", "audio/mpeg", 5, MB) == (None, ".mp3")
    assert check_upload("Voice message", "audio/ogg; codecs=opus", 5, MB) == (None, ".ogg")
    assert check_upload("x.M4A", "application/octet-stream", None, MB) == (None, ".m4a")
    assert check_upload("clip", "audio/x-flac", 5, MB) == (None, ".flac")
    assert check_upload("a.opus", "", 5, MB) == (None, ".opus")
    assert check_upload("a.mp4", "video/mp4", 5, MB) == (None, ".mp4")
    assert "too large" in check_upload("a.wav", "audio/wav", 11 * MB, 10 * MB)[0]
    for name, mime in (("a.pdf", "application/pdf"), ("a.txt", "text/plain"),
                       ("a.png", "image/png"), ("a.bin", None)):  # fmt: skip
        assert check_upload(name, mime, 5, MB)[0].startswith("not a video or audio")


def test_is_voice(voice_ogg):
    assert is_voice(audio_event(voice_ogg))
    assert not is_voice(audio_event(voice_ogg, voice=False))
    assert not is_voice(text_event(LEON, "hi"))


def test_voice_reply_to_capture_becomes_note(bot, conn, voice_ogg, fake_services):
    give_downloads(bot, voice_ogg)
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, audio_event(voice_ogg, reply_to="$link"))
    assert notes(conn) == ["Hello there."]
    assert reactions(bot.client)[-1] == NOTE
    assert count(conn, "sources") == 1
    assert len(fake_services.asr_calls) == 1
    assert inbox_files(bot) == []  # audio is not kept
    n = conn.execute("SELECT room_id, event_id FROM source_notes").fetchone()
    assert (n["room_id"], n["event_id"]) == (ROOM, "$v1")


def test_voice_in_window_becomes_note_outside_is_capture(bot, conn, voice_ogg):
    give_downloads(bot, voice_ogg)
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, audio_event(voice_ogg, event_id="$v1"))
    assert notes(conn) == ["Hello there."] and count(conn, "sources") == 1
    conn.execute("UPDATE capture_origins SET created_at = now() - interval '11 minutes'")
    conn.commit()
    run_event(bot, audio_event(voice_ogg, event_id="$v2"))
    assert count(conn, "source_notes") == 1  # not a note any more
    assert count(conn, "sources") == 2
    src = conn.execute("SELECT * FROM sources WHERE platform = 'file'").fetchone()
    assert src["meta"]["original_name"].startswith("Voice memo ")
    assert src["meta"]["original_name"].endswith(".ogg")
    assert HOURGLASS in reactions(bot.client)


def test_voice_without_any_capture_is_standalone(bot, conn, voice_ogg):
    give_downloads(bot, voice_ogg)
    run_event(bot, audio_event(voice_ogg))
    assert count(conn, "sources") == 1 and count(conn, "source_notes") == 0
    o = conn.execute("SELECT * FROM capture_origins").fetchone()
    assert (o["event_id"], o["reaction_key"]) == ("$v1", HOURGLASS)


def test_voice_reply_to_unknown_message_is_capture(bot, conn, voice_ogg):
    give_downloads(bot, voice_ogg)
    run_event(bot, audio_event(voice_ogg, reply_to="$unknown"))
    assert count(conn, "sources") == 1 and count(conn, "source_notes") == 0


def test_non_voice_audio_upload_is_always_capture(bot, conn, voice_ogg):
    give_downloads(bot, voice_ogg)
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, audio_event(voice_ogg, voice=False, mime="audio/mpeg", body="talk.mp3"))
    assert count(conn, "source_notes") == 0 and count(conn, "sources") == 2
    src = conn.execute("SELECT * FROM sources WHERE platform = 'file'").fetchone()
    assert src["meta"]["original_name"] == "talk.mp3"


def test_voice_note_asr_failure_replies_and_reacts(bot, conn, voice_ogg, fake_services):
    give_downloads(bot, voice_ogg)
    fake_services.asr_status = 500
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, audio_event(voice_ogg, reply_to="$link"))
    assert count(conn, "source_notes") == 0
    assert "Could not transcribe" in replies(bot.client)[-1]
    assert reactions(bot.client)[-1] == CROSS
    assert inbox_files(bot) == []


def test_voice_note_empty_transcript_fails_softly(bot, conn, voice_ogg, fake_services):
    give_downloads(bot, voice_ogg)
    fake_services.asr_json = {"language": "en", "segments": []}
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, audio_event(voice_ogg, reply_to="$link"))
    assert count(conn, "source_notes") == 0
    assert reactions(bot.client)[-1] == CROSS and inbox_files(bot) == []


def test_audio_only_pipeline(conn, settings, voice_ogg, tmp_path, fake_services):
    assert not has_video(voice_ogg)
    stored = tmp_path / "0123abcd.ogg"
    shutil.copyfile(voice_ogg, stored)
    res = ingest(conn, settings, str(stored), "u", filename="Voice memo 2026-11-07 14:03.ogg")
    run_all(conn, settings)
    src = conn.execute("SELECT * FROM sources WHERE id = %s", (res.source_id,)).fetchone()
    assert src["status"] == "done", src["error"]
    assert src["title"] == "Voice memo 2026-11-07 14:03"
    assert 1 < src["duration_s"] < 3
    rows = conn.execute("SELECT kind FROM media_assets WHERE source_id = %s", (res.source_id,))
    assert sorted(r["kind"] for r in rows) == ["audio", "video"]  # original retained, no frames
    assert not any("image_url" in str(c) for c in fake_services.chat_calls)  # no vision calls
    assert count(conn, "transcripts") == 1


def test_audio_with_cover_art_is_audio_only(tmp_path, voice_ogg):
    mp3 = tmp_path / "cover.mp3"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(voice_ogg), "-f", "lavfi",
         "-i", "color=c=red:size=64x64", "-map", "0:a", "-map", "1:v", "-frames:v", "1",
         "-c:a", "libmp3lame", "-c:v", "mjpeg", "-disposition:v", "attached_pic", str(mp3)],
        check=True,
    )  # fmt: skip
    assert not has_video(mp3)


def test_file_without_streams_fails_permanently(conn, settings, tmp_path):
    junk = tmp_path / "junk.mp3"
    junk.write_bytes(b"not audio at all" * 20)
    res = ingest(conn, settings, str(junk), "u")
    run_all(conn, settings)
    src = conn.execute("SELECT status FROM sources WHERE id = %s", (res.source_id,)).fetchone()
    assert src["status"] == "failed"


def test_ocr_and_vision_skip_without_frames(conn, settings, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not run without frames")

    monkeypatch.setattr(ocr, "get_engine", boom)
    monkeypatch.setattr(vision, "describe_frame", boom)
    ctx = ctx_for(conn, settings, make_source(conn, settings))
    ocr.run(ctx)
    vision.run(ctx)
    assert count(conn, "ocr_texts") == 0 and count(conn, "frame_descriptions") == 0


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("Urlaub Gardasee.mp4", "Urlaub Gardasee"),
        ("../../etc/Urlaub Gardasee.MP4", "Urlaub Gardasee"),
        ("C:\\clips\\Tag 1.mov", "Tag 1"),
        ("bad\x00na\x07me.mp4", "bad na me"),
        ("x" * 500 + ".mp4", "x" * 120),
        ("0f8fad5bd9cb469fa16570867728950e.mp4", None),
        ("0f8fad5b-d9cb-469f-a165-70867728950e.mp4", None),
        ("", None),
        (None, None),
    ],
)
def test_upload_title(name, title):
    assert upload_title(name) == title


def test_upload_named_and_nameless_titles(conn, settings, voice_ogg, tmp_path, fake_services):
    named = tmp_path / "0123456789abcdef0123456789abcdef.ogg"
    shutil.copyfile(voice_ogg, named)
    a = ingest(conn, settings, str(named), "u", filename="Urlaub Gardasee.ogg")
    nameless = tmp_path / "fedcba9876543210fedcba9876543210.ogg"
    nameless.write_bytes(voice_ogg.read_bytes() + b"\0")  # other content, other source
    b = ingest(conn, settings, str(nameless), "u")
    run_all(conn, settings)
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM sources WHERE platform = 'file'")}
    assert rows[a.source_id]["title"] == "Urlaub Gardasee"
    assert not rows[b.source_id]["title"]  # pages show the untitled fallback
