"""Failed jobs with a temporary cause start again by themselves (failures.is_temporary,
queue.revive_failed, worker.revive_tick). Time passes by moving the stored timestamps back."""

import io
import socket
import ssl
from types import SimpleNamespace

import httpx
import pytest

from reeldex import netsafe, queue, worker
from reeldex.failures import is_temporary
from reeldex.llm import LLMBusy, LLMError, LLMUnavailable
from reeldex.pipeline import ingest
from reeldex.stages import REGISTRY, PermanentError, fetch
from reeldex.stages.asr import transcribe

pytestmark = pytest.mark.portable

URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def chain(*excs):
    """The first exception, raised from the second, raised from the third ..."""
    for outer, inner in zip(excs, excs[1:], strict=False):
        outer.__cause__ = inner
    return excs[0]


def ssl_failure():
    """The prod case: RuntimeError < httpx.ConnectError < ssl certificate error."""
    return chain(RuntimeError("ASR request failed: ConnectError"),
                 httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"),
                 ssl.SSLCertVerificationError("certificate verify failed"))


def status(code):
    req = httpx.Request("GET", "http://x.test")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))


@pytest.mark.parametrize("exc", [
    ssl_failure(),
    chain(RuntimeError("x"), ssl.SSLError("x")),
    httpx.ReadTimeout("x"),
    httpx.RemoteProtocolError("x"),
    ConnectionResetError("x"),
    TimeoutError("x"),
    LLMUnavailable("x"),
    LLMBusy("x"),
    chain(LLMError("LLM request failed"), httpx.ReadTimeout("x")),
    netsafe.TemporaryDNSError("x"),
    netsafe.DeadlineError("x"),
    netsafe.HTTPStatusError(429),
    chain(RuntimeError("x"), netsafe.HTTPStatusError(503)),
    status(500),
])  # fmt: skip
def test_temporary(exc):
    assert is_temporary(exc)


@pytest.mark.parametrize("exc", [
    PermanentError("needs a login"),
    chain(PermanentError("x"), httpx.ConnectError("x")),  # the outer verdict wins
    chain(RuntimeError("x"), PermanentError("x")),
    ValueError("unknown"),
    RuntimeError("ffmpeg failed"),
    OSError("no space left on device"),
    LLMError("unexpected response shape"),
    httpx.UnsupportedProtocol("x"),
    netsafe.HTTPStatusError(404),
    status(403),
    netsafe.FetchError("too many redirects"),
    chain(netsafe.BlockedError("cannot resolve"), socket.gaierror(socket.EAI_NONAME, "x")),
    # an HTTP status is a verdict, whatever caused it below
    chain(netsafe.HTTPStatusError(404), TimeoutError("x")),
])  # fmt: skip
def test_permanent(exc):
    assert not is_temporary(exc)


def test_ytdlp_errors_keep_their_cause_elsewhere():
    """yt-dlp does not use __cause__: fetch raises RuntimeError from a DownloadError that
    carries the network error in exc_info / cause."""
    from yt_dlp.networking.common import Response
    from yt_dlp.networking.exceptions import HTTPError, TransportError
    from yt_dlp.utils import DownloadError, ExtractorError

    def failed(cause):
        e = ExtractorError("Unable to download webpage", cause=cause, expected=True)
        return chain(RuntimeError("download failed"), DownloadError("x", (type(e), e, None)))

    def http(code):
        return HTTPError(Response(io.BytesIO(), "http://x.test", {}, status=code))

    assert is_temporary(failed(TransportError("timed out")))
    assert is_temporary(failed(http(502)))
    assert is_temporary(failed(http(429)))
    assert not is_temporary(failed(http(403)))
    assert not is_temporary(failed(None))


@pytest.mark.parametrize("code", [429, 500, 503])
def test_asr_busy_or_broken_is_temporary(settings, fake_services, tmp_path, code):
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"x")
    fake_services.asr_status = code
    with pytest.raises(RuntimeError) as e:
        transcribe(settings, audio)
    assert not isinstance(e.value, PermanentError) and is_temporary(e.value)


def test_asr_rejected_audio_stays_permanent(settings, fake_services, tmp_path):
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"x")
    fake_services.asr_status = 400
    with pytest.raises(PermanentError):
        transcribe(settings, audio)


