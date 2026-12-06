"""Web search on either backend: the FTS5 query builder, an index that follows updates and
deletes, and the nearest-entry search."""

import pytest
from conftest import fake_vector

from reeldex import db
from reeldex.db import Jsonb
from reeldex.web import queries

pytestmark = pytest.mark.portable


@pytest.mark.parametrize("text, expected", [
    ("kebab", '"kebab"'),
    ("kebab berlin", '"kebab" AND "berlin"'),
    ("kebab or berlin", '"kebab" OR "berlin"'),
    ('"best kebab" berlin', '"best kebab" AND "berlin"'),
    ("kebab -tofu", '("kebab") NOT "tofu"'),
    ("co-op", '"co op"'),
    ('NEAR( * " AND', '"NEAR" AND "AND"'),
    ("", None),
    ("-only", None),
])
def test_fts_query_quotes_everything(text, expected):
    assert queries.fts_query(text) == expected


def _source(conn, uid, title, summary="A video."):
    sid = db.new_id()
    conn.execute(
        "INSERT INTO sources (id, user_id, source_key, url, platform, title, status, summary) "
        "VALUES (%s, %s, %s, 'https://example.org/v', 'web', %s, 'done', %s)",
        (sid, uid, f"k:{sid}", title, summary))
    return sid


def test_index_follows_update_and_delete(conn):
    uid = db.get_or_create_user(conn, "leon")
    sid = _source(conn, uid, "Berlin kebab tour")
    eid = db.new_id()
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload) "
        "VALUES (%s, %s, 'place', 'p:1', %s)", (eid, uid, Jsonb({"title": "Kebab Palace"})))
    conn.commit()

    def hits(q):
        res = queries.search(conn, uid, q)
        return len(res["sources"]), len(res["entries"])

    assert hits("kebab") == (1, 1)
    conn.execute("UPDATE sources SET title = 'Hamburg harbour' WHERE id = %s", (sid,))
    conn.execute("UPDATE entries SET payload = %s WHERE id = %s",
                 (Jsonb({"title": "Harbour Cafe", "summary": "Fish rolls"}), eid))
    conn.commit()
    assert hits("kebab") == (0, 0)
    assert hits("harbour") == (1, 1)
    assert hits("fish") == (0, 1)
    conn.execute("DELETE FROM sources WHERE id = %s", (sid,))
    conn.execute("DELETE FROM entries WHERE id = %s", (eid,))
    conn.commit()
    assert hits("harbour") == (0, 0)


def test_search_is_scoped_to_the_user(conn):
    leon, eve = db.get_or_create_user(conn, "leon"), db.get_or_create_user(conn, "eve")
    _source(conn, leon, "Shared word")
    _source(conn, eve, "Shared word too")
    conn.commit()
    assert len(queries.search(conn, leon, "shared")["sources"]) == 1


def test_semantic_search_orders_by_distance(settings, conn):
    uid = db.get_or_create_user(conn, "leon")
    ids = {}
    for name in ("alpha", "beta", "gamma"):
        ids[name] = db.new_id()
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload, embedding) "
            "VALUES (%s, %s, 'idea', %s, %s, %s::vector)",
            (ids[name], uid, f"k:{name}", Jsonb({"title": name}),
             db.vector_param(conn, fake_vector(name))))
    conn.commit()
    s = settings.model_copy(update={"web_semantic_search": True})
    rows, notice = queries.semantic_entries(conn, s, uid, "beta", limit=2)  # embeds to fake_vector
    assert notice is None and len(rows) == 2
    assert rows[0]["id"] == ids["beta"] and rows[0]["dist"] < 1e-3
    assert rows[0]["dist"] <= rows[1]["dist"]
    assert rows[0]["payload"]["title"] == "beta"
