"""Supervises a whisper.cpp `whisper-server` subprocess and talks to it over loopback."""
from __future__ import annotations

import asyncio
import logging
import os
import shlex
from dataclasses import dataclass

import httpx

from .config import Settings

log = logging.getLogger("reeldex_asr.whisper")

# whisper.cpp returns language names in some builds, codes in others.
_NAME_TO_CODE = {
    "english": "en", "german": "de", "french": "fr", "spanish": "es", "italian": "it",
    "portuguese": "pt", "dutch": "nl", "polish": "pl", "russian": "ru", "turkish": "tr",
    "ukrainian": "uk", "arabic": "ar", "chinese": "zh", "japanese": "ja", "korean": "ko",
    "hindi": "hi", "swedish": "sv", "danish": "da", "norwegian": "no", "finnish": "fi",
    "czech": "cs", "greek": "el", "hungarian": "hu", "romanian": "ro", "bulgarian": "bg",
    "croatian": "hr", "serbian": "sr", "slovak": "sk", "slovenian": "sl", "catalan": "ca",
    "hebrew": "he", "indonesian": "id", "vietnamese": "vi", "thai": "th", "persian": "fa",
}


def normalize_language(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    if len(v) <= 3:
        return v
    return _NAME_TO_CODE.get(v, v)


@dataclass
class RawSegment:
    start: float
    end: float
    text: str


@dataclass
class Transcript:
    language: str | None
    segments: list[RawSegment]


class WhisperBackend:
    def __init__(self, settings: Settings):
        self.s = settings
        self.proc: asyncio.subprocess.Process | None = None
        self.base = f"http://127.0.0.1:{settings.whisper_port}"
        self._client: httpx.AsyncClient | None = None
        self._start_lock = asyncio.Lock()

    def _argv(self) -> list[str]:
        s = self.s
        argv = [
            s.whisper_bin, "-m", s.whisper_model,
            "--host", "127.0.0.1", "--port", str(s.whisper_port),
            "--inference-path", "/inference",
            "-l", "auto", "-t", str(s.whisper_threads), "-fa", "-sns", "-nth", "0.8",
        ]
        if os.path.exists(s.vad_model):
            argv += ["--vad", "-vm", s.vad_model]
        if not s.use_gpu:
            argv += ["-ng"]
        elif s.whisper_device >= 0:
            argv += ["-dev", str(s.whisper_device)]
        argv += shlex.split(s.whisper_extra_args)
        return argv

    async def start(self) -> None:
        async with self._start_lock:
            if self.proc and self.proc.returncode is None:
                return
            if self._client is None:
                self._client = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.s.job_timeout_s, connect=5.0)
                )
            argv = self._argv()
            log.info("starting whisper-server: %s", " ".join(argv))
            self.proc = await asyncio.create_subprocess_exec(*argv)
            for _ in range(600):  # up to ~5 min (shader compile + model load)
                if self.proc.returncode is not None:
                    raise RuntimeError(f"whisper-server exited with {self.proc.returncode}")
                if await self._ping():
                    log.info("whisper-server ready")
                    return
                await asyncio.sleep(0.5)
            raise RuntimeError("whisper-server did not become ready")

    async def _ping(self) -> bool:
        try:
            r = await self._client.get(self.base + "/", timeout=2.0)
            return r.status_code < 500
        except httpx.HTTPError:
            return False

    async def healthy(self) -> bool:
        return bool(self.proc and self.proc.returncode is None and self._client and await self._ping())

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 10)
            except TimeoutError:
                self.proc.kill()
        if self._client:
            await self._client.aclose()

    async def transcribe(self, wav_path: str, language: str | None, task: str,
                         prompt: str | None) -> Transcript:
        if not (self.proc and self.proc.returncode is None):
            await self.start()  # crashed earlier: restart on demand
        data = {"response_format": "verbose_json", "temperature": "0.0"}
        if language:
            data["language"] = language
        if task == "translate":
            data["translate"] = "true"
        if prompt:
            data["prompt"] = prompt
        with open(wav_path, "rb") as f:
            r = await self._client.post(
                self.base + "/inference", data=data, files={"file": ("audio.wav", f, "audio/wav")}
            )
        r.raise_for_status()
        j = r.json()
        if "error" in j:
            raise RuntimeError(f"whisper-server: {j['error']}")
        segs = [
            RawSegment(float(x["start"]), float(x["end"]), x["text"].strip())
            for x in j.get("segments", [])
            if x.get("text", "").strip()
        ]
        lang = normalize_language(j.get("detected_language") or j.get("language"))
        return Transcript(language=lang, segments=segs)
