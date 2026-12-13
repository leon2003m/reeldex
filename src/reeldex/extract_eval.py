"""`reeldex extract-eval`: re-run the extraction prompt on stored inputs and measure it.

Read-only measurement for prompt work in `stages/extract.py`: the inputs (transcript, OCR, frame
descriptions, links, notes) come from the database via `load_inputs`, the model work is
`extract_source` ("writes nothing": it only SELECTs; the list gate and the follow-up calls were
checked too), and the result is compared with the extraction stored today, never stored itself.
The connection is read-only, so a stage that started writing would fail loudly. A bookmark-kind
source has no model call (see the stage's `run`): it is listed as skipped.

Outputs in `--out`: results.jsonl (per source), report.md, meta.json.
Metrics (per source and totals, for the stored and the new result; totals cover the sources that
were re-run successfully): entries by type; entries whose title and name are both absent from the
source data; entries without evidence; evidence quotes absent from the source data; entries with
confidence >= 0.9; entry summaries under 40 chars; pairs of entries with the same normalised name;
tool entries whose url is absent from the source data and links. "Absent" is matched loosely:
case-insensitive, punctuation and whitespace ignored.
`reeldex extract-eval --compare RUN_A RUN_B` compares the new results of two runs.
"""

import json
import re
import sys
from collections import Counter
from pathlib import Path

from . import entrykinds, evalkit, export
from .config import get_settings
from .kinds import BOOKMARK, source_kind
from .stages.base import StageContext
from .stages.extract import extract_source, load_inputs, system_prompt
from .storage import MediaStore

SHORT_SUMMARY = 40
COUNTS = ["entries", "title_not_in_source", "no_evidence", "quotes_not_in_source", "conf_ge_09",
          "short_summaries", "dup_pairs", "tool_url_not_in_source", "templates"]


def norm(s) -> str:
    """Loose form for matching: case-folded, only letters and digits."""
    return re.sub(r"[\W_]+", "", str(s or "").casefold())


def norm_url(u) -> str:
    return norm(re.sub(r"^\s*(?:https?://)?(?:www\.)?", "", str(u or ""), flags=re.I).rstrip("/"))


def kind_of(e: dict) -> str:
    """The kind label the model coined for an entry, folded as the registry would
    (entrykinds.key_of); "(none)" when it gave none, "(unusable)" when the registry would reject
    it. Places have no kind row: their label is still reported, for the measurement."""
    raw = e.get("kind_label")
    if not isinstance(raw, str) or not raw.strip():
        return "(none)"
    label = entrykinds.normalise(raw)
    return entrykinds.key_of(label) if label else "(unusable)"


def label(e: dict) -> str:
    return str(e.get("name") or e.get("title") or "").strip()


def haystack(source: dict, inp: dict) -> str:
    """The source's own text, normalised: caption, transcript, OCR, frame descriptions."""
    parts = [source.get("caption") or ""]
    parts += [str(sg.get("text") or "") for sg in inp["segments"] if isinstance(sg, dict)]
    parts += [o["text"] for o in inp["ocr"]] + [d["description"] for d in inp["descs"]]
    return norm("\n".join(parts))


