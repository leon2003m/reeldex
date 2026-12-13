"""Video expiry: delete stored video files whose retention date has passed.

Only `media_assets` rows of kind 'video' that are not kept and not yet deleted are touched.
Frames, audio and every other asset stay. The row stays too, stamped `deleted_at`, so the app
can tell an expired video from a source that never had one.

An upload (platform 'file') has no origin URL to fetch again, so its video never expires.

A source that has a queued or running job is skipped: a re-run reads the video. The source row
is locked while the file goes (`pipeline.reprocess` takes the same lock), so no job can start
between the check and the delete. The file goes first and the commit after it: a crash in
between leaves a row without a file, which the next pass stamps without error.
"""

import logging
from collections.abc import Callable

from .config import Settings
from .logging_setup import log
from .storage import MediaStore

logger = logging.getLogger(__name__)

GRACE_DAYS = 14  # minimum time left for a video after the migration or after "keep" is turned off

DUE_SQL = """
SELECT m.id, m.source_id, m.path FROM media_assets m
JOIN sources s ON s.id = m.source_id
WHERE s.platform <> 'file' AND m.kind = 'video' AND m.keep = false AND m.deleted_at IS NULL
  AND m.expires_at IS NOT NULL AND m.expires_at <= now()
  AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.source_id = m.source_id
                  AND j.state IN ('queued', 'running'))
ORDER BY m.expires_at, m.id LIMIT %s
"""


def sweep(
    conn, settings: Settings, limit: int | None = None, stop: Callable[[], bool] | None = None
) -> dict:
    """Delete up to `limit` expired video files. Returns {'deleted', 'missing', 'skipped'}:
    files removed, rows whose file was already gone, rows left for later (busy or locked)."""
    res = {"deleted": 0, "missing": 0, "skipped": 0}
    store = MediaStore(settings.media_dir)
    for row in conn.execute(DUE_SQL, (limit or settings.retention_sweep_batch,)).fetchall():
        if stop is not None and stop():
            break
        _expire(conn, store, row, res)
    conn.commit()
    return res


def _expire(conn, store: MediaStore, row: dict, res: dict) -> None:
    locked = conn.execute(
        "SELECT id FROM sources WHERE id = %s FOR UPDATE SKIP LOCKED", (row["source_id"],)
    ).fetchone()
    # checked again under the lock: a reprocess may have queued a job since the list was read
    fresh = (
        conn.execute(
            "SELECT m.id FROM media_assets m JOIN sources s ON s.id = m.source_id "
            "WHERE m.id = %s AND s.platform <> 'file' AND m.kind = 'video' AND m.keep = false "
            "AND m.deleted_at IS NULL AND m.expires_at <= now() AND NOT EXISTS ("
            "SELECT 1 FROM jobs j WHERE j.source_id = m.source_id "
            "AND j.state IN ('queued', 'running'))",
            (row["id"],),
        ).fetchone()
        if locked
        else None
    )
    if fresh is None:
        conn.rollback()
        res["skipped"] += 1
        return
    existed = False
    try:
        path = store.abs(row["path"])
        if path.is_file():  # abs() resolves links: only a file inside the media dir is removed
            path.unlink()
            existed = True
    except (ValueError, OSError) as e:  # outside the media dir, or not removable: try next pass
        conn.rollback()
        res["skipped"] += 1
        log(
            logger,
            logging.WARNING,
            "video expiry: file not deleted",
            asset=str(row["id"]),
            error=f"{type(e).__name__}: {e}"[:200],
        )
        return
    conn.execute("UPDATE media_assets SET deleted_at = now() WHERE id = %s", (row["id"],))
    conn.commit()
    res["deleted" if existed else "missing"] += 1
