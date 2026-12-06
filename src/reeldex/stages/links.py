"""Stage 8: fetch http(s) links explicitly present in caption / OCR / transcript.

SSRF protection lives in `reeldex.netsafe` (own DNS resolution, public addresses only,
re-checked on every redirect, size/time caps, no JavaScript). A failing link never fails the
stage; its status and reason are stored in `links`.
"""

import logging
import socket

import httpx

from ..db import new_id
from ..knowledge import find_urls
from ..logging_setup import log
from ..netsafe import BlockedError, Fetched, FetchError, fetch
from .base import StageContext, register

logger = logging.getLogger(__name__)


def extract_text(f: Fetched, max_chars: int) -> tuple[str, str | None]:
    """(text, title) from a fetched page. HTML goes through trafilatura; no JS is run."""
    import trafilatura  # lazy: the web image imports the stage registry without pipeline deps

    if f.content_type == "text/plain":
        return f.body.decode("utf-8", errors="replace")[:max_chars], None
    html = f.body.decode("utf-8", errors="replace")
    title = None
    try:
        meta = trafilatura.extract_metadata(html)
        title = meta.title if meta else None
    except Exception:  # noqa: BLE001  (parser errors on hostile markup must not fail the stage)
        title = None
    try:
        text = trafilatura.extract(html, include_comments=False, include_tables=False) or ""
    except Exception:  # noqa: BLE001
        text = ""
    return text[:max_chars], (title or None)


def collect_urls(ctx: StageContext) -> list[str]:
    c = ctx.conn
    sid = ctx.source["id"]
    texts = [ctx.source.get("caption") or ""]
    ocr = c.execute("SELECT text FROM ocr_texts WHERE source_id = %s", (sid,))
    texts += [r["text"] for r in ocr]
    tr = c.execute("SELECT segments FROM transcripts WHERE source_id = %s", (sid,)).fetchone()
    if tr:
        segs = [s for s in tr["segments"] if isinstance(s, dict)]
        texts.append(" ".join(str(s.get("text", "")) for s in segs))
    return find_urls("\n".join(texts))


@register("links")
def run(ctx: StageContext) -> None:
    s = ctx.settings
    sid = ctx.source["id"]
    ctx.conn.execute("DELETE FROM links WHERE source_id = %s", (sid,))
    urls = collect_urls(ctx)[: s.links_max_per_source]
    stats = {"fetched": 0, "blocked": 0, "error": 0}
    for url in urls:
        status, final_url, title, text, error = "fetched", None, None, None, None
        try:
            f = fetch(url, max_bytes=s.links_max_bytes, timeout=s.links_timeout_s,
                      max_redirects=s.links_max_redirects)  # fmt: skip
            final_url = f.final_url
            text, title = extract_text(f, s.links_max_text_chars)
        except BlockedError as e:
            status, error = "blocked", str(e)[:300]
        except FetchError as e:
            status, error = "error", str(e)[:300]
        except (httpx.HTTPError, socket.error) as e:  # noqa: UP024
            status, error = "error", f"{e.__class__.__name__}: {str(e)[:200]}"
        stats[status] += 1
        # Postgres refuses NUL in text
        text, final_url, title = (
            v.replace("\x00", "") if v else v for v in (text, final_url, title)
        )
        ctx.conn.execute(
            "INSERT INTO links (id, user_id, source_id, url, status, fetched_text, final_url, "
            "title, error) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (new_id(), ctx.user_id, sid, url, status, text, final_url, title, error),
        )
    log(logger, logging.INFO, "links done", source=str(sid), found=len(urls), **stats)