@pytest.mark.parametrize(("message", "temporary"), [
    ("HTTP Error 429: Too Many Requests", True),
    ("Requested content is not available, rate-limit reached or login required", False),
])  # fmt: skip
def test_rate_limit_that_may_be_a_login_wall(settings, monkeypatch, tmp_path, message, temporary):
    def download(*_args):
        raise ValueError(message)

    monkeypatch.setattr(fetch, "_ydl_download", download)
    ctx = SimpleNamespace(settings=settings,
                          source={"platform": "instagram", "url": "https://instagram.com/reel/x"})
    with pytest.raises(RuntimeError, match="rate-limiting") as e:
        fetch._download(ctx, tmp_path)
    assert is_temporary(e.value) is temporary


# ---- the job row and the tick ------------------------------------------------------------------


@pytest.fixture
def stage(monkeypatch, settings):
    """One fake 'fetch' stage that raises `stage.error` (None: succeeds); one attempt per job."""
    for k in list(REGISTRY):
        monkeypatch.delitem(REGISTRY, k)

    class Stage:
        error = staticmethod(ssl_failure)

        def __call__(self, ctx):
            if self.error:
                raise self.error()

    fake = Stage()
    REGISTRY["fetch"] = fake
    settings.max_attempts = 1
    settings.revive_gaps_s = [3600.0, 14400.0]
    return fake


def job(conn):
    row = conn.execute("SELECT * FROM jobs WHERE stage = 'fetch'").fetchone()
    conn.commit()
    return row


def source(conn):
    row = conn.execute("SELECT status, error FROM sources").fetchone()
    conn.commit()
    return row


def later(conn, seconds):
    """Let `seconds` pass for the revival: move the stored times back."""
    conn.execute(
        "UPDATE jobs SET revive_at = revive_at - make_interval(secs => %s), "
        "first_failed_at = first_failed_at - make_interval(secs => %s)", (seconds, seconds))
    conn.commit()


def fail_once(conn, settings):
    assert worker.process_one(conn, settings)["outcome"] == "failed"


def gap_of(row):
    return (row["revive_at"] - row["updated_at"]).total_seconds()


def test_revived_after_the_gap_not_before(conn, settings, stage, caplog):
    ingest(conn, settings, URL, "alice")
    fail_once(conn, settings)
    row = job(conn)
    assert row["temporary"] is True and row["revivals"] == 0
    assert gap_of(row) == pytest.approx(3600, abs=5)
    assert source(conn)["status"] == "failed"

    later(conn, 3500)
    assert worker.revive_tick(conn) == 0
    assert job(conn)["state"] == "failed"

    later(conn, 200)
    with caplog.at_level("INFO"):
        assert worker.revive_tick(conn) == 1
    assert [r.message for r in caplog.records].count("job revived") == 1
    row = job(conn)
    assert (row["state"], row["attempts"], row["revivals"], row["revive_at"]) == (
        "queued", 0, 1, None)
    assert source(conn) == {"status": "queued", "error": None}

    fail_once(conn, settings)  # claimable at once, and the next gap is longer
    assert gap_of(job(conn)) == pytest.approx(14400, abs=5)
    later(conn, 14500)
    assert worker.revive_tick(conn) == 1
    fail_once(conn, settings)
    assert gap_of(job(conn)) == pytest.approx(14400, abs=5)  # the last gap repeats


def test_gives_up_after_the_window(conn, settings, stage):
    settings.revive_gaps_s = [100.0]
    settings.revive_window_s = 250.0
    ingest(conn, settings, URL, "alice")
    for _ in range(2):
        fail_once(conn, settings)
        later(conn, 101)
        assert worker.revive_tick(conn) == 1
    fail_once(conn, settings)  # the next revival would start after the window
    row = job(conn)
    assert (row["state"], row["revive_at"], row["revivals"]) == ("failed", None, 2)
    later(conn, 10_000)
    assert worker.revive_tick(conn) == 0
    src = source(conn)
    assert src["status"] == "failed" and "ASR request failed" in src["error"]


def test_zero_window_never_revives(conn, settings, stage):
    settings.revive_window_s = 0
    ingest(conn, settings, URL, "alice")
    fail_once(conn, settings)
    assert job(conn)["revive_at"] is None


