"""Read-only SQL for the web UI. Every query is scoped by user_id (the caller passes it)."""

import math
import re
import uuid

from .. import db, geocode
from ..llm import LLMError, embed
from . import lookup

# Must match migrations/0007_web_search.sql so the GIN indexes can be used.
SOURCE_TSV = (
    "to_tsvector('simple', coalesce(s.title, '') || ' ' || coalesce(s.author, '') || ' ' "
    "|| coalesce(s.caption, '') || ' ' || coalesce(s.summary, ''))"
)
ENTRY_TSV = (
    "to_tsvector('simple', coalesce(e.payload->>'title', '') || ' ' "
    "|| coalesce(e.payload->>'name', '') || ' ' || coalesce(e.payload->>'summary', '') || ' ' "
    "|| coalesce(e.payload->>'description', '') || ' ' || coalesce(e.payload->>'category', '') "
    "|| ' ' || coalesce(e.payload->>'city', '') || ' ' || coalesce(e.payload->>'address', ''))"
)

TRANSCRIPT_TSV = "jsonb_to_tsvector('simple', t.segments, '[\"string\"]')"
STATUSES = ("queued", "processing", "done", "failed")
HL_START, HL_STOP = "⦉", "⦊"  # sentinels for ts_headline, split in Python
HL_OPTS = f"StartSel={HL_START}, StopSel={HL_STOP}, MaxWords=30, MinWords=12, MaxFragments=1"

ENTRY_NAMES = (
    "(coalesce(e.payload->>'title', '') || ' ' || coalesce(e.payload->>'name', '') || ' ' "
    "|| coalesce(e.payload->>'alias', '') || ' ' || coalesce(e.payload->>'kind', '') || ' ' "
    "|| coalesce(e.payload->>'category', '') || ' ' || coalesce(e.payload->>'city', '') || ' ' "
    "|| coalesce(e.payload->>'address', ''))"
)
THUMB_SUB = (
    "(SELECT m.id FROM media_assets m WHERE m.source_id = {sid} AND m.user_id = s.user_id "
    "AND m.kind = 'frame' "
    "ORDER BY (m.meta->>'index')::int NULLS LAST, m.created_at, m.id LIMIT 1)"
)
TYPE_RANK = "CASE e.type WHEN 'place' THEN 0 WHEN 'tool' THEN 1 WHEN 'idea' THEN 2 ELSE 3 END"


# SQLite: the same searches over the FTS5 tables of migrations_sqlite/0002_search.sql.
# bm25() is lower-is-better, so ranks are negated to keep "higher is better" like ts_rank.
_FTS_WORD = re.compile(r'"([^"]*)"|(\S+)')


def fts_query(q: str) -> str | None:
    """User text -> an FTS5 MATCH expression, with websearch_to_tsquery's rules: words are ANDed,
    "quoted words" are a phrase, `or` ORs, `-word` excludes. None when nothing searchable is left.
    Every term is quoted, so user text never acts as FTS5 syntax."""
    out: list[str] = []
    neg: list[str] = []
    or_next = False
    for phrase, word in _FTS_WORD.findall(q or ""):
        if word.lower() == "or":
            or_next = bool(out)
            continue
        negate = word.startswith("-")
        parts = re.findall(r"\w+", phrase or word)
        if not parts:
            continue
        term = '"' + " ".join(parts) + '"'
        if negate:
            neg.append(term)
            continue
        if out:
            out.append("OR" if or_next else "AND")
        out.append(term)
        or_next = False
    if not out:
        return None
    expr = " ".join(out)
    if neg:
        expr = f"({expr}) " + " ".join(f"NOT {t}" for t in neg)
    return expr


def tsquery(groups: list[list[str]], op: str = "and") -> str | None:
    """Word groups -> a Postgres to_tsquery string: the words of a group are ORed (forms of one
    keyword), the groups are joined by `op` ("and" / "or"). Lexemes are quoted word runs."""
    parts = []
    for g in groups:
        ws = list(dict.fromkeys(x for t in g for x in lookup.WORD.findall(t.lower())))
        if ws:
            parts.append("(" + " | ".join(f"'{w}'" for w in ws) + ")")
    return (" | " if op == "or" else " & ").join(parts) or None


