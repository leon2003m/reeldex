"""Contract tests against Speakr's ASR connector.

Speakr (src/services/transcription/connectors/asr_endpoint.py) POSTs multipart `audio_file` to
`{base}/asr?encode=true&task=transcribe&output=json[&language=..][&diarize=..][&enable_diarization=..]
[&min_speakers=..][&max_speakers=..][&initial_prompt=..][&hotwords=..][&model=..]` and parses
`text`, `language` and `segments[].{text,speaker,start,end}` (lines 258-325).

Live tests need a running service (ASR_URL, default http://127.0.0.1:18090) and are skipped otherwise.
Set ASR_TEST_AUDIO to a speech file to additionally assert non-empty segments.
"""
import io
import math
import os
import struct
import wave

import httpx
import pytest

from reeldex_asr.diarize import SpeakerTurn, assign_speakers
from reeldex_asr.formats import render
from reeldex_asr.whisper_backend import RawSegment, normalize_language

BASE = os.environ.get("ASR_URL", "http://127.0.0.1:18090")


def speakr_parse(data: dict) -> dict:
    """Faithful re-implementation of ASREndpointConnector._parse_response (Speakr cbc9666)."""
    segments, speakers, last = [], set(), None
    for seg in data["segments"] if isinstance(data.get("segments"), list) else []:
        speaker = seg.get("speaker")
        if speaker is None:
            speaker = last if last is not None else "UNKNOWN_SPEAKER"
        else:
            last = speaker
        text = seg.get("text", "").strip()  # must be str
        speakers.add(speaker)
        segments.append((text, speaker, seg.get("start"), seg.get("end")))
    text = data["text"] if isinstance(data.get("text"), str) else ""
    return {"text": text, "segments": segments, "language": data.get("language")}


def _tone(seconds=2.0) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 20))) for i in range(int(16000 * seconds))))
    return buf.getvalue()


def _up():
    try:
        return httpx.get(BASE + "/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


live = pytest.mark.skipif(not _up(), reason=f"reeldex-asr not running at {BASE}")


@live
def test_health():
    r = httpx.get(BASE + "/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


@live
@pytest.mark.parametrize("diarize", ["false", "true"])
def test_speakr_request_shape_and_response_schema(diarize):
    params = {"encode": "true", "task": "transcribe", "output": "json",
              "diarize": diarize, "enable_diarization": diarize}
    audio = open(os.environ["ASR_TEST_AUDIO"], "rb").read() if os.environ.get("ASR_TEST_AUDIO") else _tone()
    r = httpx.post(BASE + "/asr", params=params, files={"audio_file": ("x.wav", audio, "audio/wav")}, timeout=300)
    assert r.status_code == 200
    d = r.json()
    assert isinstance(d["text"], str)
    assert isinstance(d["segments"], list)
    assert d["language"] is None or isinstance(d["language"], str)
    for s in d["segments"]:
        assert isinstance(s["text"], str)
        assert isinstance(s["start"], (int, float)) and isinstance(s["end"], (int, float))
        assert 0 <= s["start"] <= s["end"]
        if diarize == "true":
            assert s["speaker"].startswith("SPEAKER_")
    parsed = speakr_parse(d)
    if os.environ.get("ASR_TEST_AUDIO"):
        assert parsed["segments"] and parsed["language"]


@live
def test_text_outputs():
    for fmt in ("txt", "srt", "vtt", "tsv"):
        r = httpx.post(BASE + "/asr", params={"output": fmt}, files={"audio_file": ("x.wav", _tone(), "audio/wav")}, timeout=120)
        assert r.status_code == 200


@live
def test_garbage_upload_rejected():
    r = httpx.post(BASE + "/asr", files={"audio_file": ("../../etc/passwd", b"not audio at all", "audio/wav")})
    assert r.status_code == 415


@live
def test_bad_language_rejected():
    r = httpx.post(BASE + "/asr", params={"language": "de;rm"}, files={"audio_file": ("x.wav", _tone(), "audio/wav")})
    assert r.status_code == 422


# ---- offline unit tests -------------------------------------------------------
def test_assign_speakers_by_overlap_and_order():
    segs = [RawSegment(0, 2, "a"), RawSegment(2, 4, "b"), RawSegment(4.5, 5, "c")]
    turns = [SpeakerTurn(0, 1.9, 7), SpeakerTurn(2, 3.0, 3), SpeakerTurn(3.0, 4.0, 7)]
    assert assign_speakers(segs, turns) == ["SPEAKER_00", "SPEAKER_01", "SPEAKER_00"]
    assert assign_speakers(segs, []) == [None, None, None]


def test_formats():
    segs = [{"start": 0.0, "end": 1.5, "text": " hi "}]
    assert "00:00:00,000 --> 00:00:01,500" in render("srt", segs)
    assert render("vtt", segs).startswith("WEBVTT")
    assert render("txt", segs) == "hi\n"


def test_language_normalization():
    assert normalize_language("german") == "de" and normalize_language("en") == "en" and normalize_language(None) is None
