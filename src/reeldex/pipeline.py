"""Ingest entry point: normalize, dedup per user, create the source and its first jobs."""

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import accounts, db, queue
from .config import Settings
from .db import UNIQUE_VIOLATION, Jsonb, get_or_create_user, new_id
from .stages import REGISTRY, STAGE_ORDER, next_stage
from .urls import resolve_input

if TYPE_CHECKING:
    import psycopg


@dataclass
class IngestResult:
    source_id: uuid.UUID
    source_key: str
    created: bool


def ingest(conn: psycopg.Connection, settings: Settings, raw: str, user: str | None = None,
           short_link_resolver=None, filename: str | None = None,
           create_user: bool = True) -> IngestResult:  # fmt: skip
    """Resolve `raw` (URL, text containing a URL, or file path) and enqueue the pipeline.

    Re-ingesting an existing (user, source_key) returns the existing source and creates
    nothing. The resolve step runs inline here (it is needed to know the dedup key before a
    source row can exist) and is recorded as an already-done 'resolve' job.
    For file sources, `filename` is the original upload name (default: the path's own name);
    it is kept in meta and becomes the title (without extension).
    A disabled user captures nothing, whatever the channel. Channels that identified the user
    (bots, web) pass create_user=False, so an account deleted a moment ago is not recreated by a
    request that was already on its way; only the operator's CLI creates users by name.
    Raises accounts.AccountError.
    """
    name = user or settings.default_user
    existing = accounts.find_by_name(conn, name)
    if existing is None and not create_user:
        raise accounts.AccountError(f"no such user {name!r}")
    if existing is not None and existing["disabled_at"] is not None:
        raise accounts.AccountError(f"user {name!r} is disabled")
    r = resolve_input(raw, short_link_resolver)
    user_id = existing["id"] if existing else get_or_create_user(conn, name)
    meta = {}
    if r.platform == "file":
        name = Path(filename or "").name or Path(r.url).name
        meta["original_name"] = name[:255]
    row = None
    for _ in range(8):  # a random ref can (very rarely) collide: draw again
        try:
            with conn.transaction():  # savepoint: a ref collision must not poison the outer txn
                row = conn.execute(
                    "INSERT INTO sources (id, user_id, source_key, url, platform, meta) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (user_id, source_key) "
                    "DO NOTHING RETURNING id",
                    (new_id(), user_id, r.source_key, r.url, r.platform, Jsonb(meta)),
                ).fetchone()
            break
        except UNIQUE_VIOLATION:
            continue
    else:
        raise RuntimeError("could not allocate a unique source ref")
    if row is None:
        existing = conn.execute(
            "SELECT id FROM sources WHERE user_id = %s AND source_key = %s",
            (user_id, r.source_key),
        ).fetchone()
        conn.commit()
        return IngestResult(existing["id"], r.source_key, False)
    sid = row["id"]
    conn.execute(
        "INSERT INTO jobs (id, user_id, source_id, stage, state, attempts, max_attempts) "
        "VALUES (%s, %s, %s, 'resolve', 'done', 1, %s)",
        (new_id(), user_id, sid, settings.max_attempts),
    )
    first = next_stage("resolve")
    if first:
        queue.enqueue(conn, user_id, sid, first, settings)
    conn.commit()
    return IngestResult(sid, r.source_key, True)


class ReprocessError(Exception):
    """The source cannot be reprocessed right now (message is user-facing)."""