def fts_groups(groups: list[list[str]], op: str = "and") -> str | None:
    """The same as `tsquery`, as an FTS5 MATCH expression (every term quoted)."""
    parts = []
    for g in groups:
        ws = list(dict.fromkeys(x for t in g for x in lookup.WORD.findall(t.lower())))
        if ws:
            parts.append("(" + " OR ".join(f'"{w}"' for w in ws) + ")")
    return f" {op.upper()} ".join(parts) or None


def plain_words(q: str) -> list[str] | None:
    """The words of a search text that has no operator (quotes, -word, or): those are the ones
    the lookup may expand. None otherwise."""
    if not re.fullmatch(r"[^\W_]+(?:\s+[^\W_]+)*", (q or "").strip()):
        return None
    ws = lookup.WORD.findall(q)
    return None if any(w.lower() == "or" for w in ws) else ws


def _snip(table: str, col: int) -> str:
    return f"snippet({table}, {col}, '{HL_START}', '{HL_STOP}', '…', 30)"


def cover_payload(conn) -> str:
    """COVER_PAYLOAD for the connection's backend."""
    if not db.is_sqlite(conn):
        return COVER_PAYLOAD
    return f"json_set(e.payload, '$._cover', e.cover_image_id, '$._auto', {AUTO_TOKEN}) AS payload"


def like_pattern(q: str) -> str:
    """Substring pattern for ILIKE ... ESCAPE '\\' (user text never acts as a wildcard)."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


SOURCE_LIST_SELECT = """
SELECT s.id, s.ref, s.title, s.platform, s.author, s.status, s.created_at, s.duration_s,
  s.meta->>'kind' AS kind,
  (SELECT count(DISTINCT ev.entry_id) FROM evidence ev WHERE ev.source_id = s.id) AS entry_count,
  (SELECT m.id FROM media_assets m WHERE m.source_id = s.id AND m.user_id = s.user_id
     AND m.kind = 'frame'
     ORDER BY (m.meta->>'index')::int NULLS LAST, m.created_at, m.id LIMIT 1) AS thumb_id
FROM sources s
"""


def split_highlight(text: str | None) -> list[tuple[str, bool]]:
    """ts_headline output with sentinel markers -> [(text, is_match)] (rendered escaped)."""
    out: list[tuple[str, bool]] = []
    for i, part in enumerate((text or "").split(HL_START)):
        if i == 0:
            if part:
                out.append((part, False))
            continue
        hit, _, rest = part.partition(HL_STOP)
        out.append((hit, True))
        if rest:
            out.append((rest, False))
    return out


def list_sources(conn, uid, platform: str | None, status: str | None, limit: int, offset: int,
                 q: str | None = None, oldest: bool = False):
    where, params = ["s.user_id = %s"], [uid]
    if q:
        pat = like_pattern(q)
        if db.is_sqlite(conn):
            fts = fts_query(q)
            hit = "OR s.rowid IN (SELECT rowid FROM fts_sources WHERE fts_sources MATCH %s)"
            where.append(
                "(s.title ILIKE %s ESCAPE '\\' OR s.author ILIKE %s ESCAPE '\\' "
                f"OR s.ref ILIKE %s ESCAPE '\\' {hit if fts else ''})")
            params += [pat, pat, pat, *([fts] if fts else [])]
        else:
            where.append(
                "(s.title ILIKE %s ESCAPE '\\' OR s.author ILIKE %s ESCAPE '\\' "
                "OR s.ref ILIKE %s ESCAPE '\\' "
                f"OR {SOURCE_TSV} @@ websearch_to_tsquery('simple', %s))"
            )
            params += [pat, pat, pat, q]
    if platform:
        where.append("s.platform = %s")
        params.append(platform)
    if status:
        where.append("s.status = %s")
        params.append(status)
    w = " AND ".join(where)
    total = conn.execute(f"SELECT count(*) AS n FROM sources s WHERE {w}", params).fetchone()["n"]
    d = "ASC" if oldest else "DESC"
    rows = conn.execute(
        f"{SOURCE_LIST_SELECT} WHERE {w} ORDER BY s.created_at {d}, s.id {d} LIMIT %s OFFSET %s",
        [*params, limit, offset],
    ).fetchall()
    return rows, total


def platforms(conn, uid) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT platform FROM sources WHERE user_id = %s ORDER BY 1", (uid,)
    ).fetchall()
    return [r["platform"] for r in rows]


def get_source(conn, uid, sid: uuid.UUID):
    return conn.execute(
        "SELECT * FROM sources WHERE id = %s AND user_id = %s", (sid, uid)
    ).fetchone()


def transcript_segments(conn, uid, sid: uuid.UUID) -> list:
    """The stored timed segments of the user's source ([] when there is none)."""
    row = conn.execute(
        "SELECT segments FROM transcripts WHERE source_id = %s AND user_id = %s", (sid, uid)
    ).fetchone()
    return list(row["segments"] or []) if row else []


