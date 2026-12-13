"""Stage 10: render an Obsidian-style vault (plain Markdown files, no symlinks).

Layout: sources/<slug>.md, tools/<slug>.md, places/<slug>.md, ideas/<slug>.md. Everything above
the `## Meine Notizen` heading is generated and rewritten; the heading and everything after it
are preserved byte-for-byte on re-render (created empty on first render). Notes keep their
file name once created (identified by `reeldex_id` in the frontmatter), so wikilinks stay valid
when titles change. Writes are atomic (temp file + os.replace) and skipped when unchanged.
"""

import json
import logging
import os
import re
import unicodedata
import uuid
from pathlib import Path

from .. import dates
from ..config import Settings
from ..geocode import is_pin, osm_url
from ..logging_setup import log
from ..sponsorblock import ranges_of
from .base import StageContext, register

logger = logging.getLogger(__name__)

PROTECTED_HEADING = "## Meine Notizen"
PROTECTED_RE = re.compile(rb"(?m)^## Meine Notizen[ \t]*\r?$")
TYPE_DIRS = {"tool": "tools", "place": "places", "idea": "ideas", "recipe": "recipes",
             "source": "sources"}  # fmt: skip
WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                    *(f"lpt{i}" for i in range(1, 10))}  # fmt: skip

LABELS = {
    "en": {"entries": "Entries", "links": "Links", "evidence": "Evidence", "sources": "Sources",
           "summary": "Summary", "by": "by", "notes": "Notes", "category": "Category",
           "address": "Address", "city": "City", "country": "Country", "url": "URL",
           "name": "Name", "frame": "frame", "location": "Location", "map": "map",
           "city_centre": "city centre", "kind": "Kind", "highlights": "Highlights",
           "maps": "Google Maps", "alias": "Also heard as", "servings": "Servings",
           "ingredients": "Ingredients", "steps": "Steps",
           "sponsor": "Sponsor segments (ignored for extraction)", "dates": "Dates",
           "when": "Timing", "assumed": "year assumed from the video's publish date"},
    "de": {"entries": "Einträge", "links": "Links", "evidence": "Belege", "sources": "Quellen",
           "summary": "Zusammenfassung", "by": "von", "notes": "Notiz", "category": "Kategorie",
           "address": "Adresse", "city": "Stadt", "country": "Land", "url": "URL",
           "name": "Name", "frame": "Frame", "location": "Standort", "map": "Karte",
           "city_centre": "Stadtmitte", "kind": "Art", "highlights": "Highlights",
           "maps": "Google Maps", "alias": "Auch gehört als", "servings": "Portionen",
           "ingredients": "Zutaten", "steps": "Schritte",
           "sponsor": "Sponsor-Abschnitte (bei der Extraktion ignoriert)", "dates": "Termine",
           "when": "Zeitangabe",
           "assumed": "Jahr vom Veröffentlichungsdatum des Videos angenommen"},
}  # fmt: skip
GENERATED_NOTE = f'<!-- reeldex: generated. Edit only below "{PROTECTED_HEADING}". -->'


def slugify(text: str, max_len: int = 60) -> str:
    t = text.replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    t = t.replace("Ä", "Ae").replace("Ö", "Oe").replace("Ü", "Ue")
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:max_len].strip("-")
    if not t:
        return "untitled"
    return f"{t}-note" if t in WINDOWS_RESERVED else t


def fmt_ts(sec: float | None) -> str:
    if sec is None:
        return ""
    s = int(sec)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def yaml_str(v) -> str:
    return json.dumps("" if v is None else str(v), ensure_ascii=False)


def _clean(text: str | None) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text.replace("<", "&lt;").replace(">", "&gt;")  # no raw HTML from untrusted text


def _link_text(text: str) -> str:
    return re.sub(r"[\[\]|#^]", " ", _clean(text)).strip() or "untitled"


_ID_RE = re.compile(r'(?m)^reeldex_id: "?([0-9a-f-]{36})"?\s*$')


