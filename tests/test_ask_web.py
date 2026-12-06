"""Ask routes: streaming, validation of the model's references, busy/down states, CSRF, privacy."""

import asyncio
import json
import re
import shutil
import subprocess
import uuid

import httpx
import pytest
from conftest import EMBED_URL, LLM_URL
from fastapi.testclient import TestClient
from test_ask import EVE, LEON, SAME, lib  # noqa: F401  (the two-user library fixture)

from reeldex.web import ask
from reeldex.web.app import create_app, get_conn

pytestmark = pytest.mark.portable


@pytest.fixture
def app(settings, lib):  # noqa: F811
    s = settings.model_copy(update={
        "web_semantic_search": False,
    })  # fmt: skip
    return create_app(s)


@pytest.fixture
def client(app):
    return TestClient(app)


def sse_body(reply: str, step: int = 9) -> bytes:
    pieces = [reply[i : i + step] for i in range(0, len(reply), step)] or [""]
    out = [f"data: {json.dumps({'choices': [{'delta': {'content': p}}]})}\n\n" for p in pieces]
    return ("".join(out) + "data: [DONE]\n\n").encode()


class FakeLLM:
    reply = "LIBRARY: nothing."
    status = 200
    exc: Exception | None = None
    suggest = ""  # the second, non-streaming call (next-search chips): its plain-text reply
    suggest_status = 200

    def __init__(self):
        self.calls: list[dict] = []


@pytest.fixture
def llm(fake_services):
    """Script the streaming chat server: llm.reply / llm.status / llm.exc; llm.calls = bodies."""
    f = FakeLLM()

    def handler(request):
        body = json.loads(request.content)
        f.calls.append(body)
        if not body.get("stream"):
            if f.suggest_status != 200:
                return httpx.Response(f.suggest_status, json={"error": "fake"})
            return httpx.Response(200, json={"choices": [{"message": {"content": f.suggest}}]})
        if f.exc:
            raise f.exc
        if f.status != 200:
            return httpx.Response(f.status, json={"error": "fake"})
        return httpx.Response(200, content=sse_body(f.reply),
                              headers={"content-type": "text/event-stream"})  # fmt: skip

    fake_services.router.post(f"{LLM_URL}/v1/chat/completions").mock(side_effect=handler)
    return f


def events(resp) -> list[tuple[str, dict]]:
    out = []
    for chunk in resp.text.split("\n\n"):
        name, data = "", ""
        for line in chunk.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if name:
            out.append((name, json.loads(data)))
    return out


def ask_send(client, text="which kebab places did I save?", who=LEON, headers=SAME, **kw):
    return client.post("/ask/send", json={"text": text, **kw}, headers={**who, **headers})


def done_of(resp) -> dict:
    ev = events(resp)
    assert ev[-1][0] == "done", ev
    return ev[-1][1]


def count(conn, table) -> int:
    return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def test_ask_page_renders_without_llm_or_embeddings(client, llm, fake_services):
    llm.exc = httpx.ConnectError("llm down")
    fake_services.router.post(f"{EMBED_URL}/v1/embeddings").mock(
        side_effect=httpx.ConnectError("down"))
    r = client.get("/ask", headers=LEON)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert "Ask about your library" in r.text and 'id="ask-form"' in r.text
    assert llm.calls == []
    assert 'href="/ask"' in client.get("/", headers=LEON).text  # nav and the phone tab
    assert client.get("/ask", headers={}).status_code == 403  # unknown identity: like the rest


