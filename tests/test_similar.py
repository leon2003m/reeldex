"""The "Similar entries" block: threshold, self excluded, user scoping. Plus its query time."""

import math
import time
import warnings

import pytest
from conftest import SAME
from test_entry_merge import add_entry

from reeldex import db
from reeldex.db import get_or_create_user, new_id, vector_param
from reeldex.web import queries

pytestmark = pytest.mark.portable


def vec(dist: float, axis: int = 1) -> list[float]:
    """A unit vector at cosine distance `dist` from axis 0."""
    v = [0.0] * 1024
    v[0] = 1.0 - dist
    v[axis] = math.sqrt(1.0 - (1.0 - dist) ** 2)
    return v


def embed_at(conn, eid, v) -> None:
    conn.execute("UPDATE entries SET embedding = %s::vector WHERE id = %s",
                 (vector_param(conn, v), eid))
    conn.commit()


def near(conn, uid, key, dist, axis=1, type_="tool"):
    eid = add_entry(conn, uid, key, type_=type_)
    embed_at(conn, eid, vec(dist, axis))
    return eid


def test_threshold_order_self_and_user(conn, settings):
    uid, other = get_or_create_user(conn, "u"), get_or_create_user(conn, "v")
    me = near(conn, uid, "me", 0.0)
    close = [near(conn, uid, f"n{i}", 0.02 * i, i + 1) for i in range(1, 7)]
    far = near(conn, uid, "far", 0.6, 20, "idea")
    near(conn, other, "theirs", 0.01)
    add_entry(conn, uid, "no vector")
    got = [r["id"] for r in queries.similar_entries(conn, uid, me, 0.35)]
    assert got == close[:5]
    assert queries.similar_entries(conn, uid, far, 0.05) == []
    assert queries.similar_entries(conn, other, me, 0.35) == []  # not their entry


def test_no_vector_loads_no_other_vectors(conn, settings, monkeypatch):
    uid = get_or_create_user(conn, "u")
    me = add_entry(conn, uid, "no vector", type_="tool")
    near(conn, uid, "other", 0.0)
    seen, real = [], conn.execute
    monkeypatch.setattr(conn, "execute", lambda sql, *a: seen.append(sql) or real(sql, *a))
    assert queries.similar_entries(conn, uid, me, 0.35) == []
    assert len(seen) == 1
    if db.is_sqlite(conn):
        assert "embedding IS NOT NULL" not in seen[0]


def test_entry_page_block(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    me = near(conn, uid, "pasta tool", 0.0)
    lonely = near(conn, uid, "unrelated", 0.9, 3)
    near(conn, uid, "pasta idea", 0.1, 2, "idea")
    head = {"X-Forwarded-User": "sub-leon", **SAME}
    page = acct_client.get(f"/entries/{me}", headers=head).text
    assert "Similar entries" in page
    assert "Similar entries" not in acct_client.get(f"/entries/{lonely}", headers=head).text


def test_time_with_5000_entries(conn, settings):
    uid = get_or_create_user(conn, "big")
    first = new_id()
    for i in range(5000):
        eid = first if i == 0 else new_id()
        v = vec(0.0 if i == 0 else 0.1 + (i % 800) / 1000, 1 + i % 1023)
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload, embedding) "
            "VALUES (%s, %s, 'tool', %s, %s, %s::vector)",
            (eid, uid, f"k{i}", '{"title": "t"}', vector_param(conn, v)))
    conn.commit()
    conn.execute("ANALYZE entries")
    queries.similar_entries(conn, uid, first, 0.35)  # warm the cache
    t = time.perf_counter()
    assert len(queries.similar_entries(conn, uid, first, 0.35)) == 5
    ms = (time.perf_counter() - t) * 1000
    backend = type(conn).__name__
    warnings.warn(f"similar entries, 5000 entries, {backend}: {ms:.0f} ms", stacklevel=1)
    assert ms < 2000  # a shared CI runner; the target on real hardware is 50 ms