@pytest.mark.parametrize("error", [PermanentError, ValueError])
def test_permanent_failure_is_not_revived(conn, settings, stage, error):
    stage.error = lambda: error("no")
    ingest(conn, settings, URL, "alice")
    fail_once(conn, settings)
    row = job(conn)
    assert row["temporary"] is False and row["revive_at"] is None
    assert worker.revive_tick(conn) == 0


def test_normal_retries_come_first(conn, settings, stage):
    settings.max_attempts = 2
    ingest(conn, settings, URL, "alice")
    assert worker.process_one(conn, settings)["outcome"] == "queued"
    row = job(conn)
    assert row["revive_at"] is None and row["first_failed_at"] is None


def test_long_llm_outage_is_temporary(conn, settings, stage):
    stage.error = lambda: LLMUnavailable("connection refused")
    ingest(conn, settings, URL, "alice")
    assert worker.process_one(conn, settings)["outcome"] == "waiting"
    conn.execute("UPDATE jobs SET run_after = now(), "
                 "deferred_since = now() - make_interval(secs => %s)", (25 * 3600,))
    conn.commit()
    fail_once(conn, settings)
    row = job(conn)
    assert row["temporary"] is True and row["revive_at"] is not None


def test_owner_is_told_once(conn, settings, stage):
    ingest(conn, settings, URL, "alice")
    fail_once(conn, settings)
    conn.execute("UPDATE notifications SET sent_at = now()")
    conn.commit()
    later(conn, 3700)
    assert worker.revive_tick(conn) == 1
    fail_once(conn, settings)
    n = conn.execute("SELECT count(*) AS n FROM notifications WHERE kind = 'failed'").fetchone()
    assert n["n"] == 1


def test_manual_retry_resets_the_count(conn, settings, stage):
    sid = ingest(conn, settings, URL, "alice").source_id
    fail_once(conn, settings)
    later(conn, 3700)
    worker.revive_tick(conn)
    fail_once(conn, settings)
    assert queue.retry_failed(conn, sid) == 1
    conn.commit()
    row = job(conn)
    assert (row["state"], row["revivals"], row["revive_at"], row["first_failed_at"]) == (
        "queued", 0, None, None)


def test_success_after_a_revival_clears_the_bookkeeping(conn, settings, stage):
    ingest(conn, settings, URL, "alice")
    fail_once(conn, settings)
    later(conn, 3700)
    worker.revive_tick(conn)
    stage.error = None
    assert worker.process_one(conn, settings)["outcome"] == "done"
    row = job(conn)
    assert (row["revivals"], row["temporary"], row["first_failed_at"]) == (0, None, None)
    assert source(conn)["status"] == "done"


def test_rows_from_before_are_left_alone(conn, settings, stage):
    ingest(conn, settings, URL, "alice")
    conn.execute("UPDATE jobs SET state = 'failed', last_error = 'ConnectError: old'")
    conn.commit()
    assert worker.revive_tick(conn) == 0
    assert job(conn)["temporary"] is None


def test_tick_never_raises(conn, monkeypatch):
    def broken(_conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(queue, "revive_failed", broken)
    assert worker.revive_tick(conn) is None


def test_a_job_that_cannot_be_claimed_does_not_make_the_tick_spin(conn, settings, monkeypatch):
    class Stop(Exception):
        pass

    ran, sleeps = [], []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise Stop

    settings.caldav_url = ""
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=sleep))
    monkeypatch.setattr(worker, "revive_tick", lambda conn: ran.append(1) or 0)
    monkeypatch.setattr(worker, "process_one", lambda conn, s: None)
    monkeypatch.setattr(worker, "_job_waiting", lambda conn: True)  # e.g. over the per-user cap
    with pytest.raises(Stop):
        worker.run_worker(settings)
    assert len(ran) == 1 and len(sleeps) == 3


def test_the_idle_worker_runs_the_tick(conn, settings, monkeypatch):
    class Stop(Exception):
        pass

    def tick(conn):
        raise Stop

    settings.revive_interval_s = 0
    settings.caldav_url = ""
    monkeypatch.setattr(worker, "revive_tick", tick)
    monkeypatch.setattr(worker, "process_one", lambda conn, s: None)
    with pytest.raises(Stop):
        worker.run_worker(settings)
