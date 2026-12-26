"""Worker loop: claim a job, run its stage, chain the next stage, handle failures."""

import contextlib
import logging
import signal
import time
from typing import TYPE_CHECKING

from . import (
    autophoto,
    calaccess,
    calfeed,
    datecheck,
    dedupe,
    duplicates,
    eventtype,
    geocode,
    homepage,
    purge,
    queue,
    retention,
)
from .config import Settings
from .db import connect, new_id
from .failures import is_temporary
from .llm import LLMUnavailable
from .logging_setup import log
from .outbox import enqueue_notification
from .rekey import rekey_entries
from .stages import REGISTRY, STAGE_ORDER, PermanentError, StageContext, next_stage
from .storage import MediaStore
from .web import recipe_translate

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)


def _job_gone(conn: psycopg.Connection, job: dict) -> bool:
    """The job row is gone: its user or source was deleted while the job was in flight."""
    return conn.execute("SELECT 1 FROM jobs WHERE id = %s", (job["id"],)).fetchone() is None


def _end_quietly(conn: psycopg.Connection, job: dict, ctx_log: dict) -> dict:
    """A deleted account's job ends here: no retry, no failure notice, no source update. A stage
    may have written files after the account purge ran, so the source dir is queued again."""
    conn.rollback()
    purge.enqueue(conn, "media_dir", job["source_id"])
    conn.commit()
    job["outcome"] = "gone"
    log(logger, logging.INFO, "job dropped: its source was deleted", **ctx_log)
    return job


def _source_failed(conn: psycopg.Connection, settings: Settings, job: dict, err: str) -> None:
    """A job failed for good. Normally the source becomes 'failed' and the owner is told. A
    re-index run (sources.reindex) is silent. One on a source that was done ('keep') ends as if
    it never ran: the source stays 'done' with no error, and its job rows are made whole again
    (the failed job and the stages after it, which the run had deleted, count as done), so a later
    re-index, delete or render re-run finds the rows it expects."""
    src = conn.execute(
        "SELECT meta, reindex FROM sources WHERE id = %s", (job["source_id"],)
    ).fetchone()
    mode = src["reindex"] if src else None
    if mode == "keep":
        conn.execute(
            "UPDATE jobs SET state = 'done', last_error = NULL, locked_at = NULL, "
            "temporary = NULL, revive_at = NULL, revivals = 0, first_failed_at = NULL, "
            "updated_at = now() WHERE id = %s", (job["id"],))
        for stage in STAGE_ORDER:
            if stage in REGISTRY:
                conn.execute(
                    "INSERT INTO jobs (id, user_id, source_id, stage, state, attempts, "
                    "max_attempts) VALUES (%s, %s, %s, %s, 'done', 1, %s) "
                    "ON CONFLICT (source_id, stage) DO NOTHING",
                    (new_id(), job["user_id"], job["source_id"], stage, settings.max_attempts))
        conn.execute(
            "UPDATE sources SET status = 'done', error = NULL, reindex = NULL, "
            "updated_at = now() WHERE id = %s", (job["source_id"],))
        return
    conn.execute(
        "UPDATE sources SET status = 'failed', error = %s, reindex = NULL, updated_at = now() "
        "WHERE id = %s",
        (f"{job['stage']}: {err}", job["source_id"]),
    )
    # permanent failure: tell the user (same transaction as the status change), unless this is a
    # `reeldex reprocess` or re-index run (nobody asked; it shows in `reeldex status`). A revived
    # job that fails again is silent too: the owner was told the first time.
    if not (mode or job["revivals"] or (src and (src["meta"] or {}).get("reprocess"))):
        enqueue_notification(conn, job["user_id"], job["source_id"], "failed")