# The entry's payload with the owner's chosen main image folded in as `_cover` (a uuid string or
# null), so every list, popup and card that shows `payload | photo_url` shows the cover without
# each query or template knowing about it. Never stored in the payload itself.
# `_auto` is the token of the automatic picture (entry_auto_photos), the last fallback after the
# cover and the video frame (web.app.photo_url).
AUTO_TOKEN = "(SELECT a.token FROM entry_auto_photos a WHERE a.entry_id = e.id AND a.state = 'set')"
COVER_PAYLOAD = (
    "(e.payload || jsonb_build_object('_cover', e.cover_image_id, '_auto', " + AUTO_TOKEN + "))"
    " AS payload"
)


def source_detail(conn, uid, src: dict) -> dict:
    sid = src["id"]
    q = conn.execute
    notes = q(
        "SELECT body, created_at, channel, room_id FROM source_notes "
        "WHERE source_id = %s AND user_id = %s "
        "ORDER BY created_at, id",
        (sid, uid),
    ).fetchall()
    entries = q(
        f"SELECT e.id, e.type, e.natural_key, {cover_payload(conn)}, e.confidence, e.lat, e.lon, "
        "e.geo_confidence FROM entries e WHERE e.user_id = %s "
        "AND e.id IN (SELECT entry_id FROM evidence WHERE source_id = %s) "
        "ORDER BY e.type, e.created_at, e.id",
        (uid, sid),
    ).fetchall()
    links = q(
        "SELECT url, final_url, title, status FROM links WHERE source_id = %s AND user_id = %s "
        "ORDER BY url",
        (sid, uid),
    ).fetchall()
    tr = q(
        "SELECT language, segments FROM transcripts WHERE source_id = %s AND user_id = %s",
        (sid, uid),
    ).fetchone()
    frames = q(
        "SELECT m.id, m.meta, fd.description FROM media_assets m "
        "LEFT JOIN frame_descriptions fd ON fd.frame_id = m.id AND fd.user_id = m.user_id "
        "WHERE m.source_id = %s AND m.user_id = %s AND m.kind = 'frame' "
        "ORDER BY (m.meta->>'index')::int NULLS LAST, m.created_at, m.id",
        (sid, uid),
    ).fetchall()
    jobs = q(
        "SELECT stage, state, attempts, last_error, updated_at FROM jobs "
        "WHERE source_id = %s AND user_id = %s",
        (sid, uid),
    ).fetchall()
    return {"notes": notes, "entries": entries, "links": links, "transcript": tr,
            "frames": frames, "jobs": jobs}  # fmt: skip


def entry_filters(entry_type: str | None, category: str | None, q: str | None,
                  lite: bool = False, groups: list[list[str]] | None = None, op: str = "and"):
    where, params = ["e.user_id = %s"], []
    if entry_type:
        where.append("e.type = %s")
        params.append(entry_type)
    if category:
        where.append("e.payload->>'category' = %s")
        params.append(category)
    if groups and (expr := fts_groups(groups, op) if lite else tsquery(groups, op)):
        if lite:
            where.append("e.rowid IN (SELECT rowid FROM fts_entries WHERE fts_entries MATCH %s)")
        else:
            where.append(f"{ENTRY_TSV} @@ to_tsquery('simple', %s)")
        params.append(expr)
    elif q and lite:
        fts = fts_query(q)
        hit = "e.rowid IN (SELECT rowid FROM fts_entries WHERE fts_entries MATCH %s) OR " \
            if fts else ""
        where.append(f"({hit}{ENTRY_NAMES} ILIKE %s ESCAPE '\\')")
        params += [*([fts] if fts else []), like_pattern(q)]
    elif q:
        where.append(
            f"({ENTRY_TSV} @@ websearch_to_tsquery('simple', %s) "
            f"OR {ENTRY_NAMES} ILIKE %s ESCAPE '\\')"
        )
        params += [q, like_pattern(q)]
    return " AND ".join(where), params


