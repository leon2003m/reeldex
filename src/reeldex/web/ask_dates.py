"""Date questions for Ask: which days a question is about ("nächstes Wochenende", "im Dezember",
"today"), worked out in code against today's date, because neither full-text nor embedding search
can find "next weekend". The window then selects entries whose date ranges overlap it (see
ask.retrieve); the model gets today's date and the ranges as text and only has to read them.

Pure functions, German and English, no I/O.
"""

import re
from dataclasses import dataclass
from datetime import date, timedelta

MONTHS = {
    "januar": 1, "january": 1, "februar": 2, "february": 2, "märz": 3, "maerz": 3, "march": 3,
    "april": 4, "mai": 5, "juni": 6, "june": 6, "juli": 7, "july": 7, "august": 8,
    "september": 9, "oktober": 10, "october": 10, "november": 11, "dezember": 12,
    "december": 12,
}  # fmt: skip

# Words that say "when" without naming days: the question is about dates, open-ended from today.
WHEN_WORDS = re.compile(
    r"\b(wann|when|offen|geöffnet|geoeffnet|open|opens|opening|öffnungszeit\w*|termin\w*|"
    r"stattfinden|findet statt|läuft|laeuft|was ist los|was los|what'?s on|what is on|"
    r"happening|events?|veranstaltung\w*|bis wann|until when|how long|wie lange)\b", re.I)

# Words that carry a date meaning and nothing about the topic: out of the keyword search.
DATE_WORDS = frozenset(
    "heute morgen übermorgen uebermorgen gestern wochenende woche wochen monat monate nächste "
    "nächstes nächsten naechste naechstes naechsten dieses diese diesen kommende kommenden "
    "kommendes offen geöffnet geoeffnet los läuft laeuft stattfinden termin termine "
    "veranstaltung veranstaltungen today tomorrow tonight weekend week month next this coming "
    "open opens opening happening events event when until".split()
    + list(MONTHS)
)


@dataclass(frozen=True)
class Window:
    first: date
    last: date | None  # None: open-ended (everything from `first` on)
    named: bool  # the question names days (else it only asks "when")

    def describe(self) -> str:
        if self.last is None:
            return f"from {self.first.isoformat()} on"
        if self.last == self.first:
            return self.first.isoformat()
        return f"{self.first.isoformat()} to {self.last.isoformat()}"


def _norm(q: str) -> str:
    return " ".join(q.lower().split())


def _weekend(today: date, following: bool) -> tuple[date, date]:
    """Saturday and Sunday of the coming weekend (today's, while it is on). `following`: a
    question that says "next" on a Saturday or Sunday means the one after this."""
    if today.weekday() == 6:  # Sunday: this weekend is today only
        sat = today - timedelta(days=1)
    else:
        sat = today + timedelta(days=(5 - today.weekday()) % 7)
    if following and today.weekday() >= 5:
        sat += timedelta(days=7)
    return max(sat, today), sat + timedelta(days=1)


def _month_end(year: int, month: int) -> date:
    return date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)


def _month_window(month: int, today: date) -> tuple[date, date]:
    """The month's days: this year's, or next year's when it is already over; today on for the
    current month."""
    year = today.year if month >= today.month else today.year + 1
    first = date(year, month, 1)
    if (year, month) == (today.year, today.month):
        first = today
    return first, _month_end(year, month)


def _explicit_date(q: str, today: date) -> date | None:
    """2026-12-24, 24.12., 24.12.2026, "24. dezember", "24 december 2026"."""
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", q)
    if m:
        day, month, year = int(m[3]), int(m[2]), int(m[1])
    else:
        m = re.search(r"\b(\d{1,2})\.\s?(\d{1,2})\.(?:\s?(\d{4}))?(?!\d)", q)
        if m:
            day, month, year = int(m[1]), int(m[2]), int(m[3]) if m[3] else None
        else:
            names = "|".join(sorted(MONTHS, key=len, reverse=True))
            m = re.search(rf"\b(\d{{1,2}})\.?\s+({names})\b(?:\s+(\d{{4}}))?", q)
            if not m:
                return None
            day, month, year = int(m[1]), MONTHS[m[2]], int(m[3]) if m[3] else None
    try:
        if year:
            return date(year, month, day)
        d = date(today.year, month, day)
        return d if d >= today - timedelta(days=30) else date(today.year + 1, month, day)
    except ValueError:
        return None