def process_one(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Claim and run a single job. Returns the job row (with 'outcome'), or None if idle."""
    for dead in queue.fail_abandoned(conn, settings):
        _source_failed(conn, settings, dead, dead["last_error"])
        log(logger, logging.WARNING, "abandoned job failed: no attempts left",
            job=str(dead["id"]), stage=dead["stage"])
    conn.commit()
    job = queue.claim(conn, settings)
    if job is None:
        return None
    ctx_log = {"job": str(job["id"]), "stage": job["stage"], "attempt": job["attempts"]}
    try:
        stage_fn = REGISTRY.get(job["stage"])
        if stage_fn is None:
            raise PermanentError(f"no stage registered for {job['stage']!r}")
        source = conn.execute("SELECT * FROM sources WHERE id = %s", (job["source_id"],)).fetchone()
        if source is None:
            return _end_quietly(conn, job, ctx_log)
        if source.get("reindex") != "keep":  # a finished source being re-indexed stays 'done'
            conn.execute(
                "UPDATE sources SET status = 'processing', updated_at = now() WHERE id = %s",
                (source["id"],),
            )
            # Commit the marker now: an open UPDATE would keep the source row locked for the whole
            # stage (a download or transcription takes minutes), and a reprocess, delete or note
            # request from the web UI for this source would hang on it until the stage ended.
            conn.commit()
        ctx = StageContext(settings, conn, job, source, MediaStore(settings.media_dir))
        stage_fn(ctx)
        if not queue.complete(conn, job):  # the claim was taken over: the new owner finishes it
            conn.rollback()
            if _job_gone(conn, job):  # deleted meanwhile, not reclaimed
                return _end_quietly(conn, job, ctx_log)
            job["outcome"] = "stale"
            return job
        nxt = next_stage(job["stage"])
        if nxt:
            created = queue.enqueue(conn, job["user_id"], job["source_id"], nxt, settings)
            # a stage re-run (e.g. render for a late note) on an otherwise finished source
            unfinished = conn.execute(
                "SELECT 1 FROM jobs WHERE source_id = %s AND state <> 'done'", (job["source_id"],)
            ).fetchone()
            if not created and not unfinished:
                conn.execute(
                    "UPDATE sources SET status = 'done', error = NULL, reindex = NULL, "
                    "updated_at = now() WHERE id = %s",
                    (job["source_id"],),
                )
        else:
            conn.execute(
                "UPDATE sources SET status = 'done', error = NULL, reindex = NULL, "
                "updated_at = now() WHERE id = %s",
                (job["source_id"],),
            )
        conn.commit()
        try:
            ctx.flush_discards()  # files the stage dropped; the job itself is already done
        except Exception as e:  # noqa: BLE001 - a leftover file is only an orphan
            log(logger, logging.WARNING, "discarded files not removed", error=str(e)[:200])
        job["outcome"] = "done"
        log(logger, logging.INFO, "stage done", next=nxt, **ctx_log)
    except Exception as e:  # noqa: BLE001 - every stage failure goes through the retry policy
        conn.rollback()
        if _job_gone(conn, job):
            return _end_quietly(conn, job, ctx_log)
        err = f"{type(e).__name__}: {e}"[:2000]
        if isinstance(e, LLMUnavailable) and not (
            settings.llm_defer_max_s > 0 and queue.defer_expired(conn, job, settings)
        ):  # outage: wait it out and keep the attempt, but only for llm_defer_max_s in total
            if not queue.defer(conn, job, f"waiting for model server: {err}"[:2000], settings):
                conn.rollback()
                job["outcome"] = "stale"
                return job
            conn.commit()
            job["outcome"] = "waiting"
            log(logger, logging.WARNING, "model server unavailable, job rescheduled",
                error=err, **ctx_log)
            return job
        permanent = isinstance(e, PermanentError)
        temporary = is_temporary(e)  # an LLM outage that lasted too long stays temporary
        if isinstance(e, LLMUnavailable):  # waited too long: end it through the normal failure
            err = (f"LLM outage: the model server was unavailable for over "
                   f"{settings.llm_defer_max_s / 3600:.0f} h ({err})")[:2000]
            permanent = True
        state = queue.fail(conn, job, err, settings, permanent=permanent, temporary=temporary)
        if state == "stale":
            conn.rollback()
            job["outcome"] = state
            return job
        if state == "failed":
            _source_failed(conn, settings, job, err)
        conn.commit()
        job["outcome"] = state
        log(logger, logging.WARNING, "stage failed", state=state, error=err, **ctx_log)
    return job


def _job_waiting(conn: psycopg.Connection) -> bool:
    return conn.execute("SELECT 1 FROM jobs WHERE state = 'queued' AND run_after <= now() "
                        "LIMIT 1").fetchone() is not None


def idle_sweep(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Low-priority backlog pass, only called while no job is claimable: a batch of entries
    (any user) never looked at for an automatic picture. It stops starting entries as soon as
    a job is waiting, and never raises. Returns the autophoto counts, None after an error."""
    try:
        conn.commit()
        res = autophoto.run(conn, settings, None, limit=settings.auto_photo_sweep_batch,
                            fresh=True, budget_s=settings.auto_photo_sweep_budget_s,
                            stop=lambda: _job_waiting(conn))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a picture must never take the worker down
        conn.rollback()
        log(logger, logging.WARNING, "photo sweep failed", error=f"{type(e).__name__}: {e}"[:300])
        return None
    if res["set"] or res["none"] or res["unavailable"]:
        log(logger, logging.INFO, "photo sweep", **res)
    return res


def recipe_translate_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Translate recipes into their owner's language ahead of time (web/recipe_translate.py).
    Only called while no job is claimable; never raises. Returns the counts, None on error."""
    if settings.recipe_translate_batch <= 0:
        return None
    try:
        conn.commit()
        res = recipe_translate.sweep(conn, settings, settings.recipe_translate_batch,
                                     stop=lambda: _job_waiting(conn))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a translation must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "recipe translation failed",
            error=f"{type(e).__name__}: {e}"[:300])
        return None
    if res["done"] or res["failed"]:
        log(logger, logging.INFO, "recipe translation", **res)
    return res


def _translate_outcome(res: dict | None) -> str:
    if res is None:
        return STUCK
    return BUSY if res["done"] else IDLE  # failures are skipped in-process: no hot loop


def geocode_retry_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Retry places that stayed open only because web search was denied at the time. Only called
    while no job is claimable; never raises. Returns the geocode counts, None after an error."""
    if settings.geocoder != "photon":
        return None
    try:
        conn.commit()
        res = geocode.retry_deferred(conn, settings, settings.geocode_retry_batch,
                                     settings.geocode_retry_interval_s)
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a position must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "geocode retry failed", error=f"{type(e).__name__}: {e}"[:300])
        return None
    if res["exact"] or res["city"] or res["none"] or res["deferred"] or res["unavailable"]:
        log(logger, logging.INFO, "geocode retry", **res)
    return res