def list_entries(conn, uid, entry_type, category, q, limit: int, offset: int,
                 oldest: bool = False):
    w, params = entry_filters(entry_type, category, q, db.is_sqlite(conn))
    params = [uid, *params]
    total = conn.execute(f"SELECT count(*) AS n FROM entries e WHERE {w}", params).fetchone()["n"]
    rows = conn.execute(
        f"SELECT e.id, e.type, {cover_payload(conn)}, e.confidence, e.lat, e.lon, "
        f"e.geo_confidence, (SELECT count(DISTINCT source_id) FROM evidence ev "
        f"WHERE ev.entry_id = e.id) AS n_src "
        f"FROM entries e WHERE {w} ORDER BY {'' if entry_type else TYPE_RANK + ', '}"
        f"e.updated_at {'ASC' if oldest else 'DESC'}, e.id {'ASC' if oldest else 'DESC'} "
        f"LIMIT %s OFFSET %s",
        [*params, limit, offset],
    ).fetchall()
    return rows, total


def count_entries(conn, uid, q: str, groups: list[list[str]] | None = None,
                  op: str = "and") -> int:
    """How many of the user's entries match the search text (one count). Without `groups`: the
    same match as the entries list's search box, whole words only on both backends. With
    `groups` (lists of words per keyword, see `lookup.groups`): the same match as `search`, so a
    keyword also counts its word forms in the library; `q` is then ignored."""
    w, params = entry_filters(None, None, q, db.is_sqlite(conn), groups, op)
    return conn.execute(f"SELECT count(*) AS n FROM entries e WHERE {w}",
                        [uid, *params]).fetchone()["n"]


def entry_facets(conn, uid) -> tuple[list[str], list[str]]:
    types = conn.execute(
        "SELECT DISTINCT type FROM entries WHERE user_id = %s ORDER BY 1", (uid,)
    ).fetchall()
    cats = conn.execute(
        "SELECT DISTINCT payload->>'category' AS c FROM entries WHERE user_id = %s "
        "AND coalesce(payload->>'category', '') <> '' ORDER BY 1",
        (uid,),
    ).fetchall()
    return [r["type"] for r in types], [r["c"] for r in cats]


def get_entry(conn, uid, eid: uuid.UUID):
    e = conn.execute("SELECT * FROM entries WHERE id = %s AND user_id = %s", (eid, uid)).fetchone()
    if e is not None:  # same folded-in cover as the list queries (COVER_PAYLOAD)
        cover = e["cover_image_id"]
        auto = conn.execute("SELECT token FROM entry_auto_photos WHERE entry_id = %s "
                            "AND user_id = %s AND state = 'set'", (eid, uid)).fetchone()
        e["payload"] = {**(e["payload"] or {}), "_cover": str(cover) if cover else None,
                        "_auto": auto["token"] if auto else None}
    return e


def entry_evidence(conn, uid, eid: uuid.UUID) -> list[dict]:
    """Evidence grouped per source: [{source, items: [...]}], newest source first."""
    rows = conn.execute(
        "SELECT ev.t_start, ev.t_end, ev.quote, ev.confidence, "
        "coalesce(ev.frame_id, " + THUMB_SUB.format(sid="s.id") + ") AS frame_id, "
        "s.id AS source_id, s.title, s.platform, s.url, s.created_at, s.author, s.duration_s, "
        "s.ref "
        "FROM evidence ev JOIN sources s ON s.id = ev.source_id AND s.user_id = ev.user_id "
        "WHERE ev.entry_id = %s AND ev.user_id = %s "
        "ORDER BY s.created_at DESC, s.id, ev.t_start NULLS LAST, ev.id",
        (eid, uid),
    ).fetchall()
    groups: dict[uuid.UUID, dict] = {}
    for r in rows:
        g = groups.setdefault(
            r["source_id"],
            {"id": r["source_id"], "title": r["title"], "platform": r["platform"],
             "url": r["url"], "created_at": r["created_at"], "author": r["author"],
             "duration_s": r["duration_s"], "ref": r["ref"], "frame_id": r["frame_id"],
             "items": []},
        )  # fmt: skip
        g["items"].append(r)
    return list(groups.values())


