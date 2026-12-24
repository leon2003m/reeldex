"""Memory bound of the picture decode: the largest permitted input, measured in a fresh process."""

import io
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from reeldex import imaging
from reeldex.web import avatars, entry_images

pytestmark = pytest.mark.portable

PEAK_LIMIT_MB = 260  # the web container has 512 MB
# VmHWM is the peak of this process image only; ru_maxrss would inherit the parent's peak.
PROBE = """
import sys, threading
from reeldex.web import entry_images
data = open(sys.argv[1], "rb").read()
ts = [threading.Thread(target=entry_images.process, args=(data,)) for _ in range(2)]
[t.start() for t in ts]; [t.join() for t in ts]
print(next(l for l in open("/proc/self/status") if l.startswith("VmHWM")).split()[1])
"""


def picture(w, h, mode="RGB", fmt="JPEG", **kw) -> bytes:
    # gradients: real pixel data (every page is touched) in a small file
    g = Image.linear_gradient("L").resize((w, h))
    bands = [g, g.transpose(Image.Transpose.FLIP_LEFT_RIGHT), g, g][: len(mode)]
    buf = io.BytesIO()
    Image.merge(mode, bands).save(buf, fmt, **kw)
    return buf.getvalue()


def rotated() -> Image.Exif:
    exif = Image.Exif()
    exif[0x0112] = 6
    return exif


def side(pixels: int) -> int:
    return int(pixels**0.5)


WORST = {
    "png-rgba": lambda: picture(side(imaging.MAX_PIXELS), side(imaging.MAX_PIXELS), "RGBA", "PNG"),
    "webp-rgba": lambda: picture(side(imaging.MAX_WEBP_PIXELS), side(imaging.MAX_WEBP_PIXELS),
                                 "RGBA", "WEBP", method=0, quality=50),  # fmt: skip
    "jpeg-phone-50mp": lambda: picture(8160, 6120, exif=rotated()),
    "jpeg-progressive-50mp": lambda: picture(8160, 6120, progressive=True),
    "jpeg-progressive-444": lambda: picture(5150, 5150, progressive=True, subsampling=0),
}


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs /proc")
@pytest.mark.parametrize("name", WORST)
def test_peak_memory_of_two_uploads_of_the_largest_pictures(name, tmp_path):
    f = tmp_path / name
    f.write_bytes(WORST[name]())
    assert f.stat().st_size <= entry_images.MAX_BYTES * 1.2
    src = str(Path(imaging.__file__).parents[1])
    out = subprocess.run([sys.executable, "-c", PROBE, str(f)], capture_output=True, text=True,
                         check=True, env={"PYTHONPATH": ":".join([src, *sys.path])})  # fmt: skip
    peak = int(out.stdout) // 1024
    assert peak < PEAK_LIMIT_MB, f"{name}: {peak} MB"


@pytest.mark.parametrize("w,h,size,dims", [
    (8160, 6120, (6120, 8160), (1200, 1600)),  # 50 MP phone photo, rotated
    (12000, 9000, (9000, 12000), (1200, 1600)),  # 108 MP
    (4032, 3024, (3024, 4032), (1200, 1600)),  # 12 MP
])
def test_large_phone_photos_work_and_keep_their_orientation(w, h, size, dims):
    im = Image.new("RGB", (w, h), (255, 0, 0))
    im.paste((0, 0, 255), (0, 0, w // 2, h))  # blue left half, on top after rotation 6
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=rotated(), quality=90)
    files, got = entry_images.process(buf.getvalue())
    assert got == dims
    big = Image.open(io.BytesIO(files[1600])).convert("RGB")
    assert big.size == dims and not big.getexif()
    assert big.getpixel((600, 100))[2] > 200 and big.getpixel((600, 1500))[0] > 200
    assert Image.open(io.BytesIO(files[400])).size == (300, 400)
    for blob in avatars.process_avatar(buf.getvalue()).values():
        av = Image.open(io.BytesIO(blob)).convert("RGB")
        assert av.getpixel((av.width // 2, 2))[2] > 200


@pytest.mark.parametrize("blob", [
    lambda: picture(5000, 4100, "RGB", "PNG"),  # 20.5 MP
    lambda: picture(3600, 3600, "RGB", "WEBP", method=0),  # 13 MP
    lambda: picture(6000, 6000, progressive=True, subsampling=0),  # coefficients
    lambda: picture(14000, 13000, "L"),  # 182 MP: Pillow's own hard limit
])
def test_pictures_above_the_limits_are_refused(blob):
    with pytest.raises(entry_images.AvatarError) as e:
        entry_images.process(blob())
    assert e.value.code == "too_big_pixels"


def test_transparency_survives_the_premultiplied_resize():
    im = Image.new("RGBA", (2000, 1000), (255, 0, 0, 0))
    im.paste((0, 255, 0, 255), (0, 0, 1000, 1000))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    files, dims = entry_images.process(buf.getvalue())
    big = Image.open(io.BytesIO(files[1600]))
    assert dims == (1600, 800) and big.mode == "RGBA"
    assert big.getpixel((100, 400))[3] == 255 and big.getpixel((1500, 400))[3] == 0
    # dropped alpha keeps the colour under the transparent area (menu pictures)
    flat = imaging.load(buf.getvalue(), 1600, alpha=False)
    assert flat.mode == "RGB" and flat.getpixel((1500, 400))[0] > 200