class Vault:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._ids: dict[str, str] | None = None  # reeldex_id -> relpath without .md
        self._taken: dict[str, set[str]] = {}  # dir -> casefolded names

    def _scan(self) -> None:
        self._ids, self._taken = {}, {d: set() for d in TYPE_DIRS.values()}
        for d in TYPE_DIRS.values():
            folder = self.root / d
            if not folder.is_dir():
                continue
            for p in folder.glob("*.md"):
                self._taken[d].add(p.stem.casefold())
                try:
                    with p.open("rb") as f:
                        head = f.read(1500).decode("utf-8", errors="replace")
                except OSError:
                    continue
                m = _ID_RE.search(head)
                if m:
                    self._ids[m.group(1)] = f"{d}/{p.stem}"

    def name_for(self, kind: str, obj_id: uuid.UUID, title: str) -> str:
        """Stable relative path (no extension) for an object; allocates on first use."""
        if self._ids is None:
            self._scan()
        assert self._ids is not None
        key = str(obj_id)
        if key in self._ids:
            return self._ids[key]
        d = TYPE_DIRS[kind]
        slug = slugify(title)
        taken = self._taken.setdefault(d, set())
        name = slug
        if name.casefold() in taken:
            name = f"{slug[:50].strip('-')}-{key.replace('-', '')[-6:]}"
            n = 2
            while name.casefold() in taken:
                name = f"{slug[:50].strip('-')}-{key.replace('-', '')[-6:]}-{n}"
                n += 1
        taken.add(name.casefold())
        self._ids[key] = f"{d}/{name}"
        return self._ids[key]

    def write(self, rel: str, head: str) -> bool:
        """Write generated `head`, preserving the protected section. True if file changed."""
        path = self.root / f"{rel}.md"
        if path.is_symlink():
            raise RuntimeError(f"refusing to write through symlink: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_bytes() if path.exists() else None
        head_b = head.encode("utf-8")
        if existing is None:
            tail = f"{PROTECTED_HEADING}\n\n".encode()
        else:
            m = PROTECTED_RE.search(existing)
            if m:
                tail = existing[m.start() :]
            else:  # user removed the heading: keep their whole file under a fresh one
                tail = (f"{PROTECTED_HEADING}\n\n<!-- previous file content, kept by reeldex -->\n"
                        ).encode() + existing  # fmt: skip
        data = head_b + tail
        if existing == data:
            return False
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True


def _has_user_notes(path) -> bool:
    """True if the protected section of a vault note holds anything the owner wrote."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    m = PROTECTED_RE.search(data)
    if not m:
        return True  # unknown layout: never delete
    tail = data[m.end() :].decode("utf-8", errors="replace")
    return bool(tail.replace("<!-- previous file content, kept by reeldex -->", "").strip())


def prune_orphans(conn, vault: Vault) -> list[str]:
    """Delete entry notes whose `reeldex_id` no longer exists in `entries` (e.g. after a source
    was reprocessed). Keeps symlinks, notes without a parseable id and notes holding owner
    content. Only the entry type directories are scanned. Returns the removed relative paths."""
    known = {str(r["id"]) for r in conn.execute("SELECT id FROM entries").fetchall()}
    removed: list[str] = []
    for kind, d in TYPE_DIRS.items():
        if kind == "source":
            continue
        folder = vault.root / d
        if not folder.is_dir():
            continue
        for p in sorted(folder.glob("*.md")):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                with p.open("rb") as f:
                    head = f.read(1500).decode("utf-8", errors="replace")
            except OSError:
                continue
            m = _ID_RE.search(head)
            if not m or m.group(1) in known:
                continue
            rel = f"{d}/{p.stem}"
            if _has_user_notes(p):
                log(logger, logging.INFO, "orphan vault note kept: has owner notes", note=rel)
                continue
            try:
                p.unlink()
            except OSError:
                continue
            log(logger, logging.INFO, "orphan vault note removed", note=rel)
            removed.append(rel)
            if vault._ids is not None:
                vault._ids.pop(m.group(1), None)
                vault._taken.get(d, set()).discard(p.stem.casefold())
    return removed


def _ts_link(source: dict, sec: float | None, label: str) -> str:
    if source["platform"] == "youtube" and sec is not None:
        vid = source["source_key"].split(":", 1)[1]
        return f"[{label}](https://www.youtube.com/watch?v={vid}&t={int(sec)}s)"
    return label


def _evidence_line(source: dict, ev: dict, frame_t: float | None, L: dict) -> str:
    bits = []
    t0, t1 = ev["t_start"], ev["t_end"]
    if t0 is not None:
        label = fmt_ts(t0) + (f"–{fmt_ts(t1)}" if t1 is not None and int(t1) != int(t0) else "")
        bits.append(_ts_link(source, t0, label))
    elif frame_t is not None:
        bits.append(_ts_link(source, frame_t, f"{L['frame']} {fmt_ts(frame_t)}"))
    if ev["quote"]:
        bits.append(f"„{_clean(ev['quote'])}“")
    return "- " + (" ".join(bits) if bits else "-")


def dates_md(spans: list[dict], payload: dict, L: dict) -> list[str]:
    """The `## Dates` section: one line per range (days as YYYY-MM-DD, last day included), plus the
    video's vague timing wording. Empty when there is neither."""
    out = [f"- {dates.describe(r, L['assumed'])}" for r in spans]
    if payload.get("when"):
        out.append(f"- {L['when']}: {_clean(payload['when'])}")
    return [f"## {L['dates']}", "", *out, ""] if out else []


def entry_fields_md(entry: dict, L: dict) -> list[str]:
    p = entry["payload"]
    keys = {"tool": ["name", "category", "url"],
            "place": ["name", "alias", "kind", "address", "city", "country"],
            "idea": [], "recipe": ["servings"]}[entry["type"]]  # fmt: skip
    out = [f"- **{L[k]}:** {_clean(p[k])}" for k in keys if p.get(k)]
    if entry["type"] != "place" and entry.get("kind_label"):  # the entry's kind (entrykinds.py)
        out.insert(0, f"- **{L['kind']}:** {_clean(entry['kind_label'])}")
    if entry["type"] == "place":
        if p.get("maps_url") and str(p["maps_url"]).startswith("https://"):
            out.append(f"- **{L['maps']}:** [{L['map']}]({p['maps_url']})")
        if entry.get("lat") is not None:
            out.append(f"- **{L['location']}:** {_geo_text(entry, L)}")
        hl = [_clean(h) for h in p.get("highlights") or [] if isinstance(h, str) and h.strip()]
        if hl:
            out += ["", f"## {L['highlights']}", "", *[f"- {h}" for h in hl]]
    if entry["type"] == "recipe":
        ing = [i for i in p.get("ingredients") or [] if isinstance(i, dict) and i.get("item")]
        if ing:
            out += ["", f"## {L['ingredients']}", ""]
            out += [f"- {_clean(i.get('amount'))} {_clean(i['item'])}".replace("-  ", "- ")
                    for i in ing]  # fmt: skip
        steps = [_clean(x) for x in p.get("steps") or [] if isinstance(x, str) and x.strip()]
        if steps:
            out += ["", f"## {L['steps']}", "", *[f"{n}. {t}" for n, t in enumerate(steps, 1)]]
    return out


def _geo_text(entry: dict, L: dict) -> str:
    """'52.516300, 13.377700 ([OpenStreetMap](...))' plus a city-centre hint."""
    lat, lon = entry["lat"], entry["lon"]
    text = f"{lat:.6f}, {lon:.6f} ([OpenStreetMap]({osm_url(lat, lon)}))"
    return text + (f" ({L['city_centre']})" if entry.get("geo_confidence") == "city" else "")


def render_source(ctx_conn, vault: Vault, settings: Settings, source_id: uuid.UUID, L: dict):
    """Render a source note and return the entry ids it links."""
    c = ctx_conn
    src = c.execute("SELECT * FROM sources WHERE id = %s", (source_id,)).fetchone()
    entries = c.execute(
        "SELECT e.* FROM entries e JOIN evidence ev ON ev.entry_id = e.id "
        "WHERE ev.source_id = %s GROUP BY e.id ORDER BY min(ev.t_start) NULLS LAST, e.created_at, "
        "e.id",
        (source_id,),
    ).fetchall()
    links = c.execute(
        "SELECT * FROM links WHERE source_id = %s ORDER BY url", (source_id,)
    ).fetchall()
    title = src["title"] or src["source_key"]
    rel = vault.name_for("source", source_id, title)
    fm = [
        "---",
        f"reeldex_id: {source_id}",
        "type: source",
        f"source_key: {yaml_str(src['source_key'])}",
        f"platform: {yaml_str(src['platform'])}",
        f"url: {yaml_str(src['url'])}",
        f"title: {yaml_str(title)}",
        f"author: {yaml_str(src['author'])}",
        f"duration_s: {round(src['duration_s'], 1) if src['duration_s'] else 'null'}",
        f"created: {src['created_at'].date().isoformat()}",
        "tags: [reeldex, source]",
        "---",
        GENERATED_NOTE,
        f"# {_clean(title)}",
        "",
    ]
    if src["author"]:
        fm += [f"{L['by']} {_clean(src['author'])} · [{src['platform']}]({src['url']})", ""]
    else:
        fm += [f"[{src['platform']}]({src['url']})", ""]
    if src["summary"]:
        fm += [_clean(src["summary"]), ""]
    notes = c.execute(
        "SELECT body, created_at FROM source_notes WHERE source_id = %s ORDER BY created_at, id",
        (source_id,),
    ).fetchall()
    if notes:
        fm += [f"## {L['notes']}", ""]
        fm += [f"- {n['created_at'].date().isoformat()}: {_clean(n['body'])}" for n in notes]
        fm.append("")
    e_dates = dates.for_entry_ids(c, [e["id"] for e in entries])
    if entries:
        fm += [f"## {L['entries']}", ""]
        for e in entries:
            name = vault.name_for(e["type"], e["id"], e["payload"].get("title", e["natural_key"]))
            t = _link_text(e["payload"].get("title", e["natural_key"]))
            conf = f"{round((e['confidence'] or 0) * 100)}%"
            summ = _clean(e["payload"].get("summary"))
            fm.append(f"- [[{name}|{t}]] ({e['type']}, {conf}): {summ}")
            if e["type"] == "place" and e["lat"] is not None and is_pin(
                    e["geo_confidence"], e["payload"]):
                fm.append(f"  - {L['location']}: [{L['map']}]({osm_url(e['lat'], e['lon'])})")
            for r in e_dates.get(e["id"], [])[:6]:
                fm.append(f"  - {L['dates']}: {dates.describe(r, L['assumed'])}")
            hl = e["payload"].get("highlights") if e["type"] == "place" else None
            if hl:
                fm.append(f"  - {L['highlights']}: " + ", ".join(_clean(h) for h in hl[:8]))
            evs = c.execute(
                "SELECT ev.*, (m.meta->>'t')::float AS frame_t FROM evidence ev "
                "LEFT JOIN media_assets m ON m.id = ev.frame_id "
                "WHERE ev.entry_id = %s AND ev.source_id = %s ORDER BY ev.t_start NULLS LAST",
                (e["id"], source_id),
            ).fetchall()
            for ev in evs:
                line = _evidence_line(src, ev, ev["frame_t"], L)
                if line != "- -":
                    fm.append("  " + line)
        fm.append("")
    sponsor = ranges_of(src["meta"])
    if sponsor:
        fm += [f"## {L['sponsor']}", ""]
        fm += [f"- {_ts_link(src, a, fmt_ts(a))} – {fmt_ts(b)}" for a, b in sponsor]
        fm.append("")
    ok_links = [lk for lk in links if lk["status"] == "fetched"]
    if ok_links:
        fm += [f"## {L['links']}", ""]
        for lk in ok_links:
            fm.append(f"- {lk['final_url'] or lk['url']}" + (f" ({_clean(lk['title'])})"
                                                           if lk["title"] else ""))
        fm.append("")
    vault.write(rel, "\n".join(fm) + "\n")
    return [e["id"] for e in entries]


def _geo_frontmatter(e: dict) -> list[str]:
    if e["type"] != "place" or e.get("lat") is None:
        return []
    return [f"lat: {e['lat']:.6f}", f"lon: {e['lon']:.6f}",
            f"geo_confidence: {e['geo_confidence']}"]  # fmt: skip


def _kind_frontmatter(e: dict) -> list[str]:
    kind = (e["payload"] or {}).get("kind")
    return [f"kind: {yaml_str(kind)}"] if e["type"] == "place" and kind else []


def render_entry(ctx_conn, vault: Vault, entry_id: uuid.UUID, L: dict) -> list[uuid.UUID]:
    """Render an entry note and return ids of all sources supporting it."""
    c = ctx_conn
    e = c.execute("SELECT * FROM entries WHERE id = %s", (entry_id,)).fetchone()
    k = c.execute("SELECT label FROM kinds WHERE id = %s AND user_id = %s",
                  (e["kind_id"], e["user_id"])).fetchone() if e["kind_id"] else None
    e["kind_label"] = k["label"] if k else None
    p = e["payload"]
    title = p.get("title") or e["natural_key"]
    rel = vault.name_for(e["type"], entry_id, title)
    srcs = c.execute(
        "SELECT s.* FROM sources s WHERE s.id IN "
        "(SELECT source_id FROM evidence WHERE entry_id = %s) ORDER BY s.created_at, s.id",
        (entry_id,),
    ).fetchall()
    src_links = [
        f"[[{vault.name_for('source', s['id'], s['title'] or s['source_key'])}|"
        f"{_link_text(s['title'] or s['source_key'])}]]"
        for s in srcs
    ]
    fm = [
        "---",
        f"reeldex_id: {entry_id}",
        f"type: {e['type']}",
        f"natural_key: {yaml_str(e['natural_key'])}",
        f"confidence: {round(e['confidence'] or 0, 2)}",
        f"status: {e['status']}",
        "sources:",
        *[f"  - {yaml_str(s)}" for s in src_links],
        f"created: {e['created_at'].date().isoformat()}",
        f"updated: {e['updated_at'].date().isoformat()}",
        *_geo_frontmatter(e),
        *_kind_frontmatter(e),
        f"tags: [reeldex, {e['type']}]",
        "---",
        GENERATED_NOTE,
        f"# {_clean(title)}",
        "",
        _clean(p.get("summary")),
        "",
    ]
    fields = entry_fields_md(e, L)
    if e["type"] == "idea" and p.get("description"):
        fields = [_clean(p["description"])]
    if fields:
        fm += [*fields, ""]
    fm += dates_md(dates.for_entry_ids(c, [entry_id]).get(entry_id, []), p, L)
    fm += [f"## {L['evidence']}", ""]
    for s, link in zip(srcs, src_links, strict=True):
        fm.append(f"### {link}")
        evs = c.execute(
            "SELECT ev.*, (m.meta->>'t')::float AS frame_t FROM evidence ev "
            "LEFT JOIN media_assets m ON m.id = ev.frame_id "
            "WHERE ev.entry_id = %s AND ev.source_id = %s ORDER BY ev.t_start NULLS LAST",
            (entry_id, s["id"]),
        ).fetchall()
        for ev in evs:
            line = _evidence_line(s, ev, ev["frame_t"], L)
            if line != "- -":
                fm.append(line)
        fm.append("")
    vault.write(rel, "\n".join(fm) + "\n")
    return [s["id"] for s in srcs]


@register("render")
def run(ctx: StageContext) -> None:
    s = ctx.settings
    L = LABELS.get(s.output_language.lower().split("-")[0], LABELS["en"])
    vault = Vault(s.vault_dir)
    sid = ctx.source["id"]
    entry_ids = render_source(ctx.conn, vault, s, sid, L)
    other_sources: set[uuid.UUID] = set()
    for eid in entry_ids:
        other_sources.update(render_entry(ctx.conn, vault, eid, L))
    for osid in other_sources - {sid}:  # keep their notes (and our backlinks) consistent
        render_source(ctx.conn, vault, s, osid, L)
    prune_orphans(ctx.conn, vault)
    log(logger, logging.INFO, "render done", source=str(sid), entries=len(entry_ids),
        vault=str(s.vault_dir))  # fmt: skip
