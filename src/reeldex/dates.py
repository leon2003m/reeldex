"""Dates of an entry (table entry_dates, migration 0022): resolving what extraction found, storing
it, the owner's edits, and the reads behind the entry page, the "what is on" page and Ask.

Every function takes the owner's id and filters on it; nothing here reads across users.

Extraction never invents dates. The model reports day and month as the video gives them, and the
year only when the video states one (knowledge.DateModel). `resolve_dates` fills a missing year
from the source's publish date, and only when that is unambiguous (see `_resolve_year`); the row is
then flagged `year_assumed`. Without a publish date, a range with no year is dropped.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import TYPE_CHECKING

from .db import new_id
from .knowledge import DateModel

if TYPE_CHECKING:
    import psycopg

MAX_SPAN_DAYS = 400  # longer than this is not an event but a misreading
AMBIGUOUS_DAYS = 60  # an unstated-year date this far back from the publish date is unclear
MAX_LABEL = 80
MAX_PER_ENTRY = 24  # the owner's cap for ranges on one entry (extraction adds at most 12)
PAST_SHOWN = 30


@dataclass(frozen=True)
class Span:
    starts_on: date
    ends_on: date
    start_time: time | None = None
    end_time: time | None = None
    label: str = ""
    year_assumed: bool = False

    @property
    def key(self) -> str:
        return f"{self.starts_on.isoformat()}/{self.ends_on.isoformat()}"


# ---- resolving what the model found ------------------------------------------------------------


def parse_time(v) -> time | None:
    """'18:30', '18.30', '9:00' -> time; anything else (including '24:00') -> None."""
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})(?::\d{2})?\s*(?:Uhr)?\s*", str(v or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    return time(h, mi) if h < 24 and mi < 60 else None


def parse_date(v) -> date | None:
    """'2026-12-24' -> date, else None."""
    try:
        return date.fromisoformat(str(v or "").strip())
    except ValueError:
        return None


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _resolve_year(m: int, d: int, published: date) -> int | None:
    """The year of a day and month the video gave without a year: the first occurrence on or
    after the publish date (a video announces what is coming). Unclear, so None, when that day
    fell within the AMBIGUOUS_DAYS before the publish date: it is then either a recent past event
    or ten months away, and nothing in the video says which."""
    this = _mk(published.year, m, d)
    if this is None:  # 29 February in a year without one: the next one, if next year has it
        return published.year + 1 if _mk(published.year + 1, m, d) else None
    if this >= published:
        return published.year
    if (published - this).days <= AMBIGUOUS_DAYS:
        return None
    return published.year + 1


def _resolve_one(raw: DateModel, published: date | None) -> Span | None:
    sm, sd = raw.start_month, raw.start_day
    if not sm or not sd or not 1 <= sm <= 12 or not 1 <= sd <= 31:
        return None
    em, ed = raw.end_month, raw.end_day
    if ed and not em:
        em = sm
    if em and not ed:
        return None  # "until December" is not a day
    single = not (em and ed)
    if single:
        em, ed = sm, sd
    if not 1 <= em <= 12 or not 1 <= ed <= 31:
        return None
    sy = raw.start_year if raw.start_year and 2000 <= raw.start_year <= 2100 else None
    ey = raw.end_year if raw.end_year and 2000 <= raw.end_year <= 2100 else None
    if single and sy:
        ey = sy
    assumed = False
    if sy and ey:
        pass
    elif sy:  # the end follows the start
        ey = sy if (em, ed) >= (sm, sd) else sy + 1
    elif ey:  # the start precedes the end
        sy = ey if (sm, sd) <= (em, ed) else ey - 1
    else:
        if published is None:
            return None  # no year in the video and no publish date: never guess
        ey = _resolve_year(em, ed, published)
        if ey is None:
            return None
        sy = ey if (sm, sd) <= (em, ed) else ey - 1
        assumed = True
    start, end = _mk(sy, sm, sd), _mk(ey, em, ed)
    if start is None or end is None or end < start or (end - start).days > MAX_SPAN_DAYS:
        return None
    st, et = parse_time(raw.start_time), parse_time(raw.end_time)
    if st is None:
        et = None
    if et is not None and start == end and et < st:
        et = None
    return Span(start, end, st, et, raw.label[:MAX_LABEL], assumed)


def resolve_dates(raw: list[DateModel], published: date | None) -> list[Span]:
    """The usable, deduplicated ranges of one extracted entry."""
    out: dict[str, Span] = {}
    for r in raw:
        s = _resolve_one(r, published)
        if s is not None:
            out.setdefault(s.key, s)
    return list(out.values())


# ---- storing extraction results ----------------------------------------------------------------


def sync_extracted(conn: psycopg.Connection, user_id: uuid.UUID, entry_id: uuid.UUID,
                   source_id: uuid.UUID, spans: list[Span]) -> None:
    """Apply what one run of a source extracted for an entry; safe to repeat (Re-index).

    A range already on the entry (same extracted days: from this or another source, still shown,
    edited by the owner or removed by the owner) is not added again. One the owner edited or
    removed is never touched; one still as extracted is refreshed (label, times) in place, keeping
    its id. Ranges this source stored earlier, still unedited, that this run no longer finds are
    deleted. Nothing the owner made is ever deleted here."""
    rows = conn.execute(
        "SELECT id, extracted_key, origin, source_id, dismissed_at, label, start_time, end_time, "
        "year_assumed FROM entry_dates WHERE entry_id = %s AND user_id = %s FOR UPDATE",
        (entry_id, user_id)).fetchall()  # fmt: skip
    by_key = {r["extracted_key"]: r for r in rows if r["extracted_key"]}
    mine = {s.key for s in spans}
    for s in spans:
        r = by_key.get(s.key)
        if r is None:
            conn.execute(
                "INSERT INTO entry_dates (id, entry_id, user_id, starts_on, ends_on, start_time, "
                "end_time, label, year_assumed, origin, source_id, extracted_key) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'extracted', %s, %s)",
                (new_id(), entry_id, user_id, s.starts_on, s.ends_on, s.start_time, s.end_time,
                 s.label, s.year_assumed, source_id, s.key))  # fmt: skip
        elif (r["origin"] == "extracted" and r["dismissed_at"] is None
              and r["source_id"] == source_id
              and (r["label"], r["start_time"], r["end_time"], r["year_assumed"])
              != (s.label, s.start_time, s.end_time, s.year_assumed)):
            conn.execute(
                "UPDATE entry_dates SET label = %s, start_time = %s, end_time = %s, "
                "year_assumed = %s WHERE id = %s",
                (s.label, s.start_time, s.end_time, s.year_assumed, r["id"]))  # fmt: skip
    stale = [r["id"] for r in rows
             if r["origin"] == "extracted" and r["dismissed_at"] is None
             and r["source_id"] == source_id and r["extracted_key"] not in mine]
    if stale:
        conn.execute("DELETE FROM entry_dates WHERE id = ANY(%s)", (stale,))


def drop_unedited(conn: psycopg.Connection, source_id: uuid.UUID,
                  keep_entries: list[uuid.UUID]) -> None:
    """A source no longer yields anything for these entries: their unedited ranges from it go."""
    conn.execute(
        "DELETE FROM entry_dates WHERE source_id = %s AND origin = 'extracted' "
        "AND dismissed_at IS NULL AND NOT (entry_id = ANY(%s))", (source_id, keep_entries))


# ---- the owner's edits -------------------------------------------------------------------------


class InvalidDate(ValueError):
    pass


def parse_form(start, end, start_time, end_time, label) -> Span:
    """A range from the form's values (date inputs give YYYY-MM-DD). An empty end is a single
    day; times are optional (an end time needs a start time). Raises InvalidDate."""
    s = parse_date(start)
    if s is None:
        raise InvalidDate("start")
    e = parse_date(end) if str(end or "").strip() else s
    if e is None or e < s or (e - s).days > MAX_SPAN_DAYS or not 2000 <= s.year <= 2100:
        raise InvalidDate("end")
    st = parse_time(start_time) if str(start_time or "").strip() else None
    et = parse_time(end_time) if str(end_time or "").strip() else None
    given_s, given_e = bool(str(start_time or "").strip()), bool(str(end_time or "").strip())
    if (given_s and st is None) or (given_e and et is None):
        raise InvalidDate("time")
    if et is not None and st is None:
        raise InvalidDate("time")
    if et is not None and s == e and et < st:
        raise InvalidDate("time")
    return Span(s, e, st, et, " ".join(str(label or "").split())[:MAX_LABEL], False)


def add(conn: psycopg.Connection, user_id: uuid.UUID, entry_id: uuid.UUID, s: Span) -> bool:
    """Add the owner's range to their own entry. False: no such entry (or over the cap)."""
    own = conn.execute("SELECT 1 FROM entries WHERE id = %s AND user_id = %s FOR UPDATE",
                       (entry_id, user_id)).fetchone()
    if own is None:
        return False
    n = conn.execute("SELECT count(*) AS n FROM entry_dates WHERE entry_id = %s AND user_id = %s "
                     "AND dismissed_at IS NULL", (entry_id, user_id)).fetchone()["n"]
    if n >= MAX_PER_ENTRY:
        raise InvalidDate("many")
    conn.execute(
        "INSERT INTO entry_dates (id, entry_id, user_id, starts_on, ends_on, start_time, end_time, "
        "label, year_assumed, origin) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false, 'manual')",
        (new_id(), entry_id, user_id, s.starts_on, s.ends_on, s.start_time, s.end_time, s.label))
    return True


