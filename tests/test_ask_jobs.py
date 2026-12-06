"""Ask answers run as background jobs: a disconnect never cancels one, a late subscriber gets the
current state, jobs are per user, the slot is always freed, finished jobs are forgotten."""

import asyncio
import json
import threading
import uuid

import pytest
from conftest import EMBED_URL  # noqa: F401
from test_ask import EVE, LEON, SAME, lib  # noqa: F401
from test_ask_web import count, events, llm  # noqa: F401

from reeldex import llm as llm_mod
from reeldex.web import ask_jobs
from reeldex.web.app import create_app

pytestmark = pytest.mark.portable


class Gate:
    """A scripted model: yields `first`, then waits (polling a thread-safe flag) for release()."""

    def __init__(self, first="LIBRARY: partial answer ", rest="and the rest.", exc=None):
        self.first, self.rest, self.exc = first, rest, exc
        self.flag = threading.Event()
        self.closed = False

    def release(self):
        self.flag.set()

    def __call__(self, settings, messages, **kw):
        return self.gen()

    async def gen(self):
        try:
            yield self.first
            while not self.flag.is_set():
                await asyncio.sleep(0.02)
            if self.exc:
                raise self.exc
            yield self.rest
        finally:
            self.closed = True


@pytest.fixture
def gate(monkeypatch, llm):  # noqa: F811
    g = Gate()
    monkeypatch.setattr(llm_mod, "chat_stream", g)
    return g


@pytest.fixture
def app(settings, lib):  # noqa: F811
    return create_app(settings.model_copy(update={"web_semantic_search": False}))


async def call(app, method, path, who=LEON, body=None, stop_on=None, headers=None):
    """Drive the ASGI app by hand so a client can disconnect mid-stream. Returns (status, text)."""
    raw = json.dumps(body).encode() if body is not None else b""
    hdrs = {"host": "testserver", **{k.lower(): v for k, v in {**who, **(headers or {})}.items()}}
    if body is not None:
        hdrs.update({"content-type": "application/json", "content-length": str(len(raw))})
        hdrs.update({k.lower(): v for k, v in SAME.items()})
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "path": path, "raw_path": path.encode(), "query_string": b"", "scheme": "http",
             "server": ("testserver", 80), "client": ("1.2.3.4", 1), "root_path": "",
             "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
             "state": {}}  # fmt: skip
    gone = asyncio.Event()
    sent = False
    out: list[bytes] = []
    status = 0

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = msg["status"]
        elif msg["type"] == "http.response.body":
            out.append(msg.get("body", b""))
            if stop_on and stop_on in b"".join(out).decode():
                gone.set()

    await app(scope, receive, send)
    return status, b"".join(out).decode()


def parse(text):
    return events(type("R", (), {"text": text}))


def stored_answers(conn) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM ask_messages WHERE role='assistant'").fetchone()["n"]


async def until(pred, secs=8.0):
    for _ in range(int(secs / 0.05)):
        if pred():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached")


def job_of(app):
    return next(iter(app.state.ask_jobs.latest.values()))


def test_disconnect_does_not_cancel_the_job_and_the_answer_is_stored(app, gate, conn):
    async def main():
        send = {"text": "which kebab places did I save?"}
        status, text = await call(app, "POST", "/ask/send", body=send, stop_on="event: snap")
        assert status == 200 and "event: done" not in text  # the client left mid-answer
        job = job_of(app)
        await asyncio.sleep(0.2)
        assert job.running and not job.task.done() and app.state.ask_lock.locked()
        assert not job.subs  # that subscriber is gone, the job is not
        gate.release()
        await until(lambda: not job.running)
        assert job.terminal[0] == "done"
        assert not app.state.ask_lock.locked()
        assert stored_answers(conn) == 1 and count(conn, "ask_chats") == 1

    asyncio.run(main())


def test_late_subscriber_gets_the_current_state_then_live_updates(app, gate):
    async def main():
        send = {"text": "which kebab places did I save?"}
        await call(app, "POST", "/ask/send", body=send, stop_on="event: snap")
        job = job_of(app)
        # the chat page of a running job: the question, a loading state and the attach url
        _, page = await call(app, "GET", f"/ask/{job.chat_id}")
        assert 'data-running="1"' in page and f"/ask/{job.chat_id}/stream" in page
        assert "did not answer this one" not in page
        late = asyncio.ensure_future(call(app, "GET", f"/ask/{job.chat_id}/stream"))
        await asyncio.sleep(0.3)
        assert not late.done()
        gate.release()
        status, text = await late
        names = [n for n, _ in parse(text)]
        assert status == 200 and names[0] == "start" and "snap" in names[:4]
        first_snap = next(d for n, d in parse(text) if n == "snap")
        assert "partial answer" in json.dumps(first_snap)  # the current text came first
        assert names[-1] == "done"

    asyncio.run(main())


def test_finished_job_is_replayed_then_forgotten(app, gate):
    async def main():
        gate.release()
        send = {"text": "which kebab places did I save?"}
        _, text = await call(app, "POST", "/ask/send", body=send)
        cid = parse(text)[-1][1]["chat_id"]
        _, again = await call(app, "GET", f"/ask/{cid}/stream")
        assert parse(again)[-1][0] == "done"
        app.state.ask_jobs.keep_s = -1  # the window is over
        _, gone = await call(app, "GET", f"/ask/{cid}/stream")
        assert parse(gone) == [("idle", {})]

    asyncio.run(main())


