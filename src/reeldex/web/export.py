"""Taking things out of the app: Ask answers (Markdown, WhatsApp text) and transcripts (SRT, text).

Pure functions on plain data, no I/O and no HTML. Titles, transcript text and the model's answer
are untrusted; the outputs are plain text for the clipboard or a download, never rendered as HTML.

An answer is a list of parts (see `ask.resolve_answer`, flattened by the web app):
    {"kind": "general" | "library", "text": str,
     "entries": [{"n": int, "title": str, "where": str, "url": str}],
     "sources": [{"title": str, "url": str, "t": float | None}]}
`url` is "" when there is no safe link.
"""

import re
import unicodedata

_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f  ]")
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)


def one_line(text) -> str:
    """Whitespace (including newlines) collapsed to single spaces; control characters dropped."""
    return " ".join(_CTRL.sub("", str(text or "")).split())


def ascii_filename(title, ext: str, default: str = "export", limit: int = 60) -> str:
    """A safe ASCII file name for Content-Disposition: letters, digits, dot, dash, underscore."""
    folded = unicodedata.normalize("NFKD", str(title or "")).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9]+", "-", folded).strip("-")[:limit].strip("-") or default
    return f"{stem}.{ext.lstrip('.')}"


_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def answer_filename(question, day: str) -> str:
    """reeldex-ask-<question slug>-<day>.md; without the slug if nothing ASCII is left."""
    text = unicodedata.normalize("NFC", str(question or "")).lower().translate(_UMLAUTS)
    slug = ascii_filename(text, "md", "")[: -len(".md")]
    return "-".join(x for x in ("reeldex-ask", slug, day) if x) + ".md"


def clock(seconds) -> str:
    """0:12 / 1:02:03 for a link label."""
    s = max(0, int(seconds or 0))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ---- answers ---------------------------------------------------------------------------------


def _md_label(text) -> str:
    return one_line(text).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _md_url(url: str) -> str:
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _md_link(title, url: str) -> str:
    label = _md_label(title) or url
    return f"[{label}]({_md_url(url)})" if url else label


def _source_label(s: dict) -> str:
    title = one_line(s.get("title")) or "?"
    return f"{title} ({clock(s['t'])})" if s.get("t") is not None else title


def answer_markdown(parts: list[dict], labels: dict, question: str | None = None) -> str:
    """The answer as Markdown. `labels` has "general" (the not-from-your-library tag) and
    "sources" (the heading of the reference list)."""
    out: list[str] = []
    if question and one_line(question):
        out += [f"# {one_line(question)}", ""]
    seen: set[tuple] = set()
    refs: list[dict] = []
    for p in parts:
        text = str(p.get("text") or "").strip()
        if p.get("kind") == "general":
            if text:
                out += [f"_{labels['general']}_", "", text, ""]
            continue
        if text:
            out += [text, ""]
        for it in p.get("entries") or []:
            line = _md_link(it.get("title"), it.get("url") or "")
            where = one_line(it.get("where"))
            out.append(f"{it.get('n', '-')}. {line}" + (f" - {where}" if where else ""))
        if p.get("entries"):
            out.append("")
        for s in p.get("sources") or []:
            key = (s.get("title"), s.get("url"), s.get("t"))
            if key not in seen:
                seen.add(key)
                refs.append(s)
    if refs:
        out += [f"**{labels['sources']}**", ""]
        out += [f"- {_md_link(_source_label(s), s.get('url') or '')}" for s in refs]
        out.append("")
    return "\n".join(out).strip() + "\n"


def _wa_text(text: str) -> str:
    """The model's **bold** becomes WhatsApp *bold*; stray Markdown links are left as text."""
    return _BOLD.sub(lambda m: "*" + m.group(1).replace("*", "").strip() + "*", text).strip()


def _wa_plain(text) -> str:
    return one_line(text).replace("*", "").replace("_", " ")


def answer_whatsapp(parts: list[dict], labels: dict) -> str:
    """WhatsApp formatting: *bold*, _italic_, no Markdown links, references as "title: URL"."""
    out: list[str] = []
    seen: set[tuple] = set()
    refs: list[dict] = []
    for p in parts:
        text = _wa_text(str(p.get("text") or ""))
        if p.get("kind") == "general":
            if text:
                out += [f"_{labels['general']}_", text, ""]
            continue
        if text:
            out += [text, ""]
        for it in p.get("entries") or []:
            line = f"{it.get('n', '-')}. *{_wa_plain(it.get('title')) or '?'}*"
            where = _wa_plain(it.get("where"))
            if where:
                line += f" - {where}"
            if it.get("url"):
                line += f": {it['url']}"
            out.append(line)
        if p.get("entries"):
            out.append("")
        for s in p.get("sources") or []:
            key = (s.get("title"), s.get("url"), s.get("t"))
            if key not in seen:
                seen.add(key)
                refs.append(s)
    if refs:
        out += [f"*{labels['sources']}*"]
        for s in refs:
            label = _wa_plain(_source_label(s))
            out.append(f"{label}: {s['url']}" if s.get("url") else label)
        out.append("")
    return "\n".join(out).strip() + "\n"


# ---- transcripts -----------------------------------------------------------------------------


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def clean_segments(segments) -> list[dict]:
    """[{start, end, text}] ordered by start; empty text and segments without a start dropped.
    A missing, earlier or equal end becomes the next segment's start, else start + 2 s."""
    rows = []
    for s in segments or []:
        if not isinstance(s, dict):
            continue
        text = one_line(s.get("text"))
        start = _num(s.get("start"))
        if text and start is not None and start >= 0:
            rows.append({"start": start, "end": _num(s.get("end")), "text": text})
    rows.sort(key=lambda r: r["start"])  # stable: equal starts keep their order
    for i, r in enumerate(rows):
        end = r["end"]
        if end is None or end <= r["start"]:
            nxt = rows[i + 1]["start"] if i + 1 < len(rows) else None
            end = nxt if nxt is not None and nxt > r["start"] else r["start"] + 2.0
        r["end"] = end
    return rows


def srt_time(seconds: float) -> str:
    """HH:MM:SS,mmm (hours may exceed two digits only past 99 h)."""
    ms = max(0, round(float(seconds) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def transcript_srt(segments) -> str:
    """A real SRT file: numbered cues from 1, blank line between them. "" without usable cues."""
    cues = []
    for n, r in enumerate(clean_segments(segments), 1):
        cues.append(f"{n}\n{srt_time(r['start'])} --> {srt_time(r['end'])}\n{r['text']}\n")
    return "\n".join(cues)


def transcript_text(segments) -> str:
    """Plain text, one segment per line, in the order they are spoken. Untimed text (articles)
    is kept too."""
    lines = []
    timed = [s for s in segments or [] if isinstance(s, dict) and _num(s.get("start")) is not None]
    if timed:
        lines = [r["text"] for r in clean_segments(segments)]
    else:
        lines = [one_line(s.get("text")) for s in segments or [] if isinstance(s, dict)]
        lines = [x for x in lines if x]
    return "\n".join(lines) + ("\n" if lines else "")