def update(conn: psycopg.Connection, user_id: uuid.UUID, entry_id: uuid.UUID,
           date_id: uuid.UUID, s: Span) -> bool:
    """Change a range. It becomes the owner's (origin manual, the year no longer assumed), so a
    re-run of its source leaves it alone."""
    row = conn.execute(
        "UPDATE entry_dates SET starts_on = %s, ends_on = %s, start_time = %s, end_time = %s, "
        "label = %s, year_assumed = false, origin = 'manual', web_url = NULL "
        "WHERE id = %s AND entry_id = %s AND user_id = %s AND dismissed_at IS NULL RETURNING id",
        (s.starts_on, s.ends_on, s.start_time, s.end_time, s.label, date_id, entry_id, user_id),
    ).fetchone()
    return row is not None


def remove(conn: psycopg.Connection, user_id: uuid.UUID, entry_id: uuid.UUID,
           date_id: uuid.UUID) -> bool:
    """Remove a range: it stays as a hidden tombstone (see the migration)."""
    row = conn.execute(
        "UPDATE entry_dates SET dismissed_at = now() WHERE id = %s AND entry_id = %s "
        "AND user_id = %s AND dismissed_at IS NULL RETURNING id",
        (date_id, entry_id, user_id)).fetchone()  # fmt: skip
    return row is not None


