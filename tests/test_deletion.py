"""Account deletion: the cascade, the purge queue, and jobs that outlive their account."""

import pytest
from conftest import seed_account

from reeldex import accounts, db, purge, queue
from reeldex.stages import REGISTRY
from reeldex.stages.memory import SinkError
from reeldex.worker import process_one

pytestmark = pytest.mark.portable


def user_tables(conn) -> list[str]:
    if db.is_sqlite(conn):
        return [r["name"] for r in conn.execute(
            "SELECT m.name FROM sqlite_master m, pragma_table_info(m.name) c "
            "WHERE m.type = 'table' AND c.name = 'user_id' ORDER BY 1")]  # fmt: skip
    return [r["table_name"] for r in conn.execute(
        "SELECT c.table_name FROM information_schema.columns c "
        "JOIN information_schema.tables t USING (table_schema, table_name) "
        "WHERE c.table_schema = 'public' AND c.column_name = 'user_id' "
        "AND t.table_type = 'BASE TABLE' ORDER BY 1")]  # fmt: skip


def counts(conn, uid) -> dict[str, int]:
    return {t: conn.execute(f"SELECT count(*) AS n FROM {t} WHERE user_id = %s",  # noqa: S608
                            (uid,)).fetchone()["n"] for t in user_tables(conn)}


def test_every_user_foreign_key_cascades(conn):
    if db.is_sqlite(conn):
        bad = conn.execute(
            "SELECT m.name AS tbl FROM sqlite_master m, pragma_foreign_key_list(m.name) f "
            "WHERE m.type = 'table' AND f.\"table\" = 'users' AND f.on_delete <> 'CASCADE'"
        ).fetchall()
        assert bad == []
        return
    bad = conn.execute(
        "SELECT conrelid::regclass::text AS tbl FROM pg_constraint "
        "WHERE contype = 'f' AND confrelid = 'users'::regclass AND confdeltype <> 'c'"
    ).fetchall()
    assert bad == []


def test_delete_leaves_nothing_of_the_user_and_touches_nobody_else(conn, settings):
    a = seed_account(conn, "ann", settings)
    b = seed_account(conn, "bob", settings)
    before_a, before_b = counts(conn, a["id"]), counts(conn, b["id"])
    assert all(n > 0 for n in before_a.values()), before_a  # seed_account covers every table
    assert accounts.delete_account(conn, a["id"]) is True
    conn.commit()
    assert not any(counts(conn, a["id"]).values())
    assert counts(conn, b["id"]) == before_b
    assert conn.execute("SELECT 1 FROM users WHERE id = %s", (a["id"],)).fetchone() is None
    assert conn.execute("SELECT 1 FROM users WHERE id = %s", (b["id"],)).fetchone()
    queued = {(r["kind"], r["target"]) for r in conn.execute("SELECT * FROM purge_items")}
    assert queued == {("media_dir", str(a["source"])), ("vault_note", str(a["source"])),
                      ("vault_note", str(a["entry"])), ("vault_note", str(a["entry2"])),
                      ("memory_doc", a["doc"]),
                      ("entry_image", f"{a['id']}/{a['image_token']}"),
                      ("entry_image", f"{a['id']}/{a['auto_token']}")}  # fmt: skip
    assert accounts.delete_account(conn, a["id"]) is False  # already gone


def test_delete_account_without_sources(conn):
    uid = db.get_or_create_user(conn, "empty")
    conn.commit()
    assert accounts.delete_account(conn, uid)
    conn.commit()
    assert conn.execute("SELECT count(*) AS n FROM purge_items").fetchone()["n"] == 0


def test_purge_removes_files_and_memory_docs(conn, settings, monkeypatch):
    a = seed_account(conn, "ann", settings)
    b = seed_account(conn, "bob", settings)
    gone = []
    s = settings.model_copy(update={"memory_sink": "supermemory"})
    monkeypatch.setattr("reeldex.stages.memory.delete_document", lambda _s, d: gone.append(d))
    accounts.delete_account(conn, a["id"])
    conn.commit()
    assert purge.drain(conn, s) == 7
    assert not (settings.media_dir / "sources" / str(a["source"])).exists()
    assert not a["note"].exists()
    assert gone == [a["doc"]]
    assert (settings.media_dir / "sources" / str(b["source"])).exists()
    assert b["note"].exists()
    # own entry photos: the worker removes the files even when no web code ran (CLI deletion)
    assert not (settings.web_entry_image_dir / str(a["id"])).exists()
    assert len(list((settings.web_entry_image_dir / str(b["id"])).iterdir())) == 4
    assert conn.execute("SELECT count(*) AS n FROM purge_items").fetchone()["n"] == 0


def test_vault_note_with_owner_text_is_deleted_too(conn, settings):
    a = seed_account(conn, "ann", settings)
    a["note"].write_text(a["note"].read_text() + "my own thoughts\n")
    accounts.delete_account(conn, a["id"])
    conn.commit()
    other = seed_account(conn, "bob", settings)
    purge.drain(conn, settings)
    assert not a["note"].exists()
    assert other["note"].exists()  # only the deleted user's notes (by reeldex_id)


