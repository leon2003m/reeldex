"""Stage 3: ffmpeg -> 16 kHz mono WAV + deduplicated, capped frames."""

import contextlib
import logging
import re
import subprocess
from pathlib import Path

from ..config import Settings
from ..db import Jsonb
from ..kinds import is_video
from ..logging_setup import log
from .base import PermanentError, StageContext, register

logger = logging.getLogger(__name__)
PTS_RE = re.compile(r"pts_time:([0-9.]+)")


def _ffmpeg(args: list[str], settings: Settings, capture_stderr: bool = False) -> str:
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-y", *args]
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, timeout=settings.ffmpeg_timeout_s, check=False
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("ffmpeg timed out") from e
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed (exit {p.returncode}): {p.stderr.strip()[-400:]}")
    return p.stderr if capture_stderr else ""


def extract_audio(video: Path, out: Path, settings: Settings) -> None:
    _ffmpeg(["-i", str(video), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)],
            settings)  # fmt: skip
    if not out.is_file() or out.stat().st_size < 100:
        raise PermanentError("media has no usable audio track")


def has_audio(video: Path) -> bool:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
         "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    return bool(p.stdout.strip())


def has_video(path: Path) -> bool:
    """True if the file has a real video stream (cover art of an mp3/m4a does not count)."""
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
         "stream=index:stream_disposition=attached_pic", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    return any(ln.strip() and not ln.strip().endswith(",1") for ln in p.stdout.splitlines())


def extract_candidate_frames(
    video: Path, tmpdir: Path, settings: Settings
) -> list[tuple[Path, float]]:
    """Frames at scene changes, plus the first frame, plus >= frame_interval_s spacing."""
    sel = (
        f"select='isnan(prev_selected_t)+gt(scene\\,{settings.scene_threshold})"
        f"+gte(t-prev_selected_t\\,{settings.frame_interval_s})'"
    )
    vf = f"{sel},showinfo,scale='min({settings.frame_max_width},iw)':-2"
    stderr = _ffmpeg(
        ["-i", str(video), "-an", "-vf", vf, "-fps_mode", "vfr", "-q:v", "3",
         str(tmpdir / "c_%05d.jpg")],
        settings, capture_stderr=True,
    )  # fmt: skip
    times = [float(m) for m in PTS_RE.findall(stderr)]
    files = sorted(tmpdir.glob("c_*.jpg"))
    return list(zip(files, times, strict=False))


