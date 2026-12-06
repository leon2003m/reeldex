"""Web Share Target: pull the link out of what an Android app shared, and capture it.

Everything shared (title, text, url) is third-party content. Only the first http(s) URL is used;
the rest is dropped on the floor: it never becomes a note and never a command. Capture reuses the
bots' ingest (URL validation, dedup per user + source key, job creation) and records a
`capture_origins` row on the distinct channel 'web'. Idempotent: the same link again finds the
same source and the same origin row.
"""

from .. import accounts
from ..bot import store
from ..bot.common import ingest_blocking
from ..config import Settings
from ..urls import ResolveError, extract_url
from . import notes

CHANNEL = "web"
ORIGIN_ROOM = "share"  # one origin per (source, web): a retry or a second share is a no-op
ORIGIN_EVENT = "share"
FIELD_MAX = 4000


def extract_share_url(*fields: str | None) -> str | None:
    """First http(s) URL found in the fields, in the order given (url, text, title)."""
    for f in fields:
        if isinstance(f, str) and (u := extract_url(f[:FIELD_MAX])):
            return u
    return None


class ShareError(Exception):
    """The link was understood but cannot be captured (permanent, retrying will not help)."""


def capture_url(settings: Settings, wconn, user: str, uid, url: str, note: str = "") -> dict:
    """Blocking. Returns {"status": "saved"|"duplicate", "ref": ...}; raises ShareError.
    `note` is text the owner typed on the share screen (never the shared title/text): it is added
    to their web note of the source, below an existing note. A failure to store it is raised as
    is, so the caller does not confirm and the sender keeps the item and retries."""
    try:
        res = ingest_blocking(settings, url, user)
    except (ResolveError, accounts.AccountError) as e:
        raise ShareError(str(e)[:200]) from e
    source = store.get_source(wconn, res.source_id)
    if source is None or source["user_id"] != uid:  # writes stay scoped to the logged-in user
        raise ShareError("could not save")
    store.record_origin(wconn, res.source_id, uid, ORIGIN_ROOM, ORIGIN_EVENT, channel=CHANNEL)
    if note and not notes.append_source_note(wconn, uid, res.source_id, note):
        raise ShareError("could not save")
    return {"status": "saved" if res.created else "duplicate", "ref": source.get("ref"),
            "path": f"/sources/{res.source_id}"}