def map_places(conn, uid, category: str | None = None) -> list[dict]:
    where = ["e.user_id = %s", "e.type = 'place'", "e.lat IS NOT NULL", "e.lon IS NOT NULL"]
    params = [uid]
    if category:
        where.append("e.payload->>'category' = %s")
        params.append(category)
    return conn.execute(
        f"SELECT e.id, {cover_payload(conn)}, e.lat, e.lon, e.geo_confidence, "
        "(SELECT s.id FROM evidence ev "
        "   JOIN sources s ON s.id = ev.source_id AND s.user_id = e.user_id "
        "   WHERE ev.entry_id = e.id AND ev.user_id = e.user_id "
        "   ORDER BY s.created_at DESC LIMIT 1) AS source_id, "
        "(SELECT s.title FROM evidence ev "
        "   JOIN sources s ON s.id = ev.source_id AND s.user_id = e.user_id "
        "   WHERE ev.entry_id = e.id AND ev.user_id = e.user_id "
        "   ORDER BY s.created_at DESC LIMIT 1) AS source_title "
        f"FROM entries e WHERE {' AND '.join(where)} ORDER BY e.updated_at DESC, e.id DESC",
        params,
    ).fetchall()


def split_pins(rows: list[dict]) -> tuple[list[dict], int]:
    """(rows that may be drawn on a map, number of located places that may not): a place known
    only by its city is not drawn at the city centre."""
    pins = [r for r in rows if geocode.is_pin(r["geo_confidence"], r["payload"])]
    return pins, len(rows) - len(pins)


def place_categories(conn, uid) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT payload->>'category' AS c FROM entries WHERE user_id = %s "
        "AND type = 'place' AND lat IS NOT NULL AND coalesce(payload->>'category', '') <> '' "
        "ORDER BY 1",
        (uid,),
    ).fetchall()
    return [r["c"] for r in rows]


def shell_counts(conn, uid) -> dict:
    """Sidebar numbers for one user (two small grouped queries): sources, entries per type and
    category, located places (exact vs city only), sources per platform and status."""
    out = {"sources": 0, "entries": 0, "places": 0, "exact": 0, "city": 0, "types": {},
           "cats": {}, "platforms": [], "statuses": {}}
    plat: dict[str, int] = {}
    for r in conn.execute(
        "SELECT platform, status, count(*) AS n FROM sources WHERE user_id = %s GROUP BY 1, 2",
        (uid,),
    ):
        out["sources"] += r["n"]
        plat[r["platform"]] = plat.get(r["platform"], 0) + r["n"]
        out["statuses"][r["status"]] = out["statuses"].get(r["status"], 0) + r["n"]
    out["platforms"] = sorted(plat.items())
    for r in conn.execute(
        "SELECT type, coalesce(payload->>'category', '') AS cat, count(*) AS n, "
        "count(*) FILTER (WHERE lat IS NOT NULL AND lon IS NOT NULL) AS located, "
        "count(*) FILTER (WHERE lat IS NOT NULL AND lon IS NOT NULL "
        "  AND geo_confidence = 'city' AND payload->>'kind' IS DISTINCT FROM 'city' "
        "  AND lower(coalesce(payload->>'name', '')) <> lower(coalesce(payload->>'city', '#'))) "
        "  AS city "
        "FROM entries WHERE user_id = %s GROUP BY 1, 2 ORDER BY 1, 3 DESC, 2",
        (uid,),
    ):
        out["entries"] += r["n"]
        out["types"][r["type"]] = out["types"].get(r["type"], 0) + r["n"]
        if r["cat"]:
            out["cats"].setdefault(r["type"], []).append(
                (r["cat"], r["n"], r["located"] - (r["city"] if r["type"] == "place" else 0)))
        if r["type"] == "place":
            out["places"] += r["located"] - r["city"]  # city-only ones are not on the map
            out["city"] += r["city"]
            out["exact"] += r["located"] - r["city"]
    return out


