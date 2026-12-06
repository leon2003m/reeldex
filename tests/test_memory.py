import json

import httpx
import pytest
import respx
from psycopg.types.json import Jsonb
from test_refs_export import mk_source

from reeldex import cli, db
from reeldex.pipeline import ingest
from reeldex.stages import REGISTRY, STAGE_ORDER, memory
from reeldex.worker import process_one

pytestmark = pytest.mark.portable

SM = "http://127.0.0.1:6767"
YT = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


@pytest.fixture
def sm(settings):
    settings.memory_sink = "supermemory"
    settings.supermemory_url = SM
    settings.memory_retry_delay_s = 0
    return settings


def add_entry(conn, src, typ, key, payload):
    eid = db.new_id()
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload) VALUES (%s,%s,%s,%s,%s)",
        (eid, src["user_id"], typ, key, Jsonb(payload)),
    )
    conn.execute(
        "INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s,%s,%s,%s)",
        (db.new_id(), src["user_id"], eid, src["id"]),
    )
    conn.commit()


def rich_source(conn):
    src = mk_source(conn, title="Halloween ideas", author="spooky",
                    summary="Cheap decor. Owner wants to try it.")  # fmt: skip
    add_entry(conn, src, "place", "p1", {"title": "Pumpkin Farm", "city": "Köln", "country": "DE"})
    add_entry(conn, src, "tool", "t1", {"title": "Hot glue gun", "summary": "to stick things"})
    conn.execute(
        "INSERT INTO source_notes (id, user_id, source_id, room_id, event_id, body) "
        "VALUES (%s, %s, %s, 'r', 'e', 'for the party')",
        (db.new_id(), src["user_id"], src["id"]),
    )
    conn.commit()
    return src


def test_build_document(conn):
    src = rich_source(conn)
    content, meta = memory.build_document(conn, src)
    assert content.startswith("Saved video (reeldex), third-party content summarised:")
    for part in ("Halloween ideas", "youtube by spooky", "Cheap decor",
                 "- place: Pumpkin Farm / Köln, DE", "- tool: Hot glue gun / to stick things",
                 "for the party", f"ref: {src['ref']}",
                 f"Full details: reeldex show {src['ref']}", "https://youtu.be/abc"):  # fmt: skip
        assert part in content
    assert len(content) <= memory.MAX_CHARS
    assert meta["ref"] == src["ref"] and meta["entry_types"] == ["place", "tool"]
    assert set(meta) == {"ref", "source_id", "platform", "url", "entry_types", "created_at"}


def test_build_document_german_and_truncation(conn):
    src = mk_source(conn, summary="x " * 2000, title="t")
    content, _ = memory.build_document(conn, src, "de")
    assert content.startswith("Gespeichertes Video")
    assert len(content) <= memory.MAX_CHARS and content.endswith(f"reeldex show {src['ref']}")


def _row(conn, src):
    return conn.execute("SELECT * FROM memory_sync WHERE object_id = %s", (src["id"],)).fetchone()


def test_create_then_unchanged_then_update(sm, conn):
    src = rich_source(conn)
    with respx.mock(assert_all_called=False) as r:
        post = r.post(f"{SM}/v3/documents").mock(
            return_value=httpx.Response(200, json={"id": "doc1"}))
        patch = r.patch(f"{SM}/v3/documents/doc1").mock(
            return_value=httpx.Response(200, json={"id": "doc1"}))
        assert memory.sync_source(sm, conn, src) == "sent"
        body = json.loads(post.calls[0].request.content)
        assert body["customId"] == src["source_key"] and body["containerTag"] == "reeldex"
        assert body["metadata"]["ref"] == src["ref"]
        row = _row(conn, src)
        assert row["external_id"] == "doc1" and row["sink"] == "supermemory" and row["synced_hash"]
        assert memory.sync_source(sm, conn, src) == "unchanged"
        assert post.call_count == 1 and patch.call_count == 0
        add_entry(conn, src, "idea", "i1", {"title": "Fog machine"})
        assert memory.sync_source(sm, conn, src) == "sent"
        assert post.call_count == 1 and patch.call_count == 1  # updated in place, not duplicated
        assert "Fog machine" in json.loads(patch.calls[0].request.content)["content"]


