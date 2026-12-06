"""`reeldex ask-eval`: every check, the pipeline reuse, compare, and that nothing is written."""

import json
from argparse import Namespace

import httpx
import pytest
from conftest import LLM_URL
from test_ask import lib  # noqa: F401  (the two-user library fixture)

from reeldex import ask_eval, db, evalkit
from reeldex.web import ask

pytestmark = pytest.mark.portable


def table_counts(conn) -> dict[str, int]:
    if db.is_sqlite(conn):
        q = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    else:
        q = "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = 'public'"
    names = [r["name"] for r in conn.execute(q).fetchall()]
    out = {n: conn.execute(f"SELECT count(*) AS n FROM {n}").fetchone()["n"]  # noqa: S608
           for n in sorted(names)}
    conn.rollback()
    return out


# ---- the checks -----------------------------------------------------------------------------


def part(text, kind="library", entries=(), sources=()):
    return {"kind": kind, "text": text, "entries": list(entries), "sources": list(sources)}


def answer(*parts, titles=(), chips=(), invalid=0, n_sources=0, error=None):
    return {"parts": list(parts), "cited_titles": list(titles),
            "cited_entry_ids": [f"id{i}" for i, _ in enumerate(titles)],
            "n_cited": len(titles) + n_sources,
            "chips": [{"text": c, "origin": "model"} for c in chips],
            "invalid_tags": invalid, "error": error}


def status(turn, ans, check):
    return ask_eval.compute_checks(turn, ans)[check]["status"]


GOOD = answer(part("You saved Kebab Palace and the park. They are in Berlin.", entries=["a"]),
              titles=["Kebab Palace", "Green park"], chips=["More about Hammer"])

CASES = [  # (check, turn, passing answer, failing answer)
    ("answered", {}, GOOD, answer(part("   "))),
    ("no_marker_leak", {}, GOOD, answer(part("Hello. **LIBRARY:** a thing"))),
    ("no_marker_leak", {}, GOOD, answer(part("text FOLLOWUP: more"))),
    ("no_marker_leak", {}, GOOD, answer(part("NOTHING FOUND: no such tool is saved"))),
    ("expect_any", {"expect_any": ["kebab", "nope"]}, GOOD, answer(part("x"), titles=["Hammer"])),
    ("expect_all", {"expect_all": ["kebab", "PARK"]}, GOOD,
     answer(part("x"), titles=["Kebab Palace"])),
    ("expect_none", {"expect_none": True}, answer(part("Nothing saved about that.")),
     GOOD),
    ("expect_none", {"expect_none": True}, answer(part("Nichts gefunden.")),
     answer(part("You saved a place for that."))),
    ("min_cited", {"min_cited": 2}, GOOD, answer(part("x"), titles=["Kebab Palace"])),
    ("forbid", {"forbid": ["pizza"]}, GOOD, answer(part("Try the PIZZA place."))),
    ("no_question_back", {}, GOOD, answer(part("Found two. Which one do you prefer?"))),
    ("no_question_back", {}, GOOD, answer(part("Found two. Would you like details? More text."))),
    ("no_question_back", {}, answer(part("I can't find anything.")),
     answer(part("Shall I look for more."))),
    ("language", {"lang": "en"}, GOOD, answer(part("Du hast das nicht gespeichert, ich habe es"))),
    ("language", {"lang": "de"}, answer(part("Du hast das gespeichert, es ist nicht viel.")),
     GOOD),
    ("chips_ok", {}, GOOD, answer(part("x"), chips=["Is this one good?"])),
    ("chips_ok", {}, GOOD, answer(part("x"), chips=["**Bold** chip"])),
    ("chips_ok", {}, GOOD, answer(part("x"), chips=["a" * 121])),
    ("chips_ok", {}, GOOD, answer(part("x"), chips=["Would you like pasta"])),
    ("citations_valid", {}, GOOD, answer(part("x"), invalid=2)),
    ("markup_ok", {}, GOOD, answer(part("**Foo Tool is a thing."))),
    ("markup_ok", {}, GOOD, answer(part("Foo is in essen,."))),
    ("markup_ok", {}, GOOD, answer(part("Foo is in essen , bar."))),
    ("markup_ok", {}, answer(part("**Foo** is, ok... fine.")), answer(part("two  spaces"))),
    ("no_chips_without_citation", {}, answer(part("Nichts."), chips=[]),
     answer(part("Nichts."), chips=["More about Hammer"])),
    ("general_filler", {}, GOOD,
     answer(part("Saved.", entries=["a"]), part("Many places also ...", kind="general"),
            titles=["A"])),
]


