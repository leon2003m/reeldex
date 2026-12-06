"""Date questions in Ask: the window a question is about, retrieval by date, today in the prompt."""

from datetime import date

import pytest
from psycopg.types.json import Jsonb
from test_ask import ids_of, lib  # noqa: F401  (the two-user library fixture)

from reeldex import dates, db
from reeldex.web import ask, ask_dates

pytestmark = pytest.mark.portable

MON = date(2026, 11, 9)  # a Monday


def win(q, today=MON):
    w = ask_dates.parse(q, today)
    return None if w is None else (w.first.isoformat(), w.last.isoformat() if w.last else None)


@pytest.mark.parametrize(("q", "expected"), [
    ("was ist nächstes Wochenende los?", ("2026-11-14", "2026-11-15")),
    ("what is on this weekend", ("2026-11-14", "2026-11-15")),
    ("heute", ("2026-11-09", "2026-11-09")),
    ("Was ist morgen los", ("2026-11-10", "2026-11-10")),
    ("what's happening the day after tomorrow", ("2026-11-11", "2026-11-11")),
    ("was ist diese Woche los", ("2026-11-09", "2026-11-15")),
    ("next week", ("2026-11-16", "2026-11-22")),
    ("im Dezember", ("2026-12-01", "2026-12-31")),
    ("what is open in January", ("2027-01-01", "2027-01-31")),
    ("im November", ("2026-11-09", "2026-11-30")),
    ("diesen Monat", ("2026-11-09", "2026-11-30")),
    ("nächsten Monat", ("2026-12-01", "2026-12-31")),
    ("am 24.12. offen?", ("2026-12-24", "2026-12-24")),
    ("am 3. März 2027", ("2027-03-03", "2027-03-03")),
    ("2026-12-24", ("2026-12-24", "2026-12-24")),
    ("wann hat welcher Weihnachtsmarkt offen", ("2026-11-09", None)),
    ("when is the market open", ("2026-11-09", None)),
])
def test_the_window_a_question_is_about(q, expected):
    assert win(q) == expected


@pytest.mark.parametrize("q", ["which kebab places did I save?", "I may like tools",
                               "show me the recipe for pasta"])
def test_no_window_for_other_questions(q):
    assert win(q) is None


@pytest.mark.parametrize(("q", "expected"), [
    ("was ist heute morgen los", ("2026-11-09", "2026-11-09")),
    ("was war gestern morgen", None),
    ("jeden Morgen offen?", ("2026-11-09", None)),
    ("am Morgen geöffnet", ("2026-11-09", None)),
    ("what is on tomorrow", ("2026-11-10", "2026-11-10")),
    ("vom 20. bis 24. Dezember", ("2026-12-20", "2026-12-24")),
    ("20.-24. Dezember", ("2026-12-20", "2026-12-24")),
    ("20.12. bis 24.12.", ("2026-12-20", "2026-12-24")),
    ("from December 20 to 24", ("2026-12-20", "2026-12-24")),
    ("Januar bis März", ("2027-01-01", "2027-03-31")),
    ("from november to january", ("2026-11-09", "2027-01-31")),
    ("what is on from March to June 2027", ("2027-03-01", "2027-06-30")),
    ("im Dezember 2025", ("2025-12-01", "2025-12-31")),
    ("what opens in January 2028", ("2028-01-01", "2028-01-31")),
    # cross-month and cross-year ranges, years on either side, German and English
    ("Märkte 20.-24.12.", ("2026-12-20", "2026-12-24")),
    ("Märkte 20.12.2026-03.01.2027", ("2026-12-20", "2027-01-03")),
    ("Märkte 20.12. - 03.01.", ("2026-12-20", "2027-01-03")),
    ("Märkte vom 28. Dezember bis 3. Januar", ("2026-12-28", "2027-01-03")),
    ("Märkte vom 28. Dezember bis zum 3. Januar", ("2026-12-28", "2027-01-03")),
    ("Märkte vom 28. Dezember zum 3. Januar", ("2026-12-28", "2027-01-03")),
    ("Märkte vom 28. Dezember 2026 bis 3. Januar", ("2026-12-28", "2027-01-03")),
    ("Märkte vom 28. Dezember bis 3. Januar 2027", ("2026-12-28", "2027-01-03")),
    ("December 27 to January 2", ("2026-12-27", "2027-01-02")),
    ("December 27, 2026 to January 2, 2027", ("2026-12-27", "2027-01-02")),
    ("Dezember 2026 bis Februar 2027", ("2026-12-01", "2027-02-28")),
    ("Dezember bis Februar 2027", ("2026-12-01", "2027-02-28")),
])
def test_morning_ranges_and_explicit_years(q, expected):
    assert win(q) == expected


def test_weekend_edges():
    sat, sun = date(2026, 11, 14), date(2026, 11, 15)
    assert win("dieses Wochenende", sat) == ("2026-11-14", "2026-11-15")
    assert win("dieses Wochenende", sun) == ("2026-11-15", "2026-11-15")
    assert win("nächstes Wochenende", sat) == ("2026-11-21", "2026-11-22")
    assert win("next weekend", sun) == ("2026-11-21", "2026-11-22")


def test_year_wraps_for_months_and_weeks():
    dec = date(2026, 12, 30)
    assert win("next week", dec) == ("2027-01-04", "2027-01-10")
    assert win("nächsten Monat", dec) == ("2027-01-01", "2027-01-31")
    assert win("im Februar", dec) == ("2027-02-01", "2027-02-28")


# ---- retrieval ------------------------------------------------------------------------------


