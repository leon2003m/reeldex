"""Output renderers (whisper-asr-webservice output=txt|srt|vtt|tsv|json)."""
from __future__ import annotations


def _ts(t: float, sep: str) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def render(fmt: str, segments: list[dict]) -> str:
    if fmt == "txt":
        return "\n".join(s["text"].strip() for s in segments) + "\n"
    if fmt == "srt":
        return "".join(
            f"{i}\n{_ts(s['start'], ',')} --> {_ts(s['end'], ',')}\n{s['text'].strip()}\n\n"
            for i, s in enumerate(segments, 1)
        )
    if fmt == "vtt":
        return "WEBVTT\n\n" + "".join(
            f"{_ts(s['start'], '.')} --> {_ts(s['end'], '.')}\n{s['text'].strip()}\n\n" for s in segments
        )
    if fmt == "tsv":
        return "start\tend\ttext\n" + "".join(
            f"{int(s['start'] * 1000)}\t{int(s['end'] * 1000)}\t{s['text'].strip()}\n" for s in segments
        )
    raise ValueError(fmt)