def test_streamed_answer_validated_rendered_and_stored(client, llm, lib):  # noqa: F811
    llm.reply = (
        "LIBRARY: Try **Kebab Palace** [E1] and the park [E2]. Also [S1@12] "
        f"and a sneaky one [{lib['eve_kebab']}] and [E9].\n"
        "GENERAL: Doner is <b>Turkish</b>.\nFOLLOWUP: Which is cheaper?"
    )
    r = ask_send(client)
    assert r.headers["content-type"].startswith("text/event-stream")
    names = [n for n, _ in events(r)]
    assert names[:3] == ["status", "start", "status"] and names[-1] == "done"
    d = done_of(r)
    html = d["message_html"]
    assert f"/entries/{lib['kebab']}" in html and f"/entries/{lib['park']}" in html
    assert str(lib["eve_kebab"]) not in html and "Eve" not in html
    assert "Not from your library" in html and "&lt;b&gt;Turkish&lt;/b&gt;" in html
    assert "<b>" not in html and "Which is cheaper?" not in html  # old-style block: never shown
    assert "FOLLOWUP" not in html and "More about Kebab Palace" in html  # fallback chips
    assert f"/sources/{lib['s1']}?t=12" in html
    assert "Checked 2 entries and 1 transcripts" in html
    assert 'class="ask-num' in html  # two entries: a numbered list
    assert "data-map" in html and "data-map" in d["aside_html"]  # pins numbered 1..2
    prompt = llm.calls[0]
    assert prompt["stream"] is True and prompt["messages"][0]["role"] == "system"
    assert "<<<UNTRUSTED" in prompt["messages"][-1]["content"]
    assert "Eve" not in prompt["messages"][-1]["content"]
    page = client.get(f"/ask/{d['chat_id']}", headers=LEON)
    assert page.status_code == 200 and "which kebab places did I save?" in page.text
    assert "Kebab Palace" in page.text and "Recent chats" in page.text
    assert page.text.count('class="ask-msg user"') == 1


def test_pages_keep_the_csp_clean_and_are_not_cached(client, llm):
    llm.reply = "LIBRARY: [E1]"
    cid = done_of(ask_send(client))["chat_id"]
    for url in ("/ask", f"/ask/{cid}"):
        r = client.get(url, headers=LEON)
        assert "style=" not in r.text and "<style" not in r.text and "onclick" not in r.text
        assert r.headers["cache-control"] == "no-store"
        assert "script-src 'self'" in r.headers["content-security-policy"]
    sw = client.get("/sw.js").text
    assert '"/ask/"' in sw  # the worker leaves chat requests alone


def test_model_text_is_escaped_never_html(client, llm):
    llm.reply = "LIBRARY: <img src=x onerror=alert(1)> [E1] <script>alert(2)</script>"
    html = done_of(ask_send(client))["message_html"]
    assert "<img" not in html and "<script" not in html
    assert "&lt;img" in html


@pytest.mark.parametrize("reply", ['{"parts": [oops', "no markers, just words"])
def test_malformed_model_output_degrades_to_plain_text(client, llm, reply):
    llm.reply = reply
    d = done_of(ask_send(client))
    assert "Not from your library" in d["message_html"]  # never claims the library
    assert "no markers" in d["message_html"] or "oops" in d["message_html"]


def test_empty_model_output_is_an_error_sentence(client, llm):
    llm.reply = "LIBRARY:"
    assert events(ask_send(client))[-1] == ("error", {"kind": "llm"})


def test_llm_down_gives_error_event_and_the_app_keeps_working(client, llm):
    llm.exc = httpx.ConnectError("down")
    ev = events(ask_send(client))
    assert ev[-1] == ("error", {"kind": "llm"})
    cid = dict(ev)["start"]["chat_id"]
    page = client.get(f"/ask/{cid}", headers=LEON)
    assert page.status_code == 200 and "data-ask-retry" in page.text  # stored question + retry
    assert client.get("/entries", headers=LEON).status_code == 200
    llm.exc = None  # Try again answers the stored question without storing it twice
    llm.reply = "GENERAL: back again"
    d = done_of(ask_send(client, text="", chat_id=cid, retry=True))
    assert "back again" in d["message_html"]
    page = client.get(f"/ask/{cid}", headers=LEON)
    assert page.text.count('class="ask-msg user"') == 1 and "data-ask-retry" not in page.text


def test_try_again_on_a_finished_answer_returns_the_stored_one(client, llm, conn):
    llm.reply = "GENERAL: stored answer"
    first = done_of(ask_send(client))
    cid = first["chat_id"]
    msgs = count(conn, "ask_messages")
    d = done_of(ask_send(client, text="", chat_id=cid, retry=True))  # stream dropped before "done"
    assert "stored answer" in d["message_html"] and d["chat_id"] == cid
    assert count(conn, "ask_messages") == msgs  # nothing stored or generated again
    assert ask_send(client, who=EVE, text="", chat_id=cid, retry=True).status_code == 404


