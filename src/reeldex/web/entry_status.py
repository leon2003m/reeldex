"""The owner's triage state of an entry: ONE field on the entry row, not a checklist.

    new (default) | to_evaluate | done | dropped

`done` reads by entry type: tried (tool), visited (place), cooked (recipe), attended (event).
The pipeline never writes it (stages/upsert.py updates payload and confidence only, so a
reprocess keeps it). On a merge the kept entry's status wins unless it is still `new`
(merge.py). The write takes the caller's user id in SQL and a connection from `app.write_conn`.
"""

import uuid

from .i18n import N_, gettext

STATUSES = ("new", "to_evaluate", "done", "dropped")
DEFAULT = "new"

LABEL = {
    "new": N_("New"), "to_evaluate": N_("To evaluate"), "done": N_("Done"),
    "dropped": N_("Dropped"),
}  # fmt: skip
DONE_LABEL = {
    "tool": N_("Tried"), "place": N_("Visited"), "recipe": N_("Cooked"), "event": N_("Attended"),
}  # fmt: skip


def valid(status: str | None) -> bool:
    return status in STATUSES


def label(status: str, entry_type: str | None = None) -> str:
    """The status in the UI language; `done` depends on the entry type."""
    if status == "done" and entry_type in DONE_LABEL:
        return gettext(DONE_LABEL[entry_type])
    return gettext(LABEL.get(status, status))


def options(entry_type: str | None = None) -> list[tuple[str, str]]:
    """(value, label) of every status for one entry type, in display order."""
    return [(s, label(s, entry_type)) for s in STATUSES]


def set_status(conn, uid: uuid.UUID, entry_id: uuid.UUID, status: str) -> bool:
    """Set the status of the caller's own entry. False when the status is unknown or the entry is
    not theirs (nothing changes). Does not touch updated_at: triage is not a content change.
    Commits."""
    if not valid(status):
        return False
    cur = conn.execute("UPDATE entries SET status = %s WHERE id = %s AND user_id = %s",
                       (status, entry_id, uid))  # fmt: skip
    if cur.rowcount:  # the vault note shows the status: render the entry's sources again
        conn.execute(
            "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), "
            "updated_at = now() WHERE user_id = %s AND stage = 'render' AND state = 'done' "
            "AND source_id IN (SELECT source_id FROM evidence WHERE entry_id = %s)",
            (uid, entry_id))  # fmt: skip
    conn.commit()
    return cur.rowcount > 0
