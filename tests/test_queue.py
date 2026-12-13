import threading
import time
from datetime import UTC, datetime

import pytest

from reeldex import db, queue
from reeldex.pipeline import ingest
from reeldex.stages import REGISTRY, PermanentError
from reeldex.worker import process_one

pytestmark = pytest.mark.portable

YT = "https://www.youtube.com/watch?v={}"


@pytest.fixture
def fake_stages(monkeypatch):
    """Replace real stages with fakes so queue behaviour is tested in isolation."""
    for k in list(REGISTRY):
        monkeypatch.delitem(REGISTRY, k)
    return REGISTRY


def _ids(n):
    return [f"vid{i:08d}"[:11].ljust(11, "x") for i in range(n)]


def test_dedup_per_user(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    a = ingest(conn, settings, YT.format("jNQXAC9IVRw"), "alice")
    b = ingest(conn, settings, "https://youtu.be/jNQXAC9IVRw?si=z", "alice")
    c = ingest(conn, settings, YT.format("jNQXAC9IVRw"), "bob")
    assert a.created and not b.created and c.created
    assert a.source_id == b.source_id != c.source_id
    n = conn.execute("SELECT count(*) AS n FROM sources").fetchone()["n"]
    j = conn.execute("SELECT count(*) AS n FROM jobs WHERE stage = 'fetch'").fetchone()["n"]
    assert (n, j) == (2, 2)  # re-ingest created no extra source or job


def test_two_concurrent_workers_never_process_a_job_twice(settings, fake_stages):
    seen, lock = [], threading.Lock()

    def stage(ctx):
        time.sleep(0.02)
        with lock:
            seen.append(ctx.job["id"])

    fake_stages["fetch"] = stage
    with db.transaction(settings) as c:
        for vid in _ids(40):
            ingest(c, settings, YT.format(vid), "u")

    def worker():
        c = db.connect(settings)
        try:
            while process_one(c, settings) is not None:
                pass
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(seen) == 40
    assert len(set(seen)) == 40
    with db.transaction(settings) as c:
        rows = c.execute("SELECT state, attempts FROM jobs WHERE stage = 'fetch'").fetchall()
    assert all(r["state"] == "done" and r["attempts"] == 1 for r in rows)


def test_claim_skip_locked_directly(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u")
    other = db.connect(settings)
    try:
        j1 = queue.claim(conn, settings)
        j2 = queue.claim(other, settings)
        assert j1 is not None and j1["state"] == "running" and j1["attempts"] == 1
        assert j2 is None
    finally:
        other.close()


def test_stage_chaining_and_source_done(conn, settings, fake_stages):
    order = []
    fake_stages["fetch"] = lambda ctx: order.append("fetch")
    fake_stages["media"] = lambda ctx: order.append("media")
    sid = ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u").source_id
    while process_one(conn, settings):
        pass
    assert order == ["fetch", "media"]
    st = conn.execute("SELECT status FROM sources WHERE id = %s", (sid,)).fetchone()["status"]
    assert st == "done"


def test_retry_with_exponential_backoff_then_failed(conn, settings, fake_stages):
    def boom(ctx):
        raise RuntimeError("network down")

    fake_stages["fetch"] = boom
    sid = ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u").source_id
    delays = []
    for attempt in (1, 2):
        job = process_one(conn, settings)
        assert job["outcome"] == "queued"
        row = conn.execute(
            "SELECT attempts, last_error, run_after FROM jobs "
            "WHERE source_id = %s AND stage = 'fetch'",
            (sid,),
        ).fetchone()
        conn.commit()
        delays.append((row["run_after"] - datetime.now(UTC)).total_seconds())
        assert row["attempts"] == attempt and "network down" in row["last_error"]
        assert process_one(conn, settings) is None  # not runnable until run_after
        conn.execute("UPDATE jobs SET run_after = now() WHERE stage = 'fetch'")
        conn.commit()
    assert 8 < delays[0] <= 10 and 18 < delays[1] <= 20  # base 10s, doubled
    job = process_one(conn, settings)  # third attempt == max_attempts
    assert job["outcome"] == "failed"
    src = conn.execute("SELECT status, error FROM sources WHERE id = %s", (sid,)).fetchone()
    assert src["status"] == "failed" and "network down" in src["error"]
    assert process_one(conn, settings) is None

    assert queue.retry_failed(conn, sid) == 1
    conn.commit()
    assert process_one(conn, settings)["attempts"] == 1


def test_backoff_formula_capped(settings):
    assert [queue.backoff_seconds(n, settings) for n in (1, 2, 3)] == [10, 20, 40]
    assert queue.backoff_seconds(50, settings) == settings.backoff_max_s


def test_permanent_error_fails_immediately(conn, settings, fake_stages):
    def nope(ctx):
        raise PermanentError("cookies expired")

    fake_stages["fetch"] = nope
    sid = ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u").source_id
    assert process_one(conn, settings)["outcome"] == "failed"
    src = conn.execute("SELECT status, error FROM sources WHERE id = %s", (sid,)).fetchone()
    assert src["status"] == "failed" and "cookies expired" in src["error"]


def test_abandoned_running_job_is_reclaimed(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u")
    assert queue.claim(conn, settings) is not None  # worker "crashes" holding the job
    assert queue.claim(conn, settings) is None
    conn.execute("UPDATE jobs SET locked_at = now() - interval '2 hours' WHERE state = 'running'")
    conn.commit()
    assert queue.claim(conn, settings)["attempts"] == 2


def test_stale_finisher_does_not_touch_a_reclaimed_job(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u")
    first = queue.claim(conn, settings)
    conn.execute("UPDATE jobs SET locked_at = now() - interval '2 hours' WHERE state = 'running'")
    conn.commit()
    second = queue.claim(conn, settings)  # reclaimed by another worker
    assert second["claim_token"] != first["claim_token"]
    assert queue.complete(conn, first) is False
    assert queue.fail(conn, first, "boom", settings) == "stale"
    assert queue.defer(conn, first, "down", settings) is False
    conn.commit()
    row = conn.execute("SELECT state, claim_token FROM jobs WHERE id = %s",
                       (first["id"],)).fetchone()
    assert row["state"] == "running" and row["claim_token"] == second["claim_token"]
    assert queue.complete(conn, second) is True
    assert conn.execute("SELECT state FROM jobs WHERE id = %s",
                        (first["id"],)).fetchone()["state"] == "done"


def test_defer_budget_restarts_after_a_gap(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    settings.llm_defer_max_s = 86400
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u")
    job = queue.claim(conn, settings)
    queue.defer(conn, job, "down", settings)
    # the job then sat unclaimed for 2 days (backlog), no outage in between
    conn.execute("UPDATE jobs SET deferred_since = now() - interval '2 days', "
                 "deferred_at = now() - interval '2 days', run_after = now()")
    conn.commit()
    job = queue.claim(conn, settings)
    assert not queue.defer_expired(conn, job, settings)  # short blip: not a 24 h outage
    queue.defer(conn, job, "down", settings)
    conn.commit()
    row = conn.execute("SELECT deferred_since FROM jobs WHERE id = %s", (job["id"],)).fetchone()
    assert (datetime.now(UTC) - row["deferred_since"]).total_seconds() < 300
    # a continuous outage of over 24 h still expires
    conn.execute("UPDATE jobs SET deferred_since = now() - interval '2 days', "
                 "deferred_at = now() - interval '1 minute', run_after = now()")
    conn.commit()
    job = queue.claim(conn, settings)
    assert queue.defer_expired(conn, job, settings)


def _abandon(conn, settings):
    conn.execute("UPDATE jobs SET attempts = max_attempts, "
                 "locked_at = now() - interval '2 hours', state = 'running' "
                 "WHERE stage = 'fetch'")
    conn.commit()


def test_fail_abandoned_fails_a_job_with_no_attempts_left(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u")
    _abandon(conn, settings)
    dead = queue.fail_abandoned(conn, settings)
    conn.commit()
    assert len(dead) == 1 and dead[0]["last_error"]
    row = conn.execute("SELECT state, last_error FROM jobs WHERE id = %s",
                       (dead[0]["id"],)).fetchone()
    assert row["state"] == "failed" and row["last_error"] == dead[0]["last_error"]
    assert queue.claim(conn, settings) is None


def test_worker_marks_the_source_failed_for_an_abandoned_job(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    res = ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u")
    _abandon(conn, settings)
    assert process_one(conn, settings) is None
    src = conn.execute("SELECT status FROM sources WHERE id = %s", (res.source_id,)).fetchone()
    assert src["status"] == "failed"


def test_stage_does_not_hold_the_source_row_lock(conn, settings, fake_stages):
    """The 'processing' mark is committed before the stage runs, so the source row is free while
    a long stage works: a web request (reprocess, delete, note) takes its FOR UPDATE at once
    instead of hanging until the stage ends. NOWAIT fails on PostgreSQL if the row is locked; on
    SQLite the second connection would still see the old status."""
    seen = {}

    def stage(ctx):
        other = db.connect(settings)
        try:
            row = other.execute("SELECT status FROM sources WHERE id = %s FOR UPDATE NOWAIT",
                                (ctx.source["id"],)).fetchone()
            seen["status"] = row["status"]
            other.rollback()
        finally:
            other.close()

    fake_stages["fetch"] = stage
    res = ingest(conn, settings, YT.format("jNQXAC9IVRw"), "u")
    job = process_one(conn, settings)
    assert job is not None and job["outcome"] == "done"
    assert seen == {"status": "processing"}
    assert res.created