def _search_sqlite(conn, uid, q: str, limit: int, groups=None, op: str = "and") -> dict:
    fts = fts_groups(groups, op) if groups else fts_query(q)
    if fts is None:
        return {"sources": [], "entries": [], "notes": [], "transcripts": []}
    sources = conn.execute(
        "SELECT s.id, s.title, s.platform, s.author, s.created_at, "
        f"{THUMB_SUB.format(sid='s.id')} AS thumb_id, {_snip('fts_sources', 1)} AS snip, "
        "-bm25(fts_sources) AS rank "
        "FROM fts_sources JOIN sources s ON s.rowid = fts_sources.rowid "
        "WHERE fts_sources MATCH %s AND s.user_id = %s "
        "ORDER BY rank DESC, s.created_at DESC LIMIT %s",
        (fts, uid, limit),
    ).fetchall()
    entries = conn.execute(
        f"SELECT e.id, e.type, {cover_payload(conn)}, {_snip('fts_entries', 0)} AS snip, "
        "-bm25(fts_entries) AS rank "
        "FROM fts_entries JOIN entries e ON e.rowid = fts_entries.rowid "
        "WHERE fts_entries MATCH %s AND e.user_id = %s "
        "ORDER BY rank DESC, e.updated_at DESC LIMIT %s",
        (fts, uid, limit),
    ).fetchall()
    notes = conn.execute(
        f"SELECT n.source_id, s.title, n.created_at, {THUMB_SUB.format(sid='s.id')} AS thumb_id, "
        f"{_snip('fts_notes', 0)} AS snip "
        "FROM fts_notes JOIN source_notes n ON n.rowid = fts_notes.rowid "
        "JOIN sources s ON s.id = n.source_id AND s.user_id = n.user_id "
        "WHERE fts_notes MATCH %s AND n.user_id = %s ORDER BY n.created_at DESC LIMIT %s",
        (fts, uid, limit),
    ).fetchall()
    transcripts = conn.execute(
        "SELECT t.source_id, s.title, s.platform, s.created_at, "
        f"{THUMB_SUB.format(sid='s.id')} AS thumb_id, {_snip('fts_transcripts', 0)} AS snip "
        "FROM fts_transcripts JOIN transcripts t ON t.rowid = fts_transcripts.rowid "
        "JOIN sources s ON s.id = t.source_id AND s.user_id = t.user_id "
        "WHERE fts_transcripts MATCH %s AND t.user_id = %s ORDER BY s.created_at DESC LIMIT %s",
        (fts, uid, limit),
    ).fetchall()
    return {"sources": sources, "entries": entries, "notes": notes, "transcripts": transcripts}