def test_failed_item_is_retried_not_fatal(conn, settings, monkeypatch):
    a = seed_account(conn, "ann", settings)
    s = settings.model_copy(update={"memory_sink": "supermemory", "purge_max_attempts": 3})
    calls = []

    def flaky(_s, doc):
        calls.append(doc)
        if len(calls) < 3:
            raise SinkError("sink down")

    monkeypatch.setattr("reeldex.stages.memory.delete_document", flaky)
    accounts.delete_account(conn, a["id"])
    conn.commit()
    assert purge.drain(conn, s) == 6  # the six file items; the memory one failed
    row = conn.execute("SELECT * FROM purge_items").fetchone()
    assert row["kind"] == "memory_doc" and row["attempts"] == 1 and "sink down" in row["last_error"]
    assert purge.drain(conn, s) == 0  # backoff: not due yet
    for expected_attempts in (2, 3):
        conn.execute("UPDATE purge_items SET run_after = now()")
        conn.commit()
        purge.drain(conn, s)
        row = conn.execute("SELECT * FROM purge_items").fetchone()
        if row:
            assert row["attempts"] == expected_attempts
    assert conn.execute("SELECT count(*) AS n FROM purge_items").fetchone()["n"] == 0
    assert len(calls) == 3


def test_item_that_keeps_failing_ends_as_failed(conn, settings, monkeypatch):
    seed = seed_account(conn, "ann")
    s = settings.model_copy(update={"memory_sink": "supermemory", "purge_max_attempts": 2})
    monkeypatch.setattr("reeldex.stages.memory.delete_document",
                        lambda *_: (_ for _ in ()).throw(SinkError("down")))
    accounts.delete_account(conn, seed["id"])
    conn.execute("DELETE FROM purge_items WHERE kind <> 'memory_doc'")
    conn.commit()
    for _ in range(3):
        conn.execute("UPDATE purge_items SET run_after = now()")
        conn.commit()
        purge.drain(conn, s)
    row = conn.execute("SELECT * FROM purge_items").fetchone()
    assert row["state"] == "failed" and row["attempts"] == 2


def test_purge_ignores_a_bad_target(conn, settings):
    purge.enqueue(conn, "media_dir", "../../etc")
    conn.commit()
    assert purge.drain(conn, settings) == 0
    assert conn.execute("SELECT last_error FROM purge_items").fetchone()["last_error"]


@pytest.fixture
def restore_signals():
    """run_worker installs SIGINT/SIGTERM handlers for good; give the test runner its own back."""
    import signal

    old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in old.items():
        signal.signal(sig, handler)


@pytest.fixture
def stages(monkeypatch):
    for k in list(REGISTRY):
        monkeypatch.delitem(REGISTRY, k)
    return REGISTRY


def queued_fetch_job(conn, settings, name="ann"):
    a = seed_account(conn, name, settings)
    conn.execute("UPDATE jobs SET state = 'queued', stage = 'fetch'")
    conn.commit()
    return a


def delete_elsewhere(settings, uid):
    other = db.connect(settings)
    try:
        accounts.delete_account(other, uid)
        other.commit()
    finally:
        other.close()


def test_job_claimed_just_before_the_deletion_ends_quietly(conn, settings, stages, monkeypatch):
    a = queued_fetch_job(conn, settings)
    ran = []
    stages["fetch"] = lambda ctx: ran.append(1)
    real = queue.claim

    def claim_then_delete(c, s):
        job = real(c, s)
        delete_elsewhere(settings, a["id"])
        return job

    monkeypatch.setattr(queue, "claim", claim_then_delete)
    job = process_one(conn, settings)
    assert job["outcome"] == "gone" and ran == []
    assert process_one(conn, settings) is None  # nothing loops


def test_failing_stage_of_deleted_source_ends_quietly(conn, settings, stages):
    a = queued_fetch_job(conn, settings)
    conn.execute("UPDATE jobs SET attempts = max_attempts - 1")  # the last try: would notify
    conn.commit()

    def stage(ctx):  # the account is deleted while the stage is running
        ctx.conn.commit()
        delete_elsewhere(settings, a["id"])
        raise RuntimeError("source vanished under the stage")

    stages["fetch"] = stage
    job = process_one(conn, settings)
    assert job["outcome"] == "gone"
    assert conn.execute("SELECT count(*) AS n FROM notifications").fetchone()["n"] == 0
    assert process_one(conn, settings) is None


def test_succeeding_stage_of_deleted_source_ends_quietly(conn, settings, stages):
    a = queued_fetch_job(conn, settings)
    stages["media"] = lambda ctx: None

    def stage(ctx):
        ctx.conn.commit()
        delete_elsewhere(settings, a["id"])

    stages["fetch"] = stage
    job = process_one(conn, settings)  # chaining the next stage hits the deleted source
    assert job["outcome"] == "gone"
    assert process_one(conn, settings) is None
    # files a late stage may have written are queued for removal again
    assert conn.execute("SELECT 1 FROM purge_items WHERE kind = 'media_dir' "
                        "AND target = %s", (str(a["source"]),)).fetchone()


def test_worker_loop_drains_purge_and_survives_a_broken_pass(conn, settings, monkeypatch,
                                                             restore_signals):
    from reeldex import worker

    a = seed_account(conn, "ann", settings)
    accounts.delete_account(conn, a["id"])
    conn.commit()
    real = purge.drain
    calls = []

    def broken_once(c, s):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("purge exploded")
        return real(c, s)

    monkeypatch.setattr(purge, "drain", broken_once)
    worker.run_worker(settings, once=True)
    assert (settings.media_dir / "sources" / str(a["source"])).exists()  # first pass failed
    worker.run_worker(settings, once=True)
    assert not (settings.media_dir / "sources" / str(a["source"])).exists()
