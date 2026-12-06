"""Stage 11: push ONE short pointer document per source into the configured memory sink.

Only `supermemory` is implemented (REELDEX_MEMORY_SINK=none: no-op). The document is a pointer
(title, summary, entry names, owner's notes, ref); full text stays in reeldex. One document per
source keeps us far below supermemory's 10,000-document free cap.

Update semantics: memory_sync.external_id holds supermemory's document id. When it exists the
document is updated in place with PATCH /v3/documents/{id} (falling back to create when the id
is gone), so we never depend on what re-posting a customId does. A sync is skipped when the hash
of content+metadata is unchanged. A sink outage never fails the source: after a few tries the
sync is recorded as failed (synced_hash NULL, so the next run retries) and the stage returns.
"""

import hashlib
import json
import logging
import time
from typing import TYPE_CHECKING

import httpx

from .. import dates
from ..config import Settings
from ..logging_setup import log
from .base import StageContext, register

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)

SINK = "supermemory"
MAX_CHARS = 1500
HEADER = {
    "en": "Saved video (reeldex), third-party content summarised:",
    "de": "Gespeichertes Video (reeldex), Inhalt von Dritten zusammengefasst:",
}
LABELS = {
    "en": {"by": "by", "notes": "Owner's notes", "full": "Full details", "url": "URL"},
    "de": {"by": "von", "notes": "Notizen des Besitzers", "full": "Alle Details", "url": "URL"},
}


class SinkError(Exception):
    """Memory sink unreachable or answered with an error (retryable)."""


def _clean(text, limit: int | None = None) -> str:
    t = " ".join(str(text or "").split())
    return t if limit is None or len(t) <= limit else t[: limit - 1].rstrip() + "…"


def _when(e: dict, spans: list[dict]) -> str:
    """" / dates 2026-11-24 to 2026-12-23" (at most two ranges), or the video's vague wording."""
    if spans:
        more = f" (+{len(spans) - 2} more)" if len(spans) > 2 else ""
        return " / dates " + _clean(dates.entry_dates_text(spans, 2), 160) + more
    w = _clean((e["payload"] or {}).get("when"), 60)
    return f" / when: {w}" if w else ""


def _entry_line(e: dict, spans: list[dict] | None = None) -> str:
    p = e["payload"] or {}
    name = _clean(p.get("title") or p.get("name") or e["natural_key"], 80)
    when = _when(e, spans or [])
    if e["type"] == "place":
        loc = ", ".join(_clean(p[k]) for k in ("city", "country") if p.get(k))
        return f"- place: {name}" + (f" / {loc}" if loc else "") + when
    desc = _clean(p.get("summary") or p.get("description"), 120)
    return f"- {e['type']}: {name}" + (f" / {desc}" if desc else "") + when


def build_document(conn: psycopg.Connection, src: dict, lang: str = "en") -> tuple[str, dict]:
    """Return (content, metadata) of the pointer document for a source."""
    L = LABELS.get(lang, LABELS["en"])
    entries = conn.execute(
        "SELECT e.id, e.type, e.natural_key, e.payload FROM entries e "
        "WHERE e.id IN (SELECT entry_id FROM evidence WHERE source_id = %s) "
        "ORDER BY e.created_at, e.id",
        (src["id"],),
    ).fetchall()
    notes = conn.execute(
        "SELECT body FROM source_notes WHERE source_id = %s ORDER BY created_at, id",
        (src["id"],),
    ).fetchall()
    by = f" {L['by']} {_clean(src['author'], 60)}" if src["author"] else ""
    who = f"{src['platform']}{by}"
    lines = [HEADER.get(lang, HEADER["en"]),
             _clean(src["title"] or src["source_key"], 120), who]  # fmt: skip
    if src["summary"]:
        lines.append(_clean(src["summary"], 450))
    spans = dates.for_entry_ids(conn, [e["id"] for e in entries[:12]])
    lines += [_entry_line(e, spans.get(e["id"])) for e in entries[:12]]
    if notes:
        lines.append(f"{L['notes']}: " + _clean(" | ".join(n["body"] for n in notes), 300))
    lines += [f"ref: {src['ref']}", f"{L['url']}: {src['url']}",
              f"{L['full']}: reeldex show {src['ref']}"]  # fmt: skip
    content = "\n".join(lines)
    if len(content) > MAX_CHARS:  # trim the long middle, keep the ref/url footer
        foot = "\n".join(lines[-3:])
        content = content[: MAX_CHARS - len(foot) - 2].rstrip() + "…\n" + foot
    meta = {
        "ref": src["ref"],
        "source_id": str(src["id"]),
        "platform": src["platform"],
        "url": src["url"],
        "entry_types": sorted({e["type"] for e in entries}),
        "created_at": src["created_at"].isoformat(),
    }
    return content, meta