@pytest.mark.parametrize(("check", "turn", "ok", "bad"), CASES)
def test_check_passes_and_fails(check, turn, ok, bad):
    assert status(turn, ok, check) == "pass"
    assert status(turn, bad, check) == "fail"


def test_general_filler_reports_a_count_and_a_general_only_answer_is_fine():
    only_general = answer(part("Doner is Turkish.", kind="general"))
    assert status({}, only_general, "general_filler") == "pass"
    both = answer(part("Saved.", entries=["a"]), part("Filler.", kind="general"))
    res = ask_eval.compute_checks({}, both)["general_filler"]
    assert res["status"] == "fail" and res["detail"].startswith("1 answers")


def test_chips_language_is_informational():
    de = {"lang": "de"}
    ok = answer(part("x"), chips=["Zeig mir alle Orte"], titles=["a"])
    bad = answer(part("x"), chips=["Show me all the places", "Kebab"], titles=["a"])
    assert status(de, ok, "chips_language") == "pass"
    res = ask_eval.compute_checks(de, bad)["chips_language"]
    assert res["status"] == "pass" and res["detail"].startswith("1 of 1 chips not in de")
    assert status({}, ok, "chips_language") == "n-a"  # no lang
    assert status(de, answer(part("x"), chips=["Kebab"]), "chips_language") == "n-a"  # no signal
    assert status(de, answer(part("x")), "chips_language") == "n-a"  # no chips


def test_carryover_needs_the_previous_citations_in_the_context():
    def with_ctx(prev, ctx):
        a = answer(part("x"))
        a["prev_cited"], a["context_ids"] = prev, ctx
        return a

    prev = {"entries": ["e1", "e2"], "sources": ["s1"]}
    assert status({}, with_ctx(prev, ["e1", "e2", "s1", "e9"]), "carryover") == "pass"
    bad = ask_eval.compute_checks({}, with_ctx(prev, ["e1", "e9"]))["carryover"]
    assert bad["status"] == "fail" and bad["detail"].startswith("1 of 3")
    assert status({}, with_ctx(None, []), "carryover") == "n-a"  # first turn
    assert status({}, with_ctx({"entries": [], "sources": []}, []), "carryover") == "n-a"


def test_checks_are_na_without_their_expectation():
    res = ask_eval.compute_checks({}, GOOD)
    for c in ("expect_any", "expect_all", "expect_none", "min_cited", "forbid", "language"):
        assert res[c]["status"] == "n-a"
    assert answer(part("x"), chips=[]) and status({}, answer(part("x")), "chips_ok") == "n-a"


def test_an_error_turn_fails_answered_and_skips_the_rest():
    res = ask_eval.compute_checks({"forbid": ["x"]}, answer(error="answer: down"))
    assert res["answered"] == {"status": "fail", "detail": "answer: down"}
    assert {v["status"] for k, v in res.items() if k != "answered"} == {"n-a"}


def test_expect_none_counts_cited_sources_too():
    a = answer(part("Nothing saved.", sources=[{"id": "s", "t": None}]), n_sources=1)
    assert status({"expect_none": True}, a, "expect_none") == "fail"


# ---- the run --------------------------------------------------------------------------------


class Script:
    """The fake chat server: answers come from `replies` in order, chips from `suggest`."""

    def __init__(self):
        self.replies: list = []
        self.suggest = "Kebab Palace Berlin\nHammer nails\nKebab Sushi"
        self.calls: list[dict] = []
        self.answers: list[dict] = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.calls.append(body)
        if body["max_tokens"] == ask.SUGGEST_MAX_TOKENS:
            if isinstance(self.suggest, Exception):
                raise self.suggest
            return httpx.Response(200, json={"choices": [{"message": {"content": self.suggest}}]})
        self.answers.append(body)
        reply = self.replies.pop(0) if self.replies else "LIBRARY: nothing."
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json={
            "choices": [{"message": {"content": reply}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3}})


