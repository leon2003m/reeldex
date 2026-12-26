"""Job queue (Postgres or SQLite). One job per (source, stage). Postgres claims with an advisory
lock + FOR UPDATE SKIP LOCKED; on SQLite the claim is one UPDATE inside BEGIN IMMEDIATE (single
writer), the SQL text is shared (sqlite_db.translate drops the locking clause)."""

import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from .config import Settings
from .db import is_sqlite, new_id
from .stages.base import STAGE_ORDER

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)

CLAIM_LOCK = 727302  # serialises claims: the per-user counts below must not race

# Fairness: among the due jobs, the user with the fewest running jobs goes first, then the user
# served longest ago (so a lone worker alternates between users), then the job furthest along the
# pipeline, then FIFO: a video that has started is finished before the next one takes its turn,
# so results appear one by one instead of all at the end. A user at the cap of running jobs is
# skipped. Abandoned `running` jobs (lock timeout) are claimable again and do
# not count as running; the reclaim counts as an attempt, and one with none left is failed by
# fail_abandoned() instead (a job that kills its worker must not run forever).
CLAIM_SQL = """
WITH running AS (
    SELECT user_id, count(*) AS n FROM jobs
    WHERE state = 'running' AND locked_at >= now() - make_interval(secs => %(lock_timeout)s)
    GROUP BY user_id
), served AS (
    SELECT user_id, max(updated_at) AS t FROM jobs WHERE state IN ('running', 'done')
    GROUP BY user_id
)
UPDATE jobs SET state = 'running', attempts = attempts + 1,
                locked_at = now(), updated_at = now(), claim_token = gen_random_uuid()
WHERE id = (
    SELECT j.id FROM jobs j
    LEFT JOIN running r ON r.user_id = j.user_id
    LEFT JOIN served sv ON sv.user_id = j.user_id
    WHERE ((j.state = 'queued' AND j.run_after <= now())
        OR (j.state = 'running' AND j.attempts < j.max_attempts
            AND j.locked_at < now() - make_interval(secs => %(lock_timeout)s)))
      AND (%(cap)s <= 0 OR COALESCE(r.n, 0) < %(cap)s)
    ORDER BY COALESCE(r.n, 0), sv.t NULLS FIRST,
             array_position(%(stages)s::text[], j.stage) DESC NULLS LAST, j.run_after, j.id
    FOR UPDATE OF j SKIP LOCKED
    LIMIT 1
)
RETURNING *
"""


def enqueue(
    conn: psycopg.Connection,
    user_id: uuid.UUID,
    source_id: uuid.UUID,
    stage: str,
    settings: Settings,
    run_after: datetime | None = None,
) -> bool:
    """Idempotent: a (source, stage) job exists at most once. Returns True if newly created."""
    row = conn.execute(
        "INSERT INTO jobs (id, user_id, source_id, stage, max_attempts, run_after) "
        "VALUES (%s, %s, %s, %s, %s, COALESCE(%s, now())) "
        "ON CONFLICT (source_id, stage) DO NOTHING RETURNING id",
        (new_id(), user_id, source_id, stage, settings.max_attempts, run_after),
    ).fetchone()
    return row is not None