# ---- reads (all scoped to the owner, all hide removed ranges) ----------------------------------

COLS = ("d.id, d.entry_id, d.starts_on, d.ends_on, d.start_time, d.end_time, d.label, "
        "d.year_assumed, d.origin, d.web_url, d.updated_at")


def for_entry(conn, uid, entry_id) -> list[dict]:
    return conn.execute(
        f"SELECT {COLS} FROM entry_dates d WHERE d.entry_id = %s AND d.user_id = %s "
        "AND d.dismissed_at IS NULL ORDER BY d.starts_on, d.ends_on, d.id",
        (entry_id, uid)).fetchall()  # noqa: S608


def for_entries(conn, uid, entry_ids: list) -> dict[uuid.UUID, list[dict]]:
    out: dict[uuid.UUID, list[dict]] = {}
    if not entry_ids:
        return out
    for r in conn.execute(
        f"SELECT {COLS} FROM entry_dates d WHERE d.entry_id = ANY(%s) AND d.user_id = %s "
        "AND d.dismissed_at IS NULL ORDER BY d.starts_on, d.ends_on, d.id",
        (list(entry_ids), uid)):  # noqa: S608
        out.setdefault(r["entry_id"], []).append(r)
    return out


def overlapping(conn, uid, first: date, last: date | None, limit: int = 40) -> list[dict]:
    """Ranges that touch [first, last] (last None: open-ended, everything from `first` on),
    soonest first, with the entry's id/type/payload. The owner's entries only."""
    rows = conn.execute(
        f"SELECT {COLS}, e.type, e.payload, e.natural_key FROM entry_dates d "
        "JOIN entries e ON e.id = d.entry_id AND e.user_id = d.user_id "
        "WHERE d.user_id = %s AND d.dismissed_at IS NULL AND d.ends_on >= %s "
        "AND (%s::date IS NULL OR d.starts_on <= %s::date) "
        "ORDER BY d.starts_on, d.ends_on, d.id LIMIT %s",
        (uid, first, last, last, limit)).fetchall()  # noqa: S608
    return rows


def agenda(conn, uid, today: date) -> dict:
    """The "what is on" page: {ongoing, upcoming, past}. Ongoing ends soonest first, upcoming
    starts soonest first, past (ended before today) most recent first, capped."""
    sel = (f"SELECT {COLS}, e.type, e.natural_key, e.payload, "  # noqa: S608
           "(SELECT c.token FROM entry_auto_photos c WHERE c.entry_id = e.id "
           "AND c.user_id = e.user_id AND c.state = 'set') AS _auto, e.cover_image_id AS _cover "
           "FROM entry_dates d JOIN entries e ON e.id = d.entry_id AND e.user_id = d.user_id "
           "WHERE d.user_id = %s AND d.dismissed_at IS NULL AND ")
    out = {}
    for name, cond, n, order, limit in (
        ("ongoing", "d.starts_on <= %s AND d.ends_on >= %s", 2, "d.ends_on, d.starts_on, d.id",
         200),
        ("upcoming", "d.starts_on > %s", 1, "d.starts_on, d.ends_on, d.id", 400),
        ("past", "d.ends_on < %s", 1, "d.ends_on DESC, d.starts_on DESC, d.id", PAST_SHOWN),
    ):
        rows = conn.execute(f"{sel}{cond} ORDER BY {order} LIMIT {limit}",
                            (uid, *([today] * n))).fetchall()
        for r in rows:
            p = dict(r["payload"] or {})
            p["_cover"] = str(r["_cover"]) if r["_cover"] else None
            p["_auto"] = r["_auto"]
            r["payload"] = p
        out[name] = rows
    return out


