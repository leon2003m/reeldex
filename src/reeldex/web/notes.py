"""The owner's typed notes in the web UI: one on an entry (entry_notes) and one on a source.

Typed text only, at most NOTE_MAX characters; empty text removes the note. The source note is one
row of `source_notes` with channel 'web' and a fixed room/event id, so the table's unique key
makes it a single editable row, and it reaches Ask, search, `reeldex show` and the vault like
every other note. It is the owner's own typing in our UI, so it is not marked as untrusted the
way a Telegram message is (export.py). All writes name the caller's user id in SQL and take the
connection from the caller (a write_conn).
"""

import unicodedata
import uuid

from .. import db
from ..bot.format import NOTE_MAX

WEB_CHANNEL = "web"
WEB_ROOM = "web"
WEB_EVENT = "note"


def clean(text: str | None) -> str:
    """Typed text as stored: line breaks normalized, control characters dropped (NUL would be
    refused by the database), trimmed, cut to NOTE_MAX. '' means: no note."""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = "".join(ch for ch in t if ch in "\n\t" or unicodedata.category(ch) != "Cc")
    return t.strip()[:NOTE_MAX].strip()


# ---- entry note ------------------------------------------------------------------------------


def entry_note(conn, uid: uuid.UUID, entry_id: uuid.UUID) -> str:
    row = conn.execute(
        "SELECT body FROM entry_notes WHERE user_id = %s AND entry_id = %s", (uid, entry_id)
    ).fetchone()
    return row["body"] if row else ""


def set_entry_note(conn, uid: uuid.UUID, entry_id: uuid.UUID, text: str | None) -> bool:
    """Save, replace or (empty text) remove the caller's note on their own entry. False when the
    entry is not theirs (or does not exist). Commits."""
    body = clean(text)
    own = conn.execute("SELECT 1 FROM entries WHERE id = %s AND user_id = %s",
                       (entry_id, uid)).fetchone()
    if own is None:
        conn.rollback()
        return False
    if body:
        conn.execute(
            "INSERT INTO entry_notes (user_id, entry_id, body) VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id, entry_id) DO UPDATE SET body = EXCLUDED.body, "
            "updated_at = now()", (uid, entry_id, body))  # fmt: skip
    else:
        conn.execute("DELETE FROM entry_notes WHERE user_id = %s AND entry_id = %s",
                     (uid, entry_id))
    conn.commit()
    return True


# ---- source note -----------------------------------------------------------------------------


def set_source_note(conn, uid: uuid.UUID, source_id: uuid.UUID, text: str | None) -> bool:
    """Save, replace or (empty text) remove the caller's web note on their own source. False when
    the source is not theirs. A source that is already past render gets its render and memory
    jobs queued again (as for a note from a chat), so the vault and the memory show the change.
    Commits."""
    body = clean(text)
    own = conn.execute("SELECT 1 FROM sources WHERE id = %s AND user_id = %s",
                       (source_id, uid)).fetchone()
    if own is None:
        conn.rollback()
        return False
    key = (source_id, WEB_CHANNEL, WEB_ROOM, WEB_EVENT)
    if body:
        conn.execute(
            "INSERT INTO source_notes (id, user_id, source_id, channel, room_id, event_id, body) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (source_id, channel, room_id, event_id) DO UPDATE "
            "SET body = EXCLUDED.body, created_at = now()",
            (db.new_id(), uid, *key, body))  # fmt: skip
    else:
        conn.execute(
            "DELETE FROM source_notes WHERE user_id = %s AND source_id = %s AND channel = %s "
            "AND room_id = %s AND event_id = %s", (uid, *key))  # fmt: skip
    conn.execute(
        "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), updated_at = now() "
        "WHERE source_id = %s AND stage IN ('render', 'memory') AND state = 'done'",
        (source_id,))  # fmt: skip
    conn.commit()
    return True


def append_source_note(conn, uid: uuid.UUID, source_id: uuid.UUID, text: str | None) -> bool:
    """Add typed text to the caller's web note on their own source, on a new line below what is
    already there (nothing is replaced). Text that already ends the note is not added a second
    time, so a delivery retried after a lost response does not double it. What does not fit in
    NOTE_MAX is cut off at the end. False when the source is not theirs. Commits."""
    add = clean(text)
    # The source row is locked for the read-modify-write, so two deliveries cannot lose each other.
    own = conn.execute("SELECT 1 FROM sources WHERE id = %s AND user_id = %s FOR UPDATE",
                       (source_id, uid)).fetchone()
    if own is None:
        conn.rollback()
        return False
    if not add:
        conn.rollback()
        return True
    row = conn.execute(
        "SELECT body FROM source_notes WHERE user_id = %s AND source_id = %s AND channel = %s "
        "AND room_id = %s AND event_id = %s", (uid, source_id, WEB_CHANNEL, WEB_ROOM, WEB_EVENT),
    ).fetchone()  # fmt: skip
    old = row["body"] if row else ""
    if old and (old == add or old.endswith("\n" + add)):
        conn.rollback()
        return True
    body = (old + "\n" + add if old else add)[:NOTE_MAX].strip()
    if body == old:  # the note was already full
        conn.rollback()
        return True
    return set_source_note(conn, uid, source_id, body)


def split_source_notes(notes: list[dict]) -> tuple[str, list[dict]]:
    """(the web note's text, the notes from other channels) of a source's note rows."""
    mine = ""
    others = []
    for n in notes:
        if n.get("channel") == WEB_CHANNEL and n.get("room_id") == WEB_ROOM:
            mine = n["body"]
        else:
            others.append(n)
    return mine, others
