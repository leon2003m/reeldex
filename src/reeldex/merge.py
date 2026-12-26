"""Merge entries on the owner's request: the same real thing, extracted from two videos under
two names. Everything of the merged entries moves to the kept one, and their natural keys become
aliases of it (table entry_aliases), so a re-run of a video that extracts the old name lands on
the kept entry again (stages/upsert.py) instead of creating a duplicate.
"""

import logging
import uuid
from typing import TYPE_CHECKING

from . import purge
from .config import Settings
from .db import Jsonb, vector_param
from .llm import embed
from .logging_setup import log
from .stages.upsert import embedding_text, merge_payload

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)

NOTE_MAX = 2000  # entry_notes.body CHECK

_GEO = ("lat", "lon", "geo_label", "geo_source", "geo_confidence", "geo_query", "geocoded_at")


class MergeError(ValueError):
    """The merge was refused; nothing was changed."""


def _better_geo(kept: dict, other: dict) -> bool:
    if kept["geo_source"] == "manual" or other["lat"] is None:
        return False
    if other["geo_source"] == "manual":
        return True  # the owner's pin wins over an automatic position
    if kept["lat"] is not None and kept["geo_confidence"] != "city":
        return False
    return other["geo_confidence"] == "exact"


def _merge_dates(conn: psycopg.Connection, kept_id: uuid.UUID, merged_ids: list[uuid.UUID]) -> None:
    """Move date ranges. Only a range with the same extracted days can collide (unique index);
    what the owner made or changed is never dropped, an identical extracted one collapses."""
    kept = {
        r["extracted_key"]: r
        for r in conn.execute(
            "SELECT id, extracted_key, origin, dismissed_at, dismissed_by FROM entry_dates "
            "WHERE entry_id = %s AND extracted_key IS NOT NULL", (kept_id,))
    }  # fmt: skip
    for r in conn.execute(
        "SELECT id, extracted_key, origin, dismissed_at, dismissed_by FROM entry_dates "
        "WHERE entry_id = ANY(%s) ORDER BY created_at, id", (merged_ids,)
    ).fetchall():
        other = kept.get(r["extracted_key"]) if r["extracted_key"] else None
        if other is None:
            if r["extracted_key"]:
                kept[r["extracted_key"]] = r
        elif r["dismissed_at"] is not None or r["origin"] == "extracted":
            if (r["dismissed_at"] is not None and other["origin"] == "extracted"
                    and other["dismissed_at"] is None):
                # the owner removed these days on the merged entry: the removal wins
                conn.execute(
                    "UPDATE entry_dates SET dismissed_at = %s, dismissed_by = %s WHERE id = %s",
                    (r["dismissed_at"], r["dismissed_by"], other["id"]))
                other["dismissed_at"] = r["dismissed_at"]
                other["dismissed_by"] = r["dismissed_by"]
            conn.execute("DELETE FROM entry_dates WHERE id = %s", (r["id"],))
            continue  # a removal tombstone, or extracted days the kept entry already covers
        elif other["origin"] == "extracted" and other["dismissed_at"] is None:
            conn.execute("DELETE FROM entry_dates WHERE id = %s", (other["id"],))
            kept[r["extracted_key"]] = r  # the owner's version replaces the extracted one
        else:  # both are the owner's: keep both, this one is a plain manual range now
            conn.execute("UPDATE entry_dates SET extracted_key = NULL WHERE id = %s", (r["id"],))
        conn.execute("UPDATE entry_dates SET entry_id = %s WHERE id = %s", (kept_id, r["id"]))


