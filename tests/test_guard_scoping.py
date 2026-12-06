"""Use populated libraries on both sides when checking account isolation."""

import pytest
from conftest import fake_vector

from reeldex import db
from reeldex.pipeline import ingest
from reeldex.web.queries import semantic_entries


@pytest.mark.pg_only
def test_semantic_search_returns_each_owners_matches_only(conn, settings):
    settings = settings.model_copy(update={"web_semantic_search": True})
    owners = [db.get_or_create_user(conn, name) for name in ("alice", "bob")]
    ids = [db.new_id(), db.new_id()]
    for uid, eid in zip(owners, ids, strict=True):
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload, embedding) "
            "VALUES (%s, %s, 'idea', 'shared words', '{\"title\":\"Shared words\"}', %s::vector)",
            (eid, uid, db.vector_param(conn, fake_vector("shared words"))),
        )
    conn.commit()
    for uid, eid in zip(owners, ids, strict=True):
        rows, notice = semantic_entries(conn, settings, uid, "shared words")
        assert notice is None
        assert [row["id"] for row in rows] == [eid]


def test_duplicate_capture_returns_the_requesting_users_source(conn, settings):
    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    alice = ingest(conn, settings, url, "alice")
    bob = ingest(conn, settings, url, "bob")
    assert alice.created and bob.created and alice.source_id != bob.source_id
    for name, original in (("alice", alice), ("bob", bob)):
        duplicate = ingest(conn, settings, url, name, create_user=False)
        assert not duplicate.created
        assert duplicate.source_id == original.source_id
    assert conn.execute("SELECT count(*) AS n FROM sources").fetchone()["n"] == 2
    assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 4
