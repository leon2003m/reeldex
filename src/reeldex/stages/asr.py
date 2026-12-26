"""Stage 4: transcribe the extracted audio with the local reeldex-asr service."""

import logging
from pathlib import Path

import httpx

from ..config import Settings
from ..db import Jsonb
from ..kinds import is_video
from ..llm import tls_verify
from ..logging_setup import log
from ..netsafe import HTTPStatusError, status_is_temporary
from . import reddit
from .base import PermanentError, StageContext, register

logger = logging.getLogger(__name__)


def _segments(data: dict) -> list[dict]:
    out = []
    for i, seg in enumerate(data.get("segments") or []):
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        item = {"id": seg.get("id", i), "start": float(seg.get("start") or 0),
                "end": float(seg.get("end") or 0), "text": text}  # fmt: skip
        if seg.get("speaker"):
            item["speaker"] = str(seg["speaker"])
        out.append(item)
    return out


def _store(ctx: StageContext, language: str | None, segments: list[dict]) -> None:
    # a Reddit video post: its discussion (untrusted text from fetch) follows the speech
    end = max((float(x.get("end") or 0) for x in segments), default=0.0)
    extra = reddit.thread_segments(ctx.source, end)
    segments = [*segments, *({**x, "id": len(segments) + i} for i, x in enumerate(extra))]
    ctx.conn.execute(
        "INSERT INTO transcripts (source_id, user_id, language, segments) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (source_id) DO UPDATE SET "
        "language = EXCLUDED.language, segments = EXCLUDED.segments, created_at = now()",
        (ctx.source["id"], ctx.user_id, language, Jsonb(segments)),
    )


def transcribe(settings: Settings, audio: Path) -> tuple[str | None, list[dict], dict]:
    """POST one audio file to reeldex-asr. Returns (language, segments, raw response).

    Raises PermanentError for a 4xx answer, RuntimeError for anything retryable."""
    s = settings
    params = {"output": "json", "task": "transcribe"}
    if s.asr_diarize:
        params["diarize"] = "true"
    if s.asr_language:
        params["language"] = s.asr_language
    try:
        with (
            audio.open("rb") as f,
            httpx.Client(timeout=httpx.Timeout(s.asr_timeout_s, connect=5.0),
                         verify=tls_verify(s), trust_env=False) as c,
        ):  # fmt: skip
            r = c.post(f"{s.asr_base_url}/asr", params=params,
                       files={"audio_file": (audio.name, f, "audio/wav")})
    except httpx.HTTPError as e:
        raise RuntimeError(f"ASR request failed: {e.__class__.__name__}: {e}") from e
    if 400 <= r.status_code < 500 and not status_is_temporary(r.status_code):
        raise PermanentError(f"ASR service rejected the audio (HTTP {r.status_code}): "
                             f"{r.text[:200]}")  # fmt: skip
    if r.status_code != 200:
        raise RuntimeError(f"ASR service answered HTTP {r.status_code}: {r.text[:200]}"
                           ) from HTTPStatusError(r.status_code)
    try:
        data = r.json()
        if not isinstance(data, dict):
            raise ValueError("not an object")
        segments = _segments(data)
    except (ValueError, TypeError) as e:
        raise RuntimeError("ASR service returned an unexpected response shape") from e
    return data.get("language") or None, segments, data


@register("asr")
def run(ctx: StageContext) -> None:
    s = ctx.settings
    if not is_video(ctx.source):  # an article's text already is the transcript: leave it alone
        log(logger, logging.INFO, "asr: not a video", source=str(ctx.source["id"]))
        return
    row = ctx.asset("audio")
    audio = ctx.store.abs(row["path"]) if row else None
    if audio is not None and not audio.is_file():
        # the file is gone although media recorded it: keep a good transcript rather than
        # replacing it with an empty one
        has = ctx.conn.execute(
            "SELECT 1 FROM transcripts WHERE source_id = %s AND user_id = %s",
            (ctx.source["id"], ctx.user_id),
        ).fetchone()
        if has:
            log(logger, logging.WARNING, "asr: audio file missing, kept the transcript",
                source=str(ctx.source["id"]))  # fmt: skip
            return
    if audio is None or not audio.is_file():
        log(logger, logging.INFO, "asr: no audio", source=str(ctx.source["id"]))
        _store(ctx, None, [])
        return

    language, segments, data = transcribe(s, audio)
    _store(ctx, language, segments)
    log(logger, logging.INFO, "asr done", source=str(ctx.source["id"]), language=language,
        segments=len(segments), duration=data.get("duration"))  # fmt: skip


class VoiceError(Exception):
    """Dictation could not be transcribed. `kind`: unavailable | timeout | rejected."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


async def transcribe_voice(settings: Settings, data: bytes, filename: str,
                           content_type: str) -> str:  # fmt: skip
    """Interactive variant for the web UI: one in-memory clip (browser webm/ogg/mp4), the text.

    Short timeout, no retry, no diarization, nothing written to disk. An empty string means no
    speech was found. Raises VoiceError; details only go to the log, never the audio."""
    params = {"output": "json", "task": "transcribe"}
    if settings.asr_language:
        params["language"] = settings.asr_language
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings.asr_voice_timeout_s, connect=3.0),
            verify=tls_verify(settings), trust_env=False,
        ) as c:
            r = await c.post(f"{settings.asr_base_url}/asr", params=params,
                             files={"audio_file": (filename, data, content_type)})  # fmt: skip
    except httpx.TimeoutException as e:
        log(logger, logging.WARNING, "voice asr timeout", error=e.__class__.__name__)
        raise VoiceError("timeout") from e
    except httpx.HTTPError as e:
        log(logger, logging.WARNING, "voice asr unreachable", error=e.__class__.__name__)
        raise VoiceError("unavailable") from e
    if 400 <= r.status_code < 500:
        log(logger, logging.WARNING, "voice asr rejected", status=r.status_code)
        raise VoiceError("rejected")
    if r.status_code != 200:
        log(logger, logging.WARNING, "voice asr error", status=r.status_code)
        raise VoiceError("unavailable")
    try:
        body = r.json()
        if not isinstance(body, dict):
            raise ValueError("not an object")
        text = " ".join(seg["text"] for seg in _segments(body)) or str(body.get("text") or "")
    except (ValueError, TypeError) as e:
        raise VoiceError("unavailable") from e
    return " ".join(text.split())