@pytest.fixture
def script(fake_services):
    s = Script()
    fake_services.router.post(f"{LLM_URL}/v1/chat/completions").mock(side_effect=s)
    return s


@pytest.fixture
def env(settings, lib, monkeypatch, tmp_path):  # noqa: F811
    s = settings.model_copy(update={"web_semantic_search": False})
    monkeypatch.setattr(ask_eval, "get_settings", lambda: s)

    def run(cases, out=None, label=None, only=None, user="leon"):
        qf = tmp_path / "q.json"
        qf.write_text(json.dumps({"user": user, "cases": cases}))
        out = out or tmp_path / "run"
        args = Namespace(questions=str(qf), user=None, out=str(out), label=label, case=only,
                         compare=None)
        return ask_eval.main(args), out

    return run


def rows_of(out):
    return evalkit.read_jsonl(out / "results.jsonl")


QUESTIONS = [{"id": "kebab", "turns": [
    {"q": "which kebab places did I save in Berlin?", "lang": "en", "expect_any": ["kebab"],
     "min_cited": 1, "judge": "mentions the place"},
    {"q": "and what else in Berlin?", "lang": "en"}]}]


def test_run_writes_the_three_files_and_passes_history_on(env, script):
    script.replies = ["LIBRARY: You saved **Kebab Palace** [E1] and a park [E2].",
                      "LIBRARY: Nothing else."]
    rc, out = env(QUESTIONS, label="before")
    assert rc == 0
    r0, r1 = rows_of(out)
    assert r0["checks"]["expect_any"]["status"] == "pass"
    assert r0["checks"]["citations_valid"]["status"] == "pass"
    assert r0["tokens"] == {"prompt": 7, "completion": 3}
    assert {"retrieve_s", "answer_s", "chips_s"} <= set(r0["timings"])
    assert "Kebab Palace" in r0["context"] and r0["raw"].startswith("LIBRARY:")
    assert len(r0["cited"]["entries"]) == 2 and r0["judge"] == "mentions the place"
    # turn 2 carries turn 1 as the app stores it: user text, assistant parts with markers
    msgs = script.answers[1]["messages"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
    assert msgs[1]["content"] == QUESTIONS[0]["turns"][0]["q"]
    assert msgs[2]["content"].startswith("LIBRARY: You saved")
    # the previous answer's citations reached turn 2's context, and the check saw them
    assert r1["checks"]["carryover"]["status"] == "pass"
    assert r0["checks"]["carryover"]["status"] == "n-a"
    # the answer call uses the app's limits
    assert script.answers[0]["max_tokens"] == ask.ASK_MAX_TOKENS
    assert script.answers[0]["temperature"] == ask.ANSWER_TEMPERATURE
    meta = json.loads((out / "meta.json").read_text())
    assert meta["label"] == "before" and meta["questions_sha256"] and meta["started"]
    assert "| answered | 2 | 0 | 0 |" in (out / "report.md").read_text()
    assert "mentions the place" in (out / "report.md").read_text()


def test_chips_go_through_the_apps_code_path(env, script, monkeypatch):
    seen = []
    real = ask.next_chips
    monkeypatch.setattr(ask, "next_chips", lambda *a, **k: seen.append(a) or real(*a, **k))
    script.replies = ["LIBRARY: **Kebab Palace** [E1]."]
    rc, out = env([{"id": "c", "turns": [{"q": "kebab berlin", "lang": "en"}]}])
    assert rc == 0 and len(seen) == 1
    chips = rows_of(out)[0]["chips"]
    assert [c["origin"] for c in chips] == ["model", "model"]
    assert chips[0]["text"] == "Kebab Palace Berlin"
    # an ungrounded or failed suggestion call falls back to "More about <title>"
    script.replies = ["LIBRARY: **Kebab Palace** [E1]."]
    script.suggest = httpx.ConnectError("down")
    rc, out2 = env([{"id": "c", "turns": [{"q": "kebab berlin", "lang": "en"}]}])
    chips = rows_of(out2)[0]["chips"]
    assert chips and {c["origin"] for c in chips} == {"fallback"}
    assert chips[0]["text"].startswith("More about ")


def test_an_llm_error_is_recorded_and_the_run_goes_on(env, script):
    script.replies = [httpx.ConnectError("down"), "LIBRARY: Nothing saved."]
    rc, out = env([{"id": "a", "turns": [{"q": "kebab"}, {"q": "kebab again"}]}])
    assert rc == 0
    r0, r1 = rows_of(out)
    assert "answer:" in r0["error"] and r0["checks"]["answered"]["status"] == "fail"
    assert r1["error"] is None
    # the failed turn's question is still part of the history, as in the app
    assert [m["role"] for m in script.answers[1]["messages"]] == ["system", "user", "user"]


def test_case_filter_and_bad_input(env, script, tmp_path):
    cases = QUESTIONS + [{"id": "other", "turns": [{"q": "hammer"}]}]
    rc, out = env(cases, only=["other"])
    assert rc == 0 and [r["case"] for r in rows_of(out)] == ["other"]
    assert env(cases, only=["nope"], out=tmp_path / "x")[0] == 2
    assert env(cases, user="nobody", out=tmp_path / "y")[0] == 2


def test_compare_reports_the_changed_turn(env, script, tmp_path):
    cases = [{"id": "k", "turns": [{"q": "kebab berlin", "forbid": ["pizza"]}]}]
    script.replies = ["LIBRARY: **Kebab Palace** [E1]."]
    _, a = env(cases, out=tmp_path / "a")
    script.replies = ["LIBRARY: **Kebab Palace** [E1]. Pizza too."]
    _, b = env(cases, out=tmp_path / "b")
    rc = ask_eval.main(Namespace(compare=[str(a), str(b)], questions=None))
    text = (b / "compare.md").read_text()
    assert rc == 0 and "k / turn 0: forbid pass -> fail (regressed)" in text
    assert "| forbid | 1 | 0 | 0 | 1 |" in text


def test_nothing_is_written_and_a_writable_connection_is_refused(
        env, script, settings, conn, monkeypatch, tmp_path):
    script.replies = ["LIBRARY: **Kebab Palace** [E1]."] * 2
    before = table_counts(conn)
    rc, _ = env(QUESTIONS)
    assert rc == 0 and table_counts(conn) == before

    real = db.connect

    class Writable:  # ignores `read_only = True`, like a connection that is not read-only
        def __init__(self):
            self._c = real(settings)

        read_only = property(lambda self: True, lambda self, v: None)

        def __getattr__(self, name):
            return getattr(self._c, name)

    monkeypatch.setattr(db, "connect", lambda *a, **k: Writable())
    with pytest.raises(evalkit.NotReadOnly):
        evalkit.open_readonly(settings)
    out = tmp_path / "refused"
    rc, _ = env(QUESTIONS, out=out)
    assert rc == 2 and not (out / "results.jsonl").exists()
    assert table_counts(conn) == before


def test_language_heuristic():
    assert ask_eval.detect_lang("Du hast das nicht gespeichert")[0] == "de"
    assert ask_eval.detect_lang("You have not saved this")[0] == "en"
    assert ask_eval.detect_lang("Kebab Palace")[0] is None


def test_candidate_from_code():
    nothing = part("Nothing saved with that name, it may be spelled differently. "
                   "Closest: **Zorbix** [E1].", entries=["e1"])
    ans = answer(nothing, titles=["Zorbix"])
    ans["candidate_ids"] = ["e1"]
    assert status({}, ans, "candidate_from_code") == "pass"
    ans["candidate_ids"] = ["e2"]  # the line named another item
    assert status({}, ans, "candidate_from_code") == "fail"
    ans["candidate_ids"] = []  # no candidate line at all
    assert status({}, ans, "candidate_from_code") == "fail"
    assert status({}, answer(part("Nothing saved with that name.")), "candidate_from_code") == "n-a"
    assert status({}, GOOD, "candidate_from_code") == "n-a"
