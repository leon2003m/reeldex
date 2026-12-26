"""Candidates for the duplicate review page: entries of one user and one type that may be the same
thing. Comparing every entry with every other one is too slow for a page load, so the worker
compares new and changed entries (a tick next to the dedupe one) and stores the pairs.

A pair is a candidate when the embeddings are very close or the names are nearly equal. Names with
different numbers never are, and nor are two places with exact positions far apart. The pages also
show the place pairs that dedupe.py left undecided. Nothing here merges: the owner decides."""

from difflib import SequenceMatcher
from typing import TYPE_CHECKING

from . import db, vectors
from .config import Settings
from .dedupe import _numbers, _pair, place_name
from .geocode import distance_km, norm

if TYPE_CHECKING:
    import psycopg

PLACE_MAX_KM = 1.0  # further apart: two branches, not one place
NAME_RATIO = 0.93  # "nearly equal" for names of NAME_FUZZY_LEN letters and more
NAME_FUZZY_LEN = 10
CHUNK = 20  # entries between two looks at `stop()`
PAGE_SIZE = 50  # pairs on one review page

# the open pairs of one user (parameters: user, user)
OPEN_PAIRS = (
    "(SELECT entry_a, entry_b FROM duplicate_candidates WHERE user_id = %s "
    "UNION SELECT entry_a, entry_b FROM entry_pair_checks WHERE user_id = %s "
    "AND decision = 'undecided') p WHERE NOT EXISTS (SELECT 1 FROM entry_pair_checks c "
    "WHERE c.entry_a = p.entry_a AND c.entry_b = p.entry_b "
    "AND c.decision IN ('rejected', 'different'))"
)


def _key(payload: dict) -> str:
    return norm(place_name(payload)).replace(" ", "")


def _near_name(x: str, y: str) -> bool:
    """Nearly equal. The same answer for (x, y) and (y, x): a rescan of one side must not drop
    a pair that the other side has found."""
    if 2 * min(len(x), len(y)) < NAME_RATIO * (len(x) + len(y)):
        return False  # the lengths alone rule it out
    m = SequenceMatcher(None, *sorted((x, y)), autojunk=False)
    return m.quick_ratio() >= NAME_RATIO and m.ratio() >= NAME_RATIO


def _far(a: dict, b: dict) -> bool:
    """Two exact positions too far apart to be one place."""
    if a["geo_confidence"] == b["geo_confidence"] == "exact" and None not in (a["lat"], b["lat"]):
        return distance_km((a["lat"], a["lon"]), (b["lat"], b["lon"])) > PLACE_MAX_KM
    return False


def _may_be_one(a: dict, b: dict) -> bool:
    na, nb = _numbers(place_name(a["payload"])), _numbers(place_name(b["payload"]))
    if na and nb and na != nb:
        return False
    return not _far(a, b)


def _close_vectors(conn, user_id, ids: list, units: dict, max_dist: float):
    """(id, other id) for every entry of `ids` and each entry of its type that is close."""
    if db.is_sqlite(conn):
        return [(i, o) for i in ids if i in units for o, v in units.items()
                if o != i and vectors.distance(units[i], v) <= max_dist]
    return [(r["a"], r["b"]) for r in conn.execute(
        "SELECT a.id AS a, b.id AS b FROM entries a JOIN entries b ON b.user_id = a.user_id "
        "AND b.type = a.type AND b.id <> a.id WHERE a.user_id = %s AND a.id = ANY(%s) "
        "AND a.embedding <=> b.embedding <= %s", (user_id, ids, max_dist))]


def scan(conn: psycopg.Connection, settings: Settings, stop=None) -> int:
    """Compare one batch of new or changed entries. Returns how many were done. Commits."""
    pending = conn.execute(
        "SELECT id, user_id, type FROM entries WHERE dup_scanned_at IS DISTINCT FROM updated_at "
        "ORDER BY user_id, type, id LIMIT %s", (settings.duplicate_scan_batch,)).fetchall()
    groups: dict[tuple, list] = {}
    for r in pending:
        groups.setdefault((r["user_id"], r["type"]), []).append(r["id"])
    done = 0
    for (user_id, etype), todo in groups.items():
        sqlite = db.is_sqlite(conn)
        lock = "" if sqlite else " FOR KEY SHARE"  # SQLite has one writer at a time
        rows = {r["id"]: r for r in conn.execute(
            # the two stamps: what this scan has read (as text, to write back unchanged)
            "SELECT id, payload, lat, lon, geo_confidence, "
            "CAST(updated_at AS text) AS stamp, CAST(geocoded_at AS text) AS geo_stamp"
            + (", embedding" if sqlite else "")
            + " FROM entries WHERE user_id = %s AND type = %s", (user_id, etype))}
        units = {i: vectors.unit(r["embedding"]) for i, r in rows.items()
                 if sqlite and r["embedding"] is not None}
        names: dict[str, list] = {}
        for i, r in rows.items():
            if key := _key(r["payload"]):
                names.setdefault(key, []).append(i)
        long_names = [k for k in names if len(k) >= NAME_FUZZY_LEN]
        for start in range(0, len(todo), CHUNK):
            if stop is not None and stop():
                return done
            ids = [i for i in todo[start:start + CHUNK] if i in rows]
            found = set(_close_vectors(conn, user_id, ids, units, settings.duplicate_max_dist))
            for i in ids:
                key = _key(rows[i]["payload"])
                keys = [key] if key in names else []
                if len(key) >= NAME_FUZZY_LEN:
                    keys = [k for k in long_names if _near_name(key, k)]
                found.update((i, o) for k in keys for o in names[k] if o != i)
            pairs = {_pair(i, o) for i, o in found if o in rows and _may_be_one(rows[i], rows[o])}
            conn.execute("DELETE FROM duplicate_candidates WHERE user_id = %s "
                         "AND (entry_a = ANY(%s) OR entry_b = ANY(%s))", (user_id, ids, ids))
            for a, b in sorted(pairs, key=str):
                # an entry may be gone since `rows` was read: then its pairs are skipped
                conn.execute(
                    "INSERT INTO duplicate_candidates (user_id, entry_a, entry_b) "
                    "SELECT %s, a.id, b.id FROM entries a, entries b "
                    f"WHERE a.id = %s AND b.id = %s{lock} ON CONFLICT DO NOTHING",
                    (user_id, a, b))
            # a "not sure" of the dedupe worker ends when the two places are now far apart
            for r in conn.execute(
                "SELECT entry_a, entry_b FROM entry_pair_checks WHERE user_id = %s "
                "AND decision = 'undecided' AND (entry_a = ANY(%s) OR entry_b = ANY(%s))",
                (user_id, ids, ids)).fetchall():
                a, b = rows.get(r["entry_a"]), rows.get(r["entry_b"])
                if a and b and _far(a, b):
                    # only the worker's "not sure": the owner may have decided meanwhile
                    conn.execute("DELETE FROM entry_pair_checks WHERE user_id = %s "
                                 "AND entry_a = %s AND entry_b = %s AND decision = 'undecided'",
                                 (user_id, a["id"], b["id"]))
            # Stamp the version that was read. A location change does not touch updated_at, so
            # an entry located in the meantime stays unstamped and is compared again.
            for i in ids:
                conn.execute(
                    "UPDATE entries SET dup_scanned_at = %s WHERE id = %s "
                    "AND CAST(geocoded_at AS text) IS NOT DISTINCT FROM %s",
                    (rows[i]["stamp"], i, rows[i]["geo_stamp"]))
            conn.commit()
            done += len(ids)
    return done


