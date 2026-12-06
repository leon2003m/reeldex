"""Sponsored entries are flagged by the model or fall inside sponsor ranges; upsert drops them."""

import pytest
from psycopg.types.json import Jsonb
from test_knowledge_stages import entry, make_source, run_stage, set_transcript

from reeldex.knowledge import EntryModel, extraction_json_schema
from reeldex.stages.extract import system_prompt

pytestmark = pytest.mark.portable

VID = "01a1b77eXYZ"


def ev(t0, t1):
    return [{"t_start": t0, "t_end": t1, "frame_index": None, "quote": "q"}]


def run_pipeline(conn, settings, fake_services, src, entries):
    set_transcript(conn, src, [{"start": 0, "end": 5, "text": "hello"}])
    fake_services.chat_json = {"source_summary": "s", "entries": entries}
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    return {r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")}


def test_render_marks_sponsor_segments(conn, settings, fake_services):
    src = make_source(conn, settings, key=VID, title="LTT")
    segs = [{"start": 61.0, "end": 130.0, "category": "sponsor"}]
    conn.execute("UPDATE sources SET meta = %s WHERE id = %s", (Jsonb({"sponsor_segments": segs}),
                                                                src["id"]))  # fmt: skip
    conn.commit()
    run_pipeline(conn, settings, fake_services, src, [entry(title="ripgrep")])
    run_stage(conn, settings, src, "render")
    md = (settings.vault_dir / "sources" / "ltt.md").read_text()
    assert "## Sponsor segments" in md
    assert f"[1:01](https://www.youtube.com/watch?v={VID}&t=61s) – 2:10" in md


def test_schema_has_sponsored_flag_and_prompt_rule(settings):
    item = extraction_json_schema()["properties"]["entries"]["items"]
    assert item["properties"]["sponsored"] == {"type": "boolean"}
    assert "sponsored" in item["required"]
    assert EntryModel.model_validate(entry()).sponsored is False
    p = system_prompt(settings, "abc123")
    assert "sponsor" in p.lower() and "affiliate" in p.lower() and "ABOUT that product" in p
    assert "<<<DATA abc123 name>>>" in p  # untrusted-content framing intact


def test_model_flagged_sponsored_entry_is_dropped(conn, settings, fake_services):
    src = make_source(conn, settings, key=VID)
    keys = run_pipeline(conn, settings, fake_services, src,
                        [entry(title="ripgrep"), entry(title="Odoo", sponsored=True)])  # fmt: skip
    assert keys == {"ripgrep"}


def test_entry_only_inside_sponsor_range_is_dropped(conn, settings, fake_services):
    src = make_source(conn, settings, key=VID)
    segs = [{"start": 60.0, "end": 120.0, "category": "sponsor"}]
    conn.execute("UPDATE sources SET meta = %s WHERE id = %s", (Jsonb({"sponsor_segments": segs}),
                                                                src["id"]))  # fmt: skip
    conn.commit()
    keys = run_pipeline(
        conn, settings, fake_services, src,
        [entry(title="ripgrep"), entry(title="Odoo", evidence=ev(70.0, 80.0)),
         entry(title="Mixed", evidence=ev(70.0, 80.0) + ev(10.0, 12.0))],
    )  # fmt: skip
    assert keys == {"ripgrep", "mixed"}
