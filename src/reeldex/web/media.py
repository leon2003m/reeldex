"""The stored video of a source in the web app: play it, keep it, count the disk it uses.

Every query names the caller's user id. The retention sweep (retention.py) is the only code that
deletes a video; here a video counts as playable while its row is not stamped `deleted_at` and it
is kept or not yet past `expires_at`.
"""

import uuid

from ..retention import GRACE_DAYS
from ..storage import MediaStore

LIVE = (
    "m.kind = 'video' AND m.deleted_at IS NULL "
    "AND (m.keep = true OR m.expires_at IS NULL OR m.expires_at > now())"
)


def playable_video(conn, uid, source_id: uuid.UUID, store: MediaStore) -> dict | None:
    """The newest playable video row (id, path, keep, expires_at) of the user's source. None
    when the row is dead or its file is missing from the media dir."""
    row = conn.execute(
        "SELECT m.id, m.path, m.keep, m.expires_at FROM media_assets m "
        f"WHERE m.source_id = %s AND m.user_id = %s AND {LIVE} "  # noqa: S608 - fixed text
        "ORDER BY m.created_at DESC, m.id LIMIT 1",
        (source_id, uid),
    ).fetchone()
    if row is None:
        return None
    try:
        return row if store.abs(row["path"]).is_file() else None
    except ValueError:
        return None


def set_keep(conn, uid, source_id: uuid.UUID, keep: bool) -> bool:
    """Set the keep flag on the video assets of the user's source. False if the source is not
    the user's. A video the sweep already deleted stays as it is. Does not commit."""
    if (
        conn.execute(
            "SELECT 1 FROM sources WHERE id = %s AND user_id = %s", (source_id, uid)
        ).fetchone()
        is None
    ):
        return False
    if not keep:  # a video that was kept for long must not be swept within the hour
        conn.execute(
            "UPDATE media_assets SET expires_at = GREATEST(expires_at, now() + "
            "make_interval(days => %s)) WHERE source_id = %s AND user_id = %s "
            "AND kind = 'video' AND deleted_at IS NULL AND keep = true "
            "AND expires_at IS NOT NULL",
            (GRACE_DAYS, source_id, uid),
        )
    conn.execute(
        "UPDATE media_assets SET keep = %s WHERE source_id = %s AND user_id = %s "
        "AND kind = 'video' AND deleted_at IS NULL",
        (keep, source_id, uid),
    )
    return True


def disk_usage(conn, uid) -> dict:
    """Bytes of the user's stored videos (size noted at download) and how many there are. One
    aggregate query; frames and audio are small and not counted."""
    row = conn.execute(
        "SELECT count(*) AS n, coalesce(sum((m.meta->>'bytes')::bigint), 0) AS bytes, "
        "count(*) FILTER (WHERE m.keep = true) AS kept "
        "FROM media_assets m WHERE m.user_id = %s AND m.kind = 'video' AND m.deleted_at IS NULL",
        (uid,),
    ).fetchone()
    return {"videos": int(row["n"]), "bytes": int(row["bytes"] or 0), "kept": int(row["kept"])}
