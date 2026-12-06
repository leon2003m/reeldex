"""A row of another user must never be joined, even when it points at the caller's ids."""

import pytest
from psycopg.types.json import Jsonb

from reeldex import db
from reeldex.web import queries

pytestmark = pytest.mark.portable


def _ins(conn, table, **cols):
    conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) "  # noqa: S608
        f"VALUES ({', '.join(['%s'] * len(cols))})",
        list(cols.values()),
    )


def test_foreign_rows_are_never_joined(conn):
    a = db.get_or_create_user(conn, "scope-a")
    b = db.get_or_create_user(conn, "scope-b")
    sid, eid = db.new_id(), db.new_id()
    _ins(conn, "sources", id=sid, user_id=a, source_key="k:scope", url="https://example.org/v",
         platform="web", title="mine", status="done")  # fmt: skip
    _ins(conn, "entries", id=eid, user_id=a, type="place", natural_key="place:scope",
         payload=Jsonb({"name": "x"}), lat=1.0, lon=2.0)  # fmt: skip
    _ins(conn, "evidence", id=db.new_id(), user_id=a, entry_id=eid, source_id=sid)
    # user B's frame points at A's source id
    _ins(conn, "media_assets", id=db.new_id(), user_id=b, source_id=sid, kind="frame",
         path="x/f.jpg")  # fmt: skip
    conn.commit()

    rows = queries.list_sources(conn, a, None, None, 10, 0)
    rows = rows[0] if isinstance(rows, tuple) else rows
    assert [r["thumb_id"] for r in rows] == [None]
    assert queries.entry_evidence(conn, a, eid)[0]["frame_id"] is None
    assert str(queries.map_places(conn, a)[0]["source_id"]) == str(sid)

    # the caller's own frame is still found
    fid = db.new_id()
    _ins(conn, "media_assets", id=fid, user_id=a, source_id=sid, kind="frame", path="x/g.jpg")
    conn.commit()
    assert str(queries.entry_evidence(conn, a, eid)[0]["frame_id"]) == str(fid)
