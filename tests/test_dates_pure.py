"""Pure date helpers of reeldex.dates: year inference, range resolution, form and calendar
parsing, descriptions. No database."""

from datetime import UTC, date, datetime, time

import pytest

from reeldex import dates
from reeldex.knowledge import DateModel

PUB = date(2026, 11, 20)


def dm(**kw):
    return DateModel(**kw)


@pytest.mark.parametrize("v,want", [
    ("18:30", time(18, 30)), ("18.30", time(18, 30)), ("9:00", time(9, 0)),
    (" 09:05:59 ", time(9, 5)), ("18:30 Uhr", time(18, 30)), ("0:00", time(0, 0)),
    ("24:00", None), ("12:60", None), ("1830", None), ("", None), (None, None),
    ("noon", None), ("9", None),
])
def test_parse_time(v, want):
    assert dates.parse_time(v) == want


@pytest.mark.parametrize("v,want", [
    ("2026-12-24", date(2026, 12, 24)), (" 2026-12-24 ", date(2026, 12, 24)),
    ("2026-02-30", None), ("24.12.2026", None), ("", None), (None, None),
])
def test_parse_date(v, want):
    assert dates.parse_date(v) == want


@pytest.mark.parametrize("v,want", [
    ("2026-12", date(2026, 12, 1)), ("2026-1", date(2026, 1, 1)), (" 2026-07 ", date(2026, 7, 1)),
    ("2026-13", None), ("2026-00", None), ("1999-12", None), ("2101-01", None),
    ("2026-12-01", None), ("", None), (None, None), ("abc", None),
])
def test_parse_month_bounds(v, want):
    assert dates.parse_month(v) == want


def test_parse_day_enforces_supported_years():
    assert dates.parse_day("2026-12-24") == date(2026, 12, 24)
    assert dates.parse_day("1999-12-31") is None
    assert dates.parse_day("2101-01-01") is None
    assert dates.parse_day("nope") is None


# ---- year inference for dates a video gave without a year


def test_year_is_the_first_occurrence_on_or_after_publish():
    (s,) = dates.resolve_dates([dm(start_month=12, start_day=24)], PUB)
    assert s.starts_on == date(2026, 12, 24) and s.year_assumed
    (s,) = dates.resolve_dates([dm(start_month=11, start_day=20)], PUB)  # the publish day itself
    assert s.starts_on == PUB


def test_a_recent_past_day_without_year_is_unclear_not_guessed():
    # 10 days before publish: either just happened or ten months away
    assert dates.resolve_dates([dm(start_month=11, start_day=10)], PUB) == []
    # exactly AMBIGUOUS_DAYS back is still unclear, one more day rolls to next year
    edge = date.fromordinal(PUB.toordinal() - dates.AMBIGUOUS_DAYS)
    assert dates.resolve_dates([dm(start_month=edge.month, start_day=edge.day)], PUB) == []
    before = date.fromordinal(edge.toordinal() - 1)
    (s,) = dates.resolve_dates([dm(start_month=before.month, start_day=before.day)], PUB)
    assert s.starts_on.year == 2027


def test_no_publish_date_and_no_year_means_no_range():
    assert dates.resolve_dates([dm(start_month=12, start_day=24)], None) == []
    (s,) = dates.resolve_dates([dm(start_year=2026, start_month=12, start_day=24)], None)
    assert s.starts_on == date(2026, 12, 24) and not s.year_assumed


def test_feb_29_without_a_leap_year_is_dropped():
    assert dates.resolve_dates([dm(start_month=2, start_day=29)], date(2026, 1, 5)) == []


def test_feb_29_announced_before_a_leap_year_resolves_to_it():
    (s,) = dates.resolve_dates([dm(start_month=2, start_day=29)], date(2027, 12, 1))
    assert s.starts_on == date(2028, 2, 29)


def test_range_across_new_year_puts_the_start_in_the_previous_year():
    pub = date(2026, 12, 1)
    (s,) = dates.resolve_dates(
        [dm(start_month=12, start_day=20, end_month=1, end_day=6)], pub)
    # the end is the first 6 Jan on/after publish (2027); the start precedes it
    assert (s.starts_on, s.ends_on) == (date(2026, 12, 20), date(2027, 1, 6))


def test_explicit_start_year_pushes_the_end_into_the_next_year():
    (s,) = dates.resolve_dates(
        [dm(start_year=2026, start_month=12, start_day=20, end_month=1, end_day=6)], PUB)
    assert s.ends_on == date(2027, 1, 6) and not s.year_assumed


def test_explicit_end_year_pulls_the_start_back():
    (s,) = dates.resolve_dates(
        [dm(end_year=2027, start_month=12, start_day=20, end_month=1, end_day=6)], PUB)
    assert s.starts_on == date(2026, 12, 20)


@pytest.mark.parametrize("raw", [
    dict(start_month=13, start_day=1),
    dict(start_month=0, start_day=1),
    dict(start_month=1, start_day=32),
    dict(start_month=None, start_day=5),
    dict(start_month=5, start_day=None),
    dict(start_month=2, start_day=30, start_year=2026),  # no such day
    dict(start_month=5, start_day=1, end_month=6),  # an end month without a day
    dict(start_month=5, start_day=1, end_month=13, end_day=1),
    dict(start_year=2026, start_month=5, start_day=10, end_year=2026, end_month=5, end_day=1),
    dict(start_year=2026, start_month=1, start_day=1, end_year=2027, end_month=12, end_day=31),
])
def test_unusable_ranges_are_dropped(raw):
    assert dates.resolve_dates([dm(**raw)], PUB) == []


