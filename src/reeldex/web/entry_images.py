"""The owner's own photos on an entry: validation, re-encode, storage on disk, metadata rows.

Same rules as the profile photo (see avatars.py), which does the decoding: an upload is untrusted
binary input, accepted only as real JPEG/PNG/WebP/GIF data under a byte cap and a pixel cap, and
re-encoded from the decoded pixels only as two WebP files (a large one and a thumbnail), so no
EXIF/GPS/ICC/XMP of the original survives. File names come from the user's uuid and a random
token, never from the upload. Files live in <image dir>/<user id>/<token>-<size>.webp, the second
(and only other) directory the web app writes to; the media dir stays read-only for it.
A deleted row's files are also removed by the worker (purge kind entry_image, queued by a
trigger), so no path through which a row disappears leaves files behind.
"""

import io
import logging
import uuid
from pathlib import Path

from PIL import Image

from . import avatars

logger = logging.getLogger(__name__)

AvatarError = avatars.AvatarError  # same codes: empty / too_large / not_image / too_big_pixels
SIZES = (1600, 400)  # longest edge of the full view and of the thumbnail (never upscaled)
FULL, THUMB = SIZES
MAX_BYTES = 10 * 1024 * 1024  # uploaded file (a phone photo is 2-6 MB)
MAX_PER_ENTRY = 12
TOKEN_RE = avatars.TOKEN_RE


def process(data: bytes) -> tuple[dict[int, bytes], tuple[int, int]]:
    """Validated upload -> ({1600: webp, 400: webp}, (width, height) of the large one)."""
    im = avatars.decode_upload(data, FULL, MAX_BYTES)
    out: dict[int, bytes] = {}
    dims = (0, 0)
    for size in SIZES:  # largest first: the thumbnail is made from the large one, in place
        im.thumbnail((size, size), Image.Resampling.LANCZOS)  # keeps the aspect ratio
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=85, method=4, exif=b"", icc_profile=None)
        out[size] = buf.getvalue()
        if size == FULL:
            dims = im.size
    return out, dims


def image_path(root: Path, uid: uuid.UUID, token: str, size: int) -> Path | None:
    """Path of a stored image, or None when the token/size is not one we could have written."""
    if size not in SIZES or not TOKEN_RE.fullmatch(token or ""):
        return None
    return avatars.user_dir(root, uid) / f"{token}-{size}.webp"


def write_files(root: Path, uid: uuid.UUID, files: dict[int, bytes]) -> str:
    """Store both sizes under a new random token and return it."""
    return avatars.write_files(root, uid, files)


def remove_files(root: Path, uid: uuid.UUID, token: str) -> None:
    """Delete the files of one image (missing ones are fine) and the user's directory when empty."""
    if not TOKEN_RE.fullmatch(token or ""):
        return
    d = avatars.user_dir(root, uid)
    for size in SIZES:
        try:
            (d / f"{token}-{size}.webp").unlink(missing_ok=True)
        except OSError:
            logger.warning("could not remove %s", d / f"{token}-{size}.webp")
    try:
        d.rmdir()  # only succeeds when it is empty
    except OSError:
        pass


def remove_user_files(root: Path, uid: uuid.UUID) -> None:
    """Everything of one user (account deletion)."""
    avatars.prune_files(root, uid, keep=None)


# ---- rows (callers pass the connection: the reader's or a write_conn) ------------------------


def list_images(conn, uid: uuid.UUID, entry_id: uuid.UUID) -> list[dict]:
    return conn.execute(
        "SELECT id, token, width, height FROM entry_images "
        "WHERE entry_id = %s AND user_id = %s ORDER BY created_at, id",
        (entry_id, uid),
    ).fetchall()


def lookup(conn, uid: uuid.UUID, image_id: uuid.UUID):
    return conn.execute(
        "SELECT id, token FROM entry_images WHERE id = %s AND user_id = %s", (image_id, uid)
    ).fetchone()


# ---- the automatic picture (entry_auto_photos, filled by the worker: reeldex.autophoto) --------
# Same files and sizes as an own photo. It is only a fallback shown when an entry has no frame,
# upload or cover, and the owner can remove it: the row then stays as 'dismissed' so nothing
# brings it back.


def auto_photo(conn, uid: uuid.UUID, entry_id: uuid.UUID):
    """The stored automatic picture with its credit, or None."""
    return conn.execute(
        "SELECT token, width, height, source, page_url, author, licence, licence_url "
        "FROM entry_auto_photos WHERE entry_id = %s AND user_id = %s AND state = 'set'",
        (entry_id, uid),
    ).fetchone()


def auto_lookup(conn, uid: uuid.UUID, token: str):
    return conn.execute(
        "SELECT token FROM entry_auto_photos WHERE token = %s AND user_id = %s AND state = 'set'",
        (token, uid),
    ).fetchone()


def dismiss_auto(wc, uid: uuid.UUID, entry_id: uuid.UUID) -> str | None:
    """Mark the entry's automatic picture as removed by the owner and queue its files for the
    worker's purge. Returns the old token (to delete the files now), None if there was none."""
    row = wc.execute(
        "SELECT token FROM entry_auto_photos WHERE entry_id = %s AND user_id = %s "
        "AND state = 'set' FOR UPDATE", (entry_id, uid)).fetchone()
    if row is None:
        return None
    wc.execute(
        "UPDATE entry_auto_photos SET state = 'dismissed', token = NULL, width = NULL, "
        "height = NULL, source = NULL, page_url = NULL, author = NULL, licence = NULL, "
        "licence_url = NULL, tried_at = now() WHERE entry_id = %s AND user_id = %s",
        (entry_id, uid))
    wc.execute(
        "INSERT INTO purge_items (id, kind, target) VALUES (gen_random_uuid(), 'entry_image', %s) "
        "ON CONFLICT (kind, target) DO NOTHING", (f"{uid}/{row['token']}",))
    return row["token"]
