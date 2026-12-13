"""Filters for Search and Ask: narrow a question to a part of the library.

A filter is a small dict with any of these keys (a missing key means "everything"):

    type        place | tool | idea | recipe
    kind        a kind's key (entries.kind_id, see queries.kind_facets)
    status      new | to_evaluate | done | dropped (web/entry_status.py)
    collection  the id of one of the user's collections
    country     a country as the pipeline stored it in the entry's payload

`clean` is the only way a filter enters the code: it drops every value the user does not have
(unknown, malformed, or another user's collection), so a bad value is ignored, never an error.
The SQL is `queries.facet_clauses`, the same language as the entries list. Read-only, no writes.
"""

import uuid

from .. import entrykinds
from . import collection_store, entry_status, present, queries
from .i18n import gettext

KEYS = queries.FACET_KEYS
COUNTRY_MAX = 80


def clean(conn, uid, raw) -> dict:
    """The valid part of `raw` (a dict from a URL or a stored message), as plain strings. Every
    value is checked against what this user has."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}

    def text(key: str, limit: int = 200) -> str:
        v = raw.get(key)
        v = v.replace("\x00", "") if isinstance(v, str) else ""  # Postgres text cannot hold NUL
        return v.strip()[:limit]

    if (t := text("type")) in present.TYPE_ORDER:
        out["type"] = t
    if entry_status.valid(s := text("status")):
        out["status"] = s
    if k := text("kind", 80):
        key = entrykinds.key_of(k)
        if key and conn.execute("SELECT 1 FROM kinds WHERE user_id = %s AND label_key = %s "
                                "AND state = 'active'", (uid, key)).fetchone():
            out["kind"] = key
    if c := text("collection", 64):
        try:
            cid = uuid.UUID(c)
        except ValueError:
            cid = None
        if cid and collection_store.get_collection(conn, uid, cid):
            out["collection"] = str(cid)
    if (country := text("country", COUNTRY_MAX)):
        row = conn.execute(
            "SELECT 1 FROM entries WHERE user_id = %s AND lower(payload->>'country') = lower(%s) "
            "LIMIT 1", (uid, country)).fetchone()
        if row:
            out["country"] = country
    return out


def stored(conn, uid, raw) -> dict:
    """`clean` for the filters stored with an Ask question. A collection that was deleted since
    stays as a filter (it matches no entry), so a retry does not silently search everything and
    the question bubble can say "Deleted collection"."""
    out = clean(conn, uid, raw)
    c = raw.get("collection") if isinstance(raw, dict) else None
    if isinstance(c, str) and "collection" not in out:
        try:
            out["collection"] = str(uuid.UUID(c[:64]))
        except ValueError:
            pass
    return out


def countries(conn, uid) -> list[dict]:
    """The user's countries, most entries first: [{"name", "n"}]."""
    rows = conn.execute(
        "SELECT min(payload->>'country') AS name, count(*) AS n FROM entries "
        "WHERE user_id = %s AND coalesce(payload->>'country', '') <> '' "
        "GROUP BY lower(payload->>'country') ORDER BY n DESC, 1 LIMIT 100", (uid,)).fetchall()
    return [dict(r) for r in rows]


def options(conn, uid) -> dict:
    """What the user can pick, each with its entry count: types, kinds, statuses, collections
    and countries. A list is empty when the user has no value for it (the UI hides it)."""
    types = {r["type"]: r["n"] for r in conn.execute(
        "SELECT type, count(*) AS n FROM entries WHERE user_id = %s GROUP BY type", (uid,))}
    statuses = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, count(*) AS n FROM entries WHERE user_id = %s GROUP BY status", (uid,))}
    return {
        "types": [(t, present.type_label(t, True), types[t])
                  for t in present.TYPE_ORDER if types.get(t)],
        "kinds": [(k["key"], present.kind_name(k["label"], k["key"]), k["n"])
                  for k in queries.kind_facets(conn, uid)],
        "statuses": [(s, entry_status.label(s), statuses[s])
                     for s in entry_status.STATUSES if statuses.get(s)],
        "collections": [(str(c["id"]), c["name"], c["n"])
                        for c in collection_store.list_collections(conn, uid) if c["n"]],
        "countries": [(c["name"], c["name"], c["n"]) for c in countries(conn, uid)],
    }


def labels(conn, uid, f: dict) -> list[str]:
    """The active filters as short texts in the UI language, for a question bubble."""
    out = []
    if f.get("type"):
        out.append(present.type_label(f["type"], True))
    if f.get("kind"):
        row = conn.execute("SELECT label, label_key FROM kinds WHERE user_id = %s "
                           "AND label_key = %s", (uid, f["kind"])).fetchone()
        out.append(present.kind_name(row["label"], row["label_key"]) if row else f["kind"])
    if f.get("status"):
        out.append(entry_status.label(f["status"], f.get("type")))
    if f.get("collection"):
        try:
            c = collection_store.get_collection(conn, uid, uuid.UUID(f["collection"]))
        except ValueError:
            c = None
        out.append(c["name"] if c else gettext("Deleted collection"))
    if f.get("country"):
        out.append(f["country"])
    return out