def content_hash(content: str, meta: dict) -> str:
    blob = json.dumps({"c": content, "m": meta}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def _request(
    s: Settings, c: httpx.Client, method: str, path: str, body: dict | None
) -> httpx.Response:
    headers = {}
    if key := s.supermemory_key():
        headers["Authorization"] = f"Bearer {key}"
    try:
        return c.request(method, f"{s.supermemory_url.rstrip('/')}{path}", json=body,
                         headers=headers)  # fmt: skip
    except httpx.HTTPError as e:
        raise SinkError(f"supermemory request failed: {e.__class__.__name__}: {e}") from e


def push(s: Settings, content: str, meta: dict, custom_id: str, external_id: str | None) -> str:
    """Create or update the document; returns supermemory's document id. Raises SinkError."""
    doc = {"content": content, "metadata": meta, "containerTag": s.supermemory_container_tag}
    with httpx.Client(timeout=httpx.Timeout(s.supermemory_timeout_s, connect=5.0),
                      trust_env=False) as c:  # fmt: skip
        if external_id:
            r = _request(s, c, "PATCH", f"/v3/documents/{external_id}", doc)
            if r.status_code != 404:
                if r.status_code >= 300:
                    raise SinkError(f"supermemory answered HTTP {r.status_code}: {r.text[:200]}")
                return external_id
        r = _request(s, c, "POST", "/v3/documents", {**doc, "customId": custom_id})
        if r.status_code >= 300:
            raise SinkError(f"supermemory answered HTTP {r.status_code}: {r.text[:200]}")
        try:
            doc_id = r.json().get("id")
        except ValueError:
            doc_id = None
        if not doc_id:
            raise SinkError("supermemory returned no document id")
        return str(doc_id)


def delete_document(s: Settings, external_id: str) -> None:
    """Delete one pointer document at the sink (already gone counts as deleted).
    Raises SinkError."""
    with httpx.Client(timeout=httpx.Timeout(s.supermemory_timeout_s, connect=5.0),
                      trust_env=False) as c:  # fmt: skip
        r = _request(s, c, "DELETE", f"/v3/documents/{external_id}", None)
    if r.status_code >= 300 and r.status_code != 404:
        raise SinkError(f"supermemory answered HTTP {r.status_code}: {r.text[:200]}")


def sync_source(s: Settings, conn: psycopg.Connection, src: dict, dry_run: bool = False) -> str:
    """Sync one source. Returns 'sent' | 'unchanged' | 'failed' | 'dry-run'. Never raises for
    sink problems."""
    content, meta = build_document(conn, src, s.output_language)
    digest = content_hash(content, meta)
    row = conn.execute(
        "SELECT external_id, synced_hash FROM memory_sync "
        "WHERE object_kind = 'source' AND object_id = %s AND sink = %s",
        (src["id"], SINK),
    ).fetchone()
    if row and row["synced_hash"] == digest:
        return "unchanged"
    if dry_run:
        return "dry-run"
    ext = row["external_id"] if row else None
    new_ext, err = ext, None
    for attempt in range(1, max(1, s.memory_attempts) + 1):
        try:
            new_ext = push(s, content, meta, src["source_key"], ext)
            err = None
            break
        except SinkError as e:
            err = str(e)
            if attempt < s.memory_attempts:
                time.sleep(s.memory_retry_delay_s * attempt)
    conn.execute(
        "INSERT INTO memory_sync (user_id, object_kind, object_id, sink, external_id, synced_hash) "
        "VALUES (%s, 'source', %s, %s, %s, %s) "
        "ON CONFLICT (object_kind, object_id, sink) DO UPDATE SET "
        "external_id = EXCLUDED.external_id, synced_hash = EXCLUDED.synced_hash",
        (src["user_id"], src["id"], SINK, new_ext, None if err else digest),
    )
    if err:
        log(logger, logging.WARNING, "memory sync failed; source continues",
            source=str(src["id"]), error=err)  # fmt: skip
        return "failed"
    log(logger, logging.INFO, "memory synced", source=str(src["id"]), ref=src["ref"])
    return "sent"


@register("memory")
def run(ctx: StageContext) -> None:
    sink = ctx.settings.memory_sink
    if sink == "none":
        return
    if sink != SINK:
        log(logger, logging.WARNING, "unknown memory_sink; skipping", sink=sink)
        return
    sync_source(ctx.settings, ctx.conn, ctx.source)
