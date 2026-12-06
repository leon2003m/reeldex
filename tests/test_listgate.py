"""List completeness gate: dated names found in the OCR text are never lost by the model, garbage
lines are never added, a re-run is stable, and the owner's deletions stay."""

import json
from pathlib import Path

import pytest
from test_knowledge_stages import add_frame, entry, make_source, run_stage, set_transcript

from reeldex import listgate, removal
from reeldex.db import new_id
from reeldex.knowledge import normalize_key
from reeldex.llm import LLMError, LLMUnavailable

pytestmark = pytest.mark.portable

FRAMES = json.loads((Path(__file__).parent / "data" / "invented_list_ocr.json").read_text())


def place(name, **kw):
    return entry("place", name, name=name, city="Petinup", country="Deutschland", **kw)


@pytest.fixture
def make_video(conn, settings, fake_services):
    def make(texts, model_entries, key="aaaaaaaaaaa", segments=None):
        src = make_source(conn, settings, key=key)
        for i, text in enumerate(texts, 1):
            fid = add_frame(conn, settings, src, i, float(i))
            conn.execute(
                "INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) "
                "VALUES (%s,%s,%s,%s,%s)", (new_id(), src["user_id"], src["id"], fid, text))
        if segments:
            set_transcript(conn, src, segments)
        conn.commit()
        fake_services.chat_json = {"source_summary": "S", "entries": model_entries}
        return src

    return make


def result(conn, src):
    return conn.execute("SELECT result FROM extractions WHERE source_id = %s",
                        (src["id"],)).fetchone()["result"]["entries"]


def by_title(entries):
    return {normalize_key(e["title"]): e for e in entries}


def test_detects_every_real_list_line_and_nothing_else():
    ocr = [{"frame_id": i, "text": t} for i, t in enumerate(FRAMES)]
    items = listgate.detect_items(ocr, [])
    names = {normalize_key(i.name) for i in items}
    assert len(items) == 39  # all but "Fififog Vodakot 18.1-101" (unreadable date)
    assert "christkindlmarkt kemosom sivazam" in names
    assert "nebizer (sogedef am botibag)" in names
    assert "weihnachtsmarkt dumevif deludig" in names  # the "NOV 19 - DEC 23" line is noise
    assert not names & {"places to be", "save this post & share", "povapag", "zipifiv",
                        "old town & city center", "cerpoeline"}  # headings, watermark, noise
    by = {normalize_key(i.name): i for i in items}
    assert by["christkindlmarkt kemosom sivazam"].spans == [(20, 11, 6, 1)]
    assert by["natupas tulovil weihnachtsmarkt"].partial  # "26.27.12." is unreadable
    assert len(by["kafamor christkindlmarkt"].spans) == 4
    assert by["rumagap zomotug christkindlmarkt"].spans == [(27, 11, 24, 12)]
    assert listgate.stated_year(ocr) == 2026


