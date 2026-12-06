"""Profile photo upload: validation, centre-crop, re-encode, storage on disk.

The uploaded photo is untrusted binary input. `process_avatar` accepts only real JPEG/PNG/WebP/GIF
data under a byte cap and a pixel cap (decompression bombs), centre-crops it and re-encodes it as
two WebP files from the decoded pixels only, so nothing of the original (EXIF, GPS, ICC, XMP,
comments, trailing bytes) survives. File names come from the user's uuid and a random token,
never from the upload. Files live in <avatar dir>/<user id>/, the only directory the web app
writes to.
"""

import io
import logging
import re
import shutil
import uuid
import warnings
from email import policy
from email.parser import BytesParser
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger(__name__)

SIZES = (256, 64)
MAX_BYTES = 5 * 1024 * 1024  # uploaded file
MAX_PIXELS = 40_000_000  # decoded width * height (a 12 MP phone photo is ~12M)
FORMATS = ("JPEG", "PNG", "WEBP", "GIF")
TOKEN_RE = re.compile(r"[0-9a-f]{32}")


def multipart_file(content_type: str, body: bytes, field: str) -> bytes | None:
    """Bytes of the form part `field` of a multipart/form-data body, else None.

    Stdlib MIME parser instead of a form-parsing dependency: the body is already in memory and
    capped, and only this one file field is read; everything else in the body is ignored.
    """
    if not content_type.lower().startswith("multipart/form-data") or not body:
        return None
    try:
        msg = BytesParser(policy=policy.HTTP).parsebytes(
            b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body
        )
        for part in msg.iter_parts():
            if part.get_param("name", header="content-disposition") == field:
                return part.get_payload(decode=True)
    except (ValueError, TypeError, LookupError):
        return None
    return None


class AvatarError(Exception):
    """`code` is a stable key (empty / too_large / not_image / too_big_pixels) the route maps
    to one translated inline message."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def decode_upload(data: bytes, max_bytes: int = MAX_BYTES) -> Image.Image:
    """Untrusted upload -> a fresh RGB/RGBA image holding only decoded pixels (orientation
    applied, every metadata dict gone). Raises AvatarError: empty / too_large / not_image /
    too_big_pixels. Shared with the entry photos (entry_images)."""
    if not data:
        raise AvatarError("empty")
    if len(data) > max_bytes:
        raise AvatarError("too_large")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            im = Image.open(io.BytesIO(data), formats=FORMATS)
            w, h = im.size  # header only, nothing decoded yet
            if w < 1 or h < 1 or w * h > MAX_PIXELS:
                raise AvatarError("too_big_pixels")
            im.seek(0)  # animated GIF/WebP: first frame
            im.load()
            im = ImageOps.exif_transpose(im)  # honour the orientation, then the tag is gone
    except AvatarError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise AvatarError("not_image") from None
    except (OSError, ValueError, SyntaxError, EOFError, MemoryError):
        raise AvatarError("not_image") from None
    has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
    # fresh pixel copy: drops every metadata dict of the original object
    return im.convert("RGBA" if has_alpha else "RGB")


def process_avatar(data: bytes) -> dict[int, bytes]:
    """Validated upload -> {256: webp bytes, 64: webp bytes}. Raises AvatarError."""
    px = decode_upload(data)
    out: dict[int, bytes] = {}
    for size in SIZES:
        sq = ImageOps.fit(px, (size, size), Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        sq.info.clear()
        buf = io.BytesIO()
        sq.save(buf, "WEBP", quality=85, method=4, exif=b"", icc_profile=None)
        out[size] = buf.getvalue()
    return out


def user_dir(root: Path, uid: uuid.UUID) -> Path:
    return Path(root) / str(uid)


def avatar_path(root: Path, uid: uuid.UUID, token: str, size: int) -> Path | None:
    """Path of a stored avatar, or None when the token/size is not one we could have written."""
    if size not in SIZES or not TOKEN_RE.fullmatch(token or ""):
        return None
    return user_dir(root, uid) / f"{token}-{size}.webp"


def write_files(root: Path, uid: uuid.UUID, files: dict[int, bytes]) -> str:
    """Store both sizes under a new random token (a changed photo gets a new URL) and return it."""
    token = uuid.uuid4().hex
    d = user_dir(root, uid)
    d.mkdir(parents=True, exist_ok=True)
    for size, blob in files.items():
        tmp = d / f".{token}-{size}.tmp"
        tmp.write_bytes(blob)
        tmp.replace(d / f"{token}-{size}.webp")
    return token


def prune_files(root: Path, uid: uuid.UUID, keep: str | None) -> None:
    """Delete this user's avatar files except those of token `keep` (None: all of them)."""
    d = user_dir(root, uid)
    if not d.is_dir():
        return
    for p in d.iterdir():
        if keep and p.name.startswith(keep + "-"):
            continue
        try:
            p.unlink()
        except OSError:
            logger.warning("could not remove %s", p)
    if keep is None:
        shutil.rmtree(d, ignore_errors=True)


def set_avatar_token(conn, uid: uuid.UUID, token: str | None) -> None:
    conn.execute("UPDATE users SET avatar_token = %s WHERE id = %s", (token, uid))
    conn.commit()
