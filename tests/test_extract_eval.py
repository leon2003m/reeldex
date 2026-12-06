"""`reeldex extract-eval`: metrics, stored-vs-new diff, compare, and that nothing is written."""

import json
from argparse import Namespace

import pytest
from test_ask_eval import table_counts
from test_extract_followup import FakeChat
from test_knowledge_stages import add_frame, entry, make_source, set_transcript

from reeldex import evalkit, extract_eval
from reeldex.db import Jsonb, new_id

pytestmark = pytest.mark.portable

CAPTION = "Try ripgrep and Cafe Luna, docs at https://example.org/rg"
SEGMENTS = [{"start": 1.0, "end": 3.0, "text": "I use ripgrep every day"}]


def ev(quote="I use ripgrep", **kw):
    e = entry(**kw)
    e["evidence"] = [{"t_start": 1.0, "t_end": 3.0, "frame_index": None, "quote": quote}]
    return e


def stored_entry(type_="tool", title="ripgrep", quote="I use ripgrep", **kw):
    base = ev(quote, type_=type_, title=title, **kw)
    base["evidence"] = [{"t_start": 1.0, "t_end": 3.0, "frame_id": None, "quote": quote}]
    return base


LONG = "A summary that is clearly longer than forty characters."


@pytest.fixture
def setup(conn, settings, monkeypatch):
    s = settings.model_copy(update={"extract_list_gate": False})
    monkeypatch.setattr(extract_eval, "get_settings", lambda: s)
    src = make_source(conn, settings, caption=CAPTION, title="Some video")
    set_transcript(conn, src, SEGMENTS)
    fid = add_frame(conn, settings, src, 1, 1.0)
    conn.execute("INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) "
                 "VALUES (%s,%s,%s,%s,%s)", (new_id(), src["user_id"], src["id"], fid, "Cafe-Luna"))
    stored = {"source_summary": "Old.", "entries": [
        stored_entry(title="ripgrep", summary=LONG),
        stored_entry("place", "Old Only Place", quote="never said", summary=LONG)]}
    conn.execute("INSERT INTO extractions (source_id, user_id, result) VALUES (%s, %s, %s)",
                 (src["id"], src["user_id"], Jsonb(stored)))
    conn.commit()
    return src


def args(src=None, out=None, **kw):
    base = {"user": None, "source": [str(src["id"])] if src else None, "last": 0, "all": False,
            "out": str(out), "label": None, "compare": None}
    return Namespace(**{**base, **kw})


def install(monkeypatch, entries):
    fake = FakeChat([json.dumps({"source_summary": "Short.", "entries": entries})])
    monkeypatch.setattr("reeldex.stages.extract.chat", fake)
    return fake


def new_entries():
    return [
        ev(title="ripgrep", summary=LONG, confidence=0.95, url="https://example.org/rg"),
        ev("invented words", title="Ghost Tool", summary="short", confidence=0.5,
           url="https://nowhere.test/x"),
        ev(type_="place", title="Cafe Luna", summary=LONG, confidence=0.5, url=""),
        ev(type_="place", title="cafe-luna", summary=LONG, confidence=0.5, url=""),
    ]


def test_metrics_on_a_small_fixture():
    hay = extract_eval.norm(CAPTION + "\nI use ripgrep every day\nCafe-Luna")
    result = {"source_summary": "tiny", "entries": [
        stored_entry(title="ripgrep", summary=LONG, confidence=0.95, url="https://example.org/rg"),
        {**stored_entry(title="Ghost Tool", summary="short", quote="made up", confidence=0.5,
                        url="https://nowhere.test/x"), "evidence": []},
        stored_entry("place", "Cafe Luna", summary=LONG),
        stored_entry("place", "cafe-luna", quote="CAFE luna", summary=LONG),
        stored_entry("place", "Cafe  LUNA!", summary=LONG),
    ]}
    m = extract_eval.metrics(result, hay, ["https://example.org/rg"])
    assert m["entries"] == 5 and m["by_type"] == {"tool": 2, "place": 3}
    assert m["title_not_in_source"] == 1  # Ghost Tool
    assert m["no_evidence"] == 1
    assert m["quotes_not_in_source"] == 0  # the evidence-less entry has no quote to check
    assert m["conf_ge_09"] == 1
    assert m["short_summaries"] == 1
    assert m["dup_pairs"] == 3  # three equal names: 3 pairs
    assert m["tool_url_not_in_source"] == 1
    assert m["source_summary_short"] == 1
    bad_quote = {"entries": [stored_entry(quote="totally invented")]}
    assert extract_eval.metrics(bad_quote, hay, [])["quotes_not_in_source"] == 1