def months(rows: list[dict]) -> list[tuple[date, list[dict]]]:
    """Group rows (sorted by start) by the month they start in."""
    groups: list[tuple[date, list[dict]]] = []
    for r in rows:
        m = r["starts_on"].replace(day=1)
        if not groups or groups[-1][0] != m:
            groups.append((m, []))
        groups[-1][1].append(r)
    return groups


# ---- calendar views (month grid, week) ---------------------------------------------------------

YEAR_MIN, YEAR_MAX = 2000, 2100
CAL_ROWS_MAX = 4000  # ranges read for one screen (a month holds a few dozen entries, not thousands)
CAL_DAYS_MAX = 100  # the widest window the calendar may ask for (a month grid is at most 42 days)


def parse_month(v) -> date | None:
    """'2026-12' -> 2026-12-01, else None (also outside the supported years)."""
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", str(v or "").strip())
    if not m:
        return None
    d = _mk(int(m.group(1)), int(m.group(2)), 1)
    return d if d is not None and YEAR_MIN <= d.year <= YEAR_MAX else None


def parse_day(v) -> date | None:
    d = parse_date(v)
    return d if d is not None and YEAR_MIN <= d.year <= YEAR_MAX else None


def calendar_rows(conn, uid, first: date, last: date) -> list[dict]:
    """The owner's undismissed ranges touching [first, last], with their entry (type, payload with
    the picture keys `_cover` and `_auto` as photo_url reads them)."""
    rows = conn.execute(
        f"SELECT {COLS}, e.type, e.event_type, e.natural_key, e.payload, "  # noqa: S608
        "(SELECT c.token FROM entry_auto_photos c WHERE c.entry_id = e.id "
        "AND c.user_id = e.user_id AND c.state = 'set') AS _auto, e.cover_image_id AS _cover "
        "FROM entry_dates d JOIN entries e ON e.id = d.entry_id AND e.user_id = d.user_id "
        "WHERE d.user_id = %s AND d.dismissed_at IS NULL AND d.ends_on >= %s AND d.starts_on <= %s "
        "ORDER BY d.starts_on, d.ends_on, d.id LIMIT %s", (uid, first, last, CAL_ROWS_MAX),
    ).fetchall()
    for r in rows:
        p = dict(r["payload"] or {})
        p["_cover"] = str(r["_cover"]) if r["_cover"] else None
        p["_auto"] = r["_auto"]
        r["payload"] = p
    return rows


# ---- text --------------------------------------------------------------------------------------


def describe(r, assumed: str = "year assumed from the video's publish date") -> str:
    """Plain, language-neutral text of a range for the model, the vault and the memory pointer:
    '2026-11-24 to 2026-12-23, 11:00-21:00 (year assumed from the video's publish date): label'."""
    s, e = r["starts_on"], r["ends_on"]
    out = s.isoformat() if s == e else f"{s.isoformat()} to {e.isoformat()}"
    st, et = r.get("start_time"), r.get("end_time")
    if st:
        out += f", {st:%H:%M}" + (f"-{et:%H:%M}" if et else "")
    if r.get("year_assumed"):
        out += f" ({assumed})"
    if r.get("label"):
        out += f": {r['label']}"
    return out


def entry_dates_text(rows: list[dict], limit: int = 6) -> str:
    return "; ".join(describe(r) for r in rows[:limit])


def for_entry_ids(conn, entry_ids: list) -> dict[uuid.UUID, list[dict]]:
    """Ranges per entry for the worker's stages (render, memory), which read without a user
    filter like their other queries; the ids come from the source being processed."""
    out: dict[uuid.UUID, list[dict]] = {}
    if not entry_ids:
        return out
    for r in conn.execute(
        f"SELECT {COLS} FROM entry_dates d WHERE d.entry_id = ANY(%s) AND d.dismissed_at IS NULL "
        "ORDER BY d.starts_on, d.ends_on, d.id", (list(entry_ids),)):  # noqa: S608
        out.setdefault(r["entry_id"], []).append(r)
    return out


def today_for(settings, now: datetime | None = None) -> date:
    """Today in the owner's time zone (settings.timezone)."""
    from zoneinfo import ZoneInfo

    try:
        tz = ZoneInfo(settings.timezone)
    except Exception:  # noqa: BLE001  (unknown zone name: fall back to the server's)
        tz = None
    return (now or datetime.now(tz)).astimezone(tz).date() if tz else date.today()

