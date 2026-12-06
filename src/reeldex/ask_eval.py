"""`reeldex ask-eval`: run a fixed question set through the real Ask pipeline and measure it.

Read-only measurement for prompt work: retrieve -> prompt -> answer call -> parse -> next-search
chips -> resolve citations, all through the same functions the web app uses (`web/ask.py`). The
database is opened read-only and nothing outside `--out` is written (no chats, jobs, notes).
Failed checks are data, not errors; the exit code is 0 when the run was carried out.

Question file (JSON): {"user": name, "cases": [{"id": str, "turns": [{"q": str, "lang": "de"|"en",
"expect_any": [str], "expect_all": [str], "expect_none": bool, "min_cited": int,
"forbid": [str], "judge": str}]}]}. Every turn key but `q` is optional. A case is one chat: the
earlier turns are the history of the later ones, shaped as the app stores messages.

Outputs in `--out`: results.jsonl (one line per turn), report.md, meta.json.
`reeldex ask-eval --compare RUN_A RUN_B` compares two finished runs (writes RUN_B/compare.md).
"""

import json
import re
import sys
import time
from pathlib import Path

from . import evalkit, llm
from .config import get_settings
from .textlang import detect_lang
from .web import ask

CHECKS = ["answered", "no_marker_leak", "expect_any", "expect_all", "expect_none", "min_cited",
          "forbid", "no_question_back", "language", "chips_ok", "citations_valid", "markup_ok",
          "chips_language", "no_chips_without_citation", "general_filler", "carryover",
          "candidate_from_code"]

# The protocol's markers anywhere, or any other capitals-plus-colon label at the start of a line
# (a small model turns a rule's heading into a marker of its own: "NOTHING FOUND: ...").
LEAK = re.compile(r"(?:LIBRARY|GENERAL|FOLLOW[ -]?UP)\s*\**\s*:|(?m:^[*_ ]*[A-Z][A-Z ]{3,}\**:)")
# A library part without tags is fine when it says nothing was found.
NOTHING_FOUND = re.compile(
    r"\b(?:nothing|no\s+(?:saved|matching|results?|videos?|entries|items?|places?)|not\s+found|"
    r"(?:couldn't|could\s+not|didn't|did\s+not|haven't|have\s+not)\s+(?:find|saved?|found)|"
    r"keine?n?|nichts|nicht\s+(?:gefunden|gespeichert)|"
    r"(?:fand|finde|gefunden|gespeichert)\b.*\bnicht)\b", re.I)
# "I can't find ..." is not an offer although ASSISTANT_OFFER matches "I can".
CANT = re.compile(
    r"\bi\s+(?:can(?:'|’)?t|cannot|can\s+not)\b|\bich\s+kann\b.*\b(?:nicht|kein\w*)\b", re.I)
# Left behind where citation tags were cut out, or a bold that never closes.
STRAY = re.compile(r",\s*\.|[ \t][,;:.!?](?!\.)|[,;:]\s*[,;:]|[ \t]{2,}|\(\s*\)")
CHIP_MD = re.compile(r"[*_`~#>\[\]]")
SENTENCE = re.compile(r"[^.!?\n]+[.!?]*")

def visible_text(answer: dict) -> str:
    return "\n".join(p["text"] for p in answer.get("parts") or [] if p.get("text"))


def _res(ok: bool | None, detail: str = "") -> dict:
    return {"status": "n-a" if ok is None else "pass" if ok else "fail", "detail": detail}


def markup_problem(parts: list[dict]) -> str | None:
    """Why a part's visible text looks broken (unbalanced bold, stray punctuation), else None."""
    for p in parts:
        t = p.get("text") or ""
        if t.count("**") % 2:
            return f"unbalanced **: {t[:60]!r}"
        if m := STRAY.search(t):
            near = t[max(0, m.start() - 20):m.end() + 10]
            return f"stray punctuation {m.group(0)!r}: ...{near!r}"
    return None


def question_back(text: str, parts: list[dict]) -> str | None:
    """Why the visible answer asks or offers something to the owner, else None."""
    stripped = re.sub(r"[\s*_`\"'»«)\]]+$", "", text)
    if stripped.endswith("?"):
        return "ends with a question"
    for p in parts:
        for m in SENTENCE.finditer(p.get("text") or ""):
            sent = m.group(0).strip()
            if sent.endswith("?") and (ask.ASSISTANT_OFFER.search(sent)
                                       or ask.ASKS_THE_USER.search(sent)):
                return f"asks the owner: {sent[:80]}"
            if ask.ASSISTANT_OFFER.search(sent) and not CANT.search(sent):
                return f"offers: {sent[:80]}"
    return None


