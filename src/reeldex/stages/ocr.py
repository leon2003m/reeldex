"""Stage 5: RapidOCR (ONNX, CPU) on the source's frames -> ocr_texts."""

import logging
import threading

from ..db import new_id
from ..kinds import ARTICLE, BOOKMARK, source_kind
from ..logging_setup import log
from ..sponsorblock import in_ranges, ranges_of
from .base import StageContext, register

logger = logging.getLogger(__name__)

_engine = None
_lock = threading.Lock()


def get_engine():
    global _engine
    with _lock:
        if _engine is None:
            from rapidocr import RapidOCR

            _engine = RapidOCR(params={"Global.log_level": "error"})
        return _engine


def ocr_image(path: str, min_score: float) -> str:
    """Recognised text of one image (lines joined by newline), '' if nothing reliable."""
    res = get_engine()(path)
    if res is None or res.txts is None:
        return ""
    scores = res.scores or ()
    lines = [
        t.strip()
        for t, s in zip(res.txts, scores, strict=False)
        if t and t.strip() and s >= min_score
    ]
    return "\n".join(lines)


def meaningful(text: str, min_chars: int) -> bool:
    return sum(c.isalnum() for c in text) >= min_chars


@register("ocr")
def run(ctx: StageContext) -> None:
    if source_kind(ctx.source) in (ARTICLE, BOOKMARK):  # the only picture is a page's lead image
        ctx.conn.execute(
            "DELETE FROM ocr_texts WHERE source_id = %s AND user_id = %s",
            (ctx.source["id"], ctx.user_id),
        )
        return
    frames = ctx.conn.execute(
        "SELECT id, path, (meta->>'t')::float AS t FROM media_assets "
        "WHERE source_id = %s AND kind = 'frame' "
        "ORDER BY (meta->>'index')::int",
        (ctx.source["id"],),
    ).fetchall()
    found: list[tuple[object, str]] = []
    missing = 0
    sponsor = ranges_of(ctx.source.get("meta"))
    for fr in frames:
        if sponsor and fr["t"] is not None and in_ranges(sponsor, fr["t"]):
            continue  # inside a sponsor segment: never becomes content
        path = ctx.store.abs(fr["path"])
        if not path.is_file():
            missing += 1
            continue
        text = ocr_image(str(path), ctx.settings.ocr_min_score)
        if not meaningful(text, ctx.settings.ocr_min_chars):
            continue
        found.append((fr["id"], text))
    if missing:  # input incomplete: a partial result must not replace the stored one
        log(logger, logging.WARNING, "ocr: frame files missing, kept the old texts",
            source=str(ctx.source["id"]), missing=missing)  # fmt: skip
        return
    # replace only after the work finished (same transaction as the inserts)
    ctx.conn.execute(
        "DELETE FROM ocr_texts WHERE source_id = %s AND user_id = %s",
        (ctx.source["id"], ctx.user_id),
    )
    for frame_id, text in found:
        ctx.conn.execute(
            "INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) "
            "VALUES (%s, %s, %s, %s, %s)",
            (new_id(), ctx.user_id, ctx.source["id"], frame_id, text),
        )
    log(logger, logging.INFO, "ocr done", source=str(ctx.source["id"]), frames=len(frames),
        with_text=len(found))  # fmt: skip
