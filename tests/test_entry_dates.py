"""Dates of an entry: resolving what extraction found (year from the publish date), storing it,
Re-index (no duplicates, the owner's edits stay), owner isolation and cascades."""

from datetime import date, time
from time import sleep

import pytest
from psycopg.types.json import Jsonb
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import dates, db
from reeldex.knowledge import DateModel, EntryModel, extraction_json_schema
from reeldex.stages import fetch
from reeldex.stages.extract import build_user_prompt

pytestmark = pytest.mark.portable

PUB = date(2026, 11, 20)


def dm(**kw) -> DateModel:
    return DateModel.model_validate(kw)


def span(*raw, published=PUB):
    return dates.resolve_dates([dm(**r) for r in raw], published)


# ---- resolving ------------------------------------------------------------------------------


def test_a_multi_week_range_is_one_range_and_year_comes_from_the_publish_date():
    [s] = span(dict(start_day=24, start_month=11, end_day=23, end_month=12))
    assert (s.starts_on, s.ends_on) == (date(2026, 11, 24), date(2026, 12, 23))
    assert s.year_assumed is True and s.start_time is None


def test_a_stated_year_wins_and_is_not_marked_assumed():
    [s] = span(dict(start_day=24, start_month=11, end_day=23, end_month=12, start_year=2027))
    assert (s.starts_on, s.ends_on) == (date(2027, 11, 24), date(2027, 12, 23))
    assert s.year_assumed is False


def test_a_range_over_new_year_gets_two_years():
    [s] = span(dict(start_day=28, start_month=12, end_day=6, end_month=1))
    assert (s.starts_on, s.ends_on) == (date(2026, 12, 28), date(2027, 1, 6))
    [t] = span(dict(start_day=28, start_month=12, end_day=6, end_month=1, end_year=2027))
    assert t.starts_on == date(2026, 12, 28) and not t.year_assumed


def test_no_year_and_no_publish_date_gives_no_range():
    assert span(dict(start_day=24, start_month=11, end_day=23, end_month=12),
                published=None) == []
    # a stated year needs no publish date
    assert len(span(dict(start_day=1, start_month=3, start_year=2027), published=None)) == 1


def test_an_unclear_year_gives_no_range():
    # 3 November, published 20 November: a recent past date or next year, the video does not say
    assert span(dict(start_day=3, start_month=11)) == []
    # long past in this year, so it is next year's: clear
    [s] = span(dict(start_day=1, start_month=3))
    assert s.starts_on == date(2027, 3, 1)
    # impossible date
    assert span(dict(start_day=31, start_month=11)) == []


def test_times_labels_and_several_ranges():
    out = span(
        dict(start_day=5, start_month=12, end_day=6, end_month=12, start_time="11:00",
             end_time="21:30", label="Sa und So"),
        dict(start_day=12, start_month=12, end_day=13, end_month=12, start_time="25:00",
             end_time="", label=""),
        dict(start_day=5, start_month=12, end_day=6, end_month=12),  # same days again
    )
    assert len(out) == 2  # the same days twice are one range
    a = out[0]
    assert (a.start_time, a.end_time, a.label) == (time(11, 0), time(21, 30), "Sa und So")
    assert out[1].start_time is None  # an invalid time means all day


def test_lenient_model_parsing_drops_bad_items_and_keeps_the_entry():
    e = EntryModel.model_validate(entry(dates=[
        {"start_day": "24", "start_month": 11.0, "end_day": None},
        "junk", {"start_day": "x"}], when="jedes Jahr im Dezember"))
    assert len(e.dates) == 2 and e.dates[0].start_day == 24 and e.dates[0].start_month == 11
    assert e.payload()["when"] == "jedes Jahr im Dezember"
    assert "dates" not in e.payload()


def test_schema_has_dates_and_when():
    item = extraction_json_schema()["properties"]["entries"]["items"]
    assert {"dates", "when"} <= set(item["required"]) <= set(item["properties"])
    assert "start_year" in item["properties"]["dates"]["items"]["properties"]


def test_published_date_from_ytdlp_info():
    assert fetch.published_date({"timestamp": 1763640000}) == "2025-11-20"
    assert fetch.published_date({"upload_date": "20261120"}) == "2026-11-20"
    assert fetch.published_date({"upload_date": "garbage"}) is None
    assert fetch.published_date({}) is None


