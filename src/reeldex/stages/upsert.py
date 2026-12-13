"""Stage 9: upsert extracted entries on (user_id, type, natural_key), append evidence per source
and (re)compute bge-m3 embeddings.

Merge policy (conservative): existing payload fields win, missing fields are filled from the
new data, confidence is the maximum seen. When a re-run of the same source supplies a field
that was filled by that source earlier, the existing value is kept (idempotent).
"""

import json
import logging
import uuid

from pydantic import ValidationError

from .. import dates, entrykinds, eventtype
from ..db import Jsonb, new_id, vector_param
from ..knowledge import TYPE_FIELDS, EntryModel, entry_key, merge_templates, normalize_key
from ..llm import embed
from ..logging_setup import log
from ..photo import assign_photos
from ..sponsorblock import in_ranges, ranges_of
from .base import StageContext, register

logger = logging.getLogger(__name__)


def _union(a: list, b: list) -> list:
    seen = {normalize_key(str(x)) for x in a}
    return [*a, *[x for x in b if normalize_key(str(x)) not in seen]]


def merge_payload(existing: dict, new: dict) -> dict:
    """Existing fields win, gaps are filled. Exceptions: place highlights are unioned (case
    and spacing insensitive), the longer summary wins for places and recipes, and a specific
    place kind replaces a missing or generic ("other") one. Templates are unioned by text."""
    merged = dict(existing)
    for k, v in new.items():
        if v and not merged.get(k):
            merged[k] = v
    hl = [*existing.get("highlights", []), *new.get("highlights", [])]
    if hl:
        merged["highlights"] = _union(existing.get("highlights", []), new.get("highlights", []))
    if len(new.get("summary") or "") > len(existing.get("summary") or "") and (
        "highlights" in new or "ingredients" in new or "kind" in new
    ):
        merged["summary"] = new["summary"]
    if existing.get("templates") or new.get("templates"):
        merged["templates"] = merge_templates(
            existing.get("templates") or [], new.get("templates") or [])
    if existing.get("kind", "other") == "other" and new.get("kind"):
        merged["kind"] = new["kind"]
    return merged


def embedding_text(entry_type: str, payload: dict) -> str:
    parts = [entry_type, payload.get("title", ""), payload.get("summary", "")]
    for f in (*TYPE_FIELDS[entry_type], "when"):
        v = payload.get(f)
        if isinstance(v, list):
            v = ", ".join(str(i.get("item", "") if isinstance(i, dict) else i) for i in v)
        if v:
            parts.append(str(v))
    return "\n".join(p for p in parts if p)[:2000]


def _only_in_sponsor_ranges(e: EntryModel, sponsor: list[tuple[float, float]]) -> bool:
    """True if every piece of evidence is timestamped and inside a sponsor segment."""
    if not sponsor or not e.evidence:
        return False
    return all(
        ev.t_start is not None and in_ranges(sponsor, ev.t_start, ev.t_end) for ev in e.evidence
    )


