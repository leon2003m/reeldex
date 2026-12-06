"""Calendar out: each person's own entry dates as a read-only CalDAV calendar.

Radicale (own container, no database access) serves a folder tree that this module keeps in step
with `entry_dates`: <calendar_dir>/collection-root/<username>/reeldex/<date id>.ics, one VEVENT per
file. `sync` is a full, idempotent reconcile and never raises: an outage or one broken person must
not stop the others, nor the worker.

The output is byte-stable (DTSTAMP comes from the row, never from "now") and a file is only
rewritten when its bytes differ, because a rewrite changes the etag and makes every client resync.
Only a person's own, not dismissed dates are ever rendered; the owner's private notes are not
part of the feed.
"""

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event

from .config import Settings
from .logging_setup import log

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"^rx[a-z2-7]{12}$")  # as the CHECK on calendar_accounts.username
CALENDAR_NAME = "reeldex"
LOCK_WAIT_S = 10.0
PROPS = {  # what Radicale keeps in .Radicale.props for a calendar collection
    "tag": "VCALENDAR",
    "D:displayname": CALENDAR_NAME,
    "C:supported-calendar-component-set": "VEVENT",
}
PRODID = "-//reeldex//calendar//EN"
TEXT = {  # the feed is read in the person's calendar app, in the person's language
    "en": {
        "hours": "Hours: {}",
        "year": "The video gave no year; it was taken from the video's publish date.",
    },
    "de": {
        "hours": "Öffnungszeiten: {}",
        "year": "Das Video nennt kein Jahr; es stammt aus dem Veröffentlichungsdatum.",
    },
}


def _title(row: dict) -> str:
    from .web.app import entry_title  # lazy: the web module is heavy, the worker rarely needs it

    return entry_title(row)


def _place(payload: dict) -> str:
    return ", ".join(str(payload[k]).strip() for k in ("address", "city")
                     if str(payload.get(k) or "").strip())  # fmt: skip


def _hours(row: dict) -> str:
    st, et = row["start_time"], row["end_time"]
    if st is None:
        return ""
    return f"{st:%H:%M}-{et:%H:%M}" if et is not None else f"{st:%H:%M}"


def render(row: dict, settings: Settings) -> bytes:
    """One date range of an entry as a complete .ics file (one VEVENT)."""
    payload = row.get("payload") or {}
    text = TEXT.get(row.get("language") or "", TEXT["en"])
    title = _title(row)
    label = (row["label"] or "").strip()
    start, end = row["starts_on"], row["ends_on"]
    single_day = start == end
    ev = Event()
    ev.add("uid", f"{row['id']}@reeldex")
    stamp = row["updated_at"].astimezone(UTC).replace(microsecond=0)
    ev.add("dtstamp", stamp)
    ev.add("last-modified", stamp)
    ev.add("summary", f"{title} - {label}" if label else title)
    desc: list[str] = []
    if label:
        desc.append(label)
    timed = single_day and row["start_time"] is not None
    if timed:
        tz = ZoneInfo(settings.timezone)
        ev.add("dtstart", datetime.combine(start, row["start_time"], tzinfo=tz))
        if row["end_time"] is not None:
            ev.add("dtend", datetime.combine(end, row["end_time"], tzinfo=tz))
    else:
        ev.add("dtstart", start)
        ev.add("dtend", end + timedelta(days=1))  # exclusive: the last day is included
        if _hours(row):  # opening hours of a long event, not a six-week appointment
            desc.append(text["hours"].format(_hours(row)))
    if row["year_assumed"]:
        desc.append(text["year"])
    place = _place(payload) if row.get("type") == "place" else ""
    if place:
        ev.add("location", place)
    base = (settings.public_base_url or "").strip()
    if base:
        link = f"{base.rstrip('/')}/entries/{row['entry_id']}"
        ev.add("url", link)
        desc.append(link)
    if desc:
        ev.add("description", "\n".join(desc))
    ev.add("transp", "TRANSPARENT")  # a market running for weeks must not block the calendar
    cal = Calendar()
    cal.add("prodid", PRODID)
    cal.add("version", "2.0")
    cal.add_component(ev)
    if timed:
        cal.add_missing_timezones()
    return cal.to_ical()


def _rows(conn: psycopg.Connection, user_id: uuid.UUID) -> list[dict]:
    cur = conn.execute(
        "SELECT d.id, d.entry_id, d.starts_on, d.ends_on, d.start_time, d.end_time, d.label, "
        "d.year_assumed, d.updated_at, e.type, e.natural_key, e.payload, u.language "
        "FROM entry_dates d JOIN entries e ON e.id = d.entry_id AND e.user_id = d.user_id "
        "JOIN users u ON u.id = d.user_id "
        "WHERE d.user_id = %s AND d.dismissed_at IS NULL ORDER BY d.id",
        (user_id,),
    )
    return cur.fetchall()


