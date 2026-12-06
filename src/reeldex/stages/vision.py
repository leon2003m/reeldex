"""Stage 6: describe a capped number of keyframes with the vision-capable llama.cpp server.

Requests are sequential, small (one downscaled JPEG, short answer) and time-limited.
If the server reports no vision support the stage is skipped with a log line.
"""

import logging

from ..describe import describe_frame, pick_keyframes, store_description
from ..kinds import ARTICLE, BOOKMARK, source_kind
from ..llm import server_has_vision
from ..logging_setup import log
from ..sponsorblock import in_ranges, ranges_of
from .base import StageContext, register

logger = logging.getLogger(__name__)

@register("vision")
def run(ctx: StageContext) -> None:
    sid = ctx.source["id"]
    if source_kind(ctx.source) in (ARTICLE, BOOKMARK):  # a lead image says nothing about the text
        ctx.conn.execute(
            "DELETE FROM frame_descriptions WHERE source_id = %s AND user_id = %s",
            (sid, ctx.user_id),
        )
        return
    frames = ctx.conn.execute(
        "SELECT id, path, (meta->>'t')::float AS t FROM media_assets "
        "WHERE source_id = %s AND kind = 'frame' "
        "ORDER BY (meta->>'index')::int",
        (sid,),
    ).fetchall()
    sponsor = ranges_of(ctx.source.get("meta"))
    if sponsor:  # frames inside sponsor segments are not described
        frames = [f for f in frames if f["t"] is None or not in_ranges(sponsor, f["t"])]
    if not frames or ctx.settings.vision_max_frames <= 0:
        # nothing to describe now: descriptions of an earlier run would be stale
        ctx.conn.execute(
            "DELETE FROM frame_descriptions WHERE source_id = %s AND user_id = %s",
            (sid, ctx.user_id),
        )
        log(logger, logging.INFO, "vision skipped: no frames or disabled", source=str(sid))
        return
    if not server_has_vision(ctx.settings):  # LLMError (server down) is retried by the worker
        log(logger, logging.WARNING, "vision skipped: server reports no vision support",
            source=str(sid))  # fmt: skip
        return

    results: list[tuple[object, str]] = []
    for fr in pick_keyframes(frames, ctx.settings.vision_max_frames):
        path = ctx.store.abs(fr["path"])
        if not path.is_file():
            continue
        text = describe_frame(ctx.settings, path)
        if not text:
            continue
        results.append((fr["id"], text))
    if not results:  # nothing new (frame files gone, empty answers): the old descriptions stay
        log(logger, logging.INFO, "vision: no new descriptions, kept the old ones",
            source=str(sid))  # fmt: skip
        return
    # replace only now that new results exist (same transaction as the inserts)
    ctx.conn.execute(
        "DELETE FROM frame_descriptions WHERE source_id = %s AND user_id = %s",
        (sid, ctx.user_id),
    )
    for frame_id, text in results:
        store_description(ctx.conn, ctx.user_id, sid, frame_id, text)
    log(logger, logging.INFO, "vision done", source=str(sid), described=len(results))
