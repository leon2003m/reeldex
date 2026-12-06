"""Stage 9d: official homepage and (for food and drink places) the menu of this source's places.

Fail-soft by design: no search, a model or OSM outage or nothing verified leaves the place as it
is and never fails the source; the background sweep tries again later (see reeldex.homepage).
"""

import logging

from .. import homepage
from ..logging_setup import log
from .base import StageContext, register

logger = logging.getLogger(__name__)


@register("website")
def run(ctx: StageContext) -> None:
    if not ctx.settings.homepage:
        return
    ids = [
        r["id"]
        for r in ctx.conn.execute(
            "SELECT e.id FROM entries e WHERE e.type = 'place' AND e.id IN "
            "(SELECT entry_id FROM evidence WHERE source_id = %s) ORDER BY e.created_at, e.id",
            (ctx.source["id"],),
        )
    ]
    if not ids:
        return
    try:
        with ctx.conn.transaction():  # savepoint: an error here must not poison the job's txn
            res = homepage.run(ctx.conn, ctx.settings, ids, retry=bool(ctx.source.get("reindex")),
                               limit=None, budget_s=ctx.settings.homepage_stage_budget_s)
    except Exception as e:  # noqa: BLE001 - a website must never fail the source
        log(logger, logging.WARNING, "website skipped", error=f"{type(e).__name__}: {e}"[:200])
        return
    log(logger, logging.INFO, "website done", source=str(ctx.source["id"]), places=len(ids), **res)