def test_prompt_carries_publish_date_and_date_rules(settings):
    src = {"title": "t", "author": "a", "platform": "tiktok", "duration_s": 5,
           "meta": {"published": "2026-11-20"}}
    prompt, _ = build_user_prompt(settings, src, [], None, [], {}, [], [], "n0nce")
    assert "published: 2026-11-20" in prompt
    from reeldex.stages.extract import system_prompt

    sp = system_prompt(settings, "n0nce")
    assert "never work out or guess a year" in sp and '"when"' in sp
    src["meta"] = {}
    assert "published:" not in build_user_prompt(settings, src, [], None, [], {}, [], [],
                                                  "n0nce")[0]


# ---- storing, Re-index ----------------------------------------------------------------------


def market(**kw):
    base = dict(
        type_="place", title="Weihnachtsmarkt Mitte", name="Weihnachtsmarkt Mitte",
        city="Berlin", kind="activity",
        dates=[dict(start_day=24, start_month=11, end_day=23, end_month=12,
                    label="11-21 Uhr")],
    )
    base.update(kw)
    t = base.pop("type_")
    return entry(t, **base)


def full_dates(d=None):
    out = []
    for item in d or []:
        full = dict(start_year=None, start_month=None, start_day=None, end_year=None,
                    end_month=None, end_day=None, start_time="", end_time="", label="")
        out.append({**full, **item})
    return out


def run_upsert(conn, settings, src, entries):
    for e in entries:
        e["dates"] = full_dates(e.get("dates"))
        e.setdefault("when", "")
    extraction(conn, src, entries)
    run_stage(conn, settings, src, "upsert")


def source_with_pub(conn, settings, key="aaaaaaaaaaa", published="2026-11-20"):
    src = make_source(conn, settings, key=key)
    conn.execute("UPDATE sources SET meta = %s WHERE id = %s",
                 (Jsonb({"published": published} if published else {}), src["id"]))
    conn.commit()
    return conn.execute("SELECT * FROM sources WHERE id = %s", (src["id"],)).fetchone()


def rows_of(conn, eid=None):
    return conn.execute(
        "SELECT * FROM entry_dates WHERE dismissed_at IS NULL ORDER BY starts_on, ends_on"
    ).fetchall()


def eid_of(conn):
    return conn.execute("SELECT id FROM entries LIMIT 1").fetchone()["id"]


def test_upsert_stores_several_ranges_with_the_assumed_year(conn, settings):
    src = source_with_pub(conn, settings)
    m = market(dates=[
        dict(start_day=28, start_month=11, end_day=29, end_month=11, label="Wochenende 1"),
        dict(start_day=5, start_month=12, end_day=6, end_month=12, label="Wochenende 2"),
        dict(start_day=24, start_month=11, end_day=23, end_month=12),
    ])
    run_upsert(conn, settings, src, [m])
    rows = rows_of(conn)
    assert [(r["starts_on"], r["ends_on"]) for r in rows] == [
        (date(2026, 11, 24), date(2026, 12, 23)),
        (date(2026, 11, 28), date(2026, 11, 29)),
        (date(2026, 12, 5), date(2026, 12, 6))]
    assert all(r["year_assumed"] and r["origin"] == "extracted" for r in rows)
    assert all(r["source_id"] == src["id"] for r in rows)
    assert len({r["id"] for r in rows}) == 3


def test_recurring_wording_gives_no_range_but_stays_as_text(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market(dates=[], when="jedes Jahr im Dezember")])
    assert rows_of(conn) == []
    p = conn.execute("SELECT payload FROM entries").fetchone()["payload"]
    assert p["when"] == "jedes Jahr im Dezember"


def test_no_publish_date_and_no_year_stores_nothing(conn, settings):
    src = source_with_pub(conn, settings, published=None)
    run_upsert(conn, settings, src, [market()])
    assert rows_of(conn) == []


def test_reindex_does_not_duplicate_and_keeps_ids(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market()])
    before = rows_of(conn)
    run_upsert(conn, settings, src, [market()])
    run_upsert(conn, settings, src, [market()])
    after = rows_of(conn)
    assert [r["id"] for r in after] == [r["id"] for r in before] and len(after) == 1


