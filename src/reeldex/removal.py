"""Remove entries on the owner's request (bot command `weg N`): the entry rows (evidence goes
with them via ON DELETE CASCADE) and their vault notes. Everything is scoped to one user: ids
that belong to someone else are ignored.
"""

import logging
import uuid
from typing import TYPE_CHECKING

from . import purge
from .config import Settings
from .db import is_sqlite
from .logging_setup import log

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)


def remove_entries(
    conn: psycopg.Connection,
    settings: Settings,
    user_id: uuid.UUID,
    entry_ids: list[uuid.UUID],
    *,
    defer_files: bool = False,
) -> list[str]:
    """Delete the user's entries among `entry_ids`; returns the titles actually removed.

    Vault notes go too, except one the owner wrote into (below `## Meine Notizen`). The jobs of
    the affected sources are queued for render/memory again so source notes and the memory
    pointer stop mentioning the entries. Commits.

    `defer_files` is for the web app, which has no vault: the notes are left to the worker's
    purge outbox (kind `vault_note_kept`, which applies the same keep-owner-notes rule)."""
    from .stages.render import Vault, _clean, _has_user_notes  # the web app imports this module

    rows = conn.execute(
        "SELECT id, type, natural_key, payload FROM entries "
        "WHERE id = ANY(%s) AND user_id = %s FOR UPDATE",
        (list(entry_ids), user_id),
    ).fetchall()
    if not rows:
        conn.commit()
        return []
    ids = [r["id"] for r in rows]
    sources = [
        r["source_id"]
        for r in conn.execute(
            "SELECT DISTINCT source_id FROM evidence WHERE entry_id = ANY(%s)", (ids,)
        )
    ]
    # remember per supporting source, while the evidence still exists, so a re-index of that
    # source does not recreate what the owner deleted (see stages/upsert.py)
    # k: its own key and its merge aliases (SQLite has no LATERAL: the same pairs as a join)
    keys = (
        "JOIN (SELECT id AS entry_id, natural_key FROM entries UNION "
        "SELECT entry_id, natural_key FROM entry_aliases) k ON k.entry_id = e.id "
        if is_sqlite(conn) else
        "CROSS JOIN LATERAL (SELECT e.natural_key UNION "
        "SELECT natural_key FROM entry_aliases WHERE entry_id = e.id) k(natural_key) "
    )
    conn.execute(
        "INSERT INTO removed_entries (source_id, user_id, type, natural_key) "
        "SELECT DISTINCT v.source_id, e.user_id, e.type, k.natural_key FROM evidence v "
        "JOIN entries e ON e.id = v.entry_id " + keys +
        "WHERE e.id = ANY(%s) "
        "ON CONFLICT (source_id, type, natural_key) DO UPDATE SET removed_at = now()",
        (ids,),
    )
    vault = Vault(settings.vault_dir)
    doomed = []  # notes to delete once the DELETE is committed (a rollback must keep them)
    for r in rows if defer_files else ():
        purge.enqueue(conn, "vault_note_kept", r["id"])
    for r in () if defer_files else rows:
        rel = vault.name_for(r["type"], r["id"], r["payload"].get("title") or r["natural_key"])
        path = vault.root / f"{rel}.md"
        if path.is_symlink() or not path.is_file():
            continue
        if _has_user_notes(path):
            log(logger, logging.INFO, "vault note kept: has owner notes", note=rel)
            continue
        doomed.append(path)
    conn.execute("DELETE FROM entries WHERE id = ANY(%s)", (ids,))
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
    log(logger, logging.INFO, "entries removed", user=str(user_id), count=len(rows))
    return [_clean(r["payload"].get("title") or r["natural_key"])[:80] for r in rows]


class SourceRemoval:
    """What `remove_sources` did: ids of the removed sources and of the entries that went with
    them, and the ids it left alone because the pipeline is still working on them."""

    def __init__(self) -> None:
        self.sources: list[uuid.UUID] = []
        self.entries: list[uuid.UUID] = []
        self.busy: list[uuid.UUID] = []


def remove_sources(
    conn: psycopg.Connection, user_id: uuid.UUID, source_ids: list[uuid.UUID]
) -> SourceRemoval:
    """Delete the user's sources among `source_ids` completely, in one transaction (commits).

    Database rows go at once (frames, transcripts, evidence, jobs, ... cascade from the source).
    An entry goes with them when every video that found it is among the deleted ones; one that
    another video also found stays, and that video is rendered again. Files and remote copies
    (media dir, vault notes, memory documents) are queued in the purge outbox for the worker. As in
    `remove_entries`, a vault note the owner wrote into is kept (only an account deletion takes
    those too). Own photos of a deleted entry are queued by the table's trigger.

    A source the pipeline is working on (status queued/processing, or a job running) is skipped:
    deleting it under the worker would only make its stages fail. Ids of other users are ignored."""
    out = SourceRemoval()
    rows = conn.execute(
        "SELECT s.id, s.status, EXISTS (SELECT 1 FROM jobs j WHERE j.source_id = s.id "
        "AND j.state = 'running') AS running FROM sources s "
        "WHERE s.id = ANY(%s) AND s.user_id = %s ORDER BY s.id FOR UPDATE",
        (list(source_ids), user_id),
    ).fetchall()
    def idle(r) -> bool:
        return r["status"] not in ("queued", "processing") and not r["running"]

    ids = [r["id"] for r in rows if idle(r)]
    out.busy = [r["id"] for r in rows if not idle(r)]
    if not ids:
        conn.commit()
        return out
    out.entries = [
        r["id"]
        for r in conn.execute(
            "SELECT DISTINCT ev.entry_id AS id FROM evidence ev WHERE ev.source_id = ANY(%s) "
            "AND NOT EXISTS (SELECT 1 FROM evidence o WHERE o.entry_id = ev.entry_id "
            "AND o.source_id <> ALL(%s))",
            (ids, ids),
        )
    ]
    others = [
        r["id"]
        for r in conn.execute(
            "SELECT DISTINCT o.source_id AS id FROM evidence ev "
            "JOIN evidence o ON o.entry_id = ev.entry_id AND o.source_id <> ALL(%s) "
            "WHERE ev.source_id = ANY(%s)",
            (ids, ids),
        )
    ]
    for sid in ids:
        purge.enqueue_source_media(conn, sid)
        purge.enqueue(conn, "vault_note_kept", sid)  # a hand removal: owner notes stay
    for eid in out.entries:
        purge.enqueue(conn, "vault_note_kept", eid)
    for r in conn.execute(
        "SELECT DISTINCT external_id FROM memory_sync WHERE user_id = %s "
        "AND object_id = ANY(%s) AND external_id IS NOT NULL",
        (user_id, ids),
    ):
        purge.enqueue(conn, "memory_doc", r["external_id"])
    conn.execute(
        "DELETE FROM memory_sync WHERE user_id = %s AND object_id = ANY(%s)", (user_id, ids)
    )
    conn.execute("DELETE FROM entries WHERE id = ANY(%s) AND user_id = %s", (out.entries, user_id))
    conn.execute("DELETE FROM sources WHERE id = ANY(%s) AND user_id = %s", (ids, user_id))
    if others:  # videos that keep a shared entry: their notes listed the deleted video
        conn.execute(
            "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), "
            "updated_at = now() WHERE source_id = ANY(%s) AND stage IN ('render', 'memory') "
            "AND state = 'done'",
            (others,),
        )
    conn.commit()
    out.sources = ids
    log(logger, logging.INFO, "sources removed", user=str(user_id), count=len(ids),
        entries=len(out.entries), busy=len(out.busy))  # fmt: skip
    return out