def metrics(result: dict | None, hay: str, links: list[str]) -> dict:
    entries = [e for e in (result or {}).get("entries") or [] if isinstance(e, dict)]
    url_hay = hay + "".join(norm_url(x) for x in links)
    m = dict.fromkeys(COUNTS, 0)
    m["entries"] = len(entries)
    m["by_type"] = dict(Counter(str(e.get("type")) for e in entries))
    m["by_kind"] = dict(Counter(kind_of(e) for e in entries))  # the coined labels, folded
    names: Counter = Counter()
    for e in entries:
        wanted = [norm(e.get("title")), norm(e.get("name"))]
        if not any(w and w in hay for w in wanted):
            m["title_not_in_source"] += 1
        evidence = [ev for ev in e.get("evidence") or [] if isinstance(ev, dict)]
        m["no_evidence"] += not evidence
        m["quotes_not_in_source"] += sum(
            1 for ev in evidence if ev.get("quote") and norm(ev["quote"]) not in hay)
        m["conf_ge_09"] += (e.get("confidence") or 0) >= 0.9
        m["short_summaries"] += len(str(e.get("summary") or "").strip()) < SHORT_SUMMARY
        if norm(label(e)):
            names[norm(label(e))] += 1
        m["templates"] += len(e.get("templates") or [])
        url = norm_url(e.get("url"))
        m["tool_url_not_in_source"] += (
            e.get("type") == "tool" and bool(url) and url not in url_hay)
    m["dup_pairs"] = sum(n * (n - 1) // 2 for n in names.values())
    summary = str((result or {}).get("source_summary") or "").strip()
    m["source_summary_short"] = len(summary) < SHORT_SUMMARY
    return m


def total(ms: list[dict]) -> dict:
    t = {k: sum(m[k] for m in ms) for k in [*COUNTS, "source_summary_short"]}
    t["by_type"] = dict(sum((Counter(m["by_type"]) for m in ms), Counter()))
    t["by_kind"] = dict(sum((Counter(m.get("by_kind") or {}) for m in ms), Counter()))
    return t


def titles(result: dict | None) -> dict[str, str]:
    """normalised label -> label of a result's entries."""
    out = {}
    for e in (result or {}).get("entries") or []:
        if isinstance(e, dict) and norm(label(e)):
            out.setdefault(norm(label(e)), label(e))
    return out


def diff(old: dict | None, new: dict | None) -> tuple[list[str], list[str]]:
    a, b = titles(old), titles(new)
    return [b[k] for k in b if k not in a], [a[k] for k in a if k not in b]


def prompt_hashes(settings) -> dict:
    return {k: evalkit.sha256_text(system_prompt(settings, "NONCE", k, None))
            for k in ("video", "article", "photos")}


def pick_sources(conn, args, settings) -> list[dict]:
    found: list[dict] = []

    def add(src):
        if src["id"] not in {f["id"] for f in found}:
            found.append(src)

    for tok in args.source or []:
        src = export.find_source(conn, tok)
        if src is None:
            raise ValueError(f"unknown source ref: {tok}")
        add(src)
    user = args.user or settings.default_user
    if args.last:
        for src in export.last_sources(conn, user, args.last):
            add(src)
    if args.all:
        rows = conn.execute(
            "SELECT s.* FROM sources s JOIN users u ON u.id = s.user_id "
            "WHERE u.name = %s AND s.status = 'done' ORDER BY s.created_at, s.id", (user,))
        for src in rows.fetchall():
            add(src)
    return found


def eval_source(conn, settings, src: dict) -> dict:
    rec = {"ref": src.get("ref"), "id": str(src["id"]), "title": src.get("title"),
           "kind": source_kind(src), "new": None, "stats": None, "stored": None, "error": None,
           "skipped": None, "metrics": None}
    row = conn.execute("SELECT result, model FROM extractions WHERE source_id = %s",
                       (src["id"],)).fetchone()
    rec["stored"] = row["result"] if row else None
    rec["stored_model"] = row["model"] if row else None
    if rec["kind"] == BOOKMARK:  # the stage makes no model call for these
        rec["skipped"] = "bookmark: no model call"
        return rec
    try:
        ctx = StageContext(settings, conn, {}, src, MediaStore(settings.media_dir))
        inp = load_inputs(conn, src)
        result, stats = extract_source(ctx, inp, rec["kind"])
    except Exception as e:  # noqa: BLE001  (one failing source must not end the run)
        conn.rollback()
        rec["error"] = f"{type(e).__name__}: {e}"[:300]
        return rec
    rec["new"], rec["stats"] = result, stats
    hay = haystack(src, inp)
    rec["metrics"] = {"stored": metrics(rec["stored"], hay, inp["links"]),
                      "new": metrics(result, hay, inp["links"])}
    rec["added"], rec["removed"] = diff(rec["stored"], result)
    return rec


def metric_table(cols: dict[str, dict]) -> list[str]:
    names = list(cols)
    lines = ["| metric | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for k in [*COUNTS, "source_summary_short"]:
        lines.append(f"| {k} | " + " | ".join(str(cols[n][k]) for n in names) + " |")
    types = sorted({t for c in cols.values() for t in c["by_type"]})
    for t in types:
        lines.append(f"| type: {t} | " + " | ".join(str(cols[n]["by_type"].get(t, 0))
                                                  for n in names) + " |")
    kinds = sorted({k for c in cols.values() for k in c.get("by_kind") or {}})
    for k in kinds:
        lines.append(f"| kind: {k} | " + " | ".join(str((cols[n].get("by_kind") or {}).get(k, 0))
                                                   for n in names) + " |")
    return lines


def report_md(rows: list[dict], meta: dict) -> str:
    done = [r for r in rows if r["metrics"]]
    lines = [f"# extract-eval {meta.get('label') or ''}".rstrip(), "",
             f"commit `{meta.get('git_commit')}`, model `{meta.get('model')}`, "
             f"{len(rows)} sources, "
             f"{len(done)} re-run, {sum(bool(r['error']) for r in rows)} failed, "
             f"{sum(bool(r['skipped']) for r in rows)} skipped", "", "## Totals", ""]
    lines += metric_table({"stored": total([r["metrics"]["stored"] for r in done]),
                           "new": total([r["metrics"]["new"] for r in done])})
    for r in rows:
        lines += ["", f"## {r['ref']} {r['title'] or ''} ({r['kind']})", ""]
        if r["error"]:
            lines.append(f"Error: {r['error']}")
        elif r["skipped"]:
            lines.append(f"Skipped: {r['skipped']}")
        else:
            lines += metric_table(r["metrics"])
            lines += ["", "Added: " + ("; ".join(r["added"]) or "none"),
                      "Removed: " + ("; ".join(r["removed"]) or "none")]
    return "\n".join(lines) + "\n"


def compare(a: Path, b: Path) -> str:
    ra = {r["id"]: r for r in evalkit.read_jsonl(a / "results.jsonl")}
    rb = {r["id"]: r for r in evalkit.read_jsonl(b / "results.jsonl")}
    both = [k for k in rb if k in ra and ra[k]["metrics"] and rb[k]["metrics"]]
    lines = [f"# extract-eval compare: {a.name} -> {b.name}", "",
             f"{len(both)} sources in both", "", "## Totals (new results)", ""]
    lines += metric_table({"A": total([ra[k]["metrics"]["new"] for k in both]),
                           "B": total([rb[k]["metrics"]["new"] for k in both])})
    for k in both:
        added, removed = diff(ra[k]["new"], rb[k]["new"])
        lines += ["", f"## {rb[k]['ref']} {rb[k]['title'] or ''}", "",
                  "Added in B: " + ("; ".join(added) or "none"),
                  "Removed in B: " + ("; ".join(removed) or "none")]
    only = sorted(set(ra) ^ set(rb))
    if only:
        lines += ["", f"Sources in only one run: {len(only)}"]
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
    if not (args.source or args.last or args.all):
        print("error: give --source REF, --last N or --all (or --compare RUN_A RUN_B)",
              file=sys.stderr)
        return 2
    settings = get_settings()
    try:
        conn = evalkit.open_readonly(settings)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 2
    started = evalkit.now_iso()
    rows: list[dict] = []
    try:
        try:
            sources = pick_sources(conn, args, settings)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        if not sources:
            print("error: no sources selected", file=sys.stderr)
            return 2
        out = evalkit.out_dir(args.out, "extract")
        with (out / "results.jsonl").open("w") as f:
            for src in sources:
                rec = eval_source(conn, settings, src)
                rows.append(rec)
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
                f.flush()
                print(f"{rec['ref']}: " + (rec["error"] or rec["skipped"]
                                           or f"{rec['metrics']['new']['entries']} entries"))
    finally:
        conn.rollback()
        conn.close()
    meta = {"label": args.label, "git_commit": evalkit.git_commit(), "model": settings.llm_model,
            "started": started, "ended": evalkit.now_iso(),
            "sources": [r["ref"] for r in rows], "system_prompt_sha256": prompt_hashes(settings),
            "settings": {k: getattr(settings, k) for k in (
                "llm_max_tokens", "extract_llm_timeout_s", "extract_max_entries",
                "extract_input_budget_chars", "extract_max_chunks", "extract_followup_max_calls",
                "extract_followup_budget_s", "extract_list_gate", "extract_gate_llm")}}
    evalkit.write_json(out / "meta.json", meta)
    (out / "report.md").write_text(report_md(rows, meta))
    print(f"wrote {out}")
    return 0
