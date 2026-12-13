"""Database access for the bot (sync psycopg; the bot calls these via asyncio.to_thread)."""

import uuid
from typing import TYPE_CHECKING

from ..db import Jsonb, new_id

if TYPE_CHECKING:
    import psycopg


def record_origin(
    conn: psycopg.Connection,
    source_id: uuid.UUID,
    user_id: uuid.UUID,
    room_id: str,
    event_id: str,
    channel: str = "matrix",
) -> dict:
    """Idempotent per (source, channel, room, event). One source can have many origins."""
    row = conn.execute(
        "INSERT INTO capture_origins (id, source_id, user_id, channel, room_id, event_id) "
        "VALUES (%s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (source_id, channel, room_id, event_id) "
        "DO UPDATE SET room_id = EXCLUDED.room_id RETURNING *",
        (new_id(), source_id, user_id, channel, room_id, event_id),
    ).fetchone()
    conn.commit()
    return row


def get_source(conn: psycopg.Connection, source_id: uuid.UUID) -> dict | None:
    row = conn.execute("SELECT * FROM sources WHERE id = %s", (source_id,)).fetchone()
    conn.commit()
    return row


def entries_for_source(conn: psycopg.Connection, source_id: uuid.UUID) -> list[dict]:
    rows = conn.execute(
        "SELECT e.id, e.type, e.natural_key, e.payload, e.lat, e.lon, e.geo_confidence, "
        "(SELECT k.label_key FROM kinds k WHERE k.id = e.kind_id) AS kind_key, "
        "(SELECT k.label FROM kinds k WHERE k.id = e.kind_id) AS kind_label, "
        "(SELECT count(DISTINCT v.source_id) FROM evidence v "
        " WHERE v.entry_id = e.id AND v.source_id <> %s) AS other_sources "
        "FROM entries e WHERE e.id IN "
        "(SELECT entry_id FROM evidence WHERE source_id = %s) ORDER BY e.created_at, e.id",
        (source_id, source_id),
    ).fetchall()
    conn.commit()
    return rows


def recent_sources(conn: psycopg.Connection, user_name: str, n: int = 5) -> list[dict]:
    rows = conn.execute(
        "SELECT s.* FROM sources s JOIN users u ON u.id = s.user_id WHERE u.name = %s "
        "ORDER BY s.created_at DESC LIMIT %s",
        (user_name, n),
    ).fetchall()
    conn.commit()
    return rows


def set_reaction(
    conn: psycopg.Connection, origin_id: uuid.UUID, event_id: str | None, key: str | None
) -> None:
    conn.execute(
        "UPDATE capture_origins SET reaction_event_id = %s, reaction_key = %s WHERE id = %s",
        (event_id, key, origin_id),
    )
    conn.commit()


def origins_for_source(
    conn: psycopg.Connection, source_id: uuid.UUID, channel: str | None = None
) -> list[dict]:
    """Origins of a source; `channel` limits them to one capture channel (None: all)."""
    rows = conn.execute(
        "SELECT * FROM capture_origins WHERE source_id = %s "
        "AND (%s::text IS NULL OR channel = %s) ORDER BY created_at, id",
        (source_id, channel, channel),
    ).fetchall()
    conn.commit()
    return rows


def siblings(
    conn: psycopg.Connection, room_id: str, event_id: str, channel: str = "matrix"
) -> list[dict]:
    """All origins (with their source status) created by one message (multi-URL messages)."""
    rows = conn.execute(
        "SELECT o.*, s.status AS source_status FROM capture_origins o "
        "JOIN sources s ON s.id = o.source_id "
        "WHERE o.room_id = %s AND o.event_id = %s AND o.channel = %s",
        (room_id, event_id, channel),
    ).fetchall()
    conn.commit()
    return rows


def mark_origin_notified(conn: psycopg.Connection, origin_id: uuid.UUID, nid: uuid.UUID) -> None:
    conn.execute(
        "UPDATE capture_origins SET notified_notification_id = %s, notify_attempts = 0 "
        "WHERE id = %s",
        (nid, origin_id),
    )
    conn.commit()