def test_out_of_range_explicit_years_are_ignored_like_missing():
    (s,) = dates.resolve_dates([dm(start_year=1850, start_month=12, start_day=24)], PUB)
    assert s.starts_on == date(2026, 12, 24) and s.year_assumed


def test_end_day_alone_means_same_month():
    (s,) = dates.resolve_dates([dm(start_month=12, start_day=10, end_day=14)], PUB)
    assert (s.starts_on, s.ends_on) == (date(2026, 12, 10), date(2026, 12, 14))


def test_times_need_a_start_and_a_sane_order():
    base = dict(start_year=2026, start_month=12, start_day=24)
    (s,) = dates.resolve_dates([dm(**base, start_time="18:00", end_time="22:30")], None)
    assert (s.start_time, s.end_time) == (time(18, 0), time(22, 30))
    (s,) = dates.resolve_dates([dm(**base, end_time="22:30")], None)
    assert s.start_time is None and s.end_time is None  # an end without a start is dropped
    (s,) = dates.resolve_dates([dm(**base, start_time="22:30", end_time="18:00")], None)
    assert s.end_time is None  # same-day end before start
    (s,) = dates.resolve_dates([dm(**base, start_time="bogus")], None)
    assert s.start_time is None


def test_duplicates_collapse_and_labels_are_capped():
    a = dm(start_year=2026, start_month=12, start_day=24, label="x" * 80)
    out = dates.resolve_dates([a, a], None)
    assert len(out) == 1 and len(out[0].label) <= dates.MAX_LABEL


def test_span_key():
    s = dates.Span(date(2026, 1, 2), date(2026, 1, 3))
    assert s.key == "2026-01-02/2026-01-03"


# ---- the owner's date form


@pytest.mark.parametrize("args,field", [
    (("", "", "", "", ""), "start"),
    (("nope", "", "", "", ""), "start"),
    (("2026-12-24", "bad", "", "", ""), "end"),
    (("2026-12-24", "2026-12-23", "", "", ""), "end"),
    (("2026-01-01", "2027-12-31", "", "", ""), "end"),  # beyond MAX_SPAN_DAYS
    (("1999-12-24", "", "", "", ""), "end"),
    (("2026-12-24", "", "25:00", "", ""), "time"),
    (("2026-12-24", "", "", "10:00", ""), "time"),  # end time without start time
    (("2026-12-24", "", "10:00", "9:00", ""), "time"),  # same day, end before start
    (("2026-12-24", "", "10:00", "zz", ""), "time"),
])
def test_parse_form_rejects(args, field):
    with pytest.raises(dates.InvalidDate) as e:
        dates.parse_form(*args)
    assert str(e.value) == field


def test_parse_form_accepts_and_normalises():
    s = dates.parse_form("2026-12-24", "", "18:00", "", "  Christmas \n  Eve  ")
    assert s == dates.Span(date(2026, 12, 24), date(2026, 12, 24), time(18, 0), None,
                           "Christmas Eve", False)
    s = dates.parse_form("2026-12-24", "2026-12-26", "", "", None)
    assert s.ends_on == date(2026, 12, 26) and s.label == ""
    s = dates.parse_form("2026-12-24", "2026-12-25", "18:00", "09:00", "")  # overnight is fine
    assert s.end_time == time(9, 0)
    assert len(dates.parse_form("2026-12-24", "", "", "", "y" * 200).label) == dates.MAX_LABEL


# ---- grouping and text


def test_months_groups_consecutive_rows_by_start_month():
    rows = [{"starts_on": date(2026, 11, 3)}, {"starts_on": date(2026, 11, 30)},
            {"starts_on": date(2026, 12, 1)}, {"starts_on": date(2027, 1, 9)}]
    got = dates.months(rows)
    assert [(m, len(r)) for m, r in got] == [
        (date(2026, 11, 1), 2), (date(2026, 12, 1), 1), (date(2027, 1, 1), 1)]
    assert dates.months([]) == []


def test_describe_all_variants():
    d = date(2026, 12, 24)
    assert dates.describe({"starts_on": d, "ends_on": d}) == "2026-12-24"
    assert dates.describe({"starts_on": d, "ends_on": date(2026, 12, 26)}) == \
        "2026-12-24 to 2026-12-26"
    full = {"starts_on": d, "ends_on": d, "start_time": time(18, 0), "end_time": time(22, 0),
            "year_assumed": True, "label": "Market"}
    assert dates.describe(full, assumed="year guessed") == \
        "2026-12-24, 18:00-22:00 (year guessed): Market"
    assert dates.describe({**full, "end_time": None, "year_assumed": False, "label": ""}) == \
        "2026-12-24, 18:00"


def test_entry_dates_text_joins_and_limits():
    rows = [{"starts_on": date(2026, 12, i), "ends_on": date(2026, 12, i)} for i in range(1, 10)]
    text = dates.entry_dates_text(rows, limit=3)
    assert text == "2026-12-01; 2026-12-02; 2026-12-03"
    assert dates.entry_dates_text([]) == ""


class _S:
    def __init__(self, tz):
        self.timezone = tz


def test_today_for_uses_the_owner_time_zone():
    now = datetime(2026, 12, 24, 23, 30, tzinfo=UTC)
    assert dates.today_for(_S("UTC"), now) == date(2026, 12, 24)
    assert dates.today_for(_S("Pacific/Auckland"), now) == date(2026, 12, 25)
    assert dates.today_for(_S("America/Los_Angeles"), now) == date(2026, 12, 24)


def test_today_for_unknown_zone_falls_back_to_server_date():
    assert dates.today_for(_S("Not/AZone")) == date.today()
