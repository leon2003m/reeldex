"""Bring stored natural keys of tools, ideas and recipes to the current key rule
(knowledge.entry_key), so entries that were split by a spelling variant ("Foo-Bar" / "Foo Bar")
converge without anyone editing data by hand.

Why a pass in Python and not a SQL migration: merging two entries is merge.merge_entries (evidence,
notes, photos, dates, aliases, vault notes, embedding), and the key rule lives in code. The pass is
idempotent (a second run finds nothing to do) and runs when the worker starts. The new key is
computed from the stored key, which is already normalize_key output, so no payload is needed.

Per user and type, entries with the same new key form one group. The entry whose key already is
the new key stays (otherwise the one with most evidence, then the oldest); the others are merged
into it, which makes their old keys aliases. Then the keeper takes the new key, and aliases and
removed_entries rows (the owner's deletions, per source) are re-keyed too, so lookups by an old
spelling keep working. A merge that is refused (owner notes too long for one note) leaves that
whole group as it is and is logged; nothing is dropped.
"""

import logging

from .config import Settings
from .knowledge import entry_key
from .logging_setup import log
from .merge import MergeError, merge_entries

logger = logging.getLogger(__name__)

TYPES = ("tool", "idea", "recipe")


def _rekey_table(conn, table: str, owner_col: str, stats: dict) -> None:
    """Re-key alias / removed rows of the loose-key types; a row whose new key already exists
    is redundant and goes, as does an alias of the entry that now has that very key. An alias stays
    as it is when another entry owns the new key."""
    rows = conn.execute(
        f"SELECT * FROM {table} WHERE type = ANY(%s)", (list(TYPES),)  # noqa: S608
    ).fetchall()
    for r in rows:
        new = entry_key(r["type"], r["natural_key"])
        if new == r["natural_key"]:
            continue
        where = f"{owner_col} = %s AND type = %s AND natural_key = %s"
        pk = (r[owner_col], r["type"])
        if conn.execute(f"SELECT 1 FROM {table} WHERE {where}", (*pk, new)).fetchone():  # noqa: S608
            conn.execute(f"DELETE FROM {table} WHERE {where}", (*pk, r["natural_key"]))  # noqa: S608
        elif table == "entry_aliases" and (owner := conn.execute(
            "SELECT id FROM entries WHERE user_id = %s AND type = %s AND natural_key = %s",
            (r["user_id"], r["type"], new),
        ).fetchone()):
            if owner["id"] != r["entry_id"]:
                log(logger, logging.INFO, "rekey: alias left, another entry owns the new key",
                    type=r["type"], key=new[:80])  # fmt: skip
                continue
            conn.execute(f"DELETE FROM {table} WHERE {where}", (*pk, r["natural_key"]))  # noqa: S608
        else:
            conn.execute(
                f"UPDATE {table} SET natural_key = %s WHERE {where}",  # noqa: S608
                (new, *pk, r["natural_key"]),
            )
        stats[table] += 1


def rekey_entries(conn, settings: Settings) -> dict:
    """Run the pass; commits per group. Returns counts (rekeyed, merged, skipped, entry_aliases,
    removed_entries)."""
    stats = {"rekeyed": 0, "merged": 0, "skipped": 0, "entry_aliases": 0, "removed_entries": 0}
    rows = conn.execute(
        "SELECT e.id, e.user_id, e.type, e.natural_key, e.created_at, "
        "(SELECT count(*) FROM evidence v WHERE v.entry_id = e.id) AS n_ev "
        "FROM entries e WHERE e.type = ANY(%s)", (list(TYPES),)
    ).fetchall()
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        k = (r["user_id"], r["type"], entry_key(r["type"], r["natural_key"]))
        groups.setdefault(k, []).append(r)
    for (user_id, etype, new), members in groups.items():
        if len(members) == 1 and members[0]["natural_key"] == new:
            continue
        keep = min(members, key=lambda r: (r["natural_key"] != new, -r["n_ev"],
                                           r["created_at"], str(r["id"])))
        others = [r["id"] for r in members if r["id"] != keep["id"]]
        if others:
            try:
                merge_entries(conn, settings, user_id, keep["id"], others)
            except MergeError as e:
                log(logger, logging.WARNING, "rekey: group left as it is", type=etype,
                    key=new[:80], entries=len(members), reason=str(e))  # fmt: skip
                stats["skipped"] += len(members)
                continue
            stats["merged"] += len(others)
        if keep["natural_key"] != new:
            conn.execute("UPDATE entries SET natural_key = %s WHERE id = %s", (new, keep["id"]))
            stats["rekeyed"] += 1
            # the vault note carries the key in its front matter: render it again
            conn.execute(
                "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), "
                "updated_at = now() WHERE stage IN ('render', 'memory') AND state = 'done' "
                "AND source_id IN (SELECT source_id FROM evidence WHERE entry_id = %s)",
                (keep["id"],),
            )
        conn.commit()
    _rekey_table(conn, "entry_aliases", "user_id", stats)
    _rekey_table(conn, "removed_entries", "source_id", stats)
    conn.commit()
    if any(stats.values()):
        log(logger, logging.INFO, "rekey done", **stats)
    return stats
