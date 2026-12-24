"""Memory-bounded decode of untrusted pictures: uploads, menu pictures, auto photos.

A small file can hold a huge picture, and the web container has a fixed memory limit. So:

- The size is read from the header and checked before any pixel is decoded.
- A JPEG is decoded at a reduced scale (libjpeg DCT scaling), so a large phone photo costs little.
- PNG, GIF and WebP have no reduced decode: their pixel limit is much lower.
- A progressive or multi-scan JPEG keeps all coefficients in memory, also with a reduced scale;
  their size is checked too.
- The picture is resized before anything else makes a copy of it.
- Only one picture is decoded at a time per process.
"""

import io
import math
import threading
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError

FORMATS = ("JPEG", "PNG", "WEBP", "GIF")
# Largest bitmap that is ever held. Two copies of it (4 bytes per pixel each) are the peak.
MAX_PIXELS = 20_000_000  # PNG, GIF; also a JPEG after the reduced decode
MAX_WEBP_PIXELS = 12_500_000  # the WebP decoder holds several copies of its own
MAX_JPEG_PIXELS = 170_000_000  # header size; covers 108 and 160 megapixel cameras
MAX_COEFFICIENT_BYTES = 160_000_000  # progressive JPEG: about 50 megapixels with 4:2:0

_TRANSPOSE = {  # EXIF orientation -> what brings the picture upright
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
_slot = threading.BoundedSemaphore(1)


class PictureError(Exception):
    """`code` is `not_image` or `too_big_pixels`."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _coefficient_bytes(data: bytes, pixels: int) -> int:
    """Bytes libjpeg buffers for a progressive or multi-scan JPEG; 0 for an ordinary one-scan
    file, which is decoded row by row. A header this walk cannot follow counts as the worst case."""
    worst = pixels * 4 * 2  # four full-size components, 2 bytes per coefficient
    i, frame = 2, None
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        end = i + 2 + int.from_bytes(data[i + 2:i + 4])
        seg = data[i + 4:end]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # start of frame
            if len(seg) < 6 or not seg[5] or len(seg) < 6 + 3 * seg[5]:
                break
            sampling = [(b >> 4, b & 15) for b in seg[7:6 + 3 * seg[5]:3]]
            frame = (marker in (0xC2, 0xC6, 0xCA, 0xCE), sampling)
        elif marker == 0xDA:  # first scan
            if frame is None or not seg:
                break
            progressive, sampling = frame
            if not progressive and seg[0] == len(sampling):
                return 0
            hmax = max(h for h, _ in sampling) or 1
            vmax = max(v for _, v in sampling) or 1
            return math.ceil(pixels * 2 * sum(h * v for h, v in sampling) / (hmax * vmax))
        i = end
    return worst


def _reduced_jpeg(im: Image.Image, data: bytes, edge: int, cover: bool) -> None:
    """Choose the DCT scale: still at least twice the wanted size (the quality of a full decode
    followed by a resize), and never a bitmap above MAX_PIXELS."""
    w, h = im.size
    coefficients = _coefficient_bytes(data, w * h)
    if coefficients > MAX_COEFFICIENT_BYTES:
        raise PictureError("too_big_pixels")
    # With the coefficients already in memory, keep the bitmap as small as possible.
    need = edge if coefficients else 2 * edge
    side = min(w, h) if cover else max(w, h)
    scale = next((s for s in (8, 4, 2) if side // s >= need), 1)
    while scale < 8 and (w // scale) * (h // scale) > MAX_PIXELS:
        scale *= 2
    if scale > 1:
        im.draft(None, (max(w // scale, 1), max(h // scale, 1)))


def load(data: bytes, edge: int, *, cover: bool = False,
         resample: Image.Resampling = Image.Resampling.LANCZOS,
         formats: tuple[str, ...] = FORMATS, min_side: int = 1, min_pixels: int = 1,
         max_pixels: int | None = None, alpha: bool = True) -> Image.Image:
    """Untrusted bytes -> a new upright RGB/RGBA picture without metadata.

    `cover` False: the longest side is at most `edge` (never upscaled). True: an `edge` x `edge`
    centre crop. `alpha` False: the alpha channel is dropped before the resize, so the colours
    under transparent areas stay. Raises PictureError."""
    with _slot:
        try:
            with warnings.catch_warnings():
                # The limits here are stricter and per format; Pillow's hard error stays.
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                return _load(data, edge, cover, resample, formats, min_side, min_pixels,
                             max_pixels, alpha)
        except PictureError:
            raise
        except Image.DecompressionBombError:
            raise PictureError("too_big_pixels") from None
        except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError, MemoryError):
            raise PictureError("not_image") from None


def _load(data, edge, cover, resample, formats, min_side, min_pixels, max_pixels, alpha):
    im = Image.open(io.BytesIO(data), formats=formats)
    w, h = im.size  # header only, nothing decoded yet
    jpeg = im.format in ("JPEG", "MPO")
    limit = {"JPEG": MAX_JPEG_PIXELS, "MPO": MAX_JPEG_PIXELS,
             "WEBP": MAX_WEBP_PIXELS}.get(im.format, MAX_PIXELS)  # fmt: skip
    if max_pixels is not None:
        limit = min(limit, max_pixels)
    if w < 1 or h < 1 or w * h > limit or w * h < min_pixels or max(w, h) < min_side:
        raise PictureError("too_big_pixels" if w * h > limit else "not_image")
    if jpeg:
        _reduced_jpeg(im, data, edge, cover)
    im.seek(0)  # animated GIF/WebP: first frame
    im.load()
    turn = _TRANSPOSE.get(im.getexif().get(0x0112))
    has_alpha = alpha and (im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info)
    mode = "RGBA" if has_alpha else "RGB"
    if im.mode != mode:
        im = im.convert(mode)  # rebinding frees the decoder's bitmap
    resize = im.size != (edge, edge) if cover else max(im.size) > edge
    if resize:
        if has_alpha:
            # Resize premultiplied. Pillow does this itself, but keeps the original meanwhile.
            im = im.convert("RGBa")
        # Crop and box are symmetric, so the orientation can be applied to the small result.
        if cover:
            im = ImageOps.fit(im, (edge, edge), resample, centering=(0.5, 0.5))
        else:
            im.thumbnail((edge, edge), resample)
        if has_alpha:
            im = im.convert("RGBA")
    if turn is not None:
        im = im.transpose(turn)
    im.info.clear()
    return im
