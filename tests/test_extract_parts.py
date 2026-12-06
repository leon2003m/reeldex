"""Long sources are read in time-ordered parts instead of cut: nothing is dropped, every part
fits the budget, each part is one question carrying what was found so far, a failed part keeps
what was found. All names are invented."""

import json

import pytest
from test_extract_followup import FakeChat
from test_knowledge_stages import add_frame, entry, make_source, run_stage, set_transcript

from reeldex.db import new_id
from reeldex.llm import ChatResult, LLMError
from reeldex.stages import extract

pytestmark = pytest.mark.portable

WORDS = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima".split()


def segments(n, step=10.0):
    """n transcript lines of about 100 characters, a unique marker in each."""
    return [{"start": i * step, "end": i * step + step - 1,
             "text": f"marker{i:03d} " + " ".join(WORDS[(i + j) % 12] for j in range(14))}
            for i in range(n)]


def prompts_for(settings, segs, ocr=(), descs=(), frames=None, max_chunks=None, nonce="n0nce"):
    src = {"title": "T", "author": "A", "platform": "youtube", "duration_s": 600, "caption": "c"}
    return extract.build_user_prompts(settings, src, segs, "en", list(ocr), frames or {},
                                      list(descs), [], nonce, max_chunks=max_chunks)


def test_a_short_source_is_one_prompt_with_all_of_its_text(settings):
    prompts, cut, parts = prompts_for(settings, segments(20))
    assert len(prompts) == 1 and not cut and len(parts) == 1
    assert "part 1 of" not in prompts[0]
    assert all(f"marker{i:03d}" in prompts[0] for i in range(20))


def test_a_long_source_is_split_in_order_without_losing_a_line(settings):
    settings.extract_input_budget_chars = 5000
    segs = segments(150)  # about 17k characters
    prompts, cut, parts = prompts_for(settings, segs)
    assert not cut and len(prompts) == len(parts) > 2
    assert all(len(p) <= 5000 for p in prompts)
    seen = [i for p in prompts for i in range(150) if f"marker{i:03d} " in p]
    assert seen == list(range(150))  # every line exactly once, in order
    assert "part 2 of" in prompts[1] and prompts[1].endswith(extract.PROMPT_TAIL)


def test_screen_text_and_frames_travel_with_their_part_of_the_video(settings):
    settings.extract_input_budget_chars = 5000
    segs = segments(150)  # 0 .. 1500 s
    fid_early, fid_late = new_id(), new_id()
    frames = {fid_early: {"index": 1, "t": 5.0}, fid_late: {"index": 2, "t": 1490.0}}
    ocr = [{"frame_id": fid_early, "text": "EARLYSIGN"}, {"frame_id": fid_late, "text": "LATESIGN"}]
    descs = [{"frame_id": fid_early, "description": "early picture"},
             {"frame_id": fid_late, "description": "late picture"}]
    prompts, _, _ = prompts_for(settings, segs, ocr, descs, frames)
    first = next(p for p in prompts if "EARLYSIGN" in p)
    last = next(p for p in prompts if "LATESIGN" in p)
    assert first is prompts[0] and last is prompts[-1] and first is not last
    assert "early picture" in first and "late picture" in last
    assert "marker000" in first and "marker149" in last


def test_text_without_times_is_split_by_its_place_in_the_text(settings):
    settings.extract_input_budget_chars = 4000
    st = extract.Streams([], [], [(None, f"line {i:03d} " + "x" * 90, "") for i in range(80)])
    parts = extract.split_streams(st, 1500, 6)
    assert len(parts) > 1
    flat = [i[1] for p in parts for i in p.text]
    assert flat == [i[1] for i in st.text]
    assert all(sum(len(i[1]) + 1 for i in p.text) <= 1500 for p in parts)


def test_beyond_the_part_limit_the_rest_is_cut_not_dropped_silently(settings):
    settings.extract_input_budget_chars = 5000
    prompts, cut, _ = prompts_for(settings, segments(600), max_chunks=3)
    assert len(prompts) <= 3 and cut and all(len(p) <= 5000 for p in prompts)


def test_single_prompt_helper_still_cuts_like_before(settings):
    settings.extract_input_budget_chars = 5000
    src = {"title": "T", "platform": "youtube"}
    prompt, cut = extract.build_user_prompt(settings, src, segments(150), "en", [], {}, [], [], "n")
    assert cut and len(prompt) <= 5000 and "middle of the transcript omitted" in prompt


# ------------------------------------------------------------------ the stage over parts


def place(name):
    return entry("place", name, name=name, city="Muenchen")