def _carry_rejections(
    conn: psycopg.Connection, user_id: uuid.UUID, keep_id: uuid.UUID, merge_ids: list[uuid.UUID]
) -> None:
    """"Not the same" of a merged entry is now true for the kept one. The rows of the merged
    entry go away with it, so write them again for the kept entry."""
    from .dedupe import _pair  # late: dedupe imports this module

    for r in conn.execute(
        "SELECT entry_a, entry_b, reason FROM entry_pair_checks WHERE user_id = %s "
        "AND decision = 'rejected' AND (entry_a = ANY(%s) OR entry_b = ANY(%s))",
        (user_id, merge_ids, merge_ids),
    ).fetchall():
        other = r["entry_b"] if r["entry_a"] in merge_ids else r["entry_a"]
        if other == keep_id or other in merge_ids:
            continue
        conn.execute(
            "INSERT INTO entry_pair_checks (user_id, entry_a, entry_b, decision, reason) "
            "VALUES (%s, %s, %s, 'rejected', %s) ON CONFLICT (entry_a, entry_b) DO UPDATE SET "
            "decision = 'rejected', reason = EXCLUDED.reason, checked_at = now()",
            (user_id, *_pair(keep_id, other), r["reason"]),
        )


_MENU = ("menu_state, menu_url, menu_kind, menu_text, menu_pdf, menu_hash, menu_origin, "
         "menu_rules, menu_fetched_at, menu_checked_at, menu_fails")


def _merge_website(
    conn: psycopg.Connection, keep_id: uuid.UUID, merge_ids: list[uuid.UUID]
) -> None:
    """Homepage and menu: one row per entry. Our menu copy lives in that row, so it goes away
    with a merged entry. The kept entry's row stays. Without one, a merged row moves over. A kept
    row without a menu takes the menu of a merged row."""
    pick = conn.execute(
        "SELECT entry_id, menu_state FROM entry_websites WHERE entry_id = ANY(%s) "
        "ORDER BY CASE WHEN menu_state = 'set' THEN 0 WHEN state = 'set' THEN 1 ELSE 2 END, "
        "entry_id LIMIT 1", (merge_ids,)
    ).fetchone()  # fmt: skip
    if pick is None:
        return
    has = conn.execute(
        "SELECT menu_state FROM entry_websites WHERE entry_id = %s", (keep_id,)
    ).fetchone()
    if has is None:
        conn.execute(
            "UPDATE entry_websites SET entry_id = %s WHERE entry_id = %s",
            (keep_id, pick["entry_id"]),
        )
    elif has["menu_state"] != "set" and pick["menu_state"] == "set":
        conn.execute(
            f"UPDATE entry_websites SET food = %s, ({_MENU}) = "  # noqa: S608
            f"(SELECT {_MENU} FROM entry_websites WHERE entry_id = %s) WHERE entry_id = %s",
            (True, pick["entry_id"], keep_id),
        )


