"""Processing progress for the signed-in account: what the worker is doing right now.

Counted by jobs, not by sources.status: a re-indexed finished source stays 'done' while its jobs
run. Unfinished = the source has a job that is queued or running. Everything is scoped to one
user id; nothing here writes.
"""

from .i18n import N_, gettext

WAIT_PREFIX = "waiting for model server"  # last_error that worker.py gives a deferred job
SHOW_RUNNING = 6  # running videos listed by name (the worker runs a few at once)

# One plain label per stage in stages.base.STAGE_ORDER (tests/test_progress.py checks the set).
STAGE_LABEL = {
    "resolve": N_("Checking the link"),
    "fetch": N_("Loading the video"),
    "media": N_("Preparing sound and pictures"),
    "asr": N_("Recognising speech"),
    "ocr": N_("Reading text in pictures"),
    "vision": N_("Looking at the pictures"),
    "extract": N_("Pulling out the contents"),
    "links": N_("Reading linked pages"),
    "upsert": N_("Creating entries"),
    "geocode": N_("Finding places"),
    "autophoto": N_("Finding photos"),
    "website": N_("Finding websites and menus"),
    "render": N_("Preparing the page"),
    "memory": N_("Filing the knowledge"),
    "notify": N_("Sending a notice"),
}  # fmt: skip


def stage_label(stage: str) -> str:
    return gettext(STAGE_LABEL.get(stage, N_("Working")))


def elapsed_text(seconds: float) -> str:
    """'45 s', '3 min', '1 h 5 min' (units are the same in both languages)."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60} min"


def snapshot(conn, uid) -> dict:
    """Counts and the running videos of one account; `open` is 0 when nothing is unfinished.

    The counts cover the current batch only, not every video ever saved: the unfinished
    videos plus those whose work ended after the batch began. The batch began when the
    earliest unfinished video's jobs were queued (minus 5 minutes). Jobs untouched for 12 h
    are left out of that, so the earlier stages of an old video being re-indexed do not
    drag old work in."""
    c = conn.execute(
        "WITH open AS (SELECT DISTINCT j.source_id FROM jobs j "
        "  JOIN sources s ON s.id = j.source_id AND s.user_id = %(u)s "
        "  WHERE j.user_id = %(u)s AND j.state IN ('queued', 'running')), "
        "start AS (SELECT min(j.created_at) - interval '5 minutes' AS t FROM jobs j "
        "  WHERE j.user_id = %(u)s AND j.source_id IN (SELECT source_id FROM open) "
        "    AND j.updated_at >= now() - interval '12 hours'), "
        "batch AS (SELECT source_id FROM open UNION "
        "  SELECT j.source_id FROM jobs j JOIN sources s ON s.id = j.source_id "
        "    AND s.user_id = %(u)s WHERE j.user_id = %(u)s "
        "  GROUP BY j.source_id HAVING max(j.updated_at) >= (SELECT t FROM start)), "
        "run AS (SELECT DISTINCT j.source_id FROM jobs j "
        "  JOIN sources s ON s.id = j.source_id AND s.user_id = %(u)s "
        "  WHERE j.user_id = %(u)s AND j.state = 'running'), "
        "model AS (SELECT DISTINCT j.source_id FROM jobs j "
        "  JOIN sources s ON s.id = j.source_id AND s.user_id = %(u)s "
        "  WHERE j.user_id = %(u)s AND j.state = 'queued' "
        "    AND j.last_error LIKE %(w)s AND j.source_id NOT IN (SELECT source_id FROM run)) "
        "SELECT (SELECT count(*) FROM batch) AS total, "
        "  (SELECT count(*) FROM open) AS open, (SELECT count(*) FROM run) AS running, "
        "  (SELECT count(*) FROM model) AS model, "
        "  (SELECT count(*) FROM sources WHERE user_id = %(u)s AND status = 'failed' "
        "     AND id IN (SELECT source_id FROM batch) "
        "     AND id NOT IN (SELECT source_id FROM open)) AS failed",
        {"u": uid, "w": WAIT_PREFIX + "%"},
    ).fetchone()
    out = {"total": c["total"], "open": c["open"], "failed": c["failed"],
           "model": c["model"], "running": [], "running_n": c["running"],
           "waiting": max(0, c["open"] - c["running"] - c["model"]),
           "done": max(0, c["total"] - c["open"] - c["failed"])}  # fmt: skip
    if not c["open"]:
        return out
    rows = conn.execute(
        "SELECT j.stage, s.id, s.title, "
        "  extract(epoch FROM now() - coalesce(j.locked_at, j.updated_at)) AS secs "
        "FROM jobs j JOIN sources s ON s.id = j.source_id AND s.user_id = %s "
        "WHERE j.user_id = %s AND j.state = 'running' "
        "ORDER BY j.locked_at NULLS LAST, j.id LIMIT %s",
        (uid, uid, SHOW_RUNNING),
    ).fetchall()
    # `stage` stays the English msgid: the template translates it in the request's language
    out["running"] = [{"stage": STAGE_LABEL.get(r["stage"], N_("Working")), "id": r["id"],
                       "title": r["title"] or "", "since": elapsed_text(r["secs"] or 0)}
                      for r in rows]
    return out