def test_reindex_keeps_a_hand_edited_range_and_does_not_add_the_original_back(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market()])
    uid, eid = src["user_id"], eid_of(conn)
    [r] = rows_of(conn)
    edited = dates.parse_form("2026-11-27", "2026-12-22", "10:00", "20:00", "mein Termin")
    assert dates.update(conn, uid, eid, r["id"], edited)
    conn.commit()
    run_upsert(conn, settings, src, [market()])
    [after] = rows_of(conn)
    assert after["id"] == r["id"] and after["origin"] == "manual"
    assert (after["starts_on"], after["ends_on"], after["label"]) == (
        date(2026, 11, 27), date(2026, 12, 22), "mein Termin")
    assert after["year_assumed"] is False


def test_reindex_keeps_manual_ranges_and_a_removed_range_stays_removed(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market()])
    uid, eid = src["user_id"], eid_of(conn)
    assert dates.add(conn, uid, eid, dates.parse_form("2027-01-10", "", "", "", "Extra"))
    [orig] = [r for r in rows_of(conn) if r["origin"] == "extracted"]
    assert dates.remove(conn, uid, eid, orig["id"])
    conn.commit()
    run_upsert(conn, settings, src, [market()])
    shown = rows_of(conn)
    assert [r["label"] for r in shown] == ["Extra"]  # the removed one did not come back
    assert conn.execute("SELECT count(*) AS n FROM entry_dates").fetchone()["n"] == 2


def test_reindex_refreshes_and_drops_unedited_ranges_only(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market()])
    first = rows_of(conn)[0]
    changed = market(dates=[dict(start_day=24, start_month=11, end_day=23, end_month=12,
                                 label="neu")])
    run_upsert(conn, settings, src, [changed])
    [r] = rows_of(conn)
    assert r["id"] == first["id"] and r["label"] == "neu"
    run_upsert(conn, settings, src, [market(dates=[])])  # the model no longer finds it
    assert rows_of(conn) == []


def test_a_second_source_with_the_same_days_adds_nothing(conn, settings):
    a = source_with_pub(conn, settings)
    b = source_with_pub(conn, settings, key="bbbbbbbbbbb")
    run_upsert(conn, settings, a, [market()])
    run_upsert(conn, settings, b, [market()])
    assert len(rows_of(conn)) == 1


def test_manual_date_keeps_an_entry_the_source_no_longer_extracts(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market()])
    uid, eid = src["user_id"], eid_of(conn)
    dates.add(conn, uid, eid, dates.parse_form("2027-01-10", "", "", "", ""))
    conn.commit()
    run_upsert(conn, settings, src, [])
    assert conn.execute("SELECT count(*) AS n FROM entries").fetchone()["n"] == 1


# ---- owner edits, isolation, cascade --------------------------------------------------------


def two_users(conn):
    out = []
    for name in ("ann", "bob"):
        uid = db.get_or_create_user(conn, name)
        eid = db.new_id()
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                     "VALUES (%s, %s, 'place', %s, %s)", (eid, uid, f"{name}-market",
                                                          Jsonb({"title": f"{name} market"})))
        out.append((uid, eid))
    conn.commit()
    return out


def test_form_parsing_rules():
    s = dates.parse_form("2026-12-24", "", "", "", "  Heiligabend  ")
    assert s.starts_on == s.ends_on and s.label == "Heiligabend" and s.start_time is None
    for bad in (("", "", "", ""), ("2026-12-24", "2026-12-01", "", ""),
                ("2026-12-24", "", "", "10:00"), ("2026-12-24", "", "abc", ""),
                ("2026-12-24", "", "10:00", "09:00"), ("2026-02-30", "", "", "")):
        with pytest.raises(dates.InvalidDate):
            dates.parse_form(bad[0], bad[1], bad[2], bad[3], "")
    ok = dates.parse_form("2026-12-24", "2026-12-26", "10:00", "09:00", "")
    assert ok.end_time == time(9, 0)  # an end time earlier than the start is fine over days