def bad_chip(chip: str) -> str | None:
    if not chip.strip():
        return "empty"
    if len(chip) > 120:
        return "over 120 chars"
    if CHIP_MD.search(chip):
        return "markdown"
    if chip.rstrip().endswith("?"):
        return "is a question"
    if ask._followups([chip]) != [chip]:
        return "fails the ask.py chip filters"
    return None


def compute_checks(turn: dict, ans: dict) -> dict[str, dict]:
    """The deterministic checks of one turn. `ans`: parts, cited_titles, cited_entry_ids,
    n_cited (entries + sources), chips [{text, origin}], invalid_tags, error."""
    parts, text = ans["parts"], visible_text(ans)
    said = any((p.get("text") or "").strip() for p in parts)
    out: dict[str, dict] = {"answered": _res(said, ans.get("error") or f"{len(parts)} parts")}
    if ans.get("error"):
        return {**{c: _res(None, "no answer") for c in CHECKS}, **out}
    titles = [t.lower() for t in ans["cited_titles"]]
    leak = LEAK.search(text)
    out["no_marker_leak"] = _res(not leak, leak.group(0) if leak else "")

    def has(needle: str) -> bool:
        return any(needle.lower() in t for t in titles)

    any_, all_ = turn.get("expect_any"), turn.get("expect_all")
    out["expect_any"] = _res(None if not any_ else any(has(x) for x in any_),
                             f"cited entries: {len(titles)}")
    miss = [x for x in all_ or [] if not has(x)]
    out["expect_all"] = _res(None if not all_ else not miss,
                             "missing: " + ", ".join(miss) if miss else "")
    if turn.get("expect_none"):
        claims = [p for p in parts if p["kind"] == "library"
                  and (p["entries"] or p["sources"] or not NOTHING_FOUND.search(p["text"]))]
        out["expect_none"] = _res(
            not claims and not ans["n_cited"],
            f"cited {ans['n_cited']}, library parts claiming items: {len(claims)}")
    else:
        out["expect_none"] = _res(None)
    n = len(ans["cited_entry_ids"])
    out["min_cited"] = _res(None if turn.get("min_cited") is None else n >= turn["min_cited"],
                            f"{n} distinct cited entries")
    hit = [f for f in turn.get("forbid") or [] if f.lower() in text.lower()]
    out["forbid"] = _res(None if not turn.get("forbid") else not hit,
                         "found: " + ", ".join(hit) if hit else "")
    why = question_back(text, parts)
    out["no_question_back"] = _res(why is None, why or "")
    lang = turn.get("lang")
    got, de, en = detect_lang(text)
    ok = None if lang not in ("de", "en") or got is None else got == lang
    out["language"] = _res(ok, f"detected {got} (de {de}, en {en})")
    chips = ans["chips"]
    if not chips:
        out["chips_ok"] = _res(None, "no chips")
    else:
        bad = [f"{c['text'][:40]!r}: {w}" for c in chips if (w := bad_chip(c["text"]))]
        fb = sum(c["origin"] == "fallback" for c in chips)
        out["chips_ok"] = _res(not bad, f"{len(chips)} chips, {fb} fallback"
                               + ("; " + "; ".join(bad) if bad else ""))
    out["citations_valid"] = _res(ans["invalid_tags"] == 0, f"{ans['invalid_tags']} unknown tags")
    bad = markup_problem(parts)
    out["markup_ok"] = _res(bad is None, bad or "")
    # Informational: the chips follow the library's mixed languages, so a count, never a failure.
    seen = [detect_lang(c["text"])[0] for c in chips]
    signal = [x for x in seen if x]
    wrong = sum(x != lang for x in signal)
    out["chips_language"] = _res(
        None if lang not in ("de", "en") or not signal else True,
        f"{wrong} of {len(signal)} chips not in {lang} (informational)")
    out["no_chips_without_citation"] = _res(
        not (chips and not ans["n_cited"]), f"{len(chips)} chips, {ans['n_cited']} cited")
    filler = int(
        any(p["kind"] == "library" and (p["entries"] or p["sources"]) for p in parts)
        and any(p["kind"] == "general" and (p.get("text") or "").strip() for p in parts))
    out["general_filler"] = _res(filler == 0, f"{filler} answers with a library part and a "
                                 "general part (informational)")
    prev = ans.get("prev_cited")
    if not prev or not (prev["entries"] or prev["sources"]):
        out["carryover"] = _res(None, "first turn or the previous answer cited nothing")
    else:
        ctx = set(ans.get("context_ids") or [])
        missing = [i for i in [*prev["entries"], *prev["sources"]] if i not in ctx]
        out["carryover"] = _res(
            not missing, f"{len(prev['entries']) + len(prev['sources']) - len(missing)} of "
            f"{len(prev['entries']) + len(prev['sources'])} previously cited items in the context")
    out["candidate_from_code"] = candidate_from_code(parts, ans)
    return out


