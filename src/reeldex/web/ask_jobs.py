"""Ask generation as a background job, decoupled from the HTTP response.

A job lives in memory only (no table): the runner coroutine (app.py) feeds it events, any number
of subscribers (the POST that started it, a later re-attach GET) read them. A subscriber that goes
away only ends itself. The latest state (phase, latest snapshot, terminal event) is kept, so a
late subscriber gets the current text at once and live updates after that.

Per user only the latest job is kept (the single Ask slot means at most one runs at all); a
finished one is forgotten after `KEEP_S`. Lookups are by (user id, chat id): another user's job is
indistinguishable from none.
"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable

ACTIVE_S = 30 * 60.0

KEEP_S = 600.0  # a finished job stays attachable this long
PING_S = 10.0  # SSE comment while nothing happens (keeps proxies open)
TERMINAL = ("done", "error")


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class Job:
    def __init__(self, uid: uuid.UUID, chat_id: uuid.UUID | None):
        self.uid = uid
        self.chat_id = chat_id
        self.phase: dict | None = None
        self.start: dict | None = None
        self.snap: dict | None = None
        self.terminal: tuple[str, dict] | None = None
        self.finished_at: float | None = None
        self.task: asyncio.Future | None = None
        self.subs: set[asyncio.Queue] = set()

    @property
    def running(self) -> bool:
        return self.terminal is None

    def emit(self, name: str, data: dict) -> None:
        if self.terminal is not None:
            return
        if name == "status":
            self.phase = data
        elif name == "start":
            self.start = data
        elif name == "snap":
            self.snap = data
        elif name in TERMINAL:
            self.terminal = (name, data)
            self.finished_at = time.monotonic()
        for q in self.subs:
            q.put_nowait((name, data))

    def replay(self) -> list[tuple[str, dict]]:
        out = []
        if self.start is not None:
            out.append(("start", self.start))
        if self.phase is not None:
            out.append(("status", self.phase))
        if self.snap is not None:
            out.append(("snap", self.snap))
        if self.terminal is not None:
            out.append(self.terminal)
        return out

    async def subscribe(self, ping_s: float = PING_S) -> AsyncIterator[str]:
        """SSE strings: the current state first, then live events, ending after the terminal one."""
        q: asyncio.Queue = asyncio.Queue()
        pre = self.replay()  # computed and subscribed without an await in between: nothing is lost
        self.subs.add(q)
        try:
            for name, data in pre:
                yield sse(name, data)
                if name in TERMINAL:
                    return
            while True:
                try:
                    name, data = await asyncio.wait_for(q.get(), ping_s)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield sse(name, data)
                if name in TERMINAL:
                    return
        finally:
            self.subs.discard(q)


class AskJobs:
    def __init__(self, keep_s: float = KEEP_S, clock: Callable[[], float] = time.monotonic):
        self.keep_s = keep_s
        self.clock = clock
        self.active: dict[uuid.UUID, tuple[uuid.UUID | None, float]] = {}
        self.latest: dict[uuid.UUID, Job] = {}  # uid -> that user's latest job (bounded by users)

    def _expired(self, job: Job) -> bool:
        return job.finished_at is not None and self.clock() - job.finished_at > self.keep_s

    def sweep(self) -> None:
        for uid in [u for u, j in self.latest.items() if self._expired(j)]:
            del self.latest[uid]

    def create(self, uid: uuid.UUID, chat_id: uuid.UUID | None) -> Job:
        self.sweep()
        job = Job(uid, chat_id)
        self.latest[uid] = job
        return job

    def get(self, uid: uuid.UUID, chat_id: uuid.UUID) -> Job | None:
        job = self.latest.get(uid)
        if job is None or job.chat_id != chat_id or self._expired(job):
            return None
        return job

    def remember(self, uid: uuid.UUID, chat_id: uuid.UUID | None) -> None:
        """None is an explicit blank chat, which also suppresses the restart fallback."""
        self.active[uid] = (chat_id, self.clock())

    def active_chat(self, uid: uuid.UUID) -> uuid.UUID | None:
        state = self.active.get(uid)
        if state is None or self.clock() - state[1] >= ACTIVE_S:
            return None
        return state[0]

    def cancel_all(self) -> list[asyncio.Future]:
        tasks = []
        for job in self.latest.values():
            if job.running and job.task is not None and not job.task.done():
                job.task.cancel()
                tasks.append(job.task)
        return tasks
