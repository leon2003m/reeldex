"""asr stage against the faked reeldex-asr service (conftest)."""

import pytest
from test_knowledge_stages import ctx_for, make_source, run_stage

from reeldex.stages import REGISTRY
from reeldex.stages.base import PermanentError

pytestmark = pytest.mark.portable


def add_audio(conn, settings, source):
    ctx = ctx_for(conn, settings, source)
    path = ctx.source_dir / "audio.wav"
    path.write_bytes(b"RIFF" + b"\0" * 200)
    ctx.add_asset("audio", path)
    conn.commit()


def transcript(conn, source):
    return conn.execute(
        "SELECT * FROM transcripts WHERE source_id = %s", (source["id"],)
    ).fetchone()


def test_asr_success_and_idempotent(conn, settings, fake_services):
    src = make_source(conn, settings)
    add_audio(conn, settings, src)
    run_stage(conn, settings, src, "asr")
    run_stage(conn, settings, src, "asr")
    assert conn.execute("SELECT count(*) AS n FROM transcripts").fetchone()["n"] == 1
    tr = transcript(conn, src)
    assert tr["language"] == "en"
    assert tr["segments"] == [{"id": 0, "start": 0.0, "end": 2.5, "text": "Hello there."}]
    q = fake_services.asr_calls[0]["query"]
    assert q == {"output": "json", "task": "transcribe"}
    assert b"audio_file" in fake_services.asr_calls[0]["body"]


def test_asr_options_and_speaker(conn, settings, fake_services):
    settings.asr_diarize, settings.asr_language = True, "de"
    fake_services.asr_json = {"language": "de", "segments": [
        {"id": 0, "start": 0, "end": 1, "text": "Hallo", "speaker": "SPEAKER_00"}]}  # fmt: skip
    src = make_source(conn, settings)
    add_audio(conn, settings, src)
    run_stage(conn, settings, src, "asr")
    q = fake_services.asr_calls[0]["query"]
    assert q["diarize"] == "true" and q["language"] == "de"
    assert transcript(conn, src)["segments"][0]["speaker"] == "SPEAKER_00"


def test_asr_no_audio_and_silent(conn, settings, fake_services):
    src = make_source(conn, settings)
    run_stage(conn, settings, src, "asr")  # no audio asset
    assert transcript(conn, src)["segments"] == []
    assert not fake_services.asr_calls

    add_audio(conn, settings, src)
    fake_services.asr_json = {"text": "", "language": "en", "duration": 3.0, "segments": []}
    run_stage(conn, settings, src, "asr")  # silent audio
    assert transcript(conn, src)["segments"] == []


def test_asr_415_is_permanent(conn, settings, fake_services):
    fake_services.asr_status = 415
    src = make_source(conn, settings)
    add_audio(conn, settings, src)
    with pytest.raises(PermanentError, match="415"):
        REGISTRY["asr"](ctx_for(conn, settings, src))


@pytest.mark.parametrize("status", [503, 500])
def test_asr_5xx_is_retryable(conn, settings, fake_services, status):
    fake_services.asr_status = status
    src = make_source(conn, settings)
    add_audio(conn, settings, src)
    with pytest.raises(RuntimeError) as ei:
        REGISTRY["asr"](ctx_for(conn, settings, src))
    assert not isinstance(ei.value, PermanentError) and str(status) in str(ei.value)


def test_asr_keeps_a_stored_transcript_when_the_audio_file_is_gone(conn, settings, fake_services):
    src = make_source(conn, settings)
    add_audio(conn, settings, src)
    run_stage(conn, settings, src, "asr")
    before = transcript(conn, src)
    (ctx_for(conn, settings, src).source_dir / "audio.wav").unlink()
    calls = len(fake_services.asr_calls)
    run_stage(conn, settings, src, "asr")
    after = transcript(conn, src)
    assert (after["language"], after["segments"]) == (before["language"], before["segments"])
    assert len(fake_services.asr_calls) == calls


def test_asr_clients_trust_the_internal_ca(tmp_path, settings, monkeypatch):
    """reeldex-asr sits behind the internal CA like the LLM endpoint, so both ASR clients must use
    the configured CA file (llm_ca_file), not only the default trust store."""
    import asyncio
    import ssl

    import certifi
    import httpx

    from reeldex.stages import asr

    settings.llm_ca_file = certifi.where()  # any valid PEM bundle
    seen = []

    class Stop(Exception):
        pass

    def grab(cls):
        init = cls.__init__

        def wrapped(self, *a, **kw):
            seen.append(kw.get("verify"))
            init(self, *a, **kw)
            raise Stop

        monkeypatch.setattr(cls, "__init__", wrapped)

    grab(httpx.Client)
    grab(httpx.AsyncClient)
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF")
    with pytest.raises(Stop):
        asr.transcribe(settings, audio)
    with pytest.raises(Stop):
        asyncio.run(asr.transcribe_voice(settings, b"x", "a.webm", "audio/webm"))
    assert len(seen) == 2 and all(isinstance(v, ssl.SSLContext) for v in seen)
