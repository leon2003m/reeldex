"""Untrusted media -> 16 kHz mono PCM WAV via ffmpeg.

Filenames from clients are never used: uploads are written to a fresh temp
dir under a fixed name and ffmpeg gets an argv list (no shell).
"""
from __future__ import annotations

import asyncio
import wave

import numpy as np


class AudioError(Exception):
    pass


async def to_wav16k(src: str, dst: str, timeout_s: int) -> None:
    argv = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        # only plain local files: blocks playlist/concat/http tricks in crafted uploads
        "-protocol_whitelist", "file",
        "-i", src,
        "-vn", "-sn", "-dn", "-map", "0:a:0?",
        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", "-y", dst,
    ]
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise AudioError("ffmpeg timed out")
    if proc.returncode != 0:
        raise AudioError("ffmpeg could not decode the input: " + err.decode(errors="replace")[-300:])


def wav_info(path: str) -> float:
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


def read_wav_float32(path: str) -> np.ndarray:
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise AudioError("unexpected wav format")
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