def test_upstream_503_and_timeout_map_to_states(client, llm):
    llm.status = 503
    assert events(ask_send(client))[-1] == ("error", {"kind": "busy"})
    llm.status, llm.exc = 200, httpx.ReadTimeout("slow")
    assert events(ask_send(client))[-1] == ("error", {"kind": "llm"})


def test_busy_state_while_another_generation_runs(app, client, llm, conn):
    asyncio.run(app.state.ask_lock.acquire())  # another answer is in flight
    assert events(ask_send(client)) == [("error", {"kind": "busy"})]
    assert llm.calls == [] and count(conn, "ask_chats") == 0
    app.state.ask_lock.release()
    llm.reply = "GENERAL: free now"
    assert done_of(ask_send(client))
    assert not app.state.ask_lock.locked()  # freed after the answer


def test_resending_an_unanswered_question_stores_it_once(client, llm, conn):
    """The stream died before "start", so the page sends the same text again: stored once."""
    llm.reply = "GENERAL: first"
    chat = done_of(ask_send(client))["chat_id"]
    llm.exc = httpx.ConnectError("x")
    ask_send(client, text="and which cafes?", chat_id=chat)  # stored, answer failed
    llm.exc = None
    llm.reply = "GENERAL: second"
    done_of(ask_send(client, text="and which cafes?", chat_id=chat))
    assert count(conn, "ask_messages") == 4  # 2 questions + 2 answers


def test_slot_is_freed_after_an_error(app, client, llm):
    llm.exc = httpx.ConnectError("x")
    ask_send(client)
    assert not app.state.ask_lock.locked()


def test_chats_are_private_between_users(client, llm, conn):
    llm.reply = "GENERAL: hi"
    cid = done_of(ask_send(client))["chat_id"]
    assert client.get(f"/ask/{cid}", headers=EVE).status_code == 404
    assert ask_send(client, who=EVE, chat_id=cid).status_code == 404
    r = client.post(f"/ask/{cid}/delete", headers={**EVE, **SAME}, follow_redirects=False)
    assert r.status_code == 303
    assert count(conn, "ask_chats") == 1  # eve's delete did not touch leon's chat
    assert "which kebab" not in client.get("/ask", headers=EVE).text


def test_delete_own_chat(client, llm, conn):
    llm.reply = "GENERAL: hi"
    cid = done_of(ask_send(client))["chat_id"]
    r = client.post(f"/ask/{cid}/delete", headers={**LEON, **SAME}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ask"
    assert count(conn, "ask_chats") == 0


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
    {"Sec-Fetch-Site": "same-origin", "Origin": "https://evil.example"},
    {},  # neither header: not a browser request we can vouch for
])  # fmt: skip
def test_cross_site_posts_are_rejected(client, llm, conn, headers):
    r = client.post("/ask/send", json={"text": "hi"}, headers={**LEON, **headers})
    assert r.status_code == 403 and llm.calls == []
    assert count(conn, "ask_chats") == 0
    llm.reply = "GENERAL: x"
    cid = done_of(ask_send(client))["chat_id"]
    r = client.post(f"/ask/{cid}/delete", headers={**LEON, **headers}, follow_redirects=False)
    assert r.status_code == 403
    assert count(conn, "ask_chats") == 1


def test_same_origin_header_alone_is_accepted(client, llm):
    llm.reply = "GENERAL: ok"
    r = client.post("/ask/send", json={"text": "hi"},
                    headers={**LEON, "Origin": "http://testserver"})  # fmt: skip
    assert done_of(r)


def test_bad_requests(client, llm):
    assert client.post("/ask/send", content=b"nope", headers={**LEON, **SAME}).status_code == 400
    assert ask_send(client, text="   ").status_code == 400
    assert ask_send(client, text="x" * (ask.MAX_QUESTION + 1)).status_code == 400
    assert ask_send(client, chat_id="not-a-uuid").status_code == 400
    assert ask_send(client, chat_id=str(uuid.uuid4())).status_code == 404
    assert ask_send(client, text="", retry=True).status_code == 400
    assert llm.calls == []


def test_every_other_route_keeps_the_read_only_connection(app):
    class Req:
        pass

    Req.app = app
    gen = get_conn(Req)
    assert next(gen).read_only
    gen.close()