def reprocess(conn: psycopg.Connection, settings: Settings, source: dict,
              from_stage: str = "fetch", *, reindex: bool = False) -> str:  # fmt: skip
    """Re-run `source` from `from_stage` onward through the normal worker.

    Jobs are unique per (source, stage), so the job rows of `from_stage` and every later stage
    are deleted (they are done markers) and the first registered stage is enqueued afresh; the
    worker then chains the rest. sources.meta.reprocess marks the run so notify stays silent
    (the user sent nothing). Raises ReprocessError if the source is busy. Does not commit.
    Returns the stage that was queued.

    `reindex=True` is the owner's Re-index (see `reindex_sources`): the run is marked in
    sources.reindex instead of meta. A source that was 'done' keeps that status for the whole run
    ('keep': the worker swallows a failure and restores the finished look, fetch refuses to turn
    it into a bookmark); a failed one goes through the normal processing look ('failed'). The run
    is silent either way. The CLI keeps the default (status 'processing', meta marker).
    """
    if from_stage not in STAGE_ORDER:
        raise ReprocessError(f"unknown stage {from_stage!r}; valid: {', '.join(STAGE_ORDER)}")
    sid = source["id"]
    # lock the source row so two concurrent reprocess calls cannot both pass the check
    fresh = conn.execute("SELECT * FROM sources WHERE id = %s FOR UPDATE", (sid,)).fetchone()
    jobs = {j["stage"]: j["state"] for j in conn.execute(
        "SELECT stage, state FROM jobs WHERE source_id = %s", (sid,))}  # fmt: skip
    busy = sorted(st for st, state in jobs.items() if state in ("queued", "running"))
    if reindex and not busy and fresh["status"] in ("queued", "processing"):
        busy = ["(source)"]  # a source mid-capture without job rows is just as busy
    if busy:
        raise ReprocessError(
            f"{source['ref']} is still being processed (jobs: {', '.join(busy)})"
        )
    idx = STAGE_ORDER.index(from_stage)
    blocked = [st for st, state in jobs.items()
               if state == "failed" and STAGE_ORDER.index(st) < idx]  # fmt: skip
    if blocked:
        raise ReprocessError(
            f"{source['ref']} failed at {blocked[0]}; reprocess with --from {blocked[0]} "
            f"(or earlier)"
        )
    if STAGE_ORDER.index("fetch") < idx <= STAGE_ORDER.index("media") and conn.execute(
        "SELECT 1 FROM media_assets WHERE source_id = %s AND kind = 'video' "
        "AND deleted_at IS NOT NULL", (sid,)).fetchone():
        # the media stage reads the video file: after the expiry sweep only a fresh fetch helps
        again = ("upload the file again" if fresh["platform"] == "file"
                 else "reprocess from 'fetch' to download it again")
        raise ReprocessError(
            f"{source['ref']}: the stored video expired and was deleted; {again}"
        )
    first = next((st for st in STAGE_ORDER[idx:] if st in REGISTRY), None)
    if first is None:
        raise ReprocessError(f"no registered stage at or after {from_stage!r}")
    conn.execute(
        "DELETE FROM jobs WHERE source_id = %s AND stage = ANY(%s)",
        (sid, STAGE_ORDER[idx:]),
    )
    if reindex:
        if fresh["status"] == "done":
            conn.execute("UPDATE sources SET reindex = 'keep' WHERE id = %s", (sid,))
        else:
            conn.execute(
                "UPDATE sources SET reindex = 'failed', status = 'processing', error = NULL, "
                "updated_at = now() WHERE id = %s", (sid,))
    else:
        meta = dict(fresh.get("meta") or {})
        meta["reprocess"] = True
        conn.execute(
            "UPDATE sources SET status = 'processing', error = NULL, meta = %s, "
            "updated_at = now() WHERE id = %s",
            (Jsonb(meta), sid),
        )
    queue.enqueue(conn, fresh["user_id"], sid, first, settings)
    return first


REINDEX_PER_PRESS = 20  # sources queued by one press
REINDEX_IN_FLIGHT = 30  # sources of one user with a re-index run not yet finished


@dataclass
class ReindexResult:
    queued: list[uuid.UUID]
    busy: list[uuid.UUID]  # already queued or running: left alone, not an error
    over_limit: list[uuid.UUID]  # beyond the per-press or the in-flight cap: not queued
    failed: list[uuid.UUID]  # could not be queued (database error); the others went on


def reindex_sources(conn: psycopg.Connection, settings: Settings, user_id: uuid.UUID,
                    source_ids: list[uuid.UUID]) -> ReindexResult:  # fmt: skip
    """Queue the user's own sources among `source_ids` for a full re-run (Re-index). Ids of other
    users are ignored. Each source is its own transaction (committed here), so one problem source
    does not stop the rest; `reprocess` locks the row, so a double press queues nothing twice.
    The caps are checked under a per-user lock: this press queues at most REINDEX_PER_PRESS, and
    at most REINDEX_IN_FLIGHT of the user's runs are unfinished in total."""
    ids = list(dict.fromkeys(source_ids))
    owned = {r["id"] for r in conn.execute(
        "SELECT id FROM sources WHERE id = ANY(%s) AND user_id = %s", (ids, user_id))}  # fmt: skip
    res = ReindexResult([], [], [], [])
    conn.commit()
    for sid in (i for i in ids if i in owned):
        if len(res.queued) >= REINDEX_PER_PRESS:
            res.over_limit.append(sid)
            continue
        try:
            db.xact_lock(conn, str(user_id), 727303)
            src = conn.execute(
                "SELECT * FROM sources WHERE id = %s AND user_id = %s", (sid, user_id)
            ).fetchone()
            if src is None:  # deleted meanwhile
                conn.rollback()
                continue
            n = conn.execute(
                "SELECT count(*) AS n FROM sources WHERE user_id = %s AND reindex IS NOT NULL",
                (user_id,),
            ).fetchone()["n"]
            if n >= REINDEX_IN_FLIGHT:
                conn.rollback()
                res.over_limit.append(sid)
                continue
            reprocess(conn, settings, src, "fetch", reindex=True)
            conn.commit()
            res.queued.append(sid)
        except ReprocessError:
            conn.rollback()
            res.busy.append(sid)
        except db.DB_ERROR:
            conn.rollback()
            res.failed.append(sid)
    return res