@pytest.fixture
def markets(settings, conn, lib):  # noqa: F811
    """leon: two Christmas markets (one open four weeks, one two weekends), a tool, a market
    without dates; eve: a market on the same days."""
    s = settings.model_copy(update={"web_semantic_search": False})

    def entry(user, title, typ="place", **extra):
        eid = db.new_id()
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                     "VALUES (%s, %s, %s, %s, %s)",
                     (eid, lib[user], typ, f"k:{eid}", Jsonb({"title": title, "city": "Berlin",
                                                              "summary": "Ein Markt.", **extra})))
        return eid

    def rng(user, eid, a, b, label="", assumed=False):
        conn.execute(
            "INSERT INTO entry_dates (id, entry_id, user_id, starts_on, ends_on, label, "
            "year_assumed, origin) VALUES (%s, %s, %s, %s, %s, %s, %s, 'extracted')",
            (db.new_id(), eid, lib[user], a, b, label, assumed))

    out = {"s": s, "lib": lib}
    out["long"] = entry("leon", "Weihnachtsmarkt Schloss")
    rng("leon", out["long"], "2026-11-24", "2026-12-23", "11-21 Uhr", True)
    out["weekends"] = entry("leon", "Weihnachtsmarkt Dorf")
    rng("leon", out["weekends"], "2026-11-14", "2026-11-15", "Samstag und Sonntag")
    rng("leon", out["weekends"], "2026-11-21", "2026-11-22")
    out["nodate"] = entry("leon", "Weihnachtsmarkt Ohne", when="jedes Jahr im Dezember")
    out["later"] = entry("leon", "Eisbahn")
    rng("leon", out["later"], "2027-01-10", "2027-01-20")
    out["eve"] = entry("eve", "Weihnachtsmarkt Eve")
    rng("eve", out["eve"], "2026-11-14", "2026-11-15")
    conn.commit()
    return out


def test_next_weekend_finds_the_dated_entries_with_their_dates(conn, markets):
    r = ask.retrieve(conn, markets["s"], markets["lib"]["leon"],
                     "was ist nächstes Wochenende los?", today=MON)
    assert ids_of(r) == {str(markets["weekends"])}
    assert "dates: 2026-11-14 to 2026-11-15: Samstag und Sonntag; 2026-11-21 to 2026-11-22" \
        in r.context
    assert r.window and r.window.describe() == "2026-11-14 to 2026-11-15"
    assert "Eve" not in r.context  # owner isolation


def test_a_long_market_is_found_on_any_day_inside_its_range(conn, markets):
    r = ask.retrieve(conn, markets["s"], markets["lib"]["leon"], "was ist am 6.12. los",
                     today=MON)
    assert ids_of(r) == {str(markets["long"])}
    assert "2026-11-24 to 2026-12-23, " not in r.context  # the label is not a time
    assert "(year assumed from the video's publish date)" in r.context
    assert "11-21 Uhr" in r.context


def test_when_question_ranks_dated_hits_first_and_marks_the_undated(conn, markets):
    r = ask.retrieve(conn, markets["s"], markets["lib"]["leon"],
                     "wann hat welcher Weihnachtsmarkt offen", today=MON)
    titles = [e["payload"]["title"] for e in r.entries.values()]
    assert set(titles) == {"Weihnachtsmarkt Schloss", "Weihnachtsmarkt Dorf",
                           "Weihnachtsmarkt Ohne"}
    assert titles[-1] == "Weihnachtsmarkt Ohne"  # without dates: after the dated ones
    assert "dates: none recorded" in r.context
    assert "when: jedes Jahr im Dezember" in r.context
    assert "Eve" not in r.context and "Eisbahn" not in r.context


def test_topic_plus_window_prefers_the_matching_entries(conn, markets):
    r = ask.retrieve(conn, markets["s"], markets["lib"]["leon"],
                     "Eisbahn im Januar", today=MON)
    assert next(iter(r.entries.values()))["payload"]["title"] == "Eisbahn"


def test_each_user_only_gets_their_own_dates(conn, markets):
    r = ask.retrieve(conn, markets["s"], markets["lib"]["eve"], "nächstes Wochenende",
                     today=MON)
    assert ids_of(r) == {str(markets["eve"])}


def test_the_model_is_told_todays_date_and_the_window(conn, markets):
    r = ask.retrieve(conn, markets["s"], markets["lib"]["leon"], "was ist morgen los",
                     today=MON)
    msgs = ask.build_messages("was ist morgen los", r, [])
    user = msgs[-1]["content"]
    assert user.startswith("Today: Monday 2026-11-09\nDate window of the question: 2026-11-10\n")
    assert "Never invent" in msgs[0]["content"] or "never invent" in msgs[0]["content"]
    assert "dates:" in msgs[0]["content"]
    # a question without dates still gets today's date, but no window line
    r2 = ask.retrieve(conn, markets["s"], markets["lib"]["leon"], "Eisbahn", today=MON)
    assert "Date window" not in ask.build_messages("Eisbahn", r2, [])[-1]["content"]
    assert "Today: Monday 2026-11-09" in ask.build_messages("Eisbahn", r2, [])[-1]["content"]


def test_a_removed_range_is_not_offered(conn, markets):
    uid = markets["lib"]["leon"]
    [d] = dates.for_entry(conn, uid, markets["later"])
    dates.remove(conn, uid, markets["later"], d["id"])
    conn.commit()
    r = ask.retrieve(conn, markets["s"], uid, "Eisbahn im Januar", today=MON)
    assert "2027-01-10" not in r.context


def test_date_words_do_not_pollute_the_keyword_search():
    assert ask.keywords("was ist nächstes Wochenende los") == []
    assert ask.keywords("Weihnachtsmarkt im Dezember") == ["weihnachtsmarkt"]