def test_resume_window_slides_on_open_and_ask(app, client, llm, lib):  # noqa: F811
    now = [0.0]
    jobs = app.state.ask_jobs
    jobs.clock = lambda: now[0]
    llm.reply = "GENERAL: hi"
    cid = done_of(ask_send(client))["chat_id"]
    now[0] = 1799
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/ask/{cid}"
    assert r.headers["cache-control"] == "no-store"
    assert client.get(r.headers["location"], headers=LEON).status_code == 200
    now[0] += 1799
    assert client.get("/ask", headers=LEON, follow_redirects=False).status_code == 303
    now[0] += 1800
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 200 and 'data-chat=""' in r.text
    # An explicitly opened chat renews even after the window expired.
    client.get(f"/ask/{cid}", headers=LEON)
    now[0] += 1799
    assert done_of(ask_send(client, chat_id=cid))
    now[0] += 1799
    assert jobs.active_chat(lib["leon"]) == uuid.UUID(cid)


def test_new_chat_stays_blank_then_becomes_the_active_chat(app, client, llm):
    llm.reply = "GENERAL: hi"
    old = done_of(ask_send(client))["chat_id"]
    page = client.get("/ask?new=1", headers=LEON)
    assert 'data-chat=""' in page.text and 'href="/ask?new=1"' in page.text
    client.get("/entries", headers=LEON)
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 200 and 'data-chat=""' in r.text
    new = done_of(ask_send(client, text="a new question"))["chat_id"]
    assert new != old
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/ask/{new}"
    client.get(f"/ask/{old}", headers=LEON)  # opening an older chat makes it active
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/ask/{old}"


def test_resume_rejects_foreign_and_deleted_chats(app, client, llm, lib, conn):  # noqa: F811
    llm.reply = "GENERAL: hi"
    cid = uuid.UUID(done_of(ask_send(client))["chat_id"])
    app.state.ask_jobs.remember(lib["eve"], cid)
    r = client.get("/ask", headers=EVE, follow_redirects=False)
    assert r.status_code == 200 and 'data-chat=""' in r.text
    conn.execute("DELETE FROM ask_chats WHERE id = %s AND user_id = %s", (cid, lib["leon"]))
    conn.commit()
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 200 and 'data-chat=""' in r.text


def test_restart_fallback_uses_newest_recent_message(app, client, llm, conn):
    from reeldex.web import ask_jobs

    llm.reply = "GENERAL: hi"
    old = done_of(ask_send(client))["chat_id"]
    new = done_of(ask_send(client, text="new"))["chat_id"]
    app.state.ask_jobs = ask_jobs.AskJobs()  # simulate restart
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/ask/{new}"
    # Message timestamps govern the fallback, even if updated_at is recent.
    conn.execute("UPDATE ask_messages SET created_at = now() - interval '31 minutes' "
                 "WHERE chat_id IN (%s, %s)", (old, new))
    conn.commit()
    app.state.ask_jobs = ask_jobs.AskJobs()
    assert client.get("/ask", headers=LEON, follow_redirects=False).status_code == 200
    assert client.get("/ask", headers=EVE, follow_redirects=False).status_code == 200