def claim(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Claim the next runnable job (and commit the claim). Safe across concurrent workers: claims
    take a short advisory lock so the per-user running counts are exact, and SKIP LOCKED keeps
    a claim from waiting on a job another transaction is touching."""
    if not is_sqlite(conn):  # SQLite: the write transaction the UPDATE starts is the lock
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (CLAIM_LOCK,))
    row = conn.execute(
        CLAIM_SQL,
        {"lock_timeout": settings.lock_timeout_s, "cap": settings.max_running_per_user,
         "stages": STAGE_ORDER},
    ).fetchone()
    conn.commit()
    return row


def fail_abandoned(conn: psycopg.Connection, settings: Settings) -> list[dict]:
    """Fail the `running` jobs whose lock timed out with no attempts left (the worker died on
    them every time: out of memory, a crash in a native library). Returns the failed rows; the
    caller handles the source like any other failed job. Does not commit."""
    return conn.execute(
        "UPDATE jobs SET state = 'failed', locked_at = NULL, updated_at = now(), "
        "deferred_since = NULL, claim_token = NULL, last_error = %(err)s, "
        "temporary = FALSE, revive_at = NULL "
        "WHERE state = 'running' AND attempts >= max_attempts "
        "AND locked_at < now() - make_interval(secs => %(t)s) RETURNING *",
        {"t": settings.lock_timeout_s,
         "err": "the worker stopped responding while running this stage, on every attempt "
                "(crash or out of memory?)"},
    ).fetchall()


def _stale(job: dict, what: str) -> bool:
    logger.warning("stale claim: %s ignored, the job was reclaimed by another worker "
                   "(job=%s stage=%s)", what, job["id"], job.get("stage"))
    return False


def complete(conn: psycopg.Connection, job: dict) -> bool:
    """Mark the job done, only while `job` (the claim() row) is still the current claim. False
    (nothing changed) when another worker took the job over after the lock timeout."""
    cur = conn.execute(
        "UPDATE jobs SET state = 'done', last_error = NULL, locked_at = NULL, "
        "deferred_since = NULL, deferred_at = NULL, claim_token = NULL, updated_at = now(), "
        "temporary = NULL, revive_at = NULL, revivals = 0, first_failed_at = NULL "
        "WHERE id = %s AND claim_token = %s",
        (job["id"], job["claim_token"]),
    )
    return cur.rowcount > 0 or _stale(job, "complete")


def backoff_seconds(attempts: int, settings: Settings) -> float:
    return min(settings.backoff_base_s * 2 ** max(attempts - 1, 0), settings.backoff_max_s)


def revive_delay_s(job: dict, settings: Settings) -> float | None:
    """Seconds until this job, failing now for a temporary reason, is revived. None: never.
    The window is checked separately (fail), it counts from the first failure."""
    gaps = settings.revive_gaps_s
    if not gaps or settings.revive_window_s <= 0:
        return None
    return gaps[min(job["revivals"], len(gaps) - 1)]


def fail(
    conn: psycopg.Connection, job: dict, error: str, settings: Settings, permanent: bool = False,
    temporary: bool = False,
) -> str:
    """Record a failure. Returns the new state ('queued' for retry, 'failed' when exhausted),
    or 'stale' when the claim is no longer current (nothing changed). `temporary`
    (failures.is_temporary): a job that ends as 'failed' is revived later (revive_failed)."""
    if permanent or job["attempts"] >= job["max_attempts"]:
        gap = revive_delay_s(job, settings) if temporary else None
        cur = conn.execute(
            "UPDATE jobs SET state = 'failed', last_error = %(err)s, locked_at = NULL, "
            "deferred_since = NULL, deferred_at = NULL, claim_token = NULL, updated_at = now(), "
            "temporary = %(temp)s, first_failed_at = COALESCE(first_failed_at, now()), "
            "revive_at = CASE WHEN %(revive)s AND COALESCE(first_failed_at, now()) "
            ">= now() - make_interval(secs => %(left)s) "
            "THEN now() + make_interval(secs => %(gap)s) END "
            "WHERE id = %(id)s AND claim_token = %(tok)s",
            {"err": error, "temp": temporary, "revive": gap is not None, "gap": gap or 0.0,
             "left": settings.revive_window_s - (gap or 0.0), "id": job["id"],
             "tok": job["claim_token"]},
        )
        return "failed" if cur.rowcount > 0 or _stale(job, "fail") else "stale"
    delay = backoff_seconds(job["attempts"], settings)
    cur = conn.execute(
        "UPDATE jobs SET state = 'queued', last_error = %s, locked_at = NULL, "
        "deferred_since = NULL, deferred_at = NULL, claim_token = NULL, updated_at = now(), "
        "run_after = now() + make_interval(secs => %s) WHERE id = %s AND claim_token = %s",
        (error, delay, job["id"], job["claim_token"]),
    )
    return "queued" if cur.rowcount > 0 or _stale(job, "fail") else "stale"


def defer_gap_s(settings: Settings) -> float:
    """A job deferred this long ago (or longer) no longer counts as part of the same outage:
    it was not claimed and deferred again, so the model server came back (or the job only sat
    in the queue). Generous against the flat retry delay, so a backlog does not hide an outage."""
    return max(10 * settings.llm_down_retry_s, 1800.0)


def defer(conn: psycopg.Connection, job: dict, error: str, settings: Settings) -> bool:
    """The model server is unavailable: back to 'queued' without consuming the attempt claim()
    just took. Flat delay (llm_down_retry_s); last_error says what it waits for. deferred_since
    marks the start of the outage as this job saw it: it is stamped on the first defer and again
    when the previous defer is older than defer_gap_s(); see defer_expired(). False when the
    claim is stale (nothing changed)."""
    cur = conn.execute(
        "UPDATE jobs SET state = 'queued', attempts = GREATEST(attempts - 1, 0), "
        "deferred_since = CASE WHEN deferred_since IS NULL OR deferred_at IS NULL "
        "OR deferred_at < now() - make_interval(secs => %(gap)s) THEN now() "
        "ELSE deferred_since END, "
        "deferred_at = now(), claim_token = NULL, last_error = %(err)s, locked_at = NULL, "
        "updated_at = now(), run_after = now() + make_interval(secs => %(retry)s) "
        "WHERE id = %(id)s AND claim_token = %(tok)s",
        {"gap": defer_gap_s(settings), "err": error, "retry": settings.llm_down_retry_s,
         "id": job["id"], "tok": job["claim_token"]},
    )
    return cur.rowcount > 0 or _stale(job, "defer")


def defer_expired(conn: psycopg.Connection, job: dict, settings: Settings) -> bool:
    """True when the model server has been unavailable for this job for longer than
    llm_defer_max_s: continuously, i.e. the previous defer is recent (see defer_gap_s)."""
    return conn.execute(
        "SELECT 1 FROM jobs WHERE id = %(id)s AND deferred_since IS NOT NULL "
        "AND deferred_at >= now() - make_interval(secs => %(gap)s) "
        "AND deferred_since < now() - make_interval(secs => %(t)s)",
        {"id": job["id"], "gap": defer_gap_s(settings), "t": settings.llm_defer_max_s},
    ).fetchone() is not None


def retry_failed(conn: psycopg.Connection, source_id: uuid.UUID) -> int:
    """Manual retry: requeue failed jobs of a source with a fresh attempt budget."""
    cur = conn.execute(
        "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), updated_at = now(), "
        "claim_token = NULL, temporary = NULL, revive_at = NULL, revivals = 0, "
        "first_failed_at = NULL "
        "WHERE source_id = %s AND state = 'failed'",
        (source_id,),
    )
    if cur.rowcount:
        conn.execute(
            "UPDATE sources SET status = 'queued', error = NULL, updated_at = now() WHERE id = %s",
            (source_id,),
        )
    return cur.rowcount


def revive_failed(conn: psycopg.Connection) -> list[dict]:
    """Requeue the failed jobs whose revive_at has come, each with a fresh attempt budget (as
    retry_failed does), and count the revival. Returns the revived rows. Does not commit."""
    rows = conn.execute(
        "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), updated_at = now(), "
        "claim_token = NULL, revive_at = NULL, revivals = revivals + 1 "
        "WHERE state = 'failed' AND revive_at <= now() RETURNING *"
    ).fetchall()
    for job in rows:
        conn.execute(
            "UPDATE sources SET status = 'queued', error = NULL, updated_at = now() WHERE id = %s",
            (job["source_id"],),
        )
    return rows