def test_every_read_and_write_is_scoped_to_the_owner(conn):
    (ann, a_e), (bob, b_e) = two_users(conn)
    s = dates.parse_form("2026-12-01", "2026-12-24", "", "", "x")
    assert dates.add(conn, ann, a_e, s) and not dates.add(conn, ann, b_e, s)
    assert dates.add(conn, bob, b_e, s)
    conn.commit()
    [mine] = dates.for_entry(conn, ann, a_e)
    assert dates.for_entry(conn, bob, a_e) == [] and dates.for_entry(conn, ann, b_e) == []
    assert not dates.update(conn, bob, a_e, mine["id"], s)
    assert not dates.update(conn, bob, b_e, mine["id"], s)
    assert not dates.remove(conn, bob, a_e, mine["id"])
    assert set(dates.for_entries(conn, ann, [a_e, b_e])) == {a_e}
    today = date(2026, 12, 5)
    assert [r["entry_id"] for r in dates.agenda(conn, ann, today)["ongoing"]] == [a_e]
    assert [r["entry_id"] for r in dates.agenda(conn, bob, today)["ongoing"]] == [b_e]
    assert [r["entry_id"] for r in dates.overlapping(conn, ann, today, None)] == [a_e]
    assert len(dates.for_entry(conn, ann, a_e)) == 1  # untouched by bob's attempts


def test_agenda_orders_ongoing_upcoming_and_past(conn):
    (ann, e), _ = two_users(conn)
    for a, b in (("2026-11-01", "2026-11-05"), ("2026-12-20", "2026-12-24"),
                 ("2026-11-01", "2026-12-30"), ("2027-01-10", "2027-01-11"),
                 ("2026-12-05", "2026-12-06")):
        dates.add(conn, ann, e, dates.parse_form(a, b, "", "", ""))
    conn.commit()
    ag = dates.agenda(conn, ann, date(2026, 12, 1))
    assert [r["ends_on"].isoformat() for r in ag["ongoing"]] == ["2026-12-30"]
    assert [r["starts_on"].isoformat() for r in ag["upcoming"]] == [
        "2026-12-05", "2026-12-20", "2027-01-10"]
    assert [r["ends_on"].isoformat() for r in ag["past"]] == ["2026-11-05"]
    assert [m.isoformat() for m, _ in dates.months(ag["upcoming"])] == [
        "2026-12-01", "2027-01-01"]


def test_deleting_the_entry_or_the_user_removes_the_dates(conn):
    (ann, a_e), (bob, b_e) = two_users(conn)
    s = dates.parse_form("2026-12-01", "2026-12-24", "", "", "")
    dates.add(conn, ann, a_e, s)
    dates.add(conn, bob, b_e, s)
    conn.commit()
    conn.execute("DELETE FROM entries WHERE id = %s", (a_e,))
    conn.commit()
    assert [r["entry_id"] for r in conn.execute("SELECT entry_id FROM entry_dates")] == [b_e]
    conn.execute("DELETE FROM entries WHERE user_id = %s", (bob,))
    conn.commit()
    assert conn.execute("SELECT count(*) AS n FROM entry_dates").fetchone()["n"] == 0
    # (removing the account with all its rows is covered by test_deletion via seed_account)


def test_updated_at_moves_and_the_id_is_stable(conn):
    (ann, e), _ = two_users(conn)
    dates.add(conn, ann, e, dates.parse_form("2026-12-01", "", "", "", ""))
    conn.commit()
    [r] = dates.for_entry(conn, ann, e)
    sleep(0.01)  # SQLite stamps milliseconds
    dates.update(conn, ann, e, r["id"], dates.parse_form("2026-12-02", "", "", "", ""))
    conn.commit()
    [r2] = dates.for_entry(conn, ann, e)
    assert r2["id"] == r["id"] and r2["updated_at"] > r["updated_at"]


# ---- dates that exist only as on-screen text (OCR), year once in a heading ---------------------


OCR_LINES = ["MÜNCHEN+ WEIHNACHTSMARKT DATEN 2026 +part1", "VIKTUALIENMARKT +20.11-05.12+",
             "MARIENPLATZ +20.11-24.12+", "RESIDENZ +16.11-22.12+",
             "CHINESISCHER TURM 09.11-23.12++", "TOLLWOOD WORLD 24.11-23.12"]