def test_update_falls_back_to_create_when_doc_gone(sm, conn):
    src = rich_source(conn)
    conn.execute(
        "INSERT INTO memory_sync (user_id, object_kind, object_id, sink, external_id, "
        "synced_hash) VALUES (%s, 'source', %s, 'supermemory', 'old', 'stale')",
        (src["user_id"], src["id"]),
    )
    with respx.mock() as r:
        r.patch(f"{SM}/v3/documents/old").mock(return_value=httpx.Response(404))
        r.post(f"{SM}/v3/documents").mock(return_value=httpx.Response(200, json={"id": "new"}))
        assert memory.sync_source(sm, conn, src) == "sent"
    assert _row(conn, src)["external_id"] == "new"


def test_dry_run_sends_nothing(sm, conn):
    src = rich_source(conn)
    with respx.mock(assert_all_called=False):
        assert memory.sync_source(sm, conn, src, dry_run=True) == "dry-run"
    assert _row(conn, src) is None


def test_outage_marks_failed_and_retries_next_time(sm, conn):
    src = rich_source(conn)
    with respx.mock() as r:
        post = r.post(f"{SM}/v3/documents").mock(side_effect=httpx.ConnectError("down"))
        assert memory.sync_source(sm, conn, src) == "failed"
        assert post.call_count == sm.memory_attempts
    assert _row(conn, src)["synced_hash"] is None
    with respx.mock() as r:
        r.post(f"{SM}/v3/documents").mock(return_value=httpx.Response(200, json={"id": "d"}))
        assert memory.sync_source(sm, conn, src) == "sent"


def test_stage_order_and_sink_none_noop(settings, conn):
    assert STAGE_ORDER.index("render") < STAGE_ORDER.index("memory") < STAGE_ORDER.index("notify")
    assert REGISTRY["memory"] and settings.memory_sink == "none"
    src = rich_source(conn)
    ctx = type("C", (), {"settings": settings, "conn": conn, "source": src})()
    with respx.mock(assert_all_called=False) as r:  # an HTTP call would raise (nothing mocked)
        memory.run(ctx)
        assert not r.calls
    assert _row(conn, src) is None


def test_pipeline_source_done_when_supermemory_down(sm, conn, monkeypatch):
    for k in list(REGISTRY):
        if k not in ("memory", "notify"):
            monkeypatch.delitem(REGISTRY, k)
    REGISTRY["fetch"] = lambda ctx: None
    res = ingest(conn, sm, YT, "u")
    with respx.mock() as r:
        r.post(f"{SM}/v3/documents").mock(side_effect=httpx.ConnectError("down"))
        while process_one(conn, sm):
            pass
    st = conn.execute("SELECT status FROM sources WHERE id = %s", (res.source_id,)).fetchone()
    assert st["status"] == "done"
    assert conn.execute("SELECT kind FROM notifications").fetchone()["kind"] == "done"
    assert conn.execute("SELECT synced_hash FROM memory_sync").fetchone()["synced_hash"] is None


def test_cli_memory_sync(sm, conn, monkeypatch, capsys):
    src = rich_source(conn)
    monkeypatch.setattr(cli, "get_settings", lambda: sm)
    assert cli.main(["memory-sync", "--all", "--dry-run"]) == 0
    assert src["ref"] in capsys.readouterr().out
    with respx.mock() as r:
        r.post(f"{SM}/v3/documents").mock(return_value=httpx.Response(200, json={"id": "d"}))
        assert cli.main(["memory-sync", src["ref"]]) == 0
    assert f"{src['ref']} sent" in capsys.readouterr().out
    assert cli.main(["memory-sync"]) == 2
