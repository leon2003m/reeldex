"""FastAPI app: whisper-asr-webservice compatible `POST /asr` + `GET /health`."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse

from . import audio, formats
from .config import Settings, get_settings
from .diarize import Diarizer, assign_speakers
from .whisper_backend import WhisperBackend

log = logging.getLogger("reeldex_asr")


def _parse_bool(v: str | bool | None) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or get_settings()
    backend = WhisperBackend(s)
    diarizer = Diarizer(s)
    gpu_slot = asyncio.Semaphore(1)  # one GPU job at a time; others wait in FIFO order
    state = {"inflight": 0}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        os.makedirs(s.tmp_dir, mode=0o700, exist_ok=True)
        await backend.start()
        yield
        await backend.stop()

    app = FastAPI(title="reeldex-asr", lifespan=lifespan)

    @app.get("/health")
    async def health():
        ok = await backend.healthy()
        body = {"status": "ok" if ok else "unavailable", "model": s.model_name,
                "queue": state["inflight"]}
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/v1/models")  # optional probe used by Speakr's model list
    async def models():
        return {"object": "list", "data": [{"id": s.model_name, "object": "model", "owned_by": "reeldex-asr"}]}

    async def _save_upload(up: UploadFile, dst: str) -> None:
        size = 0
        with open(dst, "wb") as f:
            while chunk := await up.read(1024 * 1024):
                size += len(chunk)
                if size > s.max_upload_bytes:
                    raise HTTPException(413, f"upload exceeds {s.max_upload_bytes // (1024 * 1024)} MB")
                f.write(chunk)
        if size == 0:
            raise HTTPException(400, "empty audio_file")

    @app.post("/asr")
    async def asr(
        audio_file: UploadFile = File(...),
        output: Literal["json", "txt", "srt", "vtt", "tsv"] = Query("json"),
        task: Literal["transcribe", "translate"] = Query("transcribe"),
        language: str | None = Query(None),
        initial_prompt: str | None = Query(None, max_length=2000),
        diarize: str | None = Query(None),
        min_speakers: int | None = Query(None, ge=1, le=64),
        max_speakers: int | None = Query(None, ge=1, le=64),
        # accepted for whisper-asr-webservice / Speakr / WhisperX compatibility:
        encode: str | None = Query(None),
        enable_diarization: str | None = Query(None),
        return_speaker_embeddings: str | None = Query(None),
        hotwords: str | None = Query(None),
        word_timestamps: str | None = Query(None),
        vad_filter: str | None = Query(None),
        model: str | None = Query(None),
        method: str | None = Query(None),
    ):
        if state["inflight"] >= s.max_queue:
            raise HTTPException(503, "queue full, retry later", headers={"Retry-After": "30"})
        lang = None if (not language or language.strip().lower() in ("auto", "none", "null")) else language.strip().lower()
        if lang and not (lang.isalpha() and 2 <= len(lang) <= 3):
            raise HTTPException(422, "invalid language")
        do_diar = _parse_bool(diarize) or _parse_bool(enable_diarization)

        state["inflight"] += 1
        workdir = tempfile.mkdtemp(prefix="job-", dir=s.tmp_dir)
        try:
            src = os.path.join(workdir, "input.bin")
            wav = os.path.join(workdir, "audio.wav")
            await _save_upload(audio_file, src)
            await audio.to_wav16k(src, wav, s.ffmpeg_timeout_s)
            os.unlink(src)
            duration = audio.wav_info(wav)
            if duration > s.max_duration_s:
                raise HTTPException(413, f"audio longer than {s.max_duration_s}s")
            if duration < 0.05:
                raise HTTPException(400, "no audio stream found")

            async with gpu_slot:
                try:
                    tr = await asyncio.wait_for(
                        backend.transcribe(wav, lang, task, initial_prompt), s.job_timeout_s
                    )
                except TimeoutError:
                    raise HTTPException(504, "transcription timed out")
                except (httpx.HTTPError, RuntimeError) as e:
                    log.exception("whisper backend failed")
                    raise HTTPException(502, f"whisper backend error: {type(e).__name__}")

            segs = [{"id": i, "start": round(x.start, 3), "end": round(x.end, 3), "text": x.text}
                    for i, x in enumerate(tr.segments)]
            if do_diar and segs:
                samples = audio.read_wav_float32(wav)
                try:
                    turns = await asyncio.wait_for(
                        asyncio.to_thread(diarizer.run, samples, min_speakers, max_speakers),
                        s.job_timeout_s,
                    )
                except TimeoutError:
                    raise HTTPException(504, "diarization timed out")
                except Exception:
                    log.exception("diarization failed")
                    raise HTTPException(500, "diarization failed")
                labels = assign_speakers(tr.segments, turns)
                for seg, lab in zip(segs, labels):
                    if lab:
                        seg["speaker"] = lab
        except audio.AudioError as e:
            raise HTTPException(415, str(e))
        finally:
            state["inflight"] -= 1
            shutil.rmtree(workdir, ignore_errors=True)

        if output != "json":
            return PlainTextResponse(formats.render(output, segs))
        return {
            "text": " ".join(x["text"] for x in segs),
            "language": tr.language or lang,
            "duration": round(duration, 3),
            "segments": segs,
        }

    return app


app = None  # created lazily by `uvicorn --factory reeldex_asr.app:create_app`
