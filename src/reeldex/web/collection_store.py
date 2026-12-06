"""Collections: named lists of a user's entries ("Rome trip", "Weeknight dinners").

Every statement names the caller's user id, so one account can never read or change another's
collection, and an entry can only be added when it belongs to the same account as the collection.
Writes take the connection from the caller (a write_conn) and commit.
"""

import unicodedata
import uuid

from .. import db
from . import queries

NAME_MAX = 80
COVER_TILES = 4


def clean_name(text: str | None) -> str:
    """A typed name as stored: control characters dropped, whitespace collapsed, cut to NAME_MAX.
    '' means: no usable name."""
    t = "".join(" " if ch in "\n\t\r" else ch for ch in (text or "")
                if ch in "\n\t\r" or unicodedata.category(ch) != "Cc")
    return " ".join(t.split())[:NAME_MAX].strip()


# ---- reading ---------------------------------------------------------------------------------


def list_collections(conn, uid: uuid.UUID) -> list[dict]:
    """The caller's collections, A to Z: id, name, n (entries in it) and `covers`, the payloads of
    up to COVER_TILES of its entries for the mosaic (newest first; those with a picture are
    preferred only by the caller, which owns photo_url)."""
    rows = conn.execute(
        "SELECT c.id, c.name, (SELECT count(*) FROM collection_entries ce "
        "WHERE ce.collection_id = c.id AND ce.user_id = c.user_id) AS n "
        "FROM collections c WHERE c.user_id = %s ORDER BY lower(c.name), c.id",
        (uid,),
    ).fetchall()
    for r in rows:
        r["covers"] = cover_payloads(conn, uid, r["id"])
    return rows


def cover_payloads(conn, uid: uuid.UUID, cid: uuid.UUID, limit: int = 24) -> list[dict]:
    """Payloads of the newest entries of one collection (enough that a few without a picture do
    not leave the mosaic empty); the caller picks the tiles."""
    return conn.execute(
        f"SELECT e.id, e.type, {queries.cover_payload(conn)} FROM collection_entries ce "
        "JOIN entries e ON e.id = ce.entry_id AND e.user_id = ce.user_id "
        "WHERE ce.collection_id = %s AND ce.user_id = %s AND e.user_id = %s "
        "ORDER BY ce.added_at DESC, e.id DESC LIMIT %s",
        (cid, uid, uid, limit),
    ).fetchall()


def get_collection(conn, uid: uuid.UUID, cid: uuid.UUID) -> dict | None:
    return conn.execute(
        "SELECT c.id, c.name, (SELECT count(*) FROM collection_entries ce "
        "WHERE ce.collection_id = c.id AND ce.user_id = c.user_id) AS n "
        "FROM collections c WHERE c.id = %s AND c.user_id = %s", (cid, uid),
    ).fetchone()


def list_entries(conn, uid: uuid.UUID, cid: uuid.UUID, limit: int, offset: int):
    """(rows, total): the collection's entries as the entries list shows them, newest first."""
    total = conn.execute(
        "SELECT count(*) AS n FROM collection_entries ce JOIN entries e ON e.id = ce.entry_id "
        "AND e.user_id = ce.user_id WHERE ce.collection_id = %s AND ce.user_id = %s "
        "AND e.user_id = %s", (cid, uid, uid)).fetchone()["n"]
    rows = conn.execute(
        f"SELECT e.id, e.type, {queries.cover_payload(conn)}, e.confidence, e.lat, e.lon, "
        "e.geo_confidence FROM collection_entries ce "
        "JOIN entries e ON e.id = ce.entry_id AND e.user_id = ce.user_id "
        "WHERE ce.collection_id = %s AND ce.user_id = %s AND e.user_id = %s "
        "ORDER BY ce.added_at DESC, e.id DESC LIMIT %s OFFSET %s",
        (cid, uid, uid, limit, offset),
    ).fetchall()
    return rows, total


def for_entry(conn, uid: uuid.UUID, entry_id: uuid.UUID) -> list[dict]:
    """All of the caller's collections with `member`: whether this entry is in it."""
    return conn.execute(
        "SELECT c.id, c.name, EXISTS (SELECT 1 FROM collection_entries ce "
        "WHERE ce.collection_id = c.id AND ce.entry_id = %s AND ce.user_id = %s) AS member "
        "FROM collections c WHERE c.user_id = %s ORDER BY lower(c.name), c.id",
        (entry_id, uid, uid),
    ).fetchall()


# ---- writing ---------------------------------------------------------------------------------