def record_origin_failure(conn: psycopg.Connection, origin_id: uuid.UUID) -> int:
    """Count one failed delivery to this origin; returns the new number of failed attempts."""
    row = conn.execute(
        "UPDATE capture_origins SET notify_attempts = notify_attempts + 1 WHERE id = %s "
        "RETURNING notify_attempts",
        (origin_id,),
    ).fetchone()
    conn.commit()
    return int(row["notify_attempts"]) if row else 0


def unsent_notifications(
    conn: psycopg.Connection, limit: int = 20, channel: str = "matrix"
) -> list[dict]:
    """Unsent notifications that `channel`'s bot has work on: an origin of its own channel is
    still undelivered, or nothing is undelivered anywhere (no origins at all, or all delivered
    but `sent_at` was never set) so the row only needs marking. Rows that wait on another
    channel's bot are not returned, so they cannot fill this channel's page."""
    undelivered = (
        "SELECT 1 FROM capture_origins o WHERE o.source_id = n.source_id "
        "AND o.channel <> 'web' AND o.notified_notification_id IS DISTINCT FROM n.id"
    )
    rows = conn.execute(
        "SELECT n.* FROM notifications n WHERE n.sent_at IS NULL AND ("
        f" EXISTS ({undelivered} AND o.channel = %s) OR NOT EXISTS ({undelivered}))"
        " ORDER BY n.created_at, n.id LIMIT %s",
        (channel, limit),
    ).fetchall()
    conn.commit()
    return rows


def mark_sent(conn: psycopg.Connection, nid: uuid.UUID) -> bool:
    """Set sent_at once no origin of the source (any channel) is undelivered for this
    notification. The row lock serialises concurrent bots: whichever marks last sees every
    committed origin. Returns True if the row is now marked sent."""
    conn.execute("SELECT 1 FROM notifications WHERE id = %s FOR UPDATE", (nid,))
    row = conn.execute(
        "UPDATE notifications AS n SET sent_at = now() WHERE n.id = %s AND n.sent_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM capture_origins o WHERE o.source_id = n.source_id "
        "AND o.channel <> 'web' AND o.notified_notification_id IS DISTINCT FROM n.id) "
        "RETURNING id",
        (nid,),
    ).fetchone()
    conn.commit()
    return row is not None


def origins_for_event(
    conn: psycopg.Connection,
    room_id: str,
    event_id: str,
    channel: str = "matrix",
    user_name: str | None = None,
) -> list[dict]:
    """Origins recorded for one chat message. With `user_name`, only that user's origins:
    rooms can be shared, so anything a user does through a reply must stay in their data."""
    if user_name is None:
        rows = conn.execute(
            "SELECT * FROM capture_origins WHERE room_id = %s AND event_id = %s"
            " AND channel = %s ORDER BY created_at, id",
            (room_id, event_id, channel),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT o.* FROM capture_origins o JOIN users u ON u.id = o.user_id"
            " WHERE o.room_id = %s AND o.event_id = %s AND o.channel = %s AND u.name = %s"
            " ORDER BY o.created_at, o.id",
            (room_id, event_id, channel, user_name),
        ).fetchall()
    conn.commit()
    return rows


def last_link_origins(
    conn: psycopg.Connection,
    user_name: str,
    room_id: str,
    window_s: float,
    channel: str = "matrix",
) -> list[dict]:
    """Origins of the user's most recent link message in the room, if within `window_s`."""
    rows = conn.execute(
        "SELECT o.* FROM capture_origins o WHERE o.room_id = %s AND o.channel = %s"
        " AND o.event_id = ("
        " SELECT o2.event_id FROM capture_origins o2 JOIN users u ON u.id = o2.user_id"
        " WHERE u.name = %s AND o2.room_id = %s AND o2.channel = %s"
        " ORDER BY o2.created_at DESC, o2.id DESC LIMIT 1)"
        " AND o.created_at >= now() - make_interval(secs => %s) ORDER BY o.created_at, o.id",
        (room_id, channel, user_name, room_id, channel, window_s),
    ).fetchall()
    conn.commit()
    return rows