def candidate_from_code(parts: list[dict], ans: dict) -> dict:
    """A "closest saved item" for a name that is not saved must be one the context's candidate
    line named (`Retrieved.candidates`, decided in code). n-a unless the answer has a library part
    that says nothing was found (NOTHING_FOUND) and still cites an entry: that is how the answer
    presents a similar item. Then every entry cited in such parts must be in
    `ans["candidate_ids"]` (ids of the candidate line; empty when the context had none), else
    fail. Limits: it recognises the situation only by the nothing-found wording and the
    citation, so a similar item named without a tag, or in a part that does not say "nothing",
    is not seen; and an answer that says "nothing about X" and cites a real match for another
    part of the question fails (a false alarm)."""
    allowed = {str(i) for i in ans.get("candidate_ids") or []}
    shown = [p for p in parts if p.get("kind") == "library" and p.get("entries")
             and NOTHING_FOUND.search(p.get("text") or "")]
    if not shown:
        return _res(None, "no nothing-found part that cites an entry")
    bad = [str(e) for p in shown for e in p["entries"] if str(e) not in allowed]
    return _res(not bad, f"{len(bad)} cited entries not on the candidate line "
                f"({len(allowed)} candidates)")


def load_questions(path: Path) -> dict:
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError("questions file needs a 'cases' list")
    for c in data["cases"]:
        if not isinstance(c.get("id"), str) or not isinstance(c.get("turns"), list):
            raise ValueError("every case needs a string 'id' and a 'turns' list")
        for t in c["turns"]:
            if not isinstance(t.get("q"), str) or not t["q"].strip():
                raise ValueError(f"case {c['id']}: every turn needs a 'q' string")
    return data