def frame_signature(path: Path, settings: Settings) -> tuple[int, tuple[float, float, float]]:
    """(64-bit dhash, mean RGB) from a 9x8 RGB downscale (no imaging dependency).

    The dhash captures structure; it is blind to flat frames (every solid colour hashes to 0),
    so the mean colour is compared as well.
    """
    p = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vf",
         "scale=9:8:flags=area,format=rgb24", "-f", "rawvideo", "-"],
        capture_output=True, timeout=60, check=False,
    )  # fmt: skip
    px = p.stdout
    if len(px) != 216:
        return 0, (0.0, 0.0, 0.0)
    rgb = [px[i : i + 3] for i in range(0, 216, 3)]
    gray = [(299 * r + 587 * g + 114 * b) // 1000 for r, g, b in rgb]
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (gray[row * 9 + col] > gray[row * 9 + col + 1])
    mean = tuple(sum(c[i] for c in rgb) / 72 for i in range(3))
    return bits, mean  # type: ignore[return-value]


def is_duplicate(a, b, settings: Settings) -> bool:
    return (a[0] ^ b[0]).bit_count() <= settings.frame_dedup_distance and all(
        abs(x - y) <= settings.frame_dedup_color_delta for x, y in zip(a[1], b[1], strict=True)
    )


def select_frames(
    candidates: list[tuple[Path, float]], settings: Settings
) -> list[tuple[Path, float]]:
    """Drop near-duplicates of the last 3 kept frames, then evenly subsample to max_frames."""
    kept: list[tuple[Path, float, tuple]] = []
    for path, t in candidates:
        sig = frame_signature(path, settings)
        if any(is_duplicate(sig, k[2], settings) for k in kept[-3:]):
            continue
        kept.append((path, t, sig))
    if len(kept) > settings.max_frames:
        n = settings.max_frames
        idx = sorted({round(i * (len(kept) - 1) / (n - 1)) for i in range(n)}) if n > 1 else [0]
        kept = [kept[i] for i in idx]
    return [(p, t) for p, t, _ in kept]


def _swap_frames(ctx: StageContext, chosen: list[tuple[Path, float]]) -> None:
    """Put the new frames in place. Existing rows are reused by position, keeping their ids: OCR
    text, vision captions and evidence point at a frame, and replacing the row would drop or
    detach them for good if a later stage of a re-run then fails. The same video yields the same
    frames, and OCR and vision rewrite their own rows when they run."""
    frames_dir = ctx.source_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    old = [r["id"] for r in ctx.conn.execute(
        "SELECT id FROM media_assets WHERE source_id = %s AND kind = 'frame' "
        "ORDER BY (meta->>'index')::int, id", (ctx.source["id"],))]  # fmt: skip
    names = set()
    for i, (path, t) in enumerate(chosen, 1):
        dest = frames_dir / f"frame_{i:04d}.jpg"
        path.replace(dest)
        names.add(dest.name)
        meta = {"t": round(t, 3), "index": i}
        if i <= len(old):
            ctx.conn.execute("UPDATE media_assets SET path = %s, meta = %s WHERE id = %s",
                             (ctx.store.rel(dest), Jsonb(meta), old[i - 1]))  # fmt: skip
        else:
            ctx.add_asset("frame", dest, meta=meta)
    if len(old) > len(chosen):
        ctx.conn.execute("DELETE FROM media_assets WHERE id = ANY(%s)", (old[len(chosen):],))
    for f in frames_dir.iterdir():
        if f.name not in names:
            ctx.discard(f)
    if not chosen:  # audio-only upload / voice memo: transcript only, no frames
        with contextlib.suppress(OSError):  # old files go after the commit (flush_discards)
            frames_dir.rmdir()


@register("media")
def run(ctx: StageContext) -> None:
    if not is_video(ctx.source):  # photo post, article, bookmark: fetch stored its own pictures
        log(logger, logging.INFO, "media: not a video", source=str(ctx.source["id"]))
        return
    video_row = ctx.asset("video")
    if video_row is None:
        raise PermanentError("no media asset; fetch stage has not produced one")
    video = ctx.store.abs(video_row["path"])
    if not video.is_file():
        if video_row.get("deleted_at"):
            again = ("upload the file again" if ctx.source["platform"] == "file"
                     else "reprocess from 'fetch' to download it again")
            raise PermanentError(
                f"the stored video was deleted when its retention time ended; {again}")
        raise PermanentError("media file missing on disk (expired or deleted); re-fetch needed")

    outdir = ctx.source_dir
    video_present = has_video(video)
    audio_present = has_audio(video)
    if not video_present and not audio_present:
        raise PermanentError("file has no audio stream and no video stream")
    if not audio_present:
        log(logger, logging.WARNING, "video has no audio stream", source=str(ctx.source["id"]))

    # Everything new is built aside first: a failure here must not cost the audio and frames a
    # finished source already has (files do not roll back with the job's transaction).
    new_audio = outdir / "audio.new.wav"
    tmp = outdir / "frames_tmp"
    tmp.mkdir(exist_ok=True)
    chosen: list[tuple[Path, float]] = []
    try:
        for f in tmp.iterdir():
            f.unlink()
        if audio_present:
            extract_audio(video, new_audio, ctx.settings)
        if video_present:
            chosen = select_frames(extract_candidate_frames(video, tmp, ctx.settings), ctx.settings)
            if not chosen:
                raise RuntimeError("no frames extracted")
        ctx.clear_assets("audio")
        if audio_present:
            audio = outdir / "audio.wav"
            new_audio.replace(audio)
            ctx.add_asset("audio", audio, meta={"sample_rate": 16000, "channels": 1})
        _swap_frames(ctx, chosen)
    finally:
        new_audio.unlink(missing_ok=True)
        for f in tmp.iterdir():
            f.unlink()
        tmp.rmdir()
    log(logger, logging.INFO, "media extracted", source=str(ctx.source["id"]), frames=len(chosen))