def test_ocr_text_reaches_the_prompt_with_the_reading_rules(settings, conn):
    src = make_source(conn, settings)
    fid = db.new_id()
    prompt, _ = build_user_prompt(
        settings, dict(src), [], None, [{"frame_id": fid, "text": "\n".join(OCR_LINES)}],
        {fid: {"index": 1, "t": 3.0}}, [], [], "n0nce")
    assert "MARIENPLATZ +20.11-24.12+" in prompt and "DATEN 2026" in prompt
    assert "TOLLWOOD WORLD 24.11-23.12" in prompt
    from reeldex.stages.extract import system_prompt

    sp = system_prompt(settings, "n0nce")
    assert "day.month-day.month" in sp and "DATES 2031" in sp and "EVERY range" in sp


def test_year_from_a_heading_and_one_range_per_place_is_not_assumed(conn, settings):
    src = source_with_pub(conn, settings, published=None)  # no publish date: the year is stated
    places = {"Viktualienmarkt": (20, 11, 5, 12), "Marienplatz": (20, 11, 24, 12),
              "Residenz": (16, 11, 22, 12), "Chinesischer Turm": (9, 11, 23, 12),
              "Tollwood World": (24, 11, 23, 12)}
    entries = [market(title=n, name=n, dates=[dict(start_day=a, start_month=b, end_day=c,
                                                   end_month=d, start_year=2026, end_year=2026)])
               for n, (a, b, c, d) in places.items()]
    run_upsert(conn, settings, src, entries)
    rows = conn.execute("SELECT e.payload->>'title' AS t, d.* FROM entry_dates d "
                        "JOIN entries e ON e.id = d.entry_id").fetchall()
    got = {r["t"]: (r["starts_on"], r["ends_on"], r["year_assumed"]) for r in rows}
    assert got["Marienplatz"] == (date(2026, 11, 20), date(2026, 12, 24), False)
    assert got["Chinesischer Turm"] == (date(2026, 11, 9), date(2026, 12, 23), False)
    assert len(got) == 5 and not any(v[2] for v in got.values())


# ---- vault and memory text -------------------------------------------------------------------


def test_vault_notes_carry_the_dates_in_both_languages(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market(when="")])
    run_stage(conn, settings, src, "render")
    note = next((settings.vault_dir / "places").glob("*.md")).read_text()
    assert "## Dates" in note
    assert ("- 2026-11-24 to 2026-12-23 (year assumed from the video's publish date): "
            "11-21 Uhr") in note
    source_note = next((settings.vault_dir / "sources").glob("*.md")).read_text()
    assert "  - Dates: 2026-11-24 to 2026-12-23" in source_note
    de = settings.model_copy(update={"output_language": "de"})
    run_stage(conn, de, src, "render")
    note = next((settings.vault_dir / "places").glob("*.md")).read_text()
    assert "## Termine" in note and "Jahr vom Veröffentlichungsdatum" in note
    assert "## Meine Notizen" in note  # the owner's part is still there


def test_vault_keeps_vague_timing_as_text(conn, settings):
    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market(dates=[], when="jedes Jahr im Dezember")])
    run_stage(conn, settings, src, "render")
    note = next((settings.vault_dir / "places").glob("*.md")).read_text()
    assert "- Timing: jedes Jahr im Dezember" in note and "to 2026" not in note


def test_memory_pointer_mentions_the_dates_and_changes_with_them(conn, settings):
    from reeldex.stages.memory import build_document, content_hash

    src = source_with_pub(conn, settings)
    run_upsert(conn, settings, src, [market()])
    row = conn.execute("SELECT * FROM sources WHERE id = %s", (src["id"],)).fetchone()
    text, meta = build_document(conn, row)
    assert "/ dates 2026-11-24 to 2026-12-23" in text
    before = content_hash(text, meta)
    uid, eid = src["user_id"], eid_of(conn)
    [r] = rows_of(conn)
    dates.update(conn, uid, eid, r["id"], dates.parse_form("2026-11-25", "2026-12-23", "", "", ""))
    conn.commit()
    text2, meta2 = build_document(conn, row)
    assert "2026-11-25" in text2 and content_hash(text2, meta2) != before
    # the owner moved the range, so a re-run that drops it keeps theirs; the pointer still has it
    run_upsert(conn, settings, src, [market(dates=[], when="jedes Jahr im Dezember")])
    assert "dates 2026-11-25" in build_document(conn, row)[0]