def run_turn(conn, settings, uid, turn: dict, history: list[dict]) -> tuple[dict, dict | None]:
    """One turn through the app's pipeline. Returns (result fields, assistant content or None)."""
    q = turn["q"]
    rec: dict = {"q": q, "lang": turn.get("lang"), "error": None, "timings": {}}
    ans = {"parts": [], "cited_titles": [], "cited_entry_ids": [], "n_cited": 0, "chips": [],
           "invalid_tags": 0, "error": None}

    def fail(msg: str):
        rec["error"] = ans["error"] = msg[:300]
        return {**rec, "checks": compute_checks(turn, ans)}, None

    t0 = time.monotonic()
    try:
        carry = ask.previous_cited(history)
        retrieved = ask.retrieve(conn, settings, uid, q, ask.previous_question(history),
                                 carry=carry)
    except Exception as e:  # noqa: BLE001  (one bad turn must not end the run)
        return fail(f"retrieve: {type(e).__name__}: {e}")
    ans["prev_cited"] = {"entries": carry[0], "sources": carry[1]}
    ans["candidate_ids"] = [str(retrieved.entries[a]["id"]) for _, a in retrieved.candidates]
    ans["context_ids"] = [str(r["id"]) for r in [*retrieved.entries.values(),
                                                  *retrieved.sources.values()]]
    messages = ask.build_messages(q, retrieved, history)
    rec["timings"]["retrieve_s"] = round(time.monotonic() - t0, 2)
    rec["context"] = retrieved.context
    rec["n_entries"], rec["n_sources"] = len(retrieved.entries), len(retrieved.sources)
    t0 = time.monotonic()
    try:
        res = llm.chat(settings, messages, max_tokens=ask.ASK_MAX_TOKENS,
                       timeout=settings.llm_timeout_s, temperature=ask.ANSWER_TEMPERATURE)
    except llm.LLMError as e:
        rec["timings"]["answer_s"] = round(time.monotonic() - t0, 2)
        return fail(f"answer: {type(e).__name__}: {e}")
    rec["timings"]["answer_s"] = round(time.monotonic() - t0, 2)
    rec["tokens"] = {"prompt": res.prompt_tokens, "completion": res.completion_tokens}
    raw = res.text[:20000]  # the app keeps no more than this (ASK_MAX_RAW)
    rec["raw"] = raw
    answer = ask.parse_reply(raw, retrieved)
    rec["parts"] = answer["parts"]
    ans["invalid_tags"] = sum(
        1 for grp in ask.REF_GROUP.findall(raw) for tok in ask._TOKEN_RE.findall(grp)
        if retrieved.resolve(tok) is None)
    if not answer["parts"]:  # the app shows an error and stores nothing
        return fail("the reply had no usable part")
    t0 = time.monotonic()
    chips, origin = ask.next_chips(settings, uid, q, answer, retrieved, turn.get("lang") or "en")
    rec["timings"]["chips_s"] = round(time.monotonic() - t0, 2)
    answer["followups"] = chips
    content = {**answer, "checked": {"entries": retrieved.n_entries,
                                     "transcripts": retrieved.n_transcripts}}
    view = ask.resolve_answer(conn, uid, content)
    ents = {str(r["row"]["id"]): ask.entry_title(r["row"]) for r in view["refs"]}
    srcs = {}
    for vp in view["parts"]:
        for s in vp["sources"]:
            srcs[(str(s["src"]["id"]), s["t"])] = s["title"]
    rec["cited"] = {"entries": [{"id": i, "title": t} for i, t in ents.items()],
                    "sources": [{"id": i, "t": t, "title": ttl} for (i, t), ttl in srcs.items()]}
    ans.update(parts=answer["parts"], cited_titles=list(ents.values()),
               cited_entry_ids=list(ents), n_cited=len(ents) + len(srcs),
               chips=[{"text": c, "origin": origin} for c in chips])
    rec["chips"] = ans["chips"]
    return {**rec, "checks": compute_checks(turn, ans)}, content


def run_cases(conn, settings, uid, data: dict, only: list[str], emit) -> int:
    n = 0
    for case in data["cases"]:
        if only and case["id"] not in only:
            continue
        history: list[dict] = []
        for i, turn in enumerate(case["turns"]):
            rec, content = run_turn(conn, settings, uid, turn, history)
            emit({"case": case["id"], "turn": i, **rec, "judge": turn.get("judge")})
            n += 1
            history.append({"role": "user", "content": {"text": turn["q"]}})
            if content is not None:
                history.append({"role": "assistant", "content": content})
    return n


def report_md(rows: list[dict], meta: dict) -> str:
    lines = [f"# ask-eval {meta.get('label') or ''}".rstrip(), "",
             f"commit `{meta.get('git_commit')}`, model `{meta.get('model')}`, "
             f"user `{meta.get('user')}`, {len(rows)} turns", "",
             "| check | pass | fail | n-a |", "|---|---|---|---|"]
    for c in CHECKS:
        st = [r["checks"].get(c, {}).get("status") for r in rows]
        lines.append(f"| {c} | {st.count('pass')} | {st.count('fail')} | {st.count('n-a')} |")
    lines.append("")
    for r in rows:
        lines += [f"## {r['case']} / turn {r['turn']}", "", f"**Q:** {r['q']}", ""]
        if r.get("error"):
            lines += [f"**Error:** {r['error']}", ""]
        else:
            lines += ["**Answer:**", ""] + [f"> {ln}" for ln in visible_text(r).split("\n")] + [""]
            cited = [e["title"] for e in r["cited"]["entries"]]
            cited += [s["title"] for s in r["cited"]["sources"]]
            lines.append("**Cited:** " + ("; ".join(cited) or "none"))
            lines.append("**Chips:** " + (" | ".join(
                f"{c['text']} ({c['origin']})" for c in r["chips"]) or "none"))
        failed = [f"{k} ({v['detail']})" for k, v in r["checks"].items() if v["status"] == "fail"]
        lines.append("**Failed checks:** " + (", ".join(failed) or "none"))
        if r.get("judge"):
            lines.append(f"**Judge:** {r['judge']}")
        lines.append("")
    return "\n".join(lines)


