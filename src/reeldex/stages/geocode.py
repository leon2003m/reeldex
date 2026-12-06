"""Stage 9b: give this source's place entries coordinates via the local Photon geocoder.

Runs after upsert, before render. It never fails a source: when Photon is down or the country is
not loaded the entry stays without coordinates (see reeldex.geocode for the acceptance rules).
The creator's POI (sources.meta.poi) supplies default city/country and, for a matching venue, a
Photon-checked address.
"""

import logging

from .. import dedupe
from ..geocode import enrich_places, geocode_entries
from ..logging_setup import log
from ..poi import clean_poi
from .base import StageContext, register

logger = logging.getLogger(__name__)


@register("geocode")
def run(ctx: StageContext) -> None:
    s = ctx.settings
    ids = [
        r["id"]
        for r in ctx.conn.execute(
            "SELECT e.id FROM entries e WHERE e.type = 'place' AND e.id IN "
            "(SELECT entry_id FROM evidence WHERE source_id = %s) ORDER BY e.created_at, e.id",
            (ctx.source["id"],),
        )
    ]
    poi = clean_poi((ctx.source.get("meta") or {}).get("poi"))
    enrich_places(ctx.conn, ids, poi)  # sibling city/country, maps link (also without a geocoder)
    if s.geocoder != "photon":
        log(logger, logging.INFO, "geocode disabled", source=str(ctx.source["id"]))
        return
    res = geocode_entries(ctx.conn, s, ids, poi=poi)
    log(logger, logging.INFO, "geocode done", source=str(ctx.source["id"]), places=len(ids),
        **res)  # fmt: skip
    ctx.conn.commit()  # the positions stand whatever the duplicate check does (it commits too)
    dedupe.run_for_source(ctx.conn, s, ctx.user_id, ids)
