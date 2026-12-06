"""The SQLite adapter on its own (no Postgres involved, runs under either REELDEX_TEST_DB)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from reeldex import db, sqlite_db
from reeldex.config import Settings


@pytest.fixture
def conn(tmp_path):
    url = f"sqlite:///{tmp_path / 'a.db'}"
    s = Settings(_env_file=None, database_url=url)
    db.migrate(s)
    c = db.connect(s)
    yield c
    c.close()


def test_translate_pg_idioms():
    t = sqlite_db.translate
    assert t("SELECT %s, %(n)s, '100%%'") == "SELECT ?, :n, '100%'"
    assert t("x = ANY(%s)") == "x IN (SELECT value FROM json_each(?))"
    assert t("SELECT 1 FOR UPDATE OF j SKIP LOCKED LIMIT 1").strip() == "SELECT 1  LIMIT 1"
    assert t("%(a)s::text[]") == ":a"
    assert t("now() - make_interval(secs => %(s)s)") == "rx_add_secs(now(), -(:s))"
    assert t("locked_at < now() - interval '2 hours'") == "locked_at < rx_add_secs(now(), -7200.0)"
    assert t("GREATEST(a - 1, 0)") == "max(a - 1, 0)"
    assert t("x < now() - make_interval(days => %(d)s::int)") == (
        "x < rx_add_secs(now(), -(:d * 86400))")
    assert t("a < now() - %(n)s * interval '1 day'") == "a < rx_add_secs(now(), -(:n * 86400))"
    assert t("x >= %(t)s::date - %(g)s") == "x >= date(:t, '-' || :g || ' days')"
    assert t("extract(epoch FROM now() - checked_at)") == "rx_age_s(checked_at)"
    assert t("o.source_id <> ALL(%s)") == "o.source_id NOT IN (SELECT value FROM json_each(?))"
    assert t("SELECT 1 LIMIT %(n)s") == "SELECT 1 LIMIT coalesce(:n, -1)"


def test_values_round_trip_as_psycopg_would_return_them(conn):
    uid, now = uuid.uuid7(), datetime.now(UTC)
    conn.execute("INSERT INTO users (id, name) VALUES (%s, 'u')", (uid,))
    conn.execute(
        "INSERT INTO sources (id, user_id, source_key, url, platform, meta) "
        "VALUES (%s, %s, 'k', 'u', 'file', %s)", (uuid.uuid7(), uid, Jsonb({"a": [1, "é"]})))
    conn.execute("UPDATE users SET disabled_at = %s", (now,))
    conn.commit()
    row = conn.execute("SELECT u.id, u.disabled_at, s.meta, s.ref FROM users u "
                       "JOIN sources s ON s.user_id = u.id").fetchone()
    assert row["id"] == uid and row["disabled_at"] == now
    assert row["meta"] == {"a": [1, "é"]} and row["ref"].startswith("rx-") and len(row["ref"]) == 9
    q = "SELECT 1 FROM users WHERE id = ANY(%s)"
    assert conn.execute(q, ([uid, uuid.uuid7()],)).fetchone()
    assert conn.execute(q, ([uuid.uuid7()],)).fetchone() is None


def test_now_and_interval_compare_as_timestamps(conn):
    sec = timedelta(seconds=1)
    assert conn.execute("SELECT now() < now() + interval '1 minute' AS x").fetchone()["x"] == 1
    later = conn.execute("SELECT now() + make_interval(secs => %s) AS t", (60,)).fetchone()["t"]
    assert abs(datetime.fromisoformat(later) - datetime.now(UTC) - 60 * sec) < 5 * sec


def test_unique_violation_and_savepoint(conn):
    conn.execute("INSERT INTO users (id, name) VALUES (%s, 'u')", (uuid.uuid7(),))
    with pytest.raises(db.UNIQUE_VIOLATION):
        with conn.transaction():
            conn.execute("INSERT INTO users (id, name) VALUES (%s, 'u')", (uuid.uuid7(),))
    conn.commit()  # the savepoint rolled back only the failed insert
    assert conn.execute("SELECT count(*) AS n FROM users").fetchone()["n"] == 1


def test_rollback_and_with_block(tmp_path):
    s = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'b.db'}")
    db.migrate(s)
    with pytest.raises(RuntimeError), db.transaction(s) as c:
        db.get_or_create_user(c, "gone")
        raise RuntimeError
    with db.transaction(s) as c:
        a = db.get_or_create_user(c, "kept")
        assert db.get_or_create_user(c, "kept") == a
    with db.transaction(s) as c:
        assert [r["name"] for r in c.execute("SELECT name FROM users")] == ["kept"]


def test_cascade_delete_and_ask_seq(conn):
    uid, chat = uuid.uuid7(), uuid.uuid7()
    conn.execute("INSERT INTO users (id, name) VALUES (%s, 'u')", (uid,))
    conn.execute("INSERT INTO ask_chats (id, user_id, title) VALUES (%s, %s, 't')", (chat, uid))
    for _ in range(2):
        conn.execute(
            "INSERT INTO ask_messages (id, chat_id, user_id, role, content) "
            "VALUES (%s, %s, %s, 'user', %s)", (uuid.uuid7(), chat, uid, Jsonb({"text": "x"})))
    seqs = [r["seq"] for r in conn.execute("SELECT seq FROM ask_messages ORDER BY seq")]
    assert seqs == [1, 2]
    conn.execute("DELETE FROM users")
    assert conn.execute("SELECT count(*) AS n FROM ask_messages").fetchone()["n"] == 0
