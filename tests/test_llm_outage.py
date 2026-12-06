"""Model-server outages are waited out (job stays queued, attempt kept); bad output still fails."""

import httpx
import pytest
import respx

from reeldex.config import Settings
from reeldex.llm import LLMError, LLMUnavailable, chat, embed, unavailable_status
from reeldex.pipeline import ingest
from reeldex.stages import REGISTRY
from reeldex.worker import process_one

pytestmark = pytest.mark.portable

URL = "http://owui.test:8444"
MSG = [{"role": "user", "content": "x"}]
YT = "https://www.youtube.com/watch?v={}"


@pytest.mark.parametrize("status,body,down", [
    (500, "", True), (502, "", True), (503, "", True), (429, "", True), (408, "", True),
    (400, '{"detail":"Model not found"}', True), (404, "Model not found", True),
    (400, "bad schema", False), (401, "", False), (404, "nope", False), (422, "", False),
])
def test_status_classification(status, body, down):
    assert unavailable_status(status, body) is down


def _chat_with(response=None, exc=None):
    s = Settings(_env_file=None, llm_base_url=URL, llm_api_key="")
    with respx.mock(assert_all_mocked=True) as r:
        route = r.post(f"{URL}{s.llm_chat_path}")
        if exc:
            route.mock(side_effect=exc)
        else:
            route.mock(return_value=response)
        chat(s, MSG, max_tokens=5, timeout=5)


def test_chat_error_classes():
    with pytest.raises(LLMUnavailable):
        _chat_with(httpx.Response(400, json={"detail": "Model not found"}))
    with pytest.raises(LLMError) as e:
        _chat_with(exc=httpx.ReadTimeout("slow"))  # could be this job's own generation
    assert not isinstance(e.value, LLMUnavailable)
    with pytest.raises(LLMUnavailable):
        _chat_with(exc=httpx.ConnectError("down"))
    with pytest.raises(LLMError) as e:
        _chat_with(httpx.Response(400, text="invalid request"))
    assert not isinstance(e.value, LLMUnavailable)
    with pytest.raises(LLMError) as e:
        _chat_with(httpx.Response(200, json={"nothing": 1}))  # healthy server, odd shape
    assert not isinstance(e.value, LLMUnavailable)


def test_embed_down_is_unavailable():
    s = Settings(_env_file=None, embed_base_url="http://emb.test")
    with respx.mock(assert_all_mocked=True) as r:
        r.post("http://emb.test/v1/embeddings").mock(return_value=httpx.Response(502))
        with pytest.raises(LLMUnavailable):
            embed(s, ["a"])


@pytest.fixture
def stages(monkeypatch):
    for k in list(REGISTRY):
        monkeypatch.delitem(REGISTRY, k)
    return REGISTRY


def _job(conn):
    return conn.execute("SELECT * FROM jobs WHERE stage = 'fetch' ORDER BY created_at").fetchone()


def _make_due(conn):
    conn.execute("UPDATE jobs SET run_after = now()")
    conn.commit()


def test_outage_never_consumes_attempts_or_fails(conn, settings, stages):
    state = {"down": True}

    def fetch(ctx):
        if state["down"]:
            raise LLMUnavailable("down")

    stages["fetch"] = fetch
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "alice")
    for _ in range(settings.max_attempts * 3):
        job = process_one(conn, settings)
        assert job["outcome"] == "waiting"
        row = _job(conn)
        assert row["state"] == "queued" and row["attempts"] == 0
        assert "waiting for model server" in row["last_error"]
        assert process_one(conn, settings) is None  # not due: no busy loop
        _make_due(conn)
    assert conn.execute("SELECT status FROM sources").fetchone()["status"] != "failed"
    state["down"] = False  # server is back
    assert process_one(conn, settings)["outcome"] == "done"
    row = _job(conn)
    assert row["state"] == "done" and row["last_error"] is None and row["attempts"] == 1


def test_outage_does_not_block_other_jobs(conn, settings, stages):
    def down(ctx):
        raise LLMUnavailable("down")

    stages["fetch"] = down
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "alice")
    assert process_one(conn, settings)["outcome"] == "waiting"
    stages["fetch"] = lambda ctx: None
    ingest(conn, settings, YT.format("aaaaaaaaaaa"), "bob")
    assert process_one(conn, settings)["outcome"] == "done"


def test_bad_output_still_consumes_attempts(conn, settings, stages):
    def fetch(ctx):
        raise LLMError("LLM output is not valid extraction JSON")

    stages["fetch"] = fetch
    ingest(conn, settings, YT.format("jNQXAC9IVRw"), "alice")
    outcomes = []
    for _ in range(settings.max_attempts):
        outcomes.append(process_one(conn, settings)["outcome"])
        _make_due(conn)
    assert outcomes == ["queued"] * (settings.max_attempts - 1) + ["failed"]
    assert _job(conn)["state"] == "failed"