_NAMES = "|".join(sorted(MONTHS, key=len, reverse=True))
_TO = r"(?:\s*[-–—]\s*|\s+(?:bis(?:\s+zum)?|zum|to|until|till|through|thru)\s+)"


def _endpoint(n: int) -> str:
    """One end of a range, as alternatives (group names end in `n`): ISO date, 24.12.[2026],
    "24. dezember [2026]", "december 24[, 2026]", a whole month ("dezember [2026]") or a bare day
    ("24", "24.", "24th": the month comes from the other end)."""
    return (
        rf"\b(?:(?P<iy{n}>\d{{4}})-(?P<im{n}>\d{{2}})-(?P<id{n}>\d{{2}})"
        rf"|(?P<dd{n}>\d{{1,2}})\.\s?(?P<dm{n}>\d{{1,2}})\.(?:\s?(?P<dy{n}>\d{{4}}))?(?!\d)"
        rf"|(?P<nd{n}>\d{{1,2}})\.?\s*(?P<nm{n}>{_NAMES})\b(?:\s+(?P<ny{n}>\d{{4}}))?"
        rf"|(?P<en{n}>{_NAMES})\s+(?P<ed{n}>\d{{1,2}})(?:st|nd|rd|th)?\b"
        rf"(?:\s*,?\s+(?P<ey{n}>\d{{4}}))?"
        rf"|(?P<mn{n}>{_NAMES})\b(?:\s+(?P<my{n}>\d{{4}}))?"
        rf"|(?P<bd{n}>\d{{1,2}})(?:st|nd|rd|th|\.)?(?!\d))"
    )


_RANGE = re.compile(_endpoint(1) + _TO + _endpoint(2))


def _read(g: dict, n: int) -> tuple[str, int | None, int | None, int | None] | None:
    """(kind, day, month, year) of endpoint n; kind "day", "month" or "bare" (day only)."""
    def num(k):
        v = g.get(f"{k}{n}")
        return int(v) if v else None
    if g[f"iy{n}"]:
        return "day", num("id"), num("im"), num("iy")
    if g[f"dd{n}"]:
        return "day", num("dd"), num("dm"), num("dy")
    if g[f"nd{n}"]:
        return "day", num("nd"), MONTHS[g[f"nm{n}"]], num("ny")
    if g[f"en{n}"]:
        return "day", num("ed"), MONTHS[g[f"en{n}"]], num("ey")
    if g[f"mn{n}"]:
        return "month", None, MONTHS[g[f"mn{n}"]], num("my")
    if g[f"bd{n}"]:
        return "bare", num("bd"), None, None
    return None


def _month_span(m1, y1, m2, y2, today: date) -> tuple[date, date]:
    if y1 is None and y2 is None:
        y1 = today.year
        y2 = y1 + (m2 < m1)
        if (y2, m2) < (today.year, today.month):  # already over: the next one
            y1, y2 = y1 + 1, y2 + 1
    elif y1 is None:
        y1 = y2 - (m2 < m1)
    elif y2 is None:
        y2 = y1 + (m2 < m1)
    first = date(y1, m1, 1)
    if first < today <= _month_end(y2, m2):
        first = today
    return first, _month_end(y2, m2)


def _day_span(e1, e2, today: date) -> tuple[date, date] | None:
    _, d1, m1, y1 = e1
    _, d2, m2, y2 = e2
    shared = e1[0] == "bare" or e2[0] == "bare"  # "20. bis 24. Dezember": one month for both
    if e1[0] == "bare":
        m1, y1 = m2, y2
    if e2[0] == "bare":
        m2, y2 = m1, y1
    if m1 is None or m2 is None:
        return None
    try:
        if y1 is not None:
            first = date(y1, m1, d1)
        elif y2 is not None:
            first = date(y2, m1, d1)
            if first > date(y2, m2, d2):  # "28. Dezember bis 3. Januar 2027"
                first = date(y2 - 1, m1, d1)
        else:
            first = _start_year(m1, d1, None, today)
            if first is None:
                return None
        year2 = y2 if y2 is not None else first.year
        last = date(year2, m2, d2)
        if last < first and y2 is None and not shared:  # "28. Dezember bis 3. Januar"
            last = date(year2 + 1, m2, d2)
    except ValueError:
        return None
    return (first, last) if first <= last else None