def create(conn, uid: uuid.UUID, name: str | None) -> uuid.UUID | None:
    """Make a collection; its id, or None for an empty name or one the caller already has
    (compared without regard to case). Commits."""
    name = clean_name(name)
    if not name:
        return None
    cid = db.new_id()
    row = conn.execute(
        "INSERT INTO collections (id, user_id, name) VALUES (%s, %s, %s) "
        "ON CONFLICT DO NOTHING RETURNING id", (cid, uid, name)).fetchone()
    conn.commit()
    return cid if row else None


def rename(conn, uid: uuid.UUID, cid: uuid.UUID, name: str | None) -> str:
    """'ok', 'invalid' (empty name), 'taken' (the caller has one by that name) or 'missing'
    (not the caller's). Commits."""
    name = clean_name(name)
    if not name:
        return "invalid"
    if get_collection(conn, uid, cid) is None:
        conn.rollback()
        return "missing"
    clash = conn.execute(
        "SELECT 1 FROM collections WHERE user_id = %s AND lower(name) = lower(%s) AND id <> %s",
        (uid, name, cid)).fetchone()
    if clash:
        conn.rollback()
        return "taken"
    conn.execute("UPDATE collections SET name = %s, updated_at = now() "
                 "WHERE id = %s AND user_id = %s", (name, cid, uid))
    conn.commit()
    return "ok"


def delete(conn, uid: uuid.UUID, cid: uuid.UUID) -> bool:
    """Delete the caller's collection (its entries stay). False when it is not theirs. Commits."""
    if get_collection(conn, uid, cid) is None:
        conn.rollback()
        return False
    conn.execute("DELETE FROM collection_entries WHERE collection_id = %s AND user_id = %s",
                 (cid, uid))
    conn.execute("DELETE FROM collections WHERE id = %s AND user_id = %s", (cid, uid))
    conn.commit()
    return True


def add_entry(conn, uid: uuid.UUID, cid: uuid.UUID, entry_id: uuid.UUID) -> bool:
    """Put the caller's entry in the caller's collection (already in: fine). False unless both are
    the caller's. Commits."""
    if not conn.execute(
        "SELECT 1 FROM collections c, entries e WHERE c.id = %s AND c.user_id = %s "
        "AND e.id = %s AND e.user_id = %s", (cid, uid, entry_id, uid)).fetchone():
        conn.rollback()
        return False
    conn.execute(
        "INSERT INTO collection_entries (collection_id, entry_id, user_id) VALUES (%s, %s, %s) "
        "ON CONFLICT DO NOTHING", (cid, entry_id, uid))
    conn.commit()
    return True


def remove_entry(conn, uid: uuid.UUID, cid: uuid.UUID, entry_id: uuid.UUID) -> bool:
    """Take the entry out of the collection. False when the collection is not the caller's.
    Commits."""
    if get_collection(conn, uid, cid) is None:
        conn.rollback()
        return False
    conn.execute("DELETE FROM collection_entries WHERE collection_id = %s AND entry_id = %s "
                 "AND user_id = %s", (cid, entry_id, uid))
    conn.commit()
    return True


def set_for_entry(conn, uid: uuid.UUID, entry_id: uuid.UUID, wanted: set[uuid.UUID]) -> bool:
    """Make the entry a member of exactly the `wanted` collections among the caller's own (ids
    that are not theirs are ignored). False when the entry is not the caller's. Commits."""
    if not conn.execute("SELECT 1 FROM entries WHERE id = %s AND user_id = %s",
                        (entry_id, uid)).fetchone():
        conn.rollback()
        return False
    for c in conn.execute("SELECT id FROM collections WHERE user_id = %s", (uid,)).fetchall():
        if c["id"] in wanted:
            conn.execute(
                "INSERT INTO collection_entries (collection_id, entry_id, user_id) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (c["id"], entry_id, uid))
        else:
            conn.execute(
                "DELETE FROM collection_entries WHERE collection_id = %s AND entry_id = %s "
                "AND user_id = %s", (c["id"], entry_id, uid))
    conn.commit()
    return True


def create_or_get(conn, uid: uuid.UUID, name: str | None) -> uuid.UUID | None:
    """The id of the caller's collection of that name, made first when it does not exist yet
    (names compare without regard to case). None for an empty name. Commits."""
    name = clean_name(name)
    if not name:
        return None
    cid = create(conn, uid, name)
    if cid:
        return cid
    row = conn.execute("SELECT id FROM collections WHERE user_id = %s AND lower(name) = lower(%s)",
                       (uid, name)).fetchone()
    return row["id"] if row else None