def add_note(
    conn: psycopg.Connection,
    source: dict,
    room_id: str,
    event_id: str,
    body: str,
    channel: str = "matrix",
) -> bool:
    """Store a note (dedup on the channel's message). Returns True if it is new. For a source that
    is already past render, requeue just the render and memory jobs so the vault and the memory
    sink show the note."""
    row = conn.execute(
        "INSERT INTO source_notes (id, user_id, source_id, channel, room_id, event_id, body) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (source_id, channel, room_id, event_id) DO NOTHING RETURNING id",
        (new_id(), source["user_id"], source["id"], channel, room_id, event_id, body),
    ).fetchone()
    if row is not None:
        conn.execute(
            "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), "
            "updated_at = now() WHERE source_id = %s AND stage IN ('render', 'memory') "
            "AND state = 'done'",
            (source["id"],),
        )
    conn.commit()
    return row is not None


def notes_for_source(conn: psycopg.Connection, source_id: uuid.UUID) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM source_notes WHERE source_id = %s ORDER BY created_at, id", (source_id,)
    ).fetchall()
    conn.commit()
    return rows


def recent_capture_rows(
    conn: psycopg.Connection,
    user_name: str,
    room_id: str,
    limit: int = 500,
    channel: str = "matrix",
) -> list[dict]:
    """The user's capture origins in the room (with source ref/status), newest first."""
    rows = conn.execute(
        "SELECT o.source_id, o.event_id, o.created_at, s.ref, s.status "
        "FROM capture_origins o JOIN users u ON u.id = o.user_id "
        "JOIN sources s ON s.id = o.source_id "
        "WHERE u.name = %s AND o.room_id = %s AND o.channel = %s "
        "ORDER BY o.created_at DESC, o.id DESC LIMIT %s",
        (user_name, room_id, channel, limit),
    ).fetchall()
    conn.commit()
    return rows


def save_reply_map(
    conn: psycopg.Connection,
    room_id: str,
    event_id: str,
    user_id: uuid.UUID,
    source_id: uuid.UUID,
    entry_ids: list[uuid.UUID],
) -> None:
    """Remember which entry was listed under which number (1-based position) in a bot reply."""
    conn.execute(
        "INSERT INTO reply_entry_maps (room_id, event_id, user_id, source_id, entry_ids) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (room_id, event_id, source_id) "
        "DO UPDATE SET entry_ids = EXCLUDED.entry_ids",
        (room_id, event_id, user_id, source_id, Jsonb([str(i) for i in entry_ids])),
    )
    conn.commit()


def reply_map_for_event(
    conn: psycopg.Connection, room_id: str, event_id: str, user_name: str
) -> dict | None:
    """The numbering of the bot reply `event_id`, only if it belongs to `user_name`."""
    row = conn.execute(
        "SELECT m.* FROM reply_entry_maps m JOIN users u ON u.id = m.user_id "
        "WHERE m.room_id = %s AND m.event_id = %s AND u.name = %s "
        "ORDER BY m.created_at DESC LIMIT 1",
        (room_id, event_id, user_name),
    ).fetchone()
    conn.commit()
    return row


def latest_reply_map(
    conn: psycopg.Connection, room_id: str, source_ids: list[uuid.UUID], user_name: str
) -> dict | None:
    """Newest numbering the bot sent in the room for any of these sources (follow-up window)."""
    row = conn.execute(
        "SELECT m.* FROM reply_entry_maps m JOIN users u ON u.id = m.user_id "
        "WHERE m.room_id = %s AND m.source_id = ANY(%s) AND u.name = %s "
        "ORDER BY m.created_at DESC LIMIT 1",
        (room_id, list(source_ids), user_name),
    ).fetchone()
    conn.commit()
    return row
