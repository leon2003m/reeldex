"""Queue fairness: one user's bulk import must not starve the others, and the per-user cap on
running jobs holds under concurrent workers."""

import threading

import pytest

from reeldex import db, queue
from reeldex.pipeline import ingest

pytestmark = pytest.mark.portable

YT = "https://www.youtube.com/watch?v={}"


def vid(n: int) -> str:
    return f"v{n:010d}"[:11]


def add_jobs(conn, settings, user: str, n: int, start: int) -> None:
    for i in range(n):
        ingest(conn, settings, YT.format(vid(start + i)), user)


def user_of(conn, job) -> str:
    row = conn.execute("SELECT name FROM users WHERE id = %s", (job["user_id"],)).fetchone()
    return row["name"]


@pytest.fixture
def cfg(settings):
    return settings.model_copy(update={"max_running_per_user": 2})


def test_a_bulk_import_does_not_starve_a_later_user(conn, cfg):
    add_jobs(conn, cfg, "big", 8, 0)
    add_jobs(conn, cfg, "small", 1, 100)
    add_jobs(conn, cfg, "mid", 2, 200)
    order = []
    while (job := queue.claim(conn, cfg)) is not None:
        order.append(user_of(conn, job))
        queue.complete(conn, job)
        conn.commit()
    assert sorted(order) == ["big"] * 8 + ["mid"] * 2 + ["small"]
    assert order[:3] == ["big", "small", "mid"]  # not 8 x big first
    assert order.index("small") < 3 and order.index("mid") < 4
    assert order[3:6] == ["big", "mid", "big"]  # the rest alternates (least recently served)


def test_fifo_within_one_user(conn, cfg):
    add_jobs(conn, cfg, "ann", 3, 0)
    ids = []
    while (job := queue.claim(conn, cfg)) is not None:
        ids.append(job["source_id"])
        queue.complete(conn, job)
        conn.commit()
    first = [r["source_id"] for r in conn.execute(
        "SELECT source_id FROM jobs WHERE stage = 'fetch' ORDER BY id")]  # fmt: skip
    assert ids == first


def test_a_started_video_finishes_before_the_next_one_moves_on(conn, cfg):
    """Each stage done queues the next one; it must not go behind every other video's job."""
    add_jobs(conn, cfg, "ann", 2, 0)
    first = queue.claim(conn, cfg)
    queue.complete(conn, first)
    conn.execute(
        "INSERT INTO jobs (id, user_id, source_id, stage, state, attempts, max_attempts) "
        "VALUES (%s, %s, %s, 'media', 'queued', 0, 3)",
        (db.new_id(), first["user_id"], first["source_id"]),
    )
    conn.commit()
    nxt = queue.claim(conn, cfg)
    assert (nxt["source_id"], nxt["stage"]) == (first["source_id"], "media")


def test_fewest_running_jobs_goes_first(conn, cfg):
    add_jobs(conn, cfg, "big", 4, 0)
    add_jobs(conn, cfg, "small", 2, 100)
    a = queue.claim(conn, cfg)  # nobody is running: FIFO -> big
    other = db.connect(cfg)
    try:
        b = queue.claim(other, cfg)  # big runs 1, small 0 -> small
    finally:
        other.close()
    assert user_of(conn, a) == "big" and user_of(conn, b) == "small"


def test_cap_on_running_jobs_per_user(conn, cfg):
    add_jobs(conn, cfg, "big", 5, 0)
    conns = [db.connect(cfg) for _ in range(4)]
    try:
        got = [queue.claim(c, cfg) for c in conns]
        assert [j is not None for j in got] == [True, True, False, False]  # cap 2, nobody else
        add_jobs(conn, cfg, "small", 1, 100)
        conn.commit()
        extra = queue.claim(conns[2], cfg)  # big is capped; small is next
        assert user_of(conn, extra) == "small"
        assert queue.claim(conns[3], cfg) is None
        queue.complete(conn, got[0])  # a slot frees up
        conn.commit()
        again = queue.claim(conns[3], cfg)
        assert again is not None and user_of(conn, again) == "big"
    finally:
        for c in conns:
            c.close()


def test_cap_zero_means_no_cap(conn, settings):
    s = settings.model_copy(update={"max_running_per_user": 0})
    add_jobs(conn, s, "big", 4, 0)
    assert all(queue.claim(conn, s) is not None for _ in range(4))


def test_cap_holds_with_many_concurrent_workers(conn, settings):
    s = settings.model_copy(update={"max_running_per_user": 3})
    add_jobs(conn, s, "big", 20, 0)
    barrier = threading.Barrier(8)
    claimed, errors, lock = [], [], threading.Lock()

    def worker():
        try:
            c = db.connect(s)
            try:
                barrier.wait()
                for _ in range(4):
                    job = queue.claim(c, s)
                    if job is not None:
                        with lock:
                            claimed.append(job["id"])
            finally:
                c.close()
        except Exception as e:  # noqa: BLE001 - surfaced by the assert below
            with lock:
                errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []  # claim returns None at the cap, it never raises
    assert len(claimed) == 3 and len(set(claimed)) == 3
    n = conn.execute("SELECT count(*) AS n FROM jobs WHERE state = 'running'").fetchone()["n"]
    assert n == 3


def test_abandoned_running_jobs_are_reclaimed_and_do_not_count(conn, settings):
    s = settings.model_copy(update={"max_running_per_user": 1, "lock_timeout_s": 60})
    add_jobs(conn, s, "ann", 2, 0)
    stale = queue.claim(conn, s)
    conn.execute("UPDATE jobs SET locked_at = now() - interval '2 hours' WHERE id = %s",
                 (stale["id"],))
    conn.commit()
    again = queue.claim(conn, s)  # the cap of 1 is not blocked by the dead worker's job
    assert again is not None and again["id"] == stale["id"] and again["attempts"] == 2