def _of(entry_id) -> tuple[str, tuple]:
    """A filter of the open pairs on one entry (no filter for None)."""
    if entry_id is None:
        return "", ()
    return " AND (p.entry_a = %s OR p.entry_b = %s)", (entry_id, entry_id)


def count(conn, user_id, entry_id=None) -> int:
    sql, args = _of(entry_id)
    return conn.execute(f"SELECT count(*) AS n FROM {OPEN_PAIRS}{sql}",  # noqa: S608
                        (user_id, user_id, *args)).fetchone()["n"]


def partner(conn, user_id, entry_id):
    """The id of one entry that may be the same as `entry_id`, else None."""
    row = conn.execute(
        f"SELECT p.entry_a, p.entry_b FROM {OPEN_PAIRS} "  # noqa: S608
        "AND (p.entry_a = %s OR p.entry_b = %s) ORDER BY p.entry_a, p.entry_b LIMIT 1",
        (user_id, user_id, entry_id, entry_id)).fetchone()
    if row is None:
        return None
    return row["entry_b"] if row["entry_a"] == entry_id else row["entry_a"]


def open_pairs(conn, user_id, limit: int = 50, offset: int = 0,
               entry_id=None) -> list[tuple]:
    """Open pairs (id, id), the pair with the newest entry first. `entry_id`: only its pairs."""
    sql, args = _of(entry_id)
    return [(r["entry_a"], r["entry_b"]) for r in conn.execute(
        "SELECT q.entry_a, q.entry_b FROM (SELECT p.entry_a, p.entry_b FROM "  # noqa: S608
        f"{OPEN_PAIRS}{sql}) q JOIN entries a ON a.id = q.entry_a AND a.user_id = %s "
        "JOIN entries b ON b.id = q.entry_b AND b.user_id = %s "
        "ORDER BY GREATEST(a.created_at, b.created_at) DESC, q.entry_a, q.entry_b "
        "LIMIT %s OFFSET %s",
        (user_id, user_id, *args, user_id, user_id, limit, offset))]


def facts(conn, user_id, ids: list) -> dict:
    """What the review page needs to compare entries, by id: videos, evidence, own photos, note,
    and `owner` (how much the owner set by hand)."""
    if not ids:
        return {}
    out = {r["id"]: r for r in conn.execute(
        "SELECT e.id, "
        "(SELECT count(DISTINCT v.source_id) FROM evidence v WHERE v.entry_id = e.id) AS videos, "
        "(SELECT count(*) FROM evidence v WHERE v.entry_id = e.id) AS evidence, "
        "(SELECT count(*) FROM entry_images i WHERE i.entry_id = e.id) AS photos, "
        "(SELECT count(*) FROM entry_notes n WHERE n.entry_id = e.id) AS notes, "
        "(SELECT count(*) FROM entry_dates d WHERE d.entry_id = e.id "
        " AND d.origin = 'manual' AND d.dismissed_at IS NULL) AS own_dates, "
        "e.geo_source, e.cover_image_id, e.status "
        "FROM entries e WHERE e.user_id = %s AND e.id = ANY(%s)", (user_id, list(ids)))}
    for f in out.values():
        f["owner"] = sum((f["geo_source"] == "manual", f["cover_image_id"] is not None,
                          f["status"] != "new", bool(f["notes"]), bool(f["photos"]),
                          bool(f["own_dates"])))
    return out


def richer(a: dict, b: dict) -> dict:
    """The entry to keep by default: what the owner set wins, then more videos, evidence and
    photos, then the older one. `a`, `b`: entry rows with their facts."""
    def rank(e):
        return (e["owner"], e["videos"], e["evidence"], e["photos"], -e["created_at"].timestamp())

    return a if rank(a) >= rank(b) else b