def test_missing_items_and_dates_are_recovered(conn, settings, make_video):
    found = [place(n) for n in ("Venemid Christkindlmarkt", "Zesumit Weihnachtsdorf",
                                "Fukifuz Bidazis Christkindlmarkt")]
    found.append(place("Nebizer Zenugug"))  # found, but without its dates
    src = make_video(FRAMES, found)
    run_stage(conn, settings, src, "extract")
    got = by_title(result(conn, src))
    assert len(got) == 39
    miss = got["christkindlmarkt kemosom sivazam"]
    assert miss["name"] == "Christkindlmarkt Kemosom Sivazam"
    assert miss["type"] == "place" and miss["city"] == "Petinup"
    assert miss["evidence"][0]["quote"] == "CHRISTKINDLMARKT KEMOSOM SIVAZAM 20.11.-06.01."
    assert miss["evidence"][0]["frame_id"]
    d = miss["dates"][0]
    assert (d["start_day"], d["start_month"], d["end_day"], d["end_month"]) == (20, 11, 6, 1)
    assert (d["start_year"], d["end_year"]) == (2026, 2027)  # the year stated once for the list
    assert "nebizer (sogedef am botibag)" in got
    vz = got["nebizer zenugug"]["dates"][0]  # found entry got its own line's date
    assert (vz["start_day"], vz["end_day"], vz["end_month"]) == (20, 5, 1)
    run_stage(conn, settings, src, "upsert")
    keys = {r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")}
    assert "christkindlmarkt kemosom sivazam" in keys
    n = conn.execute("SELECT count(*) AS n FROM entry_dates").fetchone()["n"]
    assert n >= 38


def test_garbage_lines_are_not_added(conn, settings, make_video):
    texts = [
        "Venemid Christkindlmarkt\n20.11.-24.12.\nZesumit Weihnachtsdorf\n16.11.-22.12.\n"
        "Fukifuz Bidazis Christkindlmarkt\n20.11.-22.12.",
        "Burger Menu 12.50 €\nPizza 9.90\nMo-Fr 10.00-18.00 Uhr\nOpen daily 11.30-22.30\n"
        "Follow us 20.11.\nund am 20.11. geht's richtig los\nLINK IN BIO\nSALE -20% bis 24.12.\n"
        "Eintritt 5.12.\nMore info www.example.org 1.12.-2.12.\n#ad Code XMAS 10.12.\n"
        "Das schöne Wetter heute!\n12.11.-13.11.",
    ]
    src = make_video(texts, [place("Venemid Christkindlmarkt")])
    run_stage(conn, settings, src, "extract")
    got = by_title(result(conn, src))
    assert set(got) == {"venemid christkindlmarkt", "zesumit weihnachtsdorf",
                        "fukifuz bidazis christkindlmarkt"}


def test_few_dated_lines_are_not_a_list(conn, settings, make_video):
    src = make_video(["Café Luna\n12.11.-13.11.\nBar Rot\n1.12.-2.12."], [])
    run_stage(conn, settings, src, "extract")
    assert result(conn, src) == []


def test_unrelated_text_adds_nothing_without_confirmation(conn, settings, make_video):
    """Three dated names but no entry of the model among them and fewer than five: not added."""
    src = make_video(["A Haus\n1.1.-2.1.\nB Strasse\n3.1.-4.1.\nC Platz Markt\n5.1.-6.1."],
                     [entry("tool", "ripgrep")])
    run_stage(conn, settings, src, "extract")
    assert [e["title"] for e in result(conn, src)] == ["ripgrep"]


def test_sentence_line_goes_to_the_judge_and_the_name_must_be_in_the_text(
        conn, settings, make_video, monkeypatch):
    texts = ["Venemid Christkindlmarkt\n20.11.-24.12.\nZesumit Weihnachtsdorf\n16.11.-22.12.\n"
             "Fukifuz Bidazis Christkindlmarkt\n20.11.-22.12.\n"
             "und der Markt am Dikavek 25.11.-23.12.\nGeht doch nicht am Mond 1.12.-3.12."]
    src = make_video(texts, [place("Venemid Christkindlmarkt")])
    asked = []

    def judge(settings_, messages, **kw):
        asked.append(messages[-1]["content"])
        from reeldex.llm import ChatResult

        out = {"items": [{"n": 0, "is_item": True, "name": "Markt am Dikavek"},
                         {"n": 1, "is_item": True, "name": "Erfundener Weihnachtszauber"}]}
        return ChatResult(json.dumps(out), 0.1, 1, 1)

    monkeypatch.setattr("reeldex.listgate.chat", judge)
    run_stage(conn, settings, src, "extract")
    got = by_title(result(conn, src))
    assert "markt am dikavek" in got  # validated: the name is a part of its own line
    assert "erfundener weihnachtszauber" not in got  # not in the text: rejected
    assert len(asked) == 1 and "Dikavek" in asked[0]


OUTAGE_TEXTS = [
    "Venemid Christkindlmarkt\n20.11.-24.12.\nZesumit Weihnachtsdorf\n16.11.-22.12.\n"
    "Fukifuz Bidazis Christkindlmarkt\n20.11.-22.12.\n"
    "und der Markt am Dikavek 25.11.-23.12."]


def test_judge_error_keeps_the_sure_items(conn, settings, make_video, monkeypatch):
    src = make_video(OUTAGE_TEXTS, [place("Venemid Christkindlmarkt")])

    def judge(*a, **kw):
        raise LLMError("rumagap")

    monkeypatch.setattr("reeldex.listgate.chat", judge)
    run_stage(conn, settings, src, "extract")  # fail-soft: no raise
    got = by_title(result(conn, src))
    assert "zesumit weihnachtsdorf" in got and "markt am dikavek" not in got


def test_judge_outage_defers_the_job_and_the_next_run_asks_again(
    conn, settings, make_video, monkeypatch
):
    src = make_video(OUTAGE_TEXTS, [place("Venemid Christkindlmarkt")])

    def judge(*a, **kw):
        raise LLMUnavailable("down")

    monkeypatch.setattr("reeldex.listgate.chat", judge)
    with pytest.raises(LLMUnavailable):  # the worker defers the job instead of completing it
        run_stage(conn, settings, src, "extract")
    conn.rollback()

    monkeypatch.undo()  # the server is back: the next run asks again and adds it (idempotent)
    monkeypatch.setattr("reeldex.listgate.chat", lambda *a, **kw: __import__(
        "reeldex.llm", fromlist=["ChatResult"]).ChatResult(json.dumps(
            {"items": [{"n": 0, "is_item": True, "name": "Markt am Dikavek"}]}), 0.1, 1, 1))
    run_stage(conn, settings, src, "extract")
    got = by_title(result(conn, src))
    assert "markt am dikavek" in got and "zesumit weihnachtsdorf" in got


def test_item_the_model_misses_on_rerun_survives(conn, settings, make_video, fake_services):
    texts = ["2026\nVenemid Christkindlmarkt\n20.11.-24.12.\nZesumit Weihnachtsdorf\n"
             "16.11.-22.12.\nFukifuz Bidazis Christkindlmarkt\n20.11.-22.12.\n"
             "Pinkes Winterdorf\n1.12.-2.12."]
    src = make_video(texts, [place(n) for n in (
        "Venemid Christkindlmarkt", "Zesumit Weihnachtsdorf",
        "Fukifuz Bidazis Christkindlmarkt", "Pinkes Winterdorf")])
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    assert conn.execute("SELECT count(*) AS n FROM entries").fetchone()["n"] == 4
    assert conn.execute("SELECT count(*) AS n FROM entry_dates").fetchone()["n"] == 4
    fake_services.chat_json = {"source_summary": "S",
                               "entries": [place("Venemid Christkindlmarkt")]}
    run_stage(conn, settings, src, "extract")  # the model "forgets" three of four
    run_stage(conn, settings, src, "upsert")
    keys = {r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")}
    assert keys == {"venemid christkindlmarkt", "zesumit weihnachtsdorf",
                    "fukifuz bidazis christkindlmarkt", "pinkes winterdorf"}
    ds = conn.execute("SELECT count(*) AS n FROM entry_dates").fetchone()["n"]
    assert ds == 4
    run_stage(conn, settings, src, "extract")  # and again: stable
    run_stage(conn, settings, src, "upsert")
    assert conn.execute("SELECT count(*) AS n FROM entries").fetchone()["n"] == 4


def test_entry_named_only_in_the_transcript_survives_a_rerun(conn, settings, make_video,
                                                            fake_services):
    src = make_video([], [place("Cafe Luna Berlin")], segments=[
        {"start": 1.0, "end": 4.0, "text": "Today we visit Cafe Luna Berlin, great coffee."}])
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    fake_services.chat_json = {"source_summary": "S", "entries": []}
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    assert [r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")] == [
        "cafe luna berlin"]
    # an entry whose name is no longer in any text is dropped as before
    conn.execute("UPDATE transcripts SET segments = '[]'")
    conn.commit()
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    assert conn.execute("SELECT count(*) AS n FROM entries").fetchone()["n"] == 0


def test_owner_deleted_item_stays_deleted(conn, settings, make_video, fake_services):
    texts = ["Venemid Christkindlmarkt\n20.11.-24.12.\nZesumit Weihnachtsdorf\n16.11.-22.12.\n"
             "Fukifuz Bidazis Christkindlmarkt\n20.11.-22.12."]
    src = make_video(texts, [place("Venemid Christkindlmarkt"),
                             place("Zesumit Weihnachtsdorf"),
                             place("Fukifuz Bidazis Christkindlmarkt")])
    run_stage(conn, settings, src, "extract")
    run_stage(conn, settings, src, "upsert")
    eid = conn.execute("SELECT id FROM entries WHERE natural_key = 'zesumit weihnachtsdorf'"
                       ).fetchone()["id"]
    removal.remove_entries(conn, settings, src["user_id"], [eid])
    conn.commit()
    fake_services.chat_json = {"source_summary": "S", "entries": [
        place("Venemid Christkindlmarkt"), place("Fukifuz Bidazis Christkindlmarkt")]}
    run_stage(conn, settings, src, "extract")
    got = by_title(result(conn, src))
    assert "zesumit weihnachtsdorf" not in got and len(got) == 2  # the gate does not re-add it
    run_stage(conn, settings, src, "upsert")
    keys = {r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")}
    assert "zesumit weihnachtsdorf" not in keys and len(keys) == 2


def test_sponsored_frames_are_not_mined(conn, settings, make_video):
    texts = ["Venemid Christkindlmarkt\n20.11.-24.12.\nZesumit Weihnachtsdorf\n16.11.-22.12.\n"
             "Fukifuz Bidazis Christkindlmarkt\n20.11.-22.12.",
             "Gesponserter Weihnachtsmarkt\n1.12.-2.12.\nAnzeigen Winterdorf\n3.12.-4.12.\n"
             "Reklame Vodakot\n5.12.-6.12."]
    src = make_video(texts, [place("Venemid Christkindlmarkt")])
    conn.execute("UPDATE sources SET meta = %s WHERE id = %s",
                 ('{"sponsor_segments": [{"start": 1.5, "end": 2.5}]}', src["id"]))
    conn.commit()
    run_stage(conn, settings, src, "extract")
    got = by_title(result(conn, src))
    assert "gesponserter weihnachtsmarkt" not in got


@pytest.mark.parametrize("line", ["12.–14.08. | Alpha Beta Gamma", "12.08., Alpha Beta Gamma",
                                  "12.08. - Alpha Beta Gamma"])
def test_dates_then_name_lines_are_recovered(line):
    items = listgate.detect_items(
        [{"frame_id": 1, "text": f"{line}\n13.09. Delta Epsilon Zeta\n14.09. Eta Theta Iota"}], [])
    assert "alpha beta gamma" in {normalize_key(i.name) for i in items}


def test_dates_then_name_keeps_digits_of_the_name():
    text = ("12.08. 25 Hours Bar\n13.09. | 1822 Bistro\n14.09.-16.09. Delta Epsilon Zeta\n"
            "17.09. Eta Theta Iota")
    names = {i.name for i in listgate.detect_items([{"frame_id": 1, "text": text}], [])}
    assert {"25 Hours Bar", "1822 Bistro", "Delta Epsilon Zeta"} <= names


def test_date_above_name_layout_pairs_each_date_with_the_name_below():
    text = ("WINTER FAIRS\n20.11-24.12\nNORTH GATE\n09.11-23.12\nOLD MILL\n"
            "01.12-23.12\nRIVER SIDE\n05.12-06.12\nCASTLE HILL")
    items = listgate.detect_items([{"frame_id": 1, "text": text}], [])
    got = {i.name.casefold(): i.spans for i in items}
    assert set(got) == {"north gate", "old mill", "river side", "castle hill"}
    assert got["north gate"] == [(20, 11, 24, 12)]
    assert got["old mill"] == [(9, 11, 23, 12)]


def test_name_above_date_layout_still_works_with_a_heading():
    text = ("WINTER FAIRS\nNORTH GATE\n20.11-24.12\nOLD MILL\n09.11-23.12\nRIVER SIDE\n01.12-23.12")
    got = {i.name.casefold(): i.spans for i in listgate.detect_items(
        [{"frame_id": 1, "text": text}], [])}
    assert got["north gate"] == [(20, 11, 24, 12)] and "winter fairs" not in got


def test_scroll_overlap_between_frames_is_not_a_fixed_line():
    a = "NORTH GATE\n20.11.-24.12.\nMARKT HALLE\n10.01.-15.01.\nCITY BAR"
    b = "CITY BAR\n05.02.-09.02.\nX WURST\n01.03.-02.03."
    items = listgate.detect_items(
        [{"frame_id": 1, "text": a}, {"frame_id": 2, "text": b}], [])
    got = {i.name.casefold(): i.spans for i in items}
    assert "city bar" in got
    assert got["x wurst"] == [(1, 3, 2, 3)]


def test_repeated_top_title_is_still_fixed():
    a = "WINTER FAIRS\nNORTH GATE\n20.11-24.12\nOLD MILL\n09.11-23.12\nRIVER SIDE\n01.12-23.12"
    b = "WINTER FAIRS\nCASTLE HILL\n05.12-06.12\nLAKE VIEW\n07.12-08.12\nPARK GATE\n09.12-10.12"
    names = {i.name.casefold() for i in listgate.detect_items(
        [{"frame_id": 1, "text": a}, {"frame_id": 2, "text": b}], [])}
    assert "winter fairs" not in names and {"north gate", "castle hill"} <= names