def test_resume_lookup_failure_is_blank_even_after_sql_error(app, client, monkeypatch):
    from reeldex.web import ask_db

    def broken(conn, uid):
        conn.execute("SELECT missing_resume_column FROM ask_chats WHERE user_id = %s", (uid,))

    monkeypatch.setattr(ask_db, "recent_chat", broken)
    r = client.get("/ask", headers=LEON, follow_redirects=False)
    assert r.status_code == 200 and 'data-chat=""' in r.text
    assert 'id="ask-form"' in r.text


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the worker")
def test_worker_passes_resume_redirect_and_handles_offline_navigation(client):
    script = r"""
const vm = require("node:vm");
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(0, "utf8");
const handlers = {};
let offline = false;
let fetches = 0;
let matches = [];
const resumed = {status: 200, type: "basic", redirected: true,
                 url: "http://testserver/ask/chat", headers: new Headers()};
const shell = new Response("offline shell");
const ctx = {
  URL, Response, Headers, Promise,
  self: {location: {origin: "http://testserver"},
         addEventListener: (name, handler) => { handlers[name] = handler; }},
  fetch: async () => {
    fetches++;
    if (offline) throw new Error("offline");
    return resumed;
  },
  caches: {open: async () => ({match: async key => {
    matches.push(key);
    return key === "/offline" ? shell : undefined;
  }})}
};
vm.runInNewContext(source, ctx);
async function navigate(path, pre) {
  let result;
  handlers.fetch({request: {url: "http://testserver" + path, method: "GET", mode: "navigate"},
                  preloadResponse: Promise.resolve(pre),
                  respondWith: value => { result = value; }});
  return result;
}
(async () => {
  for (const path of ["/ask", "/ask?new=1", "/ask/chat"]) {
    assert.equal(await navigate(path), resumed);
    assert.equal(await navigate(path, resumed), resumed);
  }
  assert.equal(fetches, 3);
  assert.deepEqual(matches, []); // no Ask page is ever cached
  offline = true;
  for (const path of ["/ask", "/ask?new=1", "/ask/chat"]) {
    assert.equal(await navigate(path), shell);
  }
  assert(!matches.some(key => String(key).includes("/ask")));
  assert.equal(await navigate("/ask/chat/stream"), undefined);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run([shutil.which("node"), "-e", script], input=client.get("/sw.js").text,
                   text=True, check=True, capture_output=True)


def chips_of(d) -> list[str]:
    return re.findall(r'data-ask-q="([^"]*)"', d["message_html"])


LIBRARY_REPLY = "LIBRARY: Try **Kebab Palace** [E1]."


def test_chips_come_from_a_separate_call_cleaned_and_grounded(client, llm):
    llm.reply = LIBRARY_REPLY
    llm.suggest = ("- Zeig mir alle **Kebab** Berlin\nWeißt du noch, wo du das gesehen hast?\n"
                   "Mehr zu Sushi\n")
    d = done_of(ask_send(client))
    assert chips_of(d) == ["Zeig mir alle Kebab Berlin"]  # markdown, question, no-hit gone
    streamed, suggest = llm.calls[0], llm.calls[1]
    assert streamed["stream"] is True and suggest["stream"] is False
    assert "next searches" in suggest["messages"][0]["content"]
    assert "Kebab Palace" in suggest["messages"][1]["content"]
    assert "Eve" not in suggest["messages"][1]["content"]
    # stored with the answer: the chat page shows the same chips
    page = client.get(f"/ask/{d['chat_id']}", headers=LEON)
    assert "Zeig mir alle Kebab Berlin" in page.text


def test_grounding_is_scoped_to_the_user(client, llm):
    llm.reply = LIBRARY_REPLY
    llm.suggest = "Zeig mir Eve secret"  # only eve's source has these words
    d = done_of(ask_send(client))
    assert chips_of(d) == ["More about Kebab Palace"]  # dropped, fallback


@pytest.mark.parametrize("how", ["fails", "empty", "all_ungrounded"])
def test_fallback_chips_from_entries(client, llm, how):
    llm.reply = LIBRARY_REPLY
    if how == "fails":
        llm.suggest_status = 500
    elif how == "all_ungrounded":
        llm.suggest = "Mehr zu Sushi"
    d = done_of(ask_send(client))
    assert chips_of(d) == ["More about Kebab Palace"]


def test_fallback_chips_are_localized(client, llm, conn, lib):  # noqa: F811
    llm.reply = LIBRARY_REPLY
    conn.execute("UPDATE users SET language = %s WHERE id = %s", ("de", lib["leon"]))
    conn.commit()
    assert "Mehr zu Kebab Palace" in chips_of(done_of(ask_send(client)))


def test_no_chips_when_nothing_was_retrieved(client, llm):
    llm.reply = "GENERAL: Nothing saved about that."
    llm.suggest_status = 500
    d = done_of(ask_send(client, text="quantum chromodynamics?"))
    assert chips_of(d) == [] and "ask-follow" not in d["message_html"]


def test_main_prompt_has_identity_and_no_followup_block(client, llm):
    llm.reply = LIBRARY_REPLY
    done_of(ask_send(client))
    system = llm.calls[0]["messages"][0]["content"]
    assert "You are reeldex" in system and "never ask the owner questions back" in system
    assert "FOLLOWUP" not in system
