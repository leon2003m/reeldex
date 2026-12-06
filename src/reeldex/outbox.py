"""Notification outbox. Stages and the worker only write rows here; the Matrix bot (the sole
holder of the E2EE crypto store) delivers them. Postgres NOTIFY wakes the bot up."""

import uuid
from typing import TYPE_CHECKING

from .db import is_sqlite, is_sqlite_url, new_id

if TYPE_CHECKING:
    import psycopg

CHANNEL = "reeldex_outbox"
SQLITE_SWEEP_S = 3.0  # no LISTEN/NOTIFY on SQLite: the sweep is the only wake-up, so it is short


def sweep_interval(settings, configured: float) -> float:
    """The outbox sweep period: as configured on Postgres (NOTIFY wakes the bot early), short on
    SQLite (a poll is the only way a new notification is noticed)."""
    return min(configured, SQLITE_SWEEP_S) if is_sqlite_url(settings.database_url) else configured


def enqueue_notification(
    conn: psycopg.Connection, user_id: uuid.UUID, source_id: uuid.UUID, kind: str
) -> uuid.UUID | None:
    """Insert an outbox row and NOTIFY (delivered on commit of the caller's transaction).

    Idempotent while a notification of the same kind is still unsent: returns None then.
    """
    if kind not in ("done", "failed"):
        raise ValueError(f"bad notification kind {kind!r}")
    pending = conn.execute(
        "SELECT id FROM notifications WHERE source_id = %s AND kind = %s AND sent_at IS NULL",
        (source_id, kind),
    ).fetchone()
    if pending:
        return None
    nid = new_id()
    conn.execute(
        "INSERT INTO notifications (id, user_id, source_id, kind) VALUES (%s, %s, %s, %s)",
        (nid, user_id, source_id, kind),
    )
    if not is_sqlite(conn):  # no LISTEN/NOTIFY on SQLite: the bot's periodic sweep finds the row
        conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, str(nid)))
    return nid