def desired(conn: psycopg.Connection, settings: Settings, user_id: uuid.UUID) -> dict[str, bytes]:
    """File name -> content for one person."""
    return {f"{r['id']}.ics": render(r, settings) for r in _rows(conn, user_id)}


# ---- the folder tree ---------------------------------------------------------------------------


def _real_dir(p: Path) -> bool:
    return p.is_dir() and not p.is_symlink()


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)  # replaces a symlink itself, never writes through it
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _same(path: Path, data: bytes) -> bool:
    try:
        if path.is_symlink():
            return False
        return path.read_bytes() == data
    except OSError:
        return False


def _mkdir(p: Path) -> bool:
    if p.is_symlink() or (p.exists() and not p.is_dir()):
        return False
    p.mkdir(mode=0o750, exist_ok=True)
    return True


def _apply(root: Path, username: str, files: dict[str, bytes]) -> tuple[int, int]:
    """Make <root>/<username>/reeldex hold exactly `files`; returns (written, deleted)."""
    if not USERNAME_RE.fullmatch(username):
        raise ValueError("refusing a username that is not a generated one")
    principal = root / username
    cal = principal / CALENDAR_NAME
    if not (_mkdir(principal) and _mkdir(cal)):
        raise OSError(f"not a plain folder: {principal}")
    props = json.dumps(PROPS, sort_keys=True).encode()
    if not _same(cal / ".Radicale.props", props):
        _write_atomic(cal / ".Radicale.props", props)
    written = deleted = 0
    for name, data in files.items():
        if not _same(cal / name, data):
            _write_atomic(cal / name, data)
            written += 1
    with os.scandir(cal) as it:
        stale = [e.name for e in it if e.name.endswith(".ics") and e.name not in files]
    for name in stale:
        (cal / name).unlink()
        deleted += 1
    return written, deleted


def _remove_gone(root: Path, keep: set[str]) -> int:
    """Remove generated-looking folders of people without an account; nothing else."""
    removed = 0
    with os.scandir(root) as it:
        gone = [e for e in it if USERNAME_RE.fullmatch(e.name) and e.name not in keep]
    for e in gone:
        try:
            if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                os.unlink(e.path)  # the link or file itself, never what it points to
            else:
                shutil.rmtree(e.path)
            removed += 1
        except OSError as exc:
            log(logger, logging.WARNING, "calendar folder not removed", error=str(exc)[:200])
    return removed


@contextlib.contextmanager
def _locked(calendar_dir: Path):
    """Radicale's rule for outside writers: an exclusive flock on .Radicale.lock."""
    fd = os.open(calendar_dir / ".Radicale.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("calendar storage is locked") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def sync(conn: psycopg.Connection, settings: Settings) -> dict:
    """Reconcile the calendar folders with the database. Never raises."""
    out = {"people": 0, "written": 0, "deleted": 0, "folders_removed": 0, "failed": 0}
    calendar_dir = Path(settings.calendar_dir)
    try:
        if not calendar_dir.is_dir():
            return out
        conn.rollback()  # fresh snapshot, and no transaction held open while we work
        accounts = [(r["user_id"], r["username"]) for r in conn.execute(
            "SELECT user_id, username FROM calendar_accounts").fetchall()]
        root = calendar_dir / "collection-root"
        if not accounts and not root.is_dir():
            return out
        plan: dict[str, dict[str, bytes]] = {}
        for user_id, username in accounts:
            try:
                if not USERNAME_RE.fullmatch(username):
                    raise ValueError("not a generated username")
                plan[username] = desired(conn, settings, user_id)
            except Exception as e:  # noqa: BLE001 - one person must not stop the others
                out["failed"] += 1
                log(logger, logging.WARNING, "calendar render failed", user=username,
                    error=f"{type(e).__name__}: {e}"[:300])
        conn.rollback()
        with _locked(calendar_dir):
            if not _mkdir(root):
                raise OSError("collection-root is not a plain folder")
            for username, files in plan.items():
                try:
                    w, d = _apply(root, username, files)
                    out["written"] += w
                    out["deleted"] += d
                except Exception as e:  # noqa: BLE001
                    out["failed"] += 1
                    log(logger, logging.WARNING, "calendar write failed", user=username,
                        error=f"{type(e).__name__}: {e}"[:300])
            out["folders_removed"] = _remove_gone(root, {u for _, u in accounts})
        out["people"] = len(plan)
    except Exception as e:  # noqa: BLE001 - the calendar is a side service, never fatal
        out["failed"] += 1
        with contextlib.suppress(Exception):
            conn.rollback()
        log(logger, logging.WARNING, "calendar sync failed", error=f"{type(e).__name__}: {e}"[:300])
    if out["written"] or out["deleted"] or out["folders_removed"]:
        log(logger, logging.INFO, "calendar synced", **out)
    return out