def vec_literal(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


@register("upsert")
def run(ctx: StageContext) -> None:
    c = ctx.conn
    sid = ctx.source["id"]
    row = c.execute("SELECT result FROM extractions WHERE source_id = %s", (sid,)).fetchone()
    if row is None:  # no extraction is not an empty one: never delete entries because of it
        log(logger, logging.WARNING, "upsert: no extraction, nothing changed", source=str(sid))
        return
    result = row["result"]
    pairs: list[tuple[EntryModel, dict]] = []  # (validated entry, stored dict with frame ids)
    sponsor = ranges_of(ctx.source.get("meta"))
    dropped_sponsored = 0
    for raw in result.get("entries", []):
        try:
            e = EntryModel.model_validate(raw)
        except ValidationError:
            continue  # extract already validated; stay defensive about hand-edited rows
        if e.sponsored or _only_in_sponsor_ranges(e, sponsor):
            dropped_sponsored += 1
            log(logger, logging.INFO, "upsert: dropped sponsored entry", source=str(sid),
                type=e.type, title=e.title[:80])  # fmt: skip
            continue
        pairs.append((e, raw))

    previous = {
        r["entry_id"]
        for r in c.execute("SELECT DISTINCT entry_id FROM evidence WHERE source_id = %s", (sid,))
    }
    c.execute("DELETE FROM evidence WHERE source_id = %s", (sid,))

    touched: dict[uuid.UUID, tuple[str, dict, bool]] = {}  # id -> (type, payload, changed)
    published = dates.parse_date((ctx.source.get("meta") or {}).get("published"))
    labelled: list[tuple[uuid.UUID, str]] = []  # (entry, event type the extraction named)
    kinded: list[tuple[uuid.UUID, EntryModel]] = []  # entries to file under a kind
    for e, raw in pairs:
        stype = e.stored_type  # "howto" is stored as "recipe" (knowledge.STORED_TYPE)
        key = entry_key(stype, e.natural_name())
        payload = e.payload()
        ex = c.execute(
            "SELECT id, payload, confidence FROM entries "
            "WHERE user_id = %s AND type = %s AND natural_key = %s FOR UPDATE",
            (ctx.user_id, stype, key),
        ).fetchone()
        if ex is None:  # a name of an entry the owner merged into another (merge.py)
            ex = c.execute(
                "SELECT e.id, e.payload, e.confidence FROM entry_aliases a "
                "JOIN entries e ON e.id = a.entry_id WHERE a.user_id = %s AND a.type = %s "
                "AND a.natural_key = %s FOR UPDATE OF e",
                (ctx.user_id, stype, key),
            ).fetchone()
        if ex is None and c.execute(
            "SELECT 1 FROM removed_entries WHERE source_id = %s AND type = %s "
            "AND natural_key = %s", (sid, stype, key),
        ).fetchone():
            # the owner deleted this entry once; a re-run of the same video must not bring it
            # back (another video, or the entry existing again, is ordinary behaviour)
            log(logger, logging.INFO, "upsert: skipped a deleted entry", source=str(sid),
                type=stype, key=key[:80])  # fmt: skip
            continue
        if ex is None:
            entry_id = new_id()
            c.execute(
                "INSERT INTO entries (id, user_id, type, natural_key, payload, confidence) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (entry_id, ctx.user_id, stype, key, Jsonb(payload), e.confidence),
            )
            touched[entry_id] = (stype, payload, True)
        else:
            entry_id = ex["id"]
            c.execute(
                "DELETE FROM removed_entries WHERE source_id = %s AND type = %s "
                "AND natural_key = %s", (sid, stype, key),
            )  # the entry exists again (found elsewhere): this video supports it as usual
            merged = merge_payload(ex["payload"], payload)
            conf = max(ex["confidence"] or 0.0, e.confidence)
            changed = merged != ex["payload"]
            c.execute(
                "UPDATE entries SET payload = %s, confidence = %s, updated_at = now() "
                "WHERE id = %s",
                (Jsonb(merged), conf, entry_id),
            )
            prev = touched.get(entry_id)
            touched[entry_id] = (stype, merged, changed or (prev[2] if prev else False))
        _insert_evidence(ctx, entry_id, e, raw)
        dates.sync_extracted(c, ctx.user_id, entry_id, sid,
                             dates.resolve_dates(e.dates, published))
        kinded.append((entry_id, e))
        if e.event_type and e.dates:
            labelled.append((entry_id, e.event_type))

    # entries this source supported before but no longer does, and nobody else supports. One the
    # owner added something to (a hand-set location, own photos, a note, a date) stays, without
    # evidence: their work must not vanish (nor their image files be orphaned) because a re-run
    # of the pipeline extracted something else. If the entry is extracted again later it is the
    # same row.
    dates.drop_unedited(c, sid, list(touched))  # this source no longer yields them
    for eid in previous - set(touched):
        c.execute(
            "DELETE FROM entries WHERE id = %s AND NOT EXISTS "
            "(SELECT 1 FROM evidence WHERE entry_id = %s) "
            "AND geo_source IS DISTINCT FROM 'manual' AND status = 'new' "
            "AND NOT EXISTS (SELECT 1 FROM entry_images WHERE entry_id = %s) "
            "AND NOT EXISTS (SELECT 1 FROM entry_notes WHERE entry_id = %s) "
            "AND NOT EXISTS (SELECT 1 FROM entry_dates WHERE entry_id = %s "
            "AND origin = 'manual' AND dismissed_at IS NULL)",
            (eid, eid, eid, eid, eid),
        )

    for eid, label in labelled:  # fail-soft: an entry left untyped is named later by eventtype.run
        try:
            eventtype.adopt_label(c, ctx.settings, ctx.user_id, eid, label)
        except Exception as ex:  # noqa: BLE001
            log(logger, logging.WARNING, "upsert: event type not stored", source=str(sid),
                error=f"{type(ex).__name__}: {ex}"[:150])

    for eid, e in kinded:  # fail-soft: an entry left without a kind is shown under its type
        try:
            entrykinds.assign(c, ctx.settings, ctx.user_id, eid, e.stored_type, e.type,
                              e.kind_label)
        except Exception as ex:  # noqa: BLE001
            log(logger, logging.WARNING, "upsert: kind not stored", source=str(sid),
                error=f"{type(ex).__name__}: {ex}"[:150])

    photos = assign_photos(c, ctx.settings, sid, {eid: t[0] for eid, t in touched.items()},
                         store=ctx.store)

    # embeddings: new or changed payloads, or entries that have none yet
    need = []
    for eid, (etype, payload, changed) in touched.items():
        has = c.execute("SELECT embedding IS NOT NULL AS h FROM entries WHERE id = %s", (eid,))
        if changed or not has.fetchone()["h"]:
            need.append((eid, embedding_text(etype, payload)))
    if need:
        vecs = embed(ctx.settings, [t for _, t in need])
        for (eid, _), v in zip(need, vecs, strict=True):
            c.execute("UPDATE entries SET embedding = %s::vector WHERE id = %s",
                      (vector_param(c, v), eid))  # fmt: skip
    log(logger, logging.INFO, "upsert done", source=str(sid), entries=len(touched),
        embedded=len(need), dropped_sponsored=dropped_sponsored, photos=photos)  # fmt: skip


def _insert_evidence(ctx: StageContext, entry_id, e: EntryModel, raw: dict) -> None:
    sid = ctx.source["id"]
    valid_frames = {
        str(r["id"])
        for r in ctx.conn.execute(
            "SELECT id FROM media_assets WHERE source_id = %s AND kind = 'frame'", (sid,)
        )
    }
    raw_ev = raw.get("evidence", []) if isinstance(raw, dict) else []
    items = raw_ev or [{"t_start": None, "t_end": None, "frame_id": None, "quote": ""}]
    seen = set()
    for ev in items:
        if not isinstance(ev, dict):
            continue
        frame_id = ev.get("frame_id") if ev.get("frame_id") in valid_frames else None
        sig = json.dumps([ev.get("t_start"), ev.get("t_end"), frame_id, ev.get("quote")])
        if sig in seen:
            continue
        seen.add(sig)
        ctx.conn.execute(
            "INSERT INTO evidence (id, user_id, entry_id, source_id, t_start, t_end, frame_id, "
            "quote, confidence) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (new_id(), ctx.user_id, entry_id, sid, ev.get("t_start"), ev.get("t_end"),
             frame_id, (ev.get("quote") or None), e.confidence),
        )  # fmt: skip
