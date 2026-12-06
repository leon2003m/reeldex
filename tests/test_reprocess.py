"""`reeldex reprocess`: re-run a source from a stage onward through the normal worker."""

import pytest
from test_knowledge_stages import entry, make_source, run_stage, set_transcript

from reeldex import cli
from reeldex.pipeline import ReprocessError, reprocess
from reeldex.stages import REGISTRY, STAGE_ORDER
from reeldex.worker import process_one

pytestmark = pytest.mark.portable


@pytest.fixture
def fake_stages(monkeypatch):
    """Replace real stages with recorders (notify stays real)."""
    calls: list[str] = []
    real_notify = REGISTRY["notify"]
    for k in list(REGISTRY):
        monkeypatch.delitem(REGISTRY, k)
    for k in ("fetch", "media", "upsert"):
        monkeypatch.setitem(REGISTRY, k, lambda ctx, k=k: calls.append(k))
    monkeypatch.setitem(REGISTRY, "notify", real_notify)
    return calls


def drain(conn, settings):
    while process_one(conn, settings):
        pass


def new_done_source(conn, settings, fake_stages):
    src = make_source(conn, settings)
    from reeldex.queue import enqueue

    enqueue(conn, src["user_id"], src["id"], "fetch", settings)
    conn.commit()
    drain(conn, settings)
    fake_stages.clear()
    return conn.execute("SELECT * FROM sources WHERE id = %s", (src["id"],)).fetchone()


def notifications(conn, kind=None):
    return conn.execute("SELECT * FROM notifications").fetchall()


def test_reprocess_reruns_stages_from_stage_on(conn, settings, fake_stages):
    src = new_done_source(conn, settings, fake_stages)
    assert src["status"] == "done"
    assert len(notifications(conn)) == 1  # the original done-reply

    assert reprocess(conn, settings, src, "media") == "media"
    conn.commit()
    row = conn.execute("SELECT status FROM sources WHERE id = %s", (src["id"],)).fetchone()
    assert row["status"] == "processing"
    drain(conn, settings)

    assert fake_stages == ["media", "upsert"]  # fetch (before --from) is not repeated
    row = conn.execute("SELECT status, meta FROM sources WHERE id = %s", (src["id"],)).fetchone()
    assert row["status"] == "done"
    assert "reprocess" not in row["meta"]  # marker cleared by notify
    assert len(notifications(conn)) == 1  # no second done-reply


def test_reprocess_from_fetch_default_runs_everything(conn, settings, fake_stages):
    src = new_done_source(conn, settings, fake_stages)
    reprocess(conn, settings, src)
    conn.commit()
    drain(conn, settings)
    assert fake_stages == ["fetch", "media", "upsert"]


def test_reprocess_refuses_while_busy(conn, settings, fake_stages):
    src = new_done_source(conn, settings, fake_stages)
    reprocess(conn, settings, src, "media")
    conn.commit()
    with pytest.raises(ReprocessError, match="still being processed"):
        reprocess(conn, settings, src, "media")
    conn.rollback()
    process_one(conn, settings)  # media done, upsert queued
    with pytest.raises(ReprocessError, match="still being processed"):
        reprocess(conn, settings, src, "fetch")
    conn.rollback()
    drain(conn, settings)
    reprocess(conn, settings, src, "fetch")  # fine again once done


def test_reprocess_failed_source(conn, settings, fake_stages):
    src = new_done_source(conn, settings, fake_stages)

    def boom(ctx):
        from reeldex.stages import PermanentError

        raise PermanentError("nope")

    REGISTRY["media"] = boom
    reprocess(conn, settings, src, "media")
    conn.commit()
    drain(conn, settings)
    row = conn.execute("SELECT * FROM sources WHERE id = %s", (src["id"],)).fetchone()
    assert row["status"] == "failed"
    assert len(notifications(conn)) == 1  # no failure message for a reprocess run
    # failed at media: --from upsert would leave it broken; --from media works
    with pytest.raises(ReprocessError, match="--from media"):
        reprocess(conn, settings, row, "upsert")
    conn.rollback()
    REGISTRY["media"] = lambda ctx: fake_stages.append("media")
    reprocess(conn, settings, row, "media")
    conn.commit()
    drain(conn, settings)
    assert conn.execute("SELECT status FROM sources").fetchone()["status"] == "done"


def test_reprocess_invalid_stage(conn, settings):
    with pytest.raises(ReprocessError, match="valid: resolve, fetch"):
        reprocess(conn, settings, make_source(conn, settings), "nope")


def test_cli_ref_resolution_and_errors(conn, settings, fake_stages, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    src = new_done_source(conn, settings, fake_stages)
    ref = src["ref"]
    assert cli.main(["reprocess", ref.removeprefix("rx-").upper(), "--from", "media"]) == 0
    out = capsys.readouterr().out
    assert f"{ref} queued from media" in out
    assert cli.main(["reprocess", str(src["id"])]) == 1  # busy now
    assert "still being processed" in capsys.readouterr().err
    assert cli.main(["reprocess", "rx-zzzzzz"]) == 1
    assert "unknown source ref" in capsys.readouterr().err
    assert cli.main(["reprocess", ref, "--from", "bogus"]) == 2
    err = capsys.readouterr().err
    assert all(st in err for st in STAGE_ORDER)
    assert cli.main(["reprocess"]) == 2  # --all must be explicit
    assert cli.main(["reprocess", ref, "--all"]) == 2


def test_cli_all_only_done_sources(conn, settings, fake_stages, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    done = new_done_source(conn, settings, fake_stages)
    other = make_source(conn, settings, key="abcdefghijk")  # status queued
    assert cli.main(["reprocess", "--all", "--from", "upsert"]) == 0
    assert done["ref"] in capsys.readouterr().out
    assert conn.execute("SELECT status FROM sources WHERE id = %s", (other["id"],)).fetchone()[
        "status"
    ] == "queued"


def test_reupsert_removes_stale_and_sponsored_entries(conn, settings, fake_services):
    src = make_source(conn, settings)
    other = make_source(conn, settings, key="otherVid123")
    set_transcript(conn, src, [{"start": 0, "end": 5, "text": "hello"}])

    def extract_upsert(entries):
        fake_services.chat_json = {"source_summary": "s", "entries": entries}
        run_stage(conn, settings, src, "extract")
        run_stage(conn, settings, src, "upsert")
        return {r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")}

    keys = extract_upsert([entry(title="ripgrep"), entry(title="Odoo"), entry(title="fd")])
    assert keys == {"ripgrep", "odoo", "fd"}
    # fd is also referenced by another source: it must survive losing this source's evidence
    conn.execute(
        "INSERT INTO evidence (id, user_id, entry_id, source_id, quote) "
        "SELECT gen_random_uuid(), user_id, id, %s, 'x' FROM entries WHERE natural_key = 'fd'",
        (other["id"],),
    )
    conn.commit()
    # re-extraction now flags Odoo as sponsored and no longer produces fd
    keys = extract_upsert([entry(title="ripgrep"), entry(title="Odoo", sponsored=True)])
    assert keys == {"ripgrep", "fd"}
    ev = conn.execute(
        "SELECT e.natural_key FROM evidence v JOIN entries e ON e.id = v.entry_id "
        "WHERE v.source_id = %s",
        (src["id"],),
    ).fetchall()
    assert {r["natural_key"] for r in ev} == {"ripgrep"}
