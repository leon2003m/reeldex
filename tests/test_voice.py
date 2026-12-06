"""Dictation: POST /voice/transcribe against the faked reeldex-asr (conftest)."""

import httpx
import pytest
from conftest import SAME

from reeldex.web import app as webapp

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
CLIP = b"\x1aE\xdf\xa3" + b"\x00" * 600  # opaque bytes standing in for a webm clip


def dictate(client, body=CLIP, ctype="audio/webm;codecs=opus", headers=None):
    hdrs = {"Content-Type": ctype, **LEON, **SAME, **(headers or {})}
    return client.post("/voice/transcribe", content=body, headers=hdrs)


def test_returns_the_text_and_sends_the_clip_to_asr(acct_client, fake_services):
    fake_services.asr_json = {"language": "de", "segments": [
        {"id": 0, "start": 0, "end": 1, "text": " Hallo Welt. "},
        {"id": 1, "start": 1, "end": 2, "text": "Zweiter Satz."}]}  # fmt: skip
    r = dictate(acct_client)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "text": "Hallo Welt. Zweiter Satz."}
    assert r.headers["cache-control"] == "no-store"
    call = fake_services.asr_calls[0]
    assert call["query"] == {"output": "json", "task": "transcribe"}
    assert CLIP in call["body"] and b"voice.webm" in call["body"]


def test_mp4_from_ios_is_accepted(acct_client, fake_services):
    r = dictate(acct_client, ctype="audio/mp4")
    assert r.status_code == 200
    assert b"voice.mp4" in fake_services.asr_calls[0]["body"]


def test_silence_gives_empty_text(acct_client, fake_services):
    fake_services.asr_json = {"text": "", "language": "en", "segments": []}
    assert dictate(acct_client).json() == {"ok": True, "text": ""}


@pytest.mark.parametrize(("ctype", "status"), [
    ("text/plain", 415), ("application/json", 415), ("image/png", 415)])  # fmt: skip
def test_only_audio_types(acct_client, fake_services, ctype, status):
    assert dictate(acct_client, ctype=ctype).status_code == status
    assert not fake_services.asr_calls


def test_empty_and_oversized_bodies(acct_client, fake_services):
    assert dictate(acct_client, body=b"x").status_code == 400
    r = dictate(acct_client, body=b"\0" * (webapp.VOICE_BODY + 1))
    assert r.status_code == 413 and r.json()["ok"] is False
    assert not fake_services.asr_calls


def test_cross_site_and_anonymous_are_refused(acct_client, fake_services):
    r = acct_client.post("/voice/transcribe", content=CLIP, headers={
        "Content-Type": "audio/webm", "Sec-Fetch-Site": "cross-site", **LEON})  # fmt: skip
    assert r.status_code == 403
    r = acct_client.post("/voice/transcribe", content=CLIP,
                         headers={"Content-Type": "audio/webm", **SAME})  # fmt: skip
    assert r.status_code in (401, 403)
    assert not fake_services.asr_calls


def test_asr_down_or_erroring_gives_a_clear_error(acct_client, fake_services, monkeypatch):
    fake_services.asr_status = 500
    r = dictate(acct_client)
    assert r.status_code == 503 and "unchanged" in r.json()["error"]

    fake_services.asr_status = 422
    assert dictate(acct_client).status_code == 422

    async def refuse(self, *a, **kw):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx.AsyncClient, "post", refuse)
    assert dictate(acct_client).status_code == 503

    async def slow(self, *a, **kw):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.AsyncClient, "post", slow)
    r = dictate(acct_client)
    assert r.status_code == 504 and r.json()["ok"] is False


def test_error_text_follows_the_language_cookie(acct_client, fake_services):
    fake_services.asr_status = 500
    acct_client.post("/account/language", data={"language": "de"},
                     headers={**LEON, **SAME, "Accept": "application/json"})  # fmt: skip
    r = dictate(acct_client)
    assert r.status_code == 503 and "Dein Text" in r.json()["error"]


def test_nothing_is_written_to_disk(acct_client, acct_settings, fake_services):
    dictate(acct_client)
    names = [p.name for p in acct_settings.web_avatar_dir.rglob("*")] \
        if acct_settings.web_avatar_dir.exists() else []
    assert names == []


def test_mic_allowed_for_this_origin_and_buttons_on_the_pages(acct_client, acct_users):
    r = acct_client.get("/ask", headers=LEON)
    assert r.headers["permissions-policy"] == "microphone=(self)"
    assert 'data-voice="ask-input"' in r.text and "voice.js" in r.text
    sid = acct_users["leon"]["sources"][0]["id"]
    page = acct_client.get(f"/sources/{sid}", headers=LEON).text
    assert 'data-voice="note-body"' in page and 'id="note-body"' in page