def _start_year(month: int, day: int, year: int | None, today: date) -> date | None:
    try:
        if year:
            return date(year, month, day)
        d = date(today.year, month, day)
        return d if d >= today - timedelta(days=30) else date(today.year + 1, month, day)
    except ValueError:
        return None


def _range(q: str, today: date) -> tuple[date, date] | None:
    """"vom 20. bis 24. Dezember", "20.-24.12.", "20.12. bis 24.12.", "December 20 to 24",
    "vom 28. Dezember bis 3. Januar", "Januar bis März 2027": a span of days or of whole months.
    The year is read from either end; an end before the start rolls into the next year."""
    for m in _RANGE.finditer(q):
        g = m.groupdict()
        e1, e2 = _read(g, 1), _read(g, 2)
        if not e1 or not e2:
            continue
        try:
            if e1[0] == "month" and e2[0] == "month":
                return _month_span(e1[2], e1[3], e2[2], e2[3], today)
            if "month" in (e1[0], e2[0]) or (e1[0] == e2[0] == "bare"):
                continue
            span = _day_span(e1, e2, today)
        except ValueError:
            continue
        if span:
            return span
    return None


def parse(question: str, today: date) -> Window | None:
    """The days a question is about, or an open-ended window when it only asks "when", or None
    when it has nothing to do with dates."""
    q = _norm(question)
    span = _range(q, today)
    if span:
        return Window(span[0], span[1], True)
    one = _explicit_date(q, today)
    if one:
        return Window(one, one, True)
    if re.search(r"\b(übermorgen|uebermorgen)\b|day after tomorrow", q):
        d = today + timedelta(days=2)
        return Window(d, d, True)
    # German "Morgen" is also the morning: "heute morgen", "am Morgen", "jeden Morgen"
    if re.search(r"(?<!heute )(?<!gestern )(?<!am )(?<!jeden )(?<!jeder )(?<!diesen )"
                 r"(?<!diesem )(?<!vorgestern )\b(morgen|tomorrow)\b", q):
        d = today + timedelta(days=1)
        return Window(d, d, True)
    if re.search(r"\b(heute|today|tonight)\b", q):
        return Window(today, today, True)
    if re.search(r"\bwochenende\w*|\bweekend\b", q):
        following = bool(re.search(r"\b(nächst\w*|naechst\w*|next|following)\b", q))
        a, b = _weekend(today, following)
        return Window(a, b, True)
    if re.search(r"\b(diese|kommende)\s+woche\b|\b(this|coming) week\b", q):
        return Window(today, today + timedelta(days=6 - today.weekday()), True)
    if re.search(r"\b(nächste|naechste)\s+woche\b|\bnext week\b", q):
        mon = today + timedelta(days=7 - today.weekday())
        return Window(mon, mon + timedelta(days=6), True)
    if re.search(r"\b(diesen|laufenden)\s+monat\b|\bthis month\b", q):
        return Window(*_month_window(today.month, today), True)
    if re.search(r"\b(nächsten|naechsten|kommenden)\s+monat\b|\bnext month\b", q):
        month = today.month % 12 + 1
        year = today.year + (today.month == 12)
        return Window(date(year, month, 1), _month_end(year, month), True)
    for word, month in MONTHS.items():
        m = re.search(rf"\b{word}\b(?:\s+(\d{{4}})\b)?", q)
        if m:
            if m[1]:
                year = int(m[1])
                first = date(year, month, 1)
                if (year, month) == (today.year, today.month):
                    first = today
                return Window(first, _month_end(year, month), True)
            return Window(*_month_window(month, today), True)
    if re.search(r"\bin may\b", q):  # "may" alone is the English verb
        return Window(*_month_window(5, today), True)
    if WHEN_WORDS.search(q):
        return Window(today, None, False)
    return None