def test_run_compares_with_the_stored_result_and_writes_nothing(
        setup, conn, monkeypatch, tmp_path):
    fake = install(monkeypatch, new_entries())
    before = table_counts(conn)
    out = tmp_path / "run"
    assert extract_eval.main(args(setup, out, label="v1")) == 0
    assert table_counts(conn) == before  # no row of any table changed
    rows = evalkit.read_jsonl(out / "results.jsonl")
    assert len(rows) == 1 and len(fake.calls) >= 1
    r = rows[0]
    assert r["id"] == str(setup["id"]) and r["kind"] == "video" and r["error"] is None
    assert r["stored"]["entries"][0]["title"] == "ripgrep"
    assert [e["title"] for e in r["new"]["entries"]][:2] == ["ripgrep", "Ghost Tool"]
    assert r["stats"]["entries"] == len(r["new"]["entries"])
    new, old = r["metrics"]["new"], r["metrics"]["stored"]
    assert new["title_not_in_source"] == 1 and new["tool_url_not_in_source"] == 1
    assert new["dup_pairs"] == 1 and new["short_summaries"] == 1 and new["no_evidence"] == 0
    assert old["entries"] == 2 and old["quotes_not_in_source"] == 1
    assert "Old Only Place" in r["removed"] and "Ghost Tool" in r["added"]
    report = (out / "report.md").read_text()
    assert "| entries | 2 | 4 |" in report and "Removed: Old Only Place" in report
    meta = json.loads((out / "meta.json").read_text())
    assert meta["label"] == "v1" and len(meta["system_prompt_sha256"]["video"]) == 64


def test_an_llm_failure_is_recorded_and_the_run_continues(
        setup, conn, settings, monkeypatch, tmp_path):
    second = make_source(conn, settings, key="abcdefghijk", caption="Other", title="Second")
    set_transcript(conn, second, SEGMENTS)
    from reeldex.llm import LLMError

    fake = FakeChat([LLMError("down"), json.dumps({"source_summary": "S", "entries": []})])
    monkeypatch.setattr("reeldex.stages.extract.chat", fake)
    out = tmp_path / "run"
    rc = extract_eval.main(args(None, out, source=[str(setup["id"]), str(second["id"])]))
    r0, r1 = evalkit.read_jsonl(out / "results.jsonl")
    assert rc == 0 and "down" in r0["error"] and r0["metrics"] is None
    assert r1["error"] is None and r1["new"]["entries"] == []


def test_a_bookmark_source_makes_no_model_call(setup, conn, monkeypatch, tmp_path):
    conn.execute("UPDATE sources SET meta = %s WHERE id = %s",
                 (Jsonb({"kind": "bookmark"}), setup["id"]))
    conn.commit()
    fake = install(monkeypatch, [])
    out = tmp_path / "run"
    assert extract_eval.main(args(setup, out)) == 0
    assert evalkit.read_jsonl(out / "results.jsonl")[0]["skipped"] and not fake.calls


def test_compare_lists_added_and_removed_titles(setup, monkeypatch, tmp_path):
    install(monkeypatch, new_entries()[:2])
    a, b = tmp_path / "a", tmp_path / "b"
    extract_eval.main(args(setup, a))
    install(monkeypatch, [new_entries()[0], new_entries()[2]])
    extract_eval.main(args(setup, b))
    assert extract_eval.main(Namespace(compare=[str(a), str(b)], source=None)) == 0
    text = (b / "compare.md").read_text()
    assert "Added in B: Cafe Luna" in text and "Removed in B: Ghost Tool" in text
    assert "| entries | 2 | 2 |" in text


def test_a_writing_connection_is_refused(setup, conn, settings, monkeypatch, tmp_path):
    from reeldex import db

    real = db.connect

    class Writable:
        def __init__(self):
            self._c = real(settings)

        read_only = property(lambda self: True, lambda self, v: None)

        def __getattr__(self, name):
            return getattr(self._c, name)

    fake = install(monkeypatch, new_entries())
    monkeypatch.setattr(db, "connect", lambda *a, **k: Writable())
    before = table_counts(conn)
    out = tmp_path / "run"
    assert extract_eval.main(args(setup, out)) == 2
    assert not (out / "results.jsonl").exists() and not fake.calls
    assert table_counts(conn) == before


def test_bad_arguments_exit_nonzero(setup, tmp_path):
    assert extract_eval.main(args(None, tmp_path / "x", source=None)) == 2
    assert extract_eval.main(args(None, tmp_path / "x", source=["rx-zzzzzz"])) == 2
