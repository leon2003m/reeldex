"""Calendar out: rendering of entry dates as .ics, the reconcile of the Radicale folder tree,
owner isolation, removal of people, and the worker tick."""

import json
import logging
import os
import uuid
from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest
from icalendar import Calendar
from psycopg.types.json import Jsonb

from reeldex import calfeed, worker
from reeldex.db import new_id

pytestmark = pytest.mark.portable

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def user(conn, name="ann") -> uuid.UUID:
    uid = new_id()
    conn.execute("INSERT INTO users (id, name) VALUES (%s, %s)", (uid, name))
    conn.commit()
    return uid


def account(conn, uid, username) -> None:
    conn.execute("INSERT INTO calendar_accounts (user_id, username, token_hash) "
                 "VALUES (%s, %s, 'dummy')", (uid, username))  # fmt: skip
    conn.commit()


def entry(conn, uid, payload=None, type_="place", key="k") -> uuid.UUID:
    eid = new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, %s, %s, %s)", (eid, uid, type_, key, Jsonb(payload or {})))
    conn.commit()
    return eid


def add_date(conn, uid, eid, start, end=None, st=None, et=None, label="", assumed=False):
    did = new_id()
    conn.execute(
        "INSERT INTO entry_dates (id, entry_id, user_id, starts_on, ends_on, start_time, "
        "end_time, label, year_assumed, origin, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'manual', %s)",
        (did, eid, uid, start, end or start, st, et, label, assumed, NOW))  # fmt: skip
    conn.commit()
    return did


def row(**kw) -> dict:
    base = dict(id=new_id(), entry_id=new_id(), starts_on=date(2026, 11, 9),
                ends_on=date(2026, 11, 9), start_time=None, end_time=None, label="",
                year_assumed=False, updated_at=NOW, type="place", natural_key="nk",
                payload={"name": "Markt"})  # fmt: skip
    base.update(kw)
    return base


def parse(data: bytes):
    [ev] = Calendar.from_ical(data).walk("VEVENT")
    return ev


def cal_dir(settings, tmp_path) -> Path:
    d = tmp_path / "collections"
    d.mkdir(exist_ok=True)
    settings.calendar_dir = d
    return d


def folder(settings, username) -> Path:
    return Path(settings.calendar_dir) / "collection-root" / username / "reeldex"


def ics_files(settings, username) -> set[str]:
    p = folder(settings, username)
    return {f.name for f in p.glob("*.ics")} if p.is_dir() else set()


A = "rxaaaaaaaaaaaa"
B = "rxbbbbbbbbbbbb"


# ---- rendering ---------------------------------------------------------------------------------


def test_multi_day_all_day_has_an_exclusive_end(settings):
    ev = parse(calfeed.render(row(starts_on=date(2026, 11, 9), ends_on=date(2026, 12, 23)),
                              settings))
    assert ev["DTSTART"].dt == date(2026, 11, 9)
    assert ev["DTEND"].dt == date(2026, 12, 24)
    assert not isinstance(ev["DTSTART"].dt, datetime)
    assert str(ev["SUMMARY"]) == "Markt"


def test_single_day_with_time_is_a_timed_event_in_the_app_timezone(settings):
    data = calfeed.render(row(start_time=time(18, 30), end_time=time(21, 0)), settings)
    ev = parse(data)
    assert ev["DTSTART"].dt.replace(tzinfo=None) == datetime(2026, 11, 9, 18, 30)
    assert str(ev["DTSTART"].dt.tzinfo) == "Europe/Berlin"
    assert ev["DTEND"].dt.replace(tzinfo=None) == datetime(2026, 11, 9, 21, 0)
    assert b"TZID=Europe/Berlin" in data and b"BEGIN:VTIMEZONE" in data


def test_single_day_without_end_time_has_no_dtend(settings):
    ev = parse(calfeed.render(row(start_time=time(18, 30)), settings))
    assert "DTEND" not in ev


def test_multi_day_with_times_stays_all_day_and_states_the_hours(settings):
    ev = parse(calfeed.render(row(starts_on=date(2026, 11, 24), ends_on=date(2026, 12, 23),
                                  start_time=time(11, 0), end_time=time(21, 0),
                                  label="Advent"), settings))
    assert ev["DTSTART"].dt == date(2026, 11, 24) and ev["DTEND"].dt == date(2026, 12, 24)
    assert "Hours: 11:00-21:00" in str(ev["DESCRIPTION"])
    assert str(ev["SUMMARY"]) == "Markt - Advent"


