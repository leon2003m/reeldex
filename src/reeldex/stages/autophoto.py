"""Stage 9c: an automatic picture for this source's places and tools that have none (after geocode).

Fail-soft by design: no network, a rate limit or no strict match leaves the place without a
picture and never fails the source (see reeldex.autophoto for the sources and the rules).
"""

import logging

from .. import autophoto
from ..logging_setup import log
from .base import StageContext, register

logger = logging.getLogger(__name__)


@register("autophoto")
def run(ctx: StageContext) -> None:
    if not ctx.settings.auto_photo:
        return
    ids = [
        r["id"]
        for r in ctx.conn.execute(
            "SELECT e.id FROM entries e WHERE e.type IN ('place', 'tool') AND e.id IN "
            "(SELECT entry_id FROM evidence WHERE source_id = %s) ORDER BY e.created_at, e.id",
            (ctx.source["id"],),
        )
    ]
    if not ids:
        return
    try:
        with ctx.conn.transaction():  # savepoint: an error here must not poison the job's txn
            # a re-index also looks again at places once marked "none" (a new video may help);
            # "dismissed" is never touched. Same per-run limit and time budget.
            res = autophoto.run(ctx.conn, ctx.settings, ids, budget_s=autophoto.RUN_BUDGET_S,
                                retry=bool(ctx.source.get("reindex")))
    except Exception as e:  # noqa: BLE001 - a picture must never fail the source
        log(logger, logging.WARNING, "autophoto skipped", error=f"{type(e).__name__}: {e}"[:200])
        return
    log(logger, logging.INFO, "autophoto done", source=str(ctx.source["id"]), places=len(ids),
        **res)  # fmt: skip