def dates_verify_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Check events' dates on the web (see datecheck.py). Only called while no job is
    claimable; never raises. Returns the counts, None after an error."""
    if not settings.dates_verify or not settings.search_url:
        return None
    try:
        conn.commit()
        res = datecheck.run(conn, settings, settings.dates_verify_batch,
                            stop=lambda: _job_waiting(conn))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a date check must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "date check failed", error=f"{type(e).__name__}: {e}"[:300])
        return None
    if any(res.values()):
        log(logger, logging.INFO, "date check", **res)
    return res


def event_types_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Give dated entries a model-coined event type (eventtype.py). Only called while no
    job is claimable; never raises. Returns the counts, None after an error."""
    try:
        conn.commit()
        res = eventtype.run(conn, settings, settings.event_types_batch,
                            stop=lambda: _job_waiting(conn))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a label must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "event type tick failed",
            error=f"{type(e).__name__}: {e}"[:300])
        return None
    if any(res.values()):
        log(logger, logging.INFO, "event type tick", **res)
    return res


def dedupe_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Merge duplicate places among the existing entries (dedupe.py), one batch per pass.
    Only called while no job is claimable; never raises. Returns the counts, None after an error."""
    try:
        res = dedupe.tick(conn, settings, stop=lambda: _job_waiting(conn))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a duplicate check must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "dedupe tick failed", error=f"{type(e).__name__}: {e}"[:300])
        return None
    if res["merged"] or res["deferred"] or res["undecided"] or res["different"]:
        log(logger, logging.INFO, "dedupe tick", **res)
    return res


def duplicate_scan_tick(conn: psycopg.Connection, settings: Settings) -> int | None:
    """Compare new and changed entries for the duplicate review page (duplicates.py). A tick of
    its own: an unreachable model slows the dedupe tick down, not this one. Only called while no
    job is claimable; never raises. Returns the entries compared, None after an error."""
    try:
        conn.commit()
        return duplicates.scan(conn, settings, stop=lambda: _job_waiting(conn))
    except Exception as e:  # noqa: BLE001 - a duplicate check must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "duplicate scan failed",
            error=f"{type(e).__name__}: {e}"[:300])
        return None


def _scan_outcome(done: int | None) -> str:
    if done is None:
        return STUCK
    return BUSY if done else IDLE


def website_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Find the homepage and menu of places that have none yet and re-compare old menus
    (homepage.py). Only called while no job is claimable; never raises. Returns the counts,
    None after an error."""
    try:
        conn.commit()
        res = homepage.run(conn, settings, None, limit=settings.homepage_sweep_batch,
                           budget_s=settings.homepage_sweep_budget_s,
                           stop=lambda: _job_waiting(conn))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a website must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "website tick failed", error=f"{type(e).__name__}: {e}"[:300])
        return None
    if any(res.values()):
        log(logger, logging.INFO, "website tick", **res)
    return res


