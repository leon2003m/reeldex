"""OCR line handling: repeated dates in a list keep their place next to their entry."""

import pytest
from test_knowledge_stages import make_source

from reeldex import db
from reeldex.ocrtext import dedupe_lines
from reeldex.stages.extract import build_user_prompt

pytestmark = pytest.mark.portable

LIST = ["MARIENPLATZ", "20.11.-23.12.", "RESIDENZ", "16.11.-22.12.", "MITTELALTERMARKT",
        "20.11.-23.12.", "MOOSACHER HÜTTENZAUBER", "16.11.-22.12.", "WINTERWORLD", "07.11.-20.12."]


def test_a_date_shared_by_two_entries_is_kept_for_both():
    out = [ln for _, ln in dedupe_lines(("f", x) for x in LIST)]
    assert out == LIST


def test_repeated_titles_across_frames_are_still_dropped():
    items = [("a", "PLACESTOBE"), ("a", "MUNICH"), ("b", "PLACESTOBE"), ("b", "MUNICH"),
             ("b", "20.11."), ("b", "20.11."), ("c", "x"), ("c", "  ")]
    assert dedupe_lines(items) == [("a", "PLACESTOBE"), ("a", "MUNICH"), ("b", "20.11."),
                                   ("c", "x")]


def test_the_extraction_prompt_keeps_every_date_line(settings, conn):
    src = make_source(conn, settings)
    f1, f2 = db.new_id(), db.new_id()
    frames = {f1: {"index": 1, "t": 1.0}, f2: {"index": 2, "t": 2.0}}
    ocr = [{"frame_id": f1, "text": "\n".join(LIST[:6])},
           {"frame_id": f2, "text": "\n".join(LIST[6:])}]
    prompt, _ = build_user_prompt(settings, dict(src), [], None, ocr, frames, [], [], "n0nce")
    assert prompt.count("16.11.-22.12.") == 2 and prompt.count("20.11.-23.12.") == 2
    lines = [ln for ln in prompt.splitlines() if ln.startswith("[frame")]
    i = next(k for k, ln in enumerate(lines) if "MOOSACHER" in ln)
    assert "16.11.-22.12." in lines[i + 1]