def test_year_assumed_hint_location_and_no_private_data(settings):
    settings.public_base_url = ""
    r = row(year_assumed=True, payload={"name": "Markt", "address": "Platz 1", "city": "Köln",
                                        "note": "geheim", "summary": "sum"})
    data = calfeed.render(r, settings)
    ev = parse(data)
    assert str(ev["LOCATION"]) == "Platz 1, Köln"
    assert "publish date" in str(ev["DESCRIPTION"])
    assert "URL" not in ev and b"geheim" not in data and b"http" not in data


def test_link_only_with_a_configured_base_url(settings):
    settings.public_base_url = "https://rx.example/"
    r = row()
    ev = parse(calfeed.render(r, settings))
    assert str(ev["URL"]) == f"https://rx.example/entries/{r['entry_id']}"


def test_special_and_long_text_survive_a_round_trip(settings):
    title = 'Weihnachtsmarkt "Zum Bär"; Glühwein, Äpfel\\n & more ' + "x" * 200
    label = "Sa, 11:00; So\nzweite Zeile, \\ backslash " + "y" * 150
    ev = parse(calfeed.render(row(payload={"name": title}, label=label), settings))
    assert str(ev["SUMMARY"]) == f"{title} - {label}"
    assert str(ev["DESCRIPTION"]).startswith(label)


def test_untitled_entry_falls_back(settings):
    ev = parse(calfeed.render(row(payload={}, natural_key="nk-1"), settings))
    assert str(ev["SUMMARY"]) == "nk-1"


def test_render_is_byte_stable(settings):
    r = row(start_time=time(10, 0), end_time=time(12, 0), label="x")
    assert calfeed.render(r, settings) == calfeed.render(dict(r), settings)
    r2 = row(starts_on=date(2026, 11, 9), ends_on=date(2026, 12, 1), year_assumed=True)
    assert calfeed.render(r2, settings) == calfeed.render(dict(r2), settings)


# ---- reconcile ---------------------------------------------------------------------------------


def test_reconcile_add_change_delete_and_untouched_files_are_not_rewritten(
        conn, settings, tmp_path):
    cal_dir(settings, tmp_path)
    uid = user(conn)
    account(conn, uid, A)
    eid = entry(conn, uid, {"name": "Markt"})
    d1 = add_date(conn, uid, eid, date(2026, 11, 9), date(2026, 12, 23))
    d2 = add_date(conn, uid, eid, date(2026, 12, 31))
    res = calfeed.sync(conn, settings)
    assert res["written"] == 2 and res["failed"] == 0
    assert ics_files(settings, A) == {f"{d1}.ics", f"{d2}.ics"}
    props = json.loads((folder(settings, A) / ".Radicale.props").read_text())
    assert props == {"tag": "VCALENDAR", "D:displayname": "reeldex",
                     "C:supported-calendar-component-set": "VEVENT"}
    p1, p2 = (folder(settings, A) / f"{d}.ics" for d in (d1, d2))
    os.utime(p1, (1_000_000, 1_000_000))
    os.utime(p2, (1_000_000, 1_000_000))
    again = calfeed.sync(conn, settings)
    assert again["written"] == 0 and again["deleted"] == 0
    assert p1.stat().st_mtime == 1_000_000 and p2.stat().st_mtime == 1_000_000

    conn.execute("UPDATE entry_dates SET label = 'neu' WHERE id = %s", (d2,))
    conn.commit()
    res = calfeed.sync(conn, settings)
    assert res["written"] == 1
    assert p1.stat().st_mtime == 1_000_000 and p2.stat().st_mtime != 1_000_000
    assert "neu" in str(parse(p2.read_bytes())["SUMMARY"])

    conn.execute("DELETE FROM entry_dates WHERE id = %s", (d1,))
    conn.commit()
    assert calfeed.sync(conn, settings)["deleted"] == 1
    assert ics_files(settings, A) == {f"{d2}.ics"}
    # the calendar's own bookkeeping and the props file stay
    assert (folder(settings, A) / ".Radicale.props").is_file()


