"""Extract stage follow-up calls for list videos: complete, dedupe, bound, fail soft."""

import json
from types import SimpleNamespace

import pytest
from test_knowledge_stages import add_frame, entry, make_source, run_stage

from reeldex.db import new_id
from reeldex.llm import ChatResult, LLMError
from reeldex.stages import extract

pytestmark = pytest.mark.portable

NAMES = [f"Markt {i:02d}" for i in range(40)]


def place(name):
    return entry("place", name, name=name, city="Muenchen")


class FakeChat:
    """Answers call n with batches[n]; a str is returned raw, an Exception is raised."""

    def __init__(self, batches):
        self.batches = batches
        self.calls = []

    def __call__(self, settings, messages, **kw):
        self.calls.append(messages)
        b = self.batches[min(len(self.calls) - 1, len(self.batches) - 1)]
        if isinstance(b, Exception):
            raise b
        text = b if isinstance(b, str) else json.dumps(
            {"source_summary": "S", "entries": [place(n) for n in b]})
        return ChatResult(text, 0.1, 10, 10)


@pytest.fixture
def setup(conn, settings, monkeypatch):
    src = make_source(conn, settings)
    fid = add_frame(conn, settings, src, 1, 1.0)
    conn.execute(
        "INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) VALUES (%s,%s,%s,%s,%s)",
        (new_id(), src["user_id"], src["id"], fid, "\n".join(f"{n} 1.-24.12." for n in NAMES)),
    )
    conn.commit()

    def install(batches):
        fake = FakeChat(batches)
        monkeypatch.setattr("reeldex.stages.extract.chat", fake)
        return fake

    def titles():
        res = conn.execute("SELECT result FROM extractions").fetchone()["result"]
        return [e["title"] for e in res["entries"]]

    return src, install, titles


def test_long_list_completed_over_several_calls(conn, settings, setup):
    src, install, titles = setup
    fake = install([NAMES[:10], NAMES[10:25], NAMES[25:], []])
    run_stage(conn, settings, src, "extract")
    assert titles() == NAMES
    assert len(fake.calls) == 4
    follow = fake.calls[1][1]["content"]
    assert "already_extracted" in follow and "Markt 00" in follow and "Markt 09" in follow
    assert fake.calls[1][0] == fake.calls[0][0]  # same system prompt and nonce
    nonce = fake.calls[0][0]["content"].split("<<<DATA ")[1].split(" ")[0]
    assert f"<<<DATA {nonce} already_extracted>>>" in follow


def test_duplicates_across_calls_not_added_twice(conn, settings, setup):
    src, install, titles = setup
    fake = install([NAMES[:10], ["MARKT 03", *NAMES[8:14]], ["markt 12"]])
    run_stage(conn, settings, src, "extract")
    assert titles() == NAMES[:14]
    assert len(fake.calls) == 3  # third call only returned a duplicate: stops there


def test_stops_at_bound(conn, settings, setup):
    src, install, titles = setup
    settings.extract_followup_max_calls = 2
    batches = [NAMES[i : i + 5] for i in range(0, 40, 5)]
    fake = install(batches)
    run_stage(conn, settings, src, "extract")
    assert len(fake.calls) == 3  # first call plus two follow-ups
    assert titles() == NAMES[:15]


def test_failing_followup_keeps_earlier_results(conn, settings, setup):
    src, install, titles = setup
    for bad in (LLMError("down"), "not json", '{"source_summary": 3, "entries": "x"}'):
        conn.execute("DELETE FROM extractions")
        fake = install([NAMES[:10], bad, NAMES[10:]])
        run_stage(conn, settings, src, "extract")
        assert titles() == NAMES[:10]
        assert len(fake.calls) == 2


def test_first_call_failure_unchanged(conn, settings, setup):
    src, install, _ = setup
    fake = install([LLMError("down")])
    with pytest.raises(LLMError):
        run_stage(conn, settings, src, "extract")
    assert len(fake.calls) == 1


