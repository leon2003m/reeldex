"""Channel-independent bot helpers shared by the Matrix and Telegram bots. Imports nothing from
nio, so the Telegram process never loads the Matrix stack."""

from pathlib import Path

from .. import db
from ..config import Settings
from ..pipeline import ingest
from ..stages.asr import transcribe
from ..stages.fetch import AUDIO_EXTS, MIME_EXT, VIDEO_EXTS
from ..stages.media import extract_audio
from .format import CLAUDE_MAX, REACT_DONE, REACT_FAILED

GENERIC_MIMES = {"", "application/octet-stream", "application/mp4", "application/x-matroska",
                 "application/ogg"}  # fmt: skip


def check_upload(
    filename: str, mimetype: str | None, size: int | None, max_bytes: int
) -> tuple[str | None, str]:
    """Content sanity for an uploaded video or audio file. Returns (error, extension)."""
    mime = (mimetype or "").lower().split(";")[0].strip()
    ext = Path(filename or "").suffix.lower()
    known = VIDEO_EXTS | AUDIO_EXTS
    if not (mime.startswith(("video/", "audio/")) or (ext in known and mime in GENERIC_MIMES)):
        return f"not a video or audio file (type {mime or 'unknown'})", ""
    if size is not None and size > max_bytes:
        return f"file too large ({size // 2**20} MB, limit {max_bytes // 2**20} MB)", ""
    if ext in known:
        return None, ext
    return None, MIME_EXT.get(mime, ".m4a" if mime.startswith("audio/") else ".mp4")


def final_reaction(siblings: list[dict]) -> str | None:
    """Reaction for a message once all of its sources are terminal (None while any is running)."""
    states = [s["source_status"] for s in siblings]
    if not states or any(st not in ("done", "failed") for st in states):
        return None
    return REACT_FAILED if "failed" in states else REACT_DONE


def pick_last(rows: list[dict], n: int) -> list[dict]:
    """Distinct sources of the n most recent captures (rows newest first); oldest first."""
    seen: dict = {}
    for r in rows:
        seen.setdefault(r["source_id"], r)
        if len(seen) >= n:
            break
    return list(reversed(list(seen.values())))


def pick_burst(rows: list[dict], window_s: float, cap: int = CLAUDE_MAX) -> list[dict]:
    """The latest capture plus every earlier one chained to it within window_s (rows newest
    first). Distinct sources, oldest first, at most `cap`."""
    seen: dict = {}
    prev = None
    for r in rows:
        if prev is not None and (prev - r["created_at"]).total_seconds() > window_s:
            break
        prev = r["created_at"]
        seen.setdefault(r["source_id"], r)
        if len(seen) >= cap:
            break
    return list(reversed(list(seen.values())))


def ingest_blocking(settings: Settings, raw: str, user: str, filename: str | None = None):
    """Blocking: queue `raw` (URL or local file) for `user` on its own connection."""
    conn = db.connect(settings)
    try:
        return ingest(conn, settings, raw, user, filename=filename, create_user=False)
    finally:
        conn.close()


def transcribe_voice(settings: Settings, audio: Path, wav: Path) -> str:
    """Blocking: convert to 16 kHz mono wav, run it through reeldex-asr, join the segments."""
    extract_audio(audio, wav, settings)
    _lang, segments, _raw = transcribe(settings, wav)
    return " ".join(seg["text"] for seg in segments).strip()
