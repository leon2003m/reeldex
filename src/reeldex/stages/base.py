"""Stage interface.

A stage is a plain function `run(ctx: StageContext) -> None` registered under a name with
`@register("name")`. The worker claims a job for that stage, calls `run`, and (in the same DB
transaction) marks the job done and enqueues the next registered stage in `STAGE_ORDER`.

Rules for stage authors:
- Idempotent: a stage can run again after a crash or retry; clear/overwrite your own outputs.
- Write DB rows through `ctx.conn` (one transaction, committed together with job completion).
- Raise `PermanentError` for failures that retry cannot fix (bad cookies, unsupported input);
  any other exception is retried with exponential backoff until `max_attempts`.
- A job that fails for good on a temporary cause is revived later (`failures.is_temporary`). That
  reads exception types along `__cause__`, so keep the cause: `raise ... from e`. Where there is
  no exception (an error status in a response), raise from `netsafe.HTTPStatusError(status)`.
- Error messages are shown to the user via `reeldex status`: keep them clear, never include
  secrets or cookie contents.
- Treat all downloaded content (titles, captions, subtitles) as untrusted data: no shell
  interpolation (argv lists only), ids not titles in paths.
- File outputs go under `ctx.source_dir`; record them with `ctx.add_asset`.

To add a stage: create `reeldex/stages/<name>.py` with `@register("<name>")`, import it in
`stages/__init__.py`. Its position in the pipeline comes from `STAGE_ORDER`.
"""

import contextlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ..config import Settings
from ..db import Jsonb, new_id
from ..storage import MediaStore

if TYPE_CHECKING:
    import psycopg

# Full planned pipeline (DESIGN.md). A stage runs after the previous *registered* stage.
STAGE_ORDER = [
    "resolve", "fetch", "media", "asr", "ocr", "vision", "extract",
    "links", "upsert", "geocode", "autophoto", "website", "render", "memory", "notify",
]  # fmt: skip


class PermanentError(Exception):
    """Failure that must not be retried (job goes straight to failed)."""


StageFn = Callable[["StageContext"], None]
REGISTRY: dict[str, StageFn] = {}


def register(name: str) -> Callable[[StageFn], StageFn]:
    if name not in STAGE_ORDER:
        raise ValueError(f"unknown stage {name!r}; add it to STAGE_ORDER")

    def deco(fn: StageFn) -> StageFn:
        REGISTRY[name] = fn
        return fn

    return deco


def next_stage(name: str) -> str | None:
    for later in STAGE_ORDER[STAGE_ORDER.index(name) + 1 :]:
        if later in REGISTRY:
            return later
    return None


@dataclass
class StageContext:
    settings: Settings
    conn: psycopg.Connection  # open transaction; committed with job completion
    job: dict
    source: dict  # fresh sources row at claim time
    store: MediaStore
    prev_kind: str | None = None  # fetch, re-index of a done source: what the source was before
    discards: list[Path] = field(default_factory=list)  # files to delete after the commit

    @property
    def user_id(self) -> uuid.UUID:
        return self.source["user_id"]

    @property
    def source_dir(self) -> Path:
        return self.store.source_dir(self.source["id"])

    def update_source(self, **fields) -> None:
        """Set columns on the source row (dict values are stored as jsonb)."""
        if not fields:
            return
        cols = ", ".join(f"{k} = %s" for k in fields)
        vals = [Jsonb(v) if isinstance(v, dict) else v for v in fields.values()]
        self.conn.execute(
            f"UPDATE sources SET {cols}, updated_at = now() WHERE id = %s",  # noqa: S608
            (*vals, self.source["id"]),
        )
        self.source.update(fields)

    def add_asset(
        self,
        kind: str,
        path: Path,
        expires_at: datetime | None = None,
        meta: dict | None = None,
    ) -> uuid.UUID:
        asset_id = new_id()
        self.conn.execute(
            "INSERT INTO media_assets (id, user_id, source_id, kind, path, expires_at, meta) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (asset_id, self.user_id, self.source["id"], kind, self.store.rel(path), expires_at,
             Jsonb(meta or {})),
        )  # fmt: skip
        return asset_id

    def clear_assets(self, kind: str) -> None:
        """Delete this source's assets of a kind (rows and files) so a re-run starts clean."""
        rows = self.conn.execute(
            "DELETE FROM media_assets WHERE source_id = %s AND kind = %s RETURNING path",
            (self.source["id"], kind),
        ).fetchall()
        for r in rows:
            self.discard(self.store.abs(r["path"]))

    def discard(self, path: Path) -> None:
        """Delete a file once the job's transaction is committed (`flush_discards`). Files do not
        roll back: deleting now would lose a file the rolled-back rows still point at."""
        self.discards.append(path)

    def flush_discards(self) -> None:
        """After the commit: delete the discarded files, except any a media asset row points at
        again (a re-run writes the same names). A crash before this leaves an orphan, not a hole."""
        paths, self.discards = self.discards, []
        for p in paths:
            row = self.conn.execute(
                "SELECT 1 FROM media_assets WHERE user_id = %s AND path = %s",
                (self.user_id, self.store.rel(p)),
            ).fetchone()
            if row is None and not p.is_symlink():
                p.unlink(missing_ok=True)
                if p.parent.name == "frames":  # the last frame of an audio-only re-run
                    with contextlib.suppress(OSError):
                        p.parent.rmdir()
        self.conn.commit()

    def asset(self, kind: str) -> dict | None:
        return self.conn.execute(
            "SELECT * FROM media_assets WHERE source_id = %s AND kind = %s "
            "ORDER BY created_at DESC LIMIT 1",
            (self.source["id"], kind),
        ).fetchone()
