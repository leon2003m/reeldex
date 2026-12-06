import psycopg
import pytest

from reeldex.outbox import CHANNEL, enqueue_notification
from reeldex.pipeline import ingest
from reeldex.stages import REGISTRY, STAGE_ORDER, PermanentError
from reeldex.worker import process_one

pytestmark = pytest.mark.portable

YT = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


@pytest.fixture
def fake_stages(monkeypatch):
    saved = REGISTRY["notify"]
    for k in list(REGISTRY):
        monkeypatch.delitem(REGISTRY, k)
    REGISTRY["notify"] = saved
    return REGISTRY


def _notifs(conn):
    return conn.execute("SELECT * FROM notifications ORDER BY created_at").fetchall()


def test_notify_is_last_stage():
    assert STAGE_ORDER[-1] == "notify" and "notify" in REGISTRY


def test_notify_stage_writes_outbox_and_marks_done(conn, settings, fake_stages):
    fake_stages["fetch"] = lambda ctx: None
    res = ingest(conn, settings, YT, "u")
    while process_one(conn, settings):
        pass
    n = _notifs(conn)
    assert [(x["source_id"], x["kind"], x["sent_at"]) for x in n] == [(res.source_id, "done", None)]
    assert conn.execute("SELECT status FROM sources").fetchone()["status"] == "done"


def test_enqueue_is_idempotent_while_unsent(conn, settings):
    res = ingest(conn, settings, YT, "u")
    uid = conn.execute("SELECT user_id FROM sources WHERE id = %s", (res.source_id,)).fetchone()
    a = enqueue_notification(conn, uid["user_id"], res.source_id, "done")
    b = enqueue_notification(conn, uid["user_id"], res.source_id, "done")
    conn.commit()
    assert a is not None and b is None
    with pytest.raises(ValueError):
        enqueue_notification(conn, uid["user_id"], res.source_id, "nope")


@pytest.mark.pg_only  # LISTEN/NOTIFY: SQLite has none, the bot sweeps instead
def test_notify_sends_pg_notification(conn, settings):
    listener = psycopg.connect(settings.database_url, autocommit=True)
    listener.execute(f"LISTEN {CHANNEL}")
    res = ingest(conn, settings, YT, "u")
    uid = conn.execute("SELECT user_id FROM sources").fetchone()["user_id"]
    nid = enqueue_notification(conn, uid, res.source_id, "done")
    conn.commit()
    got = next(iter(listener.notifies(timeout=3, stop_after=1)))
    listener.close()
    assert got.payload == str(nid)


def test_permanent_failure_enqueues_failed_notification(conn, settings, fake_stages):
    def boom(ctx):
        raise PermanentError("instagram: login required")

    fake_stages["fetch"] = boom
    res = ingest(conn, settings, YT, "u")
    job = process_one(conn, settings)
    assert job["outcome"] == "failed"
    n = _notifs(conn)
    assert [(x["source_id"], x["kind"]) for x in n] == [(res.source_id, "failed")]
    assert "login required" in conn.execute("SELECT error FROM sources").fetchone()["error"]


def test_retryable_failure_does_not_notify(conn, settings, fake_stages):
    def flaky(ctx):
        raise RuntimeError("temporary")

    fake_stages["fetch"] = flaky
    ingest(conn, settings, YT, "u")
    assert process_one(conn, settings)["outcome"] == "queued"
    assert _notifs(conn) == []


def test_exhausted_retries_notify_once(conn, settings, fake_stages):
    def flaky(ctx):
        raise RuntimeError("temporary")

    fake_stages["fetch"] = flaky
    ingest(conn, settings, YT, "u")
    for _ in range(settings.max_attempts):
        conn.execute("UPDATE jobs SET run_after = now()")
        conn.commit()
        process_one(conn, settings)
    assert [x["kind"] for x in _notifs(conn)] == ["failed"]