def test_short_video_makes_one_call(conn, settings, monkeypatch):
    src = make_source(conn, settings)
    fake = FakeChat([NAMES[:2], NAMES[2:5]])
    monkeypatch.setattr("reeldex.stages.extract.chat", fake)
    run_stage(conn, settings, src, "extract")
    assert len(fake.calls) == 1


def test_entry_limit_allows_long_lists(settings):
    assert settings.extract_max_entries >= 50


def test_answer_size_is_enforced_by_the_schema():
    assert extract._answer_schema()["properties"]["entries"]["maxItems"] == extract.ANSWER_MAX


def test_budget_below_job_lock(settings):
    longest = settings.extract_followup_budget_s + settings.extract_llm_timeout_s
    assert longest < settings.lock_timeout_s


def test_followups_stop_when_budget_is_used(conn, settings, setup):
    settings.extract_followup_budget_s = 0.0
    src, install, titles = setup
    fake = install([NAMES[:6], NAMES[6:12]])
    run_stage(conn, settings, src, "extract")
    assert len(fake.calls) == 1
    assert titles() == NAMES[:6]


def test_system_prompt_is_the_same_up_to_the_nonce(settings):
    """The LLM server reuses a cached prompt prefix, so the per-call nonce must come last."""
    a, b = extract.system_prompt(settings, "aaaaaaaa"), extract.system_prompt(settings, "bbbbbbbb")
    shared = a[: a.index("aaaaaaaa")]
    assert b.startswith(shared)
    assert len(shared) > 0.9 * len(a)
    assert '"<<<DATA aaaaaaaa name>>>"' in a and '"<<<END aaaaaaaa>>>"' in a


# ---- lines the model skipped are pointed out in the follow-up ---------------------------------

LIST_OCR = ["MARIENPLATZ CHRISTKINDLMARKT", "20.11.-24.12.", "SENDLINGER BERGWEIHNACHT (HARRAS)",
            "20.11.-23.12.", "CHRISTKINDLMARKT UNTERM MAIBAUM", "20.11.-06.01.",
            "RESIDENZ WEIHNACHTSDORF", "PLACESTOBE"]


def test_unmatched_lines_are_the_ones_no_entry_covers():
    found = [SimpleNamespace(natural_name=lambda n=n: n)
             for n in ("Marienplatz Christkindlmarkt", "Residenz Weihnachtsdorf")]
    out = extract.unmatched_lines(LIST_OCR, found)
    assert out == ["SENDLINGER BERGWEIHNACHT (HARRAS)", "CHRISTKINDLMARKT UNTERM MAIBAUM",
                   "PLACESTOBE"]  # dates have no words, a half-covered line still counts


def test_followup_names_the_skipped_lines(conn, settings, monkeypatch):
    src = make_source(conn, settings)
    fid = add_frame(conn, settings, src, 1, 1.0)
    conn.execute(
        "INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) VALUES (%s,%s,%s,%s,%s)",
        (new_id(), src["user_id"], src["id"], fid, "\n".join(LIST_OCR)))
    conn.commit()
    fake = FakeChat([["Marienplatz Christkindlmarkt", "Residenz Weihnachtsdorf",
                      "Sendlinger Tor Markt", "Alpenwahn Markt"],
                     ["Christkindlmarkt unterm Maibaum", "Sendlinger Bergweihnacht (Harras)"], []])
    monkeypatch.setattr("reeldex.stages.extract.chat", fake)
    run_stage(conn, settings, src, "extract")
    follow = fake.calls[1][1]["content"]
    assert "unmatched_on_screen_lines" in follow
    assert "CHRISTKINDLMARKT UNTERM MAIBAUM" in follow and "(HARRAS)" in follow
    assert "RESIDENZ WEIHNACHTSDORF" not in follow.split("unmatched_on_screen_lines")[1]
    titles = [e["title"] for e in conn.execute(
        "SELECT result FROM extractions").fetchone()["result"]["entries"]]
    assert "Christkindlmarkt unterm Maibaum" in titles