def test_another_user_gets_no_job(app, gate):
    async def main():
        send = {"text": "which kebab places did I save?"}
        await call(app, "POST", "/ask/send", body=send, stop_on="event: snap")
        job = job_of(app)
        cid = job.chat_id
        status, text = await call(app, "GET", f"/ask/{cid}/stream", who=EVE)
        none_status, none_text = await call(app, "GET", f"/ask/{uuid.uuid4()}/stream", who=EVE)
        assert (status, text) == (none_status, none_text) == (200, 'event: idle\ndata: {}\n\n')
        _, page = await call(app, "GET", "/ask", who=EVE)
        assert "still running" not in page and "answer is ready" not in page
        assert "/ask/" + str(cid) not in page
        gate.release()
        await until(lambda: not job.running)

    asyncio.run(main())


def test_second_question_while_running_is_busy(app, gate):
    async def main():
        send = {"text": "which kebab places did I save?"}
        await call(app, "POST", "/ask/send", body=send, stop_on="event: snap")
        _, text = await call(app, "POST", "/ask/send", who=EVE, body={"text": "hello"})
        assert parse(text) == [("error", {"kind": "busy"})]
        gate.release()
        await until(lambda: not job_of(app).running)

    asyncio.run(main())


def test_active_running_chat_redirects_and_reattaches(app, gate):
    async def main():
        await call(app, "POST", "/ask/send", body={"text": "which kebab places?"},
                   stop_on="event: snap")
        job = job_of(app)
        status, _ = await call(app, "GET", "/ask")
        assert status == 303
        _, page = await call(app, "GET", f"/ask/{job.chat_id}")
        assert 'data-running="1"' in page
        assert f'data-stream-url="/ask/{job.chat_id}/stream"' in page
        assert "ask-notice" not in page
        gate.release()
        await until(lambda: not job.running)

    asyncio.run(main())


def test_slot_released_on_success_error_and_timeout(settings, lib, monkeypatch, llm):  # noqa: F811
    app = create_app(settings.model_copy(update={"web_semantic_search": False,
                                                 "llm_timeout_s": 0.4}))  # fmt: skip

    async def one(g):
        monkeypatch.setattr(llm_mod, "chat_stream", g)
        _, text = await call(app, "POST", "/ask/send", body={"text": "q " + uuid.uuid4().hex})
        assert not app.state.ask_lock.locked()
        return parse(text)[-1]

    async def main():
        ok = Gate()
        ok.release()
        assert (await one(ok))[0] == "done"
        bad = Gate(exc=llm_mod.LLMError("down"))
        bad.release()
        assert await one(bad) == ("error", {"kind": "llm"})
        slow = Gate()  # never released: the deadline ends it
        assert await one(slow) == ("error", {"kind": "timeout"})
        await until(lambda: slow.closed)  # the upstream request was closed too

    asyncio.run(main())


def test_shutdown_cancels_a_running_job_cleanly(app, gate):
    async def main():
        send = {"text": "which kebab places did I save?"}
        await call(app, "POST", "/ask/send", body=send, stop_on="event: snap")
        job = job_of(app)
        for fn in app.router.on_shutdown:
            await fn()
        assert job.task.done() and not job.running
        assert job.terminal == ("error", {"kind": "internal"})
        assert not app.state.ask_lock.locked()
        _, text = await call(app, "GET", f"/ask/{job.chat_id}/stream")
        assert parse(text)[-1][0] == "error"  # never a hanging stream

    asyncio.run(main())


def test_after_restart_the_chat_offers_a_retry_and_attach_says_idle(app, gate, conn):
    async def main():
        send = {"text": "which kebab places did I save?"}
        await call(app, "POST", "/ask/send", body=send, stop_on="event: snap")
        cid = job_of(app).chat_id
        for fn in app.router.on_shutdown:
            await fn()
        fresh = create_app(app.state.settings)  # a new process: no jobs
        _, page = await call(fresh, "GET", f"/ask/{cid}")
        assert "did not answer this one" in page and "data-running" not in page
        _, text = await call(fresh, "GET", f"/ask/{cid}/stream")
        assert parse(text) == [("idle", {})]

    asyncio.run(main())


# ---- the registry on its own ----------------------------------------------------------------


def test_finished_jobs_are_forgotten_and_the_registry_stays_bounded():
    now = [0.0]
    jobs = ask_jobs.AskJobs(keep_s=600, clock=lambda: now[0])
    users = [uuid.uuid4() for _ in range(50)]
    for u in users:
        j = jobs.create(u, uuid.uuid4())
        j.finished_at = now[0]  # finished
        j.terminal = ("done", {})
        now[0] += 1
    now[0] += 700
    assert all(jobs.get(u, uuid.uuid4()) is None for u in users)
    jobs.create(uuid.uuid4(), None)  # creating sweeps the expired ones
    assert len(jobs.latest) == 1


def test_per_user_latest_only():
    jobs = ask_jobs.AskJobs()
    u, cid = uuid.uuid4(), uuid.uuid4()
    a = jobs.create(u, uuid.uuid4())
    b = jobs.create(u, cid)
    assert jobs.get(u, a.chat_id) is None and jobs.get(u, cid) is b
    assert jobs.get(uuid.uuid4(), cid) is None


def test_active_chat_window_and_blank_state():
    now = [0.0]
    jobs = ask_jobs.AskJobs(clock=lambda: now[0])
    u, cid = uuid.uuid4(), uuid.uuid4()
    jobs.remember(u, cid)
    now[0] = 1799
    assert jobs.active_chat(u) == cid
    jobs.remember(u, cid)
    now[0] += 1800
    assert jobs.active_chat(u) is None
    jobs.remember(u, None)
    assert jobs.active_chat(u) is None and u in jobs.active
    assert jobs.active_chat(uuid.uuid4()) is None