def test_a_dismissed_date_vanishes(conn, settings, tmp_path):
    cal_dir(settings, tmp_path)
    uid = user(conn)
    account(conn, uid, A)
    d = add_date(conn, uid, entry(conn, uid), date(2026, 11, 9))
    calfeed.sync(conn, settings)
    assert ics_files(settings, A) == {f"{d}.ics"}
    conn.execute("UPDATE entry_dates SET dismissed_at = now() WHERE id = %s", (d,))
    conn.commit()
    calfeed.sync(conn, settings)
    assert ics_files(settings, A) == set()


def test_a_person_never_gets_another_persons_dates(conn, settings, tmp_path):
    cal_dir(settings, tmp_path)
    ua, ub = user(conn, "ann"), user(conn, "bob")
    account(conn, ua, A)
    account(conn, ub, B)
    da = add_date(conn, ua, entry(conn, ua, {"name": "Annas Markt"}), date(2026, 11, 9))
    db_ = add_date(conn, ub, entry(conn, ub, {"name": "Bobs Markt"}), date(2026, 11, 10))
    calfeed.sync(conn, settings)
    assert ics_files(settings, A) == {f"{da}.ics"}
    assert ics_files(settings, B) == {f"{db_}.ics"}
    assert b"Bobs" not in (folder(settings, A) / f"{da}.ics").read_bytes()
    for f in (folder(settings, A)).glob("*.ics"):
        assert b"Bobs" not in f.read_bytes()


def test_a_person_without_account_gets_no_calendar(conn, settings, tmp_path):
    cal_dir(settings, tmp_path)
    ua, ub = user(conn, "ann"), user(conn, "bob")
    account(conn, ua, A)
    add_date(conn, ub, entry(conn, ub), date(2026, 11, 9))
    calfeed.sync(conn, settings)
    root = Path(settings.calendar_dir) / "collection-root"
    assert sorted(p.name for p in root.iterdir()) == [A]


def test_removed_account_folder_goes_and_foreign_names_stay(conn, settings, tmp_path):
    d = cal_dir(settings, tmp_path)
    uid = user(conn)
    account(conn, uid, A)
    calfeed.sync(conn, settings)
    root = d / "collection-root"
    for name in (B, "rxbbbbbbbbbbbbb", "RXbbbbbbbbbbbb", "alice", ".hidden", "rx1bbbbbbbbbbb"):
        (root / name).mkdir()
        (root / name / "keep.txt").write_text("x")
    (root / B / "reeldex").mkdir()
    (root / ".Radicale.stuff").write_text("x")
    calfeed.sync(conn, settings)
    assert not (root / B).exists()
    assert (root / A).is_dir()
    for name in ("rxbbbbbbbbbbbbb", "RXbbbbbbbbbbbb", "alice", ".hidden", "rx1bbbbbbbbbbb"):
        assert (root / name / "keep.txt").is_file(), name
    assert (root / ".Radicale.stuff").is_file()
    conn.execute("DELETE FROM users WHERE id = %s", (uid,))  # cascades to the account
    conn.commit()
    calfeed.sync(conn, settings)
    assert not (root / A).exists()


def test_a_bad_username_is_refused(conn, settings, tmp_path):
    d = cal_dir(settings, tmp_path)
    root = d / "collection-root"
    root.mkdir()
    for bad in ("../evil", "alice", "rx" + "a" * 13, "RXaaaaaaaaaaaa", ""):
        with pytest.raises(ValueError):
            calfeed._apply(root, bad, {})
    assert list(root.iterdir()) == []


def test_symlinks_are_never_followed(conn, settings, tmp_path):
    d = cal_dir(settings, tmp_path)
    uid = user(conn)
    account(conn, uid, A)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("x")
    (outside / "x.ics").write_text("x")
    root = d / "collection-root"
    root.mkdir()
    (root / B).symlink_to(outside)  # a gone person's folder that is a link
    (root / A).symlink_to(outside)  # a live person's folder that is a link
    add_date(conn, uid, entry(conn, uid), date(2026, 11, 9))
    res = calfeed.sync(conn, settings)
    assert res["failed"] == 1  # A refused
    assert not (root / B).is_symlink() and not (root / B).exists()
    assert sorted(p.name for p in outside.iterdir()) == ["precious.txt", "x.ics"]
    # a link inside the calendar folder is replaced by a file, never written through
    (root / A).unlink()
    calfeed.sync(conn, settings)
    victim = outside / "victim.ics"
    victim.write_text("keep")
    [f] = folder(settings, A).glob("*.ics")
    f.unlink()
    f.symlink_to(victim)
    calfeed.sync(conn, settings)
    assert victim.read_text() == "keep" and not f.is_symlink()
    # a stale link named *.ics is removed as a link
    stale = folder(settings, A) / "stale.ics"
    stale.symlink_to(victim)
    calfeed.sync(conn, settings)
    assert victim.read_text() == "keep" and not stale.exists()