def merge_entries(
    conn: psycopg.Connection,
    settings: Settings,
    user_id: uuid.UUID,
    keep_id: uuid.UUID,
    merge_ids: list[uuid.UUID],
    *,
    defer_files: bool = False,
) -> None:
    """Merge the user's entries `merge_ids` into `keep_id`; commits. Raises MergeError (and
    changes nothing) when an id is missing or another user's, the kept id is among the merged
    ones, the types differ, or the owner's notes would not fit into one.

    Evidence, own images, automatic photo, dates, notes and the menu copy move to the kept entry.
    The payload is merged like a re-run does (kept wins, gaps filled, lists unioned), confidence
    is the maximum, a manual location of the kept entry stays, otherwise a manual one of a merged
    entry or
    a better automatic one is taken, the cover
    stays if set. The status of the kept entry stays unless it is `new` (then the first merged
    entry's status that is not `new` is taken). Natural keys (and aliases) of the merged entries
    become aliases of the kept one.
    Their vault notes are handled as in `remove_entries` (`defer_files` likewise); the merged
    entries are not recorded in `removed_entries`. The jobs `render` and `memory` of the affected
    sources are queued again.

    The embedding is recomputed (the merged payload differs). When the embedding service does not
    answer, the old one is kept: nothing else would pick up a cleared one, since the pipeline
    only embeds entries a source run touches and semantic search skips entries without one."""
    from .stages.render import Vault, _has_user_notes

    merge_ids = list(dict.fromkeys(merge_ids))
    if not merge_ids:
        raise MergeError("nothing to merge")
    if keep_id in merge_ids:
        raise MergeError("the kept entry is among the merged ones")
    all_ids = [keep_id, *merge_ids]
    try:
        rows = {
            r["id"]: r
            for r in conn.execute(
                "SELECT id, user_id, type, natural_key, payload, confidence, cover_image_id, "
                "status, "
                f"{', '.join(_GEO)} FROM entries WHERE id = ANY(%s) "  # noqa: S608
                "ORDER BY id FOR UPDATE",
                (all_ids,),
            )
        }
        if len(rows) != len(all_ids):
            raise MergeError("an entry does not exist")
        if any(r["user_id"] != user_id for r in rows.values()):
            raise MergeError("an entry belongs to another user")
        kept = rows[keep_id]
        merged = [rows[i] for i in merge_ids]
        if any(r["type"] != kept["type"] for r in merged):
            raise MergeError("the entries are of different types")
        bodies: list[str] = []
        moves_note = False
        for r in conn.execute(
            "SELECT entry_id, body FROM entry_notes WHERE user_id = %s AND entry_id = ANY(%s) "
            "ORDER BY entry_id = %s DESC, created_at, entry_id", (user_id, all_ids, keep_id)
        ):
            moves_note = moves_note or r["entry_id"] != keep_id
            if r["body"] not in bodies:
                bodies.append(r["body"])
        note = "\n\n".join(bodies)
        if len(note) > NOTE_MAX:
            raise MergeError("the notes of the entries together are too long for one note")
    except MergeError:
        conn.rollback()
        raise

    payload = kept["payload"]
    conf = kept["confidence"]
    for r in merged:
        payload = merge_payload(payload, r["payload"])
        known = [c for c in (conf, r["confidence"]) if c is not None]
        conf = max(known) if known else None
    vec = None
    if payload != kept["payload"]:
        try:
            vec = embed(settings, [embedding_text(kept["type"], payload)])[0]
        except Exception as e:  # noqa: BLE001  (whatever went wrong: keep the old vector)
            log(logger, logging.WARNING, "merge: embedding failed, old one kept",
                error=e.__class__.__name__)  # fmt: skip

    sources = [
        r["source_id"]
        for r in conn.execute(
            "SELECT DISTINCT source_id FROM evidence WHERE entry_id = ANY(%s)", (all_ids,)
        )
    ]
    conn.execute("UPDATE evidence SET entry_id = %s WHERE entry_id = ANY(%s)", (keep_id, merge_ids))
    conn.execute(
        "UPDATE entry_images SET entry_id = %s WHERE entry_id = ANY(%s)", (keep_id, merge_ids)
    )
    _merge_dates(conn, keep_id, merge_ids)
    # Collections: the kept entry joins every collection of the merged ones (earliest date wins).
    conn.execute(
        "INSERT INTO collection_entries (collection_id, entry_id, user_id, added_at) "
        "SELECT collection_id, %s, user_id, min(added_at) FROM collection_entries "
        "WHERE entry_id = ANY(%s) GROUP BY collection_id, user_id "
        "ON CONFLICT (collection_id, entry_id) DO UPDATE SET "
        "added_at = LEAST(collection_entries.added_at, EXCLUDED.added_at)",
        (keep_id, merge_ids),
    )

    # automatic photo (one row per entry): the kept entry's stays unless it is a mere "none" and
    # a merged entry has a picture; the rest is deleted with the merged entry (files purged)
    has = conn.execute(
        "SELECT state FROM entry_auto_photos WHERE entry_id = %s", (keep_id,)
    ).fetchone()
    pick = conn.execute(
        "SELECT entry_id, state FROM entry_auto_photos WHERE entry_id = ANY(%s) "
        "ORDER BY state = 'set' DESC, entry_id LIMIT 1", (merge_ids,)
    ).fetchone()  # fmt: skip
    # a "none"/"dismissed" marker moves too, so nothing is looked up or revived again
    if pick and (has is None or (has["state"] == "none" and pick["state"] == "set")):
        conn.execute("DELETE FROM entry_auto_photos WHERE entry_id = %s", (keep_id,))
        conn.execute(
            "UPDATE entry_auto_photos SET entry_id = %s WHERE entry_id = %s",
            (keep_id, pick["entry_id"]),
        )

    _merge_website(conn, keep_id, merge_ids)

    if moves_note:
        conn.execute("DELETE FROM entry_notes WHERE entry_id = ANY(%s)", (all_ids,))
        conn.execute(
            "INSERT INTO entry_notes (user_id, entry_id, body) VALUES (%s, %s, %s)",
            (user_id, keep_id, note),
        )

    better = [r for r in merged if _better_geo(kept, r)]
    geo = next((r for r in better if r["geo_source"] == "manual"), next(iter(better), None))
    if geo is not None:
        conn.execute(
            f"UPDATE entries SET {', '.join(f'{c} = %s' for c in _GEO)} WHERE id = %s",  # noqa: S608
            [*(geo[c] for c in _GEO), keep_id],
        )
    # status: the kept entry's wins; only a still-`new` one takes the status of a merged entry
    # (the first one that is not `new`, in the order given), so triage work is never lost
    status = kept["status"]
    if status == "new":
        status = next((r["status"] for r in merged if r["status"] != "new"), "new")
    cover = kept["cover_image_id"] or next(
        (r["cover_image_id"] for r in merged if r["cover_image_id"]), None
    )

    # aliases: the merged entries' own keys and the aliases they already had
    keys = {r["natural_key"] for r in merged}
    keys.update(
        r["natural_key"]
        for r in conn.execute(
            "SELECT natural_key FROM entry_aliases WHERE entry_id = ANY(%s)", (merge_ids,)
        )
    )
    keys.discard(kept["natural_key"])

    vault = Vault(settings.vault_dir)
    doomed = []  # notes to delete once the merge is committed (a rollback must keep them)
    for r in merged:
        if defer_files:
            purge.enqueue(conn, "vault_note_kept", r["id"])
            continue
        rel = vault.name_for(r["type"], r["id"], r["payload"].get("title") or r["natural_key"])
        path = vault.root / f"{rel}.md"
        if path.is_symlink() or not path.is_file():
            continue
        if _has_user_notes(path):
            log(logger, logging.INFO, "vault note kept: has owner notes", note=rel)
            continue
        doomed.append(path)
    _carry_rejections(conn, user_id, keep_id, merge_ids)
    conn.execute("DELETE FROM entries WHERE id = ANY(%s)", (merge_ids,))  # aliases cascade
    for k in sorted(keys):
        conn.execute(
            "INSERT INTO entry_aliases (user_id, type, natural_key, entry_id) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (user_id, type, natural_key) "
            "DO UPDATE SET entry_id = EXCLUDED.entry_id",
            (user_id, kept["type"], k, keep_id),
        )
    conn.execute(
        "UPDATE entries SET payload = %s, confidence = %s, cover_image_id = %s, status = %s, "
        "updated_at = now() WHERE id = %s",
        (Jsonb(payload), conf, cover, status, keep_id),
    )
    if vec is not None:
        conn.execute("UPDATE entries SET embedding = %s::vector WHERE id = %s",
                     (vector_param(conn, vec), keep_id))  # fmt: skip
    if sources:
        conn.execute(
            "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), "
            "updated_at = now() WHERE source_id = ANY(%s) AND stage IN ('render', 'memory') "
            "AND state = 'done'",
            (sources,),
        )
    conn.commit()
    for path in doomed:
        path.unlink(missing_ok=True)
    log(logger, logging.INFO, "entries merged", user=str(user_id), kept=str(keep_id),
        merged=len(merge_ids))  # fmt: skip