def search(conn, uid, q: str, limit: int = 20, groups: list[list[str]] | None = None,
           op: str = "and") -> dict:
    """Full-text search over sources, entries, notes and transcripts (all user-scoped).

    `groups`: one list of words per keyword (the keyword and its forms from `lookup.groups`),
    ORed inside a group and joined by `op`; then `q` is ignored. Without it, a plain text (no
    quotes, `-word` or `or`) is expanded through the user's library vocabulary the same way, and
    any other text goes to websearch_to_tsquery / the FTS5 builder as typed."""
    if groups is None and (words := plain_words(q)):
        groups = lookup.groups(conn, uid, words)
    if db.is_sqlite(conn):
        return _search_sqlite(conn, uid, q, limit, groups, op)
    tsq = "websearch_to_tsquery('simple', %s)"
    if groups and (expr := tsquery(groups, op)):
        tsq, q = "to_tsquery('simple', %s)", expr
    sources = conn.execute(
        f"SELECT s.id, s.title, s.platform, s.author, s.created_at, "
        f"{THUMB_SUB.format(sid='s.id')} AS thumb_id, "
        f"ts_headline('simple', coalesce(s.summary, s.caption, ''), {tsq}, %s) AS snip, "
        f"ts_rank({SOURCE_TSV}, {tsq}) AS rank "
        f"FROM sources s WHERE s.user_id = %s AND {SOURCE_TSV} @@ {tsq} "
        f"ORDER BY rank DESC, s.created_at DESC LIMIT %s",
        (q, HL_OPTS, q, uid, q, limit),
    ).fetchall()
    entries = conn.execute(
        f"SELECT e.id, e.type, {COVER_PAYLOAD}, "
        f"ts_headline('simple', coalesce(e.payload->>'summary', ''), {tsq}, %s) AS snip, "
        f"ts_rank({ENTRY_TSV}, {tsq}) AS rank "
        f"FROM entries e WHERE e.user_id = %s AND {ENTRY_TSV} @@ {tsq} "
        f"ORDER BY rank DESC, e.updated_at DESC LIMIT %s",
        (q, HL_OPTS, q, uid, q, limit),
    ).fetchall()
    notes = conn.execute(
        f"SELECT n.source_id, s.title, n.created_at, {THUMB_SUB.format(sid='s.id')} AS thumb_id, "
        f"ts_headline('simple', n.body, {tsq}, %s) AS snip "
        f"FROM source_notes n JOIN sources s ON s.id = n.source_id AND s.user_id = n.user_id "
        f"WHERE n.user_id = %s AND to_tsvector('simple', n.body) @@ {tsq} "
        f"ORDER BY n.created_at DESC LIMIT %s",
        (q, HL_OPTS, uid, q, limit),
    ).fetchall()
    transcripts = conn.execute(
        f"SELECT t.source_id, s.title, s.platform, s.created_at, "
        f"{THUMB_SUB.format(sid='s.id')} AS thumb_id, "
        f"ts_headline('simple', (SELECT string_agg(seg->>'text', ' ') "
        f"   FROM jsonb_array_elements(t.segments) seg), {tsq}, %s) AS snip "
        f"FROM transcripts t JOIN sources s ON s.id = t.source_id AND s.user_id = t.user_id "
        f"WHERE t.user_id = %s AND {TRANSCRIPT_TSV} @@ {tsq} "
        f"ORDER BY s.created_at DESC LIMIT %s",
        (q, HL_OPTS, uid, q, limit),
    ).fetchall()
    return {"sources": sources, "entries": entries, "notes": notes, "transcripts": transcripts}


def semantic_entries(conn, settings, uid, q: str, limit: int = 8) -> tuple[list[dict], str | None]:
    """Nearest entries by embedding. Returns (rows, notice); never raises if embed is down."""
    if not settings.web_semantic_search:
        return [], None
    short = settings.model_copy(update={"embed_timeout_s": settings.web_semantic_timeout_s})
    try:
        vec = embed(short, [q])[0]
    except LLMError:
        return [], "Semantic search is unavailable right now (embedding service not reachable)."
    if db.is_sqlite(conn):
        return _semantic_sqlite(conn, uid, vec, limit), None
    literal = "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
    rows = conn.execute(
        f"SELECT e.id, e.type, {COVER_PAYLOAD}, e.embedding <=> %s::vector AS dist FROM entries e "
        "WHERE e.user_id = %s AND e.embedding IS NOT NULL "
        "ORDER BY e.embedding <=> %s::vector LIMIT %s",
        (literal, uid, literal, limit),
    ).fetchall()
    return rows, None


def _semantic_sqlite(conn, uid, vec: list[float], limit: int) -> list[dict]:
    """Brute-force cosine distance in Python (no vector extension: a personal library is a few
    thousand entries), same result shape as the pgvector query: `dist` = 1 - cosine similarity."""
    rows = conn.execute(
        f"SELECT e.id, e.type, {cover_payload(conn)}, e.embedding AS emb FROM entries e "
        "WHERE e.user_id = %s AND e.embedding IS NOT NULL",
        (uid,),
    ).fetchall()
    qn = math.sqrt(sum(x * x for x in vec)) or 1.0
    out = []
    for r in rows:
        v = db.unpack_vector(r.pop("emb"))
        if len(v) != len(vec):
            continue
        vn = math.sqrt(sum(x * x for x in v)) or 1.0
        r["dist"] = 1.0 - sum(a * b for a, b in zip(vec, v, strict=True)) / (qn * vn)
        out.append(r)
    out.sort(key=lambda r: r["dist"])
    return out[:limit]