class PartChat(FakeChat):
    """Answers per call: (summary, [names]) tuples, an Exception is raised."""

    def __call__(self, settings, messages, **kw):
        self.calls.append(messages)
        b = self.batches[min(len(self.calls) - 1, len(self.batches) - 1)]
        if isinstance(b, Exception):
            raise b
        if isinstance(b, str):
            return ChatResult(b, 0.1, 10, 10)
        summary, names = b
        return ChatResult(json.dumps({"source_summary": summary,
                                      "entries": [place(n) for n in names]}), 0.1, 10, 10)


@pytest.fixture
def long_source(conn, settings, monkeypatch):
    settings.extract_input_budget_chars = 6000
    settings.extract_followup_max_calls = 0  # parts only
    src = make_source(conn, settings)
    set_transcript(conn, src, segments(150))
    add_frame(conn, settings, src, 1, 2.0)

    def install(batches):
        fake = PartChat(batches)
        monkeypatch.setattr("reeldex.stages.extract.chat", fake)
        return fake

    def stored():
        return conn.execute("SELECT result FROM extractions").fetchone()["result"]

    return src, install, stored


def user_of(fake, n):
    return fake.calls[n][1]["content"]


def test_each_part_is_one_question_with_what_was_found_so_far(conn, settings, long_source):
    src, install, stored = long_source
    fake = install([("Part one story.", ["Aaa One"]), ("Story so far.", ["Bbb Two"]),
                    ("Still going.", ["Ccc Three"]), ("Whole story.", [])])
    run_stage(conn, settings, src, "extract")
    res = stored()
    assert [e["title"] for e in res["entries"]] == ["Aaa One", "Bbb Two", "Ccc Three"]
    assert res["parts"] == 4 and len(fake.calls) == 4
    second = user_of(fake, 1)
    assert "part 2 of 4" in second and "marker000" not in second
    assert "already_extracted" in second and "Aaa One" in second
    assert "summary_so_far" in second and "Part one story." in second
    nonce = fake.calls[0][0]["content"].split("<<<DATA ")[1].split(" ")[0]
    assert f"<<<DATA {nonce} summary_so_far>>>" in second
    assert "Bbb Two" in user_of(fake, 2) and "Ccc Three" not in user_of(fake, 2)
    assert "Story so far." in user_of(fake, 2)
    assert res["source_summary"] == "Whole story."  # the last part saw the summary so far


def test_a_name_found_again_in_a_later_part_is_kept_once(conn, settings, long_source):
    src, install, stored = long_source
    install([("S", ["Aaa One", "Bbb Two"]), ("S", ["AAA ONE", "Ccc Three"]), ("S", ["bbb two"]),
             ("S", [])])
    run_stage(conn, settings, src, "extract")
    assert [e["title"] for e in stored()["entries"]] == ["Aaa One", "Bbb Two", "Ccc Three"]


def test_a_failing_part_keeps_what_was_found_and_the_next_part_still_runs(
        conn, settings, long_source):
    src, install, stored = long_source
    fake = install([("S1", ["Aaa One"]), LLMError("busy"), ("S3", ["Ccc Three"]), ("S4", [])])
    run_stage(conn, settings, src, "extract")
    res = stored()
    assert [e["title"] for e in res["entries"]] == ["Aaa One", "Ccc Three"]
    assert res["source_summary"] == "S4" and len(fake.calls) == 4


def test_a_server_outage_in_a_later_part_retries_the_job_instead_of_dropping_parts(
        conn, settings, long_source):
    from reeldex.llm import LLMUnavailable

    src, install, stored = long_source
    install([("S1", ["Aaa One"]), LLMUnavailable("connect refused"), ("S3", ["Ccc Three"])])
    with pytest.raises(LLMUnavailable):
        run_stage(conn, settings, src, "extract")


def test_unusable_part_answers_are_skipped(conn, settings, long_source):
    src, install, stored = long_source
    install([("S1", ["Aaa One"]), "not json", '{"source_summary": 3, "entries": "x"}'])
    run_stage(conn, settings, src, "extract")
    assert [e["title"] for e in stored()["entries"]] == ["Aaa One"]


def test_parts_stop_when_the_time_budget_is_used(conn, settings, long_source):
    settings.extract_followup_budget_s = 0.0
    src, install, stored = long_source
    fake = install([("S1", ["Aaa One"]), ("S2", ["Bbb Two"])])
    run_stage(conn, settings, src, "extract")
    assert len(fake.calls) == 1 and [e["title"] for e in stored()["entries"]] == ["Aaa One"]


def test_a_short_source_is_still_one_call(conn, settings, monkeypatch):
    src = make_source(conn, settings)
    set_transcript(conn, src, segments(10))
    fake = PartChat([("S", ["Aaa One"]), ("S", ["Bbb Two"])])
    monkeypatch.setattr("reeldex.stages.extract.chat", fake)
    run_stage(conn, settings, src, "extract")
    assert len(fake.calls) == 1
    assert conn.execute("SELECT result FROM extractions").fetchone()["result"]["parts"] == 1