def compare(a: Path, b: Path) -> str:
    ra = {(r["case"], r["turn"]): r for r in evalkit.read_jsonl(a / "results.jsonl")}
    rb = {(r["case"], r["turn"]): r for r in evalkit.read_jsonl(b / "results.jsonl")}

    def count(rows, c, s):
        return sum(r["checks"].get(c, {}).get("status") == s for r in rows.values())

    lines = [f"# ask-eval compare: {a.name} -> {b.name}", "",
             "| check | A pass | A fail | B pass | B fail |", "|---|---|---|---|---|"]
    for c in CHECKS:
        lines.append(f"| {c} | {count(ra, c, 'pass')} | {count(ra, c, 'fail')} | "
                     f"{count(rb, c, 'pass')} | {count(rb, c, 'fail')} |")
    lines += ["", "## Changed turns", ""]
    changed = 0
    for key in sorted(set(ra) & set(rb)):
        for c in CHECKS:
            sa = ra[key]["checks"].get(c, {}).get("status")
            sb = rb[key]["checks"].get(c, {}).get("status")
            if sa != sb:
                kind = "improved" if sb == "pass" else "regressed" if sa == "pass" else "changed"
                lines.append(f"- {key[0]} / turn {key[1]}: {c} {sa} -> {sb} ({kind}): "
                             f"{rb[key]['checks'].get(c, {}).get('detail', '')}")
                changed += 1
    if not changed:
        lines.append("none")
    only = sorted(set(ra) ^ set(rb))
    if only:
        lines += ["", "Turns present in only one run: " + ", ".join(f"{k[0]}/{k[1]}" for k in only)]
    return "\n".join(lines) + "\n"


def main(args) -> int:
    if args.compare:
        a, b = (Path(p) for p in args.compare)
        for p in (a, b):
            if not (p / "results.jsonl").is_file():
                print(f"error: no results.jsonl in {p}", file=sys.stderr)
                return 2
        text = compare(a, b)
        (b / "compare.md").write_text(text)
        print(text)
        return 0
    if not args.questions:
        print("error: give --questions FILE (or --compare RUN_A RUN_B)", file=sys.stderr)
        return 2
    try:
        data = load_questions(Path(args.questions))
    except (OSError, ValueError) as e:
        print(f"error: cannot read the question file: {e}", file=sys.stderr)
        return 2
    settings = get_settings()
    user = args.user or data.get("user") or settings.default_user
    known = {c["id"] for c in data["cases"]}
    if unknown := [c for c in args.case or [] if c not in known]:
        print(f"error: unknown case id(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    try:
        conn = evalkit.open_readonly(settings)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 2
    out = evalkit.out_dir(args.out, "ask")
    started = evalkit.now_iso()
    rows: list[dict] = []
    try:
        row = conn.execute("SELECT id FROM users WHERE name = %s", (user,)).fetchone()
        if row is None:
            print(f"error: unknown user {user!r}", file=sys.stderr)
            return 2
        with (out / "results.jsonl").open("w") as f:

            def emit(rec):
                rows.append(rec)
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
                f.flush()
                nfail = sum(v["status"] == "fail" for v in rec["checks"].values())
                print(f"{rec['case']}/{rec['turn']}: " + (rec["error"] or f"{nfail} failed"))

            run_cases(conn, settings, row["id"], data, args.case or [], emit)
    finally:
        conn.rollback()
        conn.close()
    meta = {"label": args.label, "git_commit": evalkit.git_commit(), "model": settings.llm_model,
            "user": user, "cases": args.case or None, "started": started,
            "ended": evalkit.now_iso(),
            "questions_sha256": evalkit.sha256_file(Path(args.questions)),
            "settings": {"llm_timeout_s": settings.llm_timeout_s,
                         "web_semantic_search": settings.web_semantic_search,
                         "max_tokens": ask.ASK_MAX_TOKENS, "temperature": ask.ANSWER_TEMPERATURE,
                         "ctx_chars": ask.CTX_CHARS, "max_entries": ask.MAX_ENTRIES,
                         "max_sources": ask.MAX_SOURCES, "history_messages": ask.HISTORY_MESSAGES,
                         "history_chars": ask.HISTORY_CHARS},
            "prompt_sha256": {"system": evalkit.sha256_text(ask.SYSTEM_PROMPT),
                              "suggest": evalkit.sha256_text(ask.SUGGEST_PROMPT)}}
    evalkit.write_json(out / "meta.json", meta)
    (out / "report.md").write_text(report_md(rows, meta))
    print(f"wrote {out}")
    return 0