def test_sync_is_a_noop_when_unconfigured(conn, settings, tmp_path):
    uid = user(conn)
    account(conn, uid, A)
    settings.calendar_dir = tmp_path / "missing"
    res = calfeed.sync(conn, settings)
    assert res["failed"] == 0 and res["written"] == 0
    assert not (tmp_path / "missing").exists()
    # an existing folder and no accounts: nothing is created
    conn.execute("DELETE FROM calendar_accounts")
    conn.commit()
    d = cal_dir(settings, tmp_path)
    calfeed.sync(conn, settings)
    assert list(d.iterdir()) == []


def test_one_broken_person_does_not_stop_the_others(conn, settings, tmp_path, monkeypatch):
    cal_dir(settings, tmp_path)
    ua, ub = user(conn, "ann"), user(conn, "bob")
    account(conn, ua, A)
    account(conn, ub, B)
    add_date(conn, ua, entry(conn, ua), date(2026, 11, 9))
    db_ = add_date(conn, ub, entry(conn, ub), date(2026, 11, 10))
    real = calfeed.desired

    def flaky(c, s, user_id):
        if user_id == ua:
            raise RuntimeError("boom")
        return real(c, s, user_id)

    monkeypatch.setattr(calfeed, "desired", flaky)
    res = calfeed.sync(conn, settings)
    assert res["failed"] == 1
    assert ics_files(settings, B) == {f"{db_}.ics"}


def test_sync_holds_the_radicale_lock_only_while_writing(conn, settings, tmp_path, monkeypatch):
    d = cal_dir(settings, tmp_path)
    uid = user(conn)
    account(conn, uid, A)
    add_date(conn, uid, entry(conn, uid), date(2026, 11, 9))
    seen = []
    real = calfeed.desired

    def spy(*a):
        seen.append(_lock_free(d))
        return real(*a)

    monkeypatch.setattr(calfeed, "desired", spy)
    calfeed.sync(conn, settings)
    assert seen == [True] and _lock_free(d)


def _lock_free(d: Path) -> bool:
    import fcntl

    fd = os.open(d / ".Radicale.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


# ---- worker ------------------------------------------------------------------------------------


def test_calendar_tick_never_raises(conn, settings, monkeypatch, caplog):
    def boom(*a):
        raise RuntimeError("down")

    monkeypatch.setattr(calfeed, "sync", boom)
    with caplog.at_level(logging.WARNING):
        assert worker.calendar_tick(conn, settings) is None
    assert conn.execute("SELECT 1 AS x").fetchone() == {"x": 1}  # the connection is still usable


def test_worker_loop_ticks_the_calendar_and_survives_failures(settings, monkeypatch):
    calls = []

    def flaky(c, s):
        calls.append(1)
        raise RuntimeError("down")

    monkeypatch.setattr(calfeed, "sync", flaky)
    settings.caldav_url = "https://cal.example/"
    settings.calendar_sync_interval_s = 0.0
    settings.worker_poll_s = 0.01
    n = 0

    def sleeper(_):
        nonlocal n
        n += 1
        if n >= 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(worker.time, "sleep", sleeper)
    with pytest.raises(KeyboardInterrupt):
        worker.run_worker(settings)
    assert len(calls) >= 3  # a failed sync is retried on the next tick


def test_worker_skips_the_calendar_without_a_url(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(calfeed, "sync", lambda c, s: calls.append(1))
    settings.caldav_url = ""
    n = 0

    def sleeper(_):
        nonlocal n
        n += 1
        if n >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(worker.time, "sleep", sleeper)
    with pytest.raises(KeyboardInterrupt):
        worker.run_worker(settings)
    assert calls == []


def test_the_fixed_lines_follow_the_language_of_the_person(settings):
    ev = parse(calfeed.render(row(starts_on=date(2026, 11, 24), ends_on=date(2026, 12, 23),
                                  start_time=time(11, 0), end_time=time(21, 0),
                                  year_assumed=True, language="de"), settings))
    text = str(ev["DESCRIPTION"])
    assert "Öffnungszeiten: 11:00-21:00" in text and "Veröffentlichungsdatum" in text
    assert "Hours" not in text and "publish date" not in text
