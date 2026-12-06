"""Stage 12: queue a 'done' notification. Delivery is the Matrix bot's job (outbox)."""

from ..outbox import enqueue_notification
from .base import StageContext, register


@register("notify")
def run(ctx: StageContext) -> None:
    if ctx.source.get("reindex"):
        return  # the owner's Re-index: nothing was sent, nothing is announced (worker clears it)
    meta = ctx.source.get("meta") or {}
    if meta.get("reprocess"):
        # `reeldex reprocess` run: the user sent nothing, so no done-reply; clear the marker
        ctx.update_source(meta={k: v for k, v in meta.items() if k != "reprocess"})
        return
    enqueue_notification(ctx.conn, ctx.user_id, ctx.source["id"], "done")
