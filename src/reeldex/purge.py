"""Cleanup after an account deletion: what only the worker can remove.

The web container mounts the media dir read-only, so deleting an account (see
`accounts.delete_account`) writes `purge_items` rows and the worker drains them here: the
media dir of every source, the vault notes of its sources and entries, and the pointer
documents at the memory sink. Notes are found by their `reeldex_id` and deleted even when
they hold owner-written text: the user confirmed the deletion of everything. An item is
deleted once done. A failure schedules a retry with backoff and never raises; after
`purge_max_attempts` the row stays as 'failed' for the operator.

The files of the owner's own entry photos are queued by a database trigger on entry_images
(migration 0016), whichever way the row was deleted; the worker mounts that directory.

Not attributable and therefore not purged: documents in the memory sink that were created
without a memory_sync row, and the avatar files (the web app removes those itself).
"""

import logging
import shutil
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from . import queue
from .config import Settings
from .logging_setup import log
from .storage import MediaStore

if TYPE_CHECKING:
    import psycopg

if TYPE_CHECKING:  # the stages pull in the whole pipeline; the web app only needs enqueue()
    from .stages.render import Vault

logger = logging.getLogger(__name__)

CLAIM_SQL = """
UPDATE purge_items SET attempts = attempts + 1,
       run_after = now() + make_interval(secs => %(lease)s)
WHERE id IN (
    SELECT id FROM purge_items WHERE state = 'queued' AND run_after <= now()
    ORDER BY run_after, id FOR UPDATE SKIP LOCKED LIMIT %(n)s
)
RETURNING *
"""


def enqueue(conn: psycopg.Connection, kind: str, target: str) -> None:
    """Idempotent. Does not commit."""
    conn.execute(
        "INSERT INTO purge_items (id, kind, target) VALUES (%s, %s, %s) "
        "ON CONFLICT (kind, target) DO NOTHING",
        (uuid.uuid4(), kind, str(target)),
    )


def enqueue_source_media(conn: psycopg.Connection, source_id) -> None:
    """Queue everything on disk that belongs to a source about to be deleted: its media dir and,
    for an upload imported before the inbox original was dropped, that original (sources.url
    points under media_dir/inbox). Call before the DELETE; does not commit."""
    enqueue(conn, "media_dir", str(source_id))
    row = conn.execute(
        "SELECT url FROM sources WHERE id = %s AND platform = 'file'", (source_id,)
    ).fetchone()
    if row and row["url"]:
        enqueue(conn, "media_dir", UPLOAD_PREFIX + row["url"])  # checked by the worker


UPLOAD_PREFIX = "upload:"


def _inbox_file(settings: Settings, url: str) -> None:
    """Delete an upload original, only if it resolves to a file inside media_dir/inbox."""
    inbox = (settings.media_dir / "inbox").resolve()
    p = Path(url)
    if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(inbox):
        return
    p.unlink(missing_ok=True)


def _media_dir(settings: Settings, source_id: str, _vault: Vault | None) -> None:
    if source_id.startswith(UPLOAD_PREFIX):
        return _inbox_file(settings, source_id.removeprefix(UPLOAD_PREFIX))
    d = MediaStore(settings.media_dir).source_dir(uuid.UUID(source_id), create=False)
    if d.is_symlink():
        d.unlink()
    elif d.exists():
        shutil.rmtree(d)


def _vault_note(settings: Settings, object_id: str, vault: Vault | None) -> None:
    assert vault is not None
    assert vault._ids is not None  # scanned once per batch in drain()
    rel = vault._ids.get(str(uuid.UUID(object_id)))
    if rel is None:
        return
    path = vault.root / f"{rel}.md"
    if path.is_symlink() or not path.is_file():
        return
    path.unlink()  # owner notes in it go too: the user asked for everything to be deleted


def _vault_note_kept(settings: Settings, object_id: str, vault: Vault | None) -> None:
    """An entry the owner removed by hand: its note goes unless they wrote into it (the same rule
    as `removal.remove_entries` applies when it can reach the vault itself)."""
    from .stages.render import _has_user_notes

    assert vault is not None
    assert vault._ids is not None  # scanned once per batch in drain()
    rel = vault._ids.get(str(uuid.UUID(object_id)))
    if rel is None:
        return
    path = vault.root / f"{rel}.md"
    if path.is_symlink() or not path.is_file() or _has_user_notes(path):
        return
    path.unlink()


class SinkNotConfigured(Exception):
    """The item cannot be done until the operator configures the sink again: it stays queued."""


def _memory_doc(settings: Settings, external_id: str, _vault: Vault | None) -> None:
    from .stages import memory

    if settings.memory_sink != memory.SINK:
        raise SinkNotConfigured("no memory sink configured, document left in the store")
    memory.delete_document(settings, external_id)


def _entry_image(settings: Settings, target: str, _vault: Vault | None) -> None:
    """target '<user id>/<token>': the files of an own photo whose row is gone (a trigger queues
    one per deleted entry_images row). Missing files are fine: the web app usually was first."""
    from .web import entry_images

    user, _, token = target.partition("/")
    entry_images.remove_files(settings.web_entry_image_dir, uuid.UUID(user), token)


HANDLERS = {"media_dir": _media_dir, "vault_note": _vault_note, "memory_doc": _memory_doc,
            "entry_image": _entry_image, "vault_note_kept": _vault_note_kept}  # fmt: skip


def drain(conn: psycopg.Connection, settings: Settings) -> int:
    """Process the due items (one batch). Returns the number finished. Never raises for an item."""
    items = conn.execute(
        CLAIM_SQL, {"lease": settings.purge_lease_s, "n": settings.purge_batch}
    ).fetchall()
    conn.commit()
    done = 0
    from .stages.render import Vault

    vault = Vault(settings.vault_dir)
    if any(i["kind"] in ("vault_note", "vault_note_kept") for i in items):
        vault._scan()
    for item in items:
        try:
            HANDLERS[item["kind"]](settings, item["target"], vault)
        except SinkNotConfigured as e:  # not a failed try: wait without using up an attempt
            conn.execute(
                "UPDATE purge_items SET last_error = %s, attempts = GREATEST(attempts - 1, 0), "
                "run_after = now() + make_interval(secs => %s) WHERE id = %s",
                (str(e), settings.backoff_max_s, item["id"]),
            )
            conn.commit()
            log(logger, logging.WARNING, "purge: no memory sink configured, document kept queued",
                document=item["target"])  # fmt: skip
        except Exception as e:  # noqa: BLE001 - every failure takes the retry path
            err = f"{type(e).__name__}: {e}"[:2000]
            if item["attempts"] >= settings.purge_max_attempts:
                conn.execute(
                    "UPDATE purge_items SET state = 'failed', last_error = %s WHERE id = %s",
                    (err, item["id"]),
                )
            else:
                conn.execute(
                    "UPDATE purge_items SET last_error = %s, "
                    "run_after = now() + make_interval(secs => %s) WHERE id = %s",
                    (err, queue.backoff_seconds(item["attempts"], settings), item["id"]),
                )
            conn.commit()
            log(logger, logging.WARNING, "purge item failed; will retry", kind=item["kind"],
                target=item["target"], error=err)  # fmt: skip
            continue
        conn.execute("DELETE FROM purge_items WHERE id = %s", (item["id"],))
        conn.commit()
        done += 1
    return done