def calendar_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Keep the outbound calendar in step with the database. Never raises; None after an error."""
    try:  # logins first and on their own: whoever left must lose access whatever the feed does
        calaccess.write_users_file(conn, settings)
    except Exception as e:  # noqa: BLE001
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "calendar logins not written", error=type(e).__name__)
    try:
        res = calfeed.sync(conn, settings)
        conn.commit()
        return res
    except Exception as e:  # noqa: BLE001 - the calendar must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "calendar tick failed", error=f"{type(e).__name__}: {e}"[:300])
        return None


def retention_tick(conn: psycopg.Connection, settings: Settings) -> dict | None:
    """Delete expired, non-kept video files (retention.py). Only called while no job is claimable;
    never raises. Returns the counts, None after an error."""
    try:
        conn.commit()
        res = retention.sweep(conn, settings, stop=lambda: _job_waiting(conn))
    except Exception as e:  # noqa: BLE001 - a cleanup must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "video expiry failed", error=f"{type(e).__name__}: {e}"[:300])
        return None
    if res["deleted"] or res["missing"]:
        log(logger, logging.INFO, "video expiry", **res)
    return res


def _retention_outcome(res: dict | None) -> str:
    if res is None:
        return STUCK
    return BUSY if res["deleted"] or res["missing"] else IDLE


def revive_tick(conn: psycopg.Connection) -> int | None:
    """Queue failed jobs with a temporary cause again once their gap has passed. Only called
    while no job is claimable; never raises. Returns the jobs revived, None after an error."""
    try:
        conn.commit()
        rows = queue.revive_failed(conn)
        conn.commit()
    except Exception as e:  # noqa: BLE001 - a revival must never take the worker down
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "job revival failed", error=f"{type(e).__name__}: {e}"[:300])
        return None
    for job in rows:
        log(logger, logging.INFO, "job revived", job=str(job["id"]), stage=job["stage"],
            revival=job["revivals"], error=(job["last_error"] or "")[:200])
    return len(rows)


# What a background pass found, which decides when it runs again:
BUSY = "busy"    # it handled items: run again at once (there may be more)
IDLE = "idle"    # nothing to do: look again after the normal interval
STUCK = "stuck"  # it failed or a service is unavailable: back off (a multiple of the interval)
BACKOFF_FACTOR = 5


def next_delay(outcome: str, interval_s: float) -> float:
    """Seconds until a background tick may run again. Work found: no pause at all; the interval
    is only the idle poll, and a failing pass backs off."""
    if outcome == BUSY:
        return 0.0
    return interval_s * (BACKOFF_FACTOR if outcome == STUCK else 1)


def _photo_outcome(res: dict | None) -> str:
    if res is None or (res["unavailable"] and not (res["set"] or res["none"])):
        return STUCK
    return BUSY if (res["set"] or res["none"]) else IDLE


def _geo_outcome(res: dict | None) -> str:
    if res is None or res["deferred"] or res["unavailable"]:
        return STUCK  # search or Photon still unavailable
    return IDLE  # retried places wait out their own minimum age; no immediate rerun


def _dates_outcome(res: dict | None) -> str:
    if res is None or res["deferred"]:
        return STUCK
    return BUSY if (res["applied"] or res["none"] or res["skipped"]) else IDLE


def _types_outcome(res: dict | None) -> str:
    if res is None or res["deferred"]:
        return STUCK
    return BUSY if (res["set"] or res["rejected"]) else IDLE


def _dedupe_outcome(res: dict | None) -> str:
    if res is None or res["deferred"]:
        return STUCK
    busy = res["merged"] or res["different"] or res["undecided"]
    return BUSY if busy else IDLE


def _website_outcome(res: dict | None) -> str:
    if res is None or (res["unavailable"] and not (res["homepage"] or res["menu"] or res["none"])):
        return STUCK
    return BUSY if (res["homepage"] or res["menu"] or res["none"]) else IDLE


def run_worker(settings: Settings, once: bool = False) -> int:
    """Run until no job is claimable (once=True) or SIGINT/SIGTERM. Returns jobs processed.

    Order: queue jobs always come first (every loop turn claims a job before any background
    tick is considered), so a newly saved video waits at most for the one background item in
    flight. Background ticks run back to back while they find work; their interval is only the
    idle poll, and a failing tick backs off. Due ticks take turns (round robin), so a long
    backlog in one cannot starve the others."""
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    processed = 0
    now = time.monotonic()
    next_calendar = next_revival = now
    # (enabled, interval, run, outcome); each is first due one interval after start
    ticks = [
        ("photo sweep", lambda: bool(settings.auto_photo and settings.auto_photo_sweep),
         settings.auto_photo_sweep_interval_s, lambda: idle_sweep(conn, settings), _photo_outcome),
        ("recipe translation", lambda: settings.recipe_translate_batch > 0,
         settings.recipe_translate_interval_s, lambda: recipe_translate_tick(conn, settings),
         _translate_outcome),
        ("geocode retry", lambda: bool(settings.geocode_retry),
         settings.geocode_retry_interval_s, lambda: geocode_retry_tick(conn, settings),
         _geo_outcome),
        ("date check", lambda: bool(settings.dates_verify and settings.search_url),
         settings.dates_verify_interval_s, lambda: dates_verify_tick(conn, settings),
         _dates_outcome),
        ("event types", lambda: bool(settings.event_types),
         settings.event_types_interval_s, lambda: event_types_tick(conn, settings),
         _types_outcome),
        ("dedupe", lambda: bool(settings.dedupe_enabled),
         settings.dedupe_interval_s, lambda: dedupe_tick(conn, settings), _dedupe_outcome),
        ("duplicate scan", lambda: bool(settings.dedupe_enabled),
         settings.dedupe_interval_s, lambda: duplicate_scan_tick(conn, settings), _scan_outcome),
        ("website", lambda: bool(settings.homepage and settings.homepage_sweep),
         settings.homepage_sweep_interval_s, lambda: website_tick(conn, settings),
         _website_outcome),
        ("video expiry", lambda: True,
         settings.retention_sweep_interval_s, lambda: retention_tick(conn, settings),
         _retention_outcome),
    ]
    due = [now + t[2] for t in ticks]
    rotate = 0
    conn = connect(settings)
    try:
        try:  # stored keys follow the current key rule (rekey.py); idempotent, fail-soft
            rekey_entries(conn, settings)
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            log(logger, logging.WARNING, "rekey pass failed", error=str(e)[:500])
        while not stop:
            try:
                purge.drain(conn, settings)
            except Exception as e:  # noqa: BLE001 - cleanup must never take the worker down
                conn.rollback()
                log(logger, logging.WARNING, "purge pass failed", error=str(e)[:500])
            if not once and settings.caldav_url and time.monotonic() >= next_calendar:
                # rescheduled first: a failing sync is retried next interval, not skipped for good
                next_calendar = time.monotonic() + settings.calendar_sync_interval_s
                calendar_tick(conn, settings)
            job = process_one(conn, settings)
            if job is not None:
                processed += 1
                continue
            if once:
                break  # jobs delayed by backoff stay queued for the next run
            # On its own timer, not one of the ticks below: it is one cheap statement, and a
            # queued job that cannot be claimed must not make it run again and again.
            if settings.revive_window_s > 0 and time.monotonic() >= next_revival:
                next_revival = time.monotonic() + settings.revive_interval_s
                if revive_tick(conn):
                    continue  # claim the revived jobs first
            ran = False
            for k in range(len(ticks)):
                i = (rotate + k) % len(ticks)
                _name, enabled, interval, run, outcome = ticks[i]
                if enabled() and time.monotonic() >= due[i]:
                    result = outcome(run())
                    if result == IDLE and _job_waiting(conn):
                        result = BUSY  # the pass was cut short for a job: carry on right after it
                    due[i] = time.monotonic() + next_delay(result, interval)
                    rotate = i + 1
                    ran = True
                    break
            if not ran:
                time.sleep(settings.worker_poll_s)
    finally:
        conn.close()
    return processed
