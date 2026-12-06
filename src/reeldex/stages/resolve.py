"""Stage 1: normalize the source URL/path and record canonical url + platform."""

from ..urls import ResolveError, resolve_input
from .base import PermanentError, StageContext, register


@register("resolve")
def run(ctx: StageContext) -> None:
    try:
        r = resolve_input(ctx.source["url"])
    except ResolveError as e:
        raise PermanentError(f"cannot resolve source: {e}") from e
    if r.source_key != ctx.source["source_key"]:
        raise PermanentError("source_key changed on re-resolve; refusing")
    ctx.update_source(url=r.url, platform=r.platform)
