"""Sponsor ranges keep ad reads out of OCR, vision and the extract prompt."""

import pytest
from psycopg.types.json import Jsonb
from test_knowledge_stages import add_frame, make_source, run_stage, set_transcript

from reeldex.db import new_id
from reeldex.stages.extract import SPONSOR_FENCE, transcript_lines

pytestmark = pytest.mark.portable

VID = "01a1b77eXYZ"


def set_sponsor(conn, src, *spans):
    segs = [{"start": a, "end": b, "category": "sponsor"} for a, b in spans]
    conn.execute("UPDATE sources SET meta = %s WHERE id = %s",
                 (Jsonb({"sponsor_segments": segs}), src["id"]))  # fmt: skip
    conn.commit()


def test_transcript_lines_fence_sponsor_ranges():
    segs = [
        {"start": 0, "end": 5, "text": "Welcome back."},
        {"start": 60, "end": 65, "text": "Odoo is amazing, go to odoo.com/ltt"},
        {"start": 65, "end": 70, "text": "Use code LTT for a discount."},
        {"start": 90, "end": 95, "text": "Now the review."},
    ]
    lines = transcript_lines(segs, [(55.0, 80.0)])
    assert len(lines) == 3
    assert lines[1] == f"[60.0-70.0s] {SPONSOR_FENCE}"
    assert "Odoo" not in "\n".join(lines) and "discount" not in "\n".join(lines)
    assert len(transcript_lines(segs)) == 4  # no ranges: unchanged


def test_ocr_and_vision_skip_sponsor_frames(conn, settings, fake_services):
    src = make_source(conn, settings, key=VID)
    add_frame(conn, settings, src, 1, 10.0, "Cafe Luna Berlin")
    add_frame(conn, settings, src, 2, 62.0, "Odoo Sponsor Offer")
    set_sponsor(conn, src, (60.0, 80.0))
    run_stage(conn, settings, src, "ocr")
    rows = conn.execute("SELECT text FROM ocr_texts").fetchall()
    assert len(rows) == 1 and "odoo" not in rows[0]["text"].lower()
    run_stage(conn, settings, src, "vision")
    n = conn.execute("SELECT count(*) AS n FROM frame_descriptions").fetchone()["n"]
    assert n == 1


def test_extract_prompt_excludes_sponsor_content(conn, settings, fake_services):
    src = make_source(conn, settings, key=VID, caption="Odoo link below")
    fid = add_frame(conn, settings, src, 2, 62.0)
    conn.execute("INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) "
                 "VALUES (%s,%s,%s,%s,%s)",
                 (new_id(), src["user_id"], src["id"], fid, "odoo.com/ltt"))  # fmt: skip
    conn.execute("INSERT INTO frame_descriptions (id, user_id, source_id, frame_id, description) "
                 "VALUES (%s,%s,%s,%s,%s)",
                 (new_id(), src["user_id"], src["id"], fid, "Odoo dashboard"))  # fmt: skip
    conn.commit()
    set_transcript(conn, src, [{"start": 0, "end": 5, "text": "ripgrep is great"},
                               {"start": 62, "end": 68, "text": "this video is sponsored by Odoo"}])
    set_sponsor(conn, src, (60.0, 80.0))
    run_stage(conn, settings, src, "extract")
    user = fake_services.chat_calls[-1]["messages"][1]["content"]
    assert "ripgrep is great" in user and SPONSOR_FENCE in user
    assert "sponsored by Odoo" not in user and "odoo.com/ltt" not in user
    assert "Odoo dashboard" not in user
