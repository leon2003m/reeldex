"""Background ticks run back to back while there is work; the interval is only the idle poll
(nothing found) and the error backoff. Queue jobs always go first. A fake clock makes the
timing exact: sleeping advances it."""

from types import SimpleNamespace

import pytest
from test_eventtype import add, answer

from reeldex import eventtype, worker

pytestmark = pytest.mark.portable

INTERVAL = 100.0
POLL = 2.0
BUSY_RES = {"set": 1, "rejected": 0, "deferred": 0}
IDLE_RES = {"set": 0, "rejected": 0, "deferred": 0}
DOWN_RES = {"set": 0, "rejected": 0, "deferred": 1}


class Stop(Exception):
    pass


def drive(settings, monkeypatch, results, *, job_after_tick=False, sleeps=3):
    """Run the worker loop with only the event-type tick enabled. The tick answers from
    `results`, then idle. `job_after_tick`: a queue job shows up right after the first pass.
    Stops after the initial wait for the first pass plus `sleeps` polls. Returns the event log:
    'tick', 'job' and ('sleep', seconds)."""
    for flag in ("auto_photo", "geocode_retry", "dates_verify", "dedupe_enabled"):
        setattr(settings, flag, False)
    settings.event_types = True
    settings.event_types_interval_s = INTERVAL
    settings.caldav_url = ""
    settings.worker_poll_s = POLL
    events: list = []
    clock = [0.0]
    res_iter = iter(results)
    job_sent = []
    limit = int(INTERVAL / POLL) + sleeps

    def tick(conn, s):
        events.append("tick")
        if events.count("tick") > 20:
            raise Stop  # a tick storm without any pause must not hang the test
        return next(res_iter, IDLE_RES)

    def process_one(conn, s):
        if job_after_tick and events and events[-1] == "tick" and not job_sent:
            job_sent.append(1)
            events.append("job")
            return {"id": 1}
        return None

    def sleep(sec):
        events.append(("sleep", sec))
        clock[0] += sec
        if sum(isinstance(e, tuple) for e in events) >= limit:
            raise Stop

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(worker, "event_types_tick", tick)
    monkeypatch.setattr(worker, "process_one", process_one)
    with pytest.raises(Stop):
        worker.run_worker(settings)
    return events


def slept_between_first_two_ticks(ev):
    ticks = [i for i, e in enumerate(ev) if e == "tick"]
    assert len(ticks) >= 2
    return sum(e[1] for e in ev[ticks[0]:ticks[1]] if isinstance(e, tuple))


def test_next_delay():
    assert worker.next_delay(worker.BUSY, 900) == 0
    assert worker.next_delay(worker.IDLE, 900) == 900
    assert worker.next_delay(worker.STUCK, 900) == 900 * worker.BACKOFF_FACTOR


def test_full_batches_run_back_to_back_then_the_interval_applies(settings, monkeypatch):
    ev = drive(settings, monkeypatch, [BUSY_RES, BUSY_RES, BUSY_RES, IDLE_RES])
    first = ev.index("tick")
    assert ev[first:first + 4] == ["tick"] * 4  # no pause between busy passes
    assert ev.count("tick") == 4  # the empty pass was followed by waiting, not another pass
    assert isinstance(ev[first + 4], tuple)


def test_empty_tick_waits_a_full_interval(settings, monkeypatch):
    ev = drive(settings, monkeypatch, [IDLE_RES], sleeps=60)
    assert slept_between_first_two_ticks(ev) >= INTERVAL


def test_llm_unavailable_backs_off(settings, monkeypatch):
    ev = drive(settings, monkeypatch, [DOWN_RES], sleeps=300)
    assert slept_between_first_two_ticks(ev) >= INTERVAL * worker.BACKOFF_FACTOR


def test_a_failed_tick_backs_off_too(settings, monkeypatch):
    ev = drive(settings, monkeypatch, [None], sleeps=300)
    assert slept_between_first_two_ticks(ev) >= INTERVAL * worker.BACKOFF_FACTOR


def test_queue_jobs_win_over_a_busy_background_tick(settings, monkeypatch):
    # a video is saved while the backlog tick is busy: it is claimed before the next pass
    ev = drive(settings, monkeypatch, [BUSY_RES] * 5, job_after_tick=True)
    first = ev.index("tick")
    assert ev[first:first + 3] == ["tick", "job", "tick"]


def test_a_pass_cut_short_by_a_waiting_job_reruns_at_once(settings, monkeypatch):
    monkeypatch.setattr(worker, "_job_waiting", lambda conn: True)
    ev = drive(settings, monkeypatch, [IDLE_RES, IDLE_RES, IDLE_RES])
    first = ev.index("tick")
    assert ev[first:first + 3] == ["tick"] * 3


def test_eventtype_pass_starts_no_entry_while_a_job_waits(conn, settings, fake_services):
    add(conn, "u1", "One")
    add(conn, "u1", "Two")
    answer(fake_services, "Fair")
    res = eventtype.run(conn, settings, 10, stop=lambda: True)
    assert res == IDLE_RES and fake_services.chat_calls == []
    assert eventtype.run(conn, settings, 10)["set"] == 2
