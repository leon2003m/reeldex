"""Profile photo upload: validation, metadata stripping, isolation between users, cross-site."""

import io

import pytest
from conftest import SAME
from PIL import Image

from reeldex.web import avatars

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}
GPS_MARK = b"GPS-SECRET-LOCATION"


def jpeg_with_exif(size=(300, 200), color=(200, 30, 30)) -> bytes:
    im = Image.new("RGB", size, color)
    exif = Image.Exif()
    exif[0x010E] = "ImageDescription " + GPS_MARK.decode()  # a comment field
    exif[0x0112] = 1
    gps = exif.get_ifd(0x8825)
    gps[1], gps[2], gps[3], gps[4] = "N", (52.0, 31.0, 0.0), "E", (13.0, 24.0, 0.0)
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=exif, comment=GPS_MARK, icc_profile=b"fake-icc-profile" * 4)
    return buf.getvalue()


def png_bytes(size=(64, 64), mode="RGB", **kw) -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, 1 if mode == "1" else (10, 120, 200)).save(buf, "PNG", **kw)
    return buf.getvalue()


def upload(client, data: bytes, headers=None, name="me.jpg", ctype="image/jpeg"):
    return client.post("/account/avatar", files={"photo": (name, data, ctype)},
                       headers={**LEON, **SAME, **(headers or {})})  # fmt: skip


def stored(settings, user) -> list[str]:
    d = settings.web_avatar_dir / str(user["id"])
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def token_of(conn, user):
    return conn.execute("SELECT avatar_token FROM users WHERE id = %s",
                        (user["id"],)).fetchone()["avatar_token"]


# ---- processing (unit) ---------------------------------------------------------------------


def test_process_makes_two_square_webp_files_and_centre_crops():
    im = Image.new("RGB", (400, 200), (255, 0, 0))
    im.paste((0, 0, 255), (200, 0, 400, 200))  # left half red, right half blue
    buf = io.BytesIO()
    im.save(buf, "PNG")
    out = avatars.process_avatar(buf.getvalue())
    assert set(out) == {256, 64}
    big = Image.open(io.BytesIO(out[256]))
    small = Image.open(io.BytesIO(out[64]))
    assert big.format == "WEBP" and big.size == (256, 256) and small.size == (64, 64)
    # the centre 200x200 square: left half red, right half blue (WebP is lossy: be loose)
    px = big.convert("RGB")
    assert px.getpixel((20, 128))[0] > 200 and px.getpixel((20, 128))[2] < 60
    assert px.getpixel((236, 128))[2] > 200 and px.getpixel((236, 128))[0] < 60


def test_process_strips_exif_gps_comment_and_icc():
    out = avatars.process_avatar(jpeg_with_exif())
    for blob in out.values():
        assert GPS_MARK not in blob and b"Exif" not in blob and b"ICCP" not in blob
        assert b"ImageDescription" not in blob
        im = Image.open(io.BytesIO(blob))
        assert not im.getexif() and "exif" not in im.info and "icc_profile" not in im.info
        assert "comment" not in im.info


def test_process_strips_png_text_chunks():
    buf = io.BytesIO()
    from PIL.PngImagePlugin import PngInfo

    meta = PngInfo()
    meta.add_text("Author", "someone-secret")
    Image.new("RGB", (50, 50), (1, 2, 3)).save(buf, "PNG", pnginfo=meta)
    for blob in avatars.process_avatar(buf.getvalue()).values():
        assert b"someone-secret" not in blob


def test_process_applies_exif_orientation():
    im = Image.new("RGB", (200, 100), (255, 0, 0))
    im.paste((0, 0, 255), (0, 0, 100, 100))  # blue square on the left
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 clockwise when displayed: blue ends up on top
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=exif, quality=95)
    px = Image.open(io.BytesIO(avatars.process_avatar(buf.getvalue())[256])).convert("RGB")
    assert px.getpixel((128, 10))[2] > 150 and px.getpixel((128, 245))[0] > 150


@pytest.mark.parametrize("blob", [
    b"hello, not an image",
    b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
    b"GIF89a" + b"\x00" * 3,  # a header with nothing behind it
    jpeg_with_exif()[:200],  # truncated
    b"\x89PNG\r\n\x1a\n" + b"\x00" * 40,
])
def test_process_rejects_non_images(blob):
    with pytest.raises(avatars.AvatarError) as e:
        avatars.process_avatar(blob)
    assert e.value.code == "not_image"


def test_process_rejects_empty_and_oversized():
    with pytest.raises(avatars.AvatarError) as e:
        avatars.process_avatar(b"")
    assert e.value.code == "empty"
    with pytest.raises(avatars.AvatarError) as e:
        avatars.process_avatar(b"\xff\xd8" + b"0" * avatars.MAX_BYTES)
    assert e.value.code == "too_large"


def test_process_rejects_decompression_bomb():
    # tiny file, 64 million pixels: refused from the header, never decoded
    blob = png_bytes((8000, 8000), "1")
    assert len(blob) < avatars.MAX_BYTES
    with pytest.raises(avatars.AvatarError) as e:
        avatars.process_avatar(blob)
    assert e.value.code == "too_big_pixels"


def test_process_rejects_unlisted_formats():
    buf = io.BytesIO()
    Image.new("RGB", (20, 20)).save(buf, "BMP")
    with pytest.raises(avatars.AvatarError):
        avatars.process_avatar(buf.getvalue())


def test_process_keeps_transparency_and_first_frame_of_gif():
    buf = io.BytesIO()
    Image.new("RGBA", (40, 40), (0, 255, 0, 0)).save(buf, "PNG")
    out = Image.open(io.BytesIO(avatars.process_avatar(buf.getvalue())[64]))
    assert out.mode == "RGBA" and out.getpixel((10, 10))[3] == 0
    frames = [Image.new("P", (30, 30), i) for i in (0, 1)]
    gif = io.BytesIO()
    frames[0].save(gif, "GIF", save_all=True, append_images=frames[1:])
    assert set(avatars.process_avatar(gif.getvalue())) == {256, 64}


def test_multipart_file_reads_only_the_named_field():
    body = (b'--B\r\nContent-Disposition: form-data; name="other"; filename="a.bin"\r\n\r\nXXX\r\n'
            b'--B\r\nContent-Disposition: form-data; name="photo"; filename="../../evil"\r\n'
            b"Content-Type: image/png\r\n\r\nPNGDATA\x00\xff\r\n--B--\r\n")
    assert avatars.multipart_file("multipart/form-data; boundary=B", body, "photo") == b"PNGDATA\x00\xff"
    assert avatars.multipart_file("application/json", body, "photo") is None
    assert avatars.multipart_file("multipart/form-data; boundary=B", b"garbage", "photo") is None


# ---- HTTP -------------------------------------------------------------------------------------


def test_upload_serves_same_origin_webp_and_every_avatar_spot_uses_it(
        acct_client, acct_users, acct_settings, conn):
    leon = acct_users["leon"]
    page = acct_client.get("/", headers=LEON).text
    assert 'class="avatar a28" aria-hidden="true">L</span>' in page  # the initial until a photo
    assert "data-avatar-remove hidden" in page  # no "Remove photo" yet
    r = upload(acct_client, jpeg_with_exif())
    assert r.status_code == 200 and r.json()["ok"] is True
    token = token_of(conn, leon)
    assert r.json()["urls"] == {"256": f"/media/avatar/256?v={token}",
                                "64": f"/media/avatar/64?v={token}"}
    assert stored(acct_settings, leon) == [f"{token}-256.webp", f"{token}-64.webp"]
    for size, px in ((256, 256), (64, 64)):
        img = acct_client.get(f"/media/avatar/{size}?v={token}", headers=LEON)
        assert img.status_code == 200 and img.headers["content-type"] == "image/webp"
        assert "private" in img.headers["cache-control"]
        assert GPS_MARK not in img.content and b"Exif" not in img.content
        assert Image.open(io.BytesIO(img.content)).size == (px, px)
    page = acct_client.get("/", headers=LEON).text
    assert f'<img src="/media/avatar/64?v={token}" alt="">' in page  # 28 px spot
    assert page.count(f'/media/avatar/256?v={token}') >= 2  # popover 44 px + sheet 72 px (+ 36 px)
    assert "data-avatar-remove hidden" not in page  # "Remove photo" shows once a photo is set
    # a list page header avatar (36 px) too
    assert f'<span class="avatar a36" aria-hidden="true"><img src="/media/avatar/256?v={token}"' in page


def test_replacing_the_photo_removes_the_old_files(acct_client, acct_users, acct_settings, conn):
    leon = acct_users["leon"]
    upload(acct_client, jpeg_with_exif())
    first = token_of(conn, leon)
    upload(acct_client, png_bytes(), name="a.png", ctype="image/png")
    second = token_of(conn, leon)
    assert first != second
    assert stored(acct_settings, leon) == [f"{second}-256.webp", f"{second}-64.webp"]


def test_remove_photo(acct_client, acct_users, acct_settings, conn):
    leon = acct_users["leon"]
    upload(acct_client, jpeg_with_exif())
    r = acct_client.post("/account/avatar/remove", headers={**LEON, **SAME})
    assert r.status_code == 200 and r.json() == {"ok": True, "urls": {}}
    assert token_of(conn, leon) is None and stored(acct_settings, leon) == []
    assert acct_client.get("/media/avatar/256", headers=LEON).status_code == 404
    assert 'avatar a28" aria-hidden="true">L</span>' in acct_client.get("/", headers=LEON).text


def test_file_names_never_come_from_the_upload(acct_client, acct_users, acct_settings, conn):
    r = upload(acct_client, jpeg_with_exif(), name="../../../../etc/evil.webp")
    assert r.status_code == 200
    token = token_of(conn, acct_users["leon"])
    names = stored(acct_settings, acct_users["leon"])
    assert names == [f"{token}-256.webp", f"{token}-64.webp"]
    assert [p.name for p in acct_settings.web_avatar_dir.iterdir()] == [str(acct_users["leon"]["id"])]
    assert acct_client.get("/media/avatar/512", headers=LEON).status_code == 404
    assert acct_client.get("/media/avatar/..%2f..%2fetc", headers=LEON).status_code == 404


@pytest.mark.parametrize(("blob", "status", "needle"), [
    (b"not an image at all", 415, "not a supported image"),
    (png_bytes((8000, 8000), "1"), 413, "too many pixels"),
])
def test_bad_upload_gives_one_inline_message_and_changes_nothing(
        acct_client, acct_users, acct_settings, conn, blob, status, needle):
    r = upload(acct_client, blob, name="x.png", ctype="image/png")
    assert r.status_code == status and r.headers["content-type"].startswith("application/json")
    j = r.json()
    assert j["ok"] is False and needle in j["error"] and "Traceback" not in j["error"]
    assert token_of(conn, acct_users["leon"]) is None and stored(acct_settings, acct_users["leon"]) == []


def test_too_large_is_refused_before_reading_and_changes_nothing(
        acct_client, acct_users, acct_settings, conn):
    big = b"\xff\xd8" + b"0" * (avatars.MAX_BYTES + 100_000)
    r = upload(acct_client, big)
    assert r.status_code == 413 and "too large" in r.json()["error"]
    # just over the photo cap but within the framing allowance: refused by the processing step
    r = upload(acct_client, b"\xff\xd8" + b"0" * (avatars.MAX_BYTES + 10))
    assert r.status_code == 413 and "too large" in r.json()["error"]
    assert token_of(conn, acct_users["leon"]) is None and stored(acct_settings, acct_users["leon"]) == []


def test_error_messages_follow_the_user_language(acct_client, acct_users, conn):
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (acct_users["leon"]["id"],))
    conn.commit()
    r = upload(acct_client, b"nope", ctype="image/png")
    assert r.status_code == 415 and "kein unterstütztes Bild" in r.json()["error"]


def test_missing_file_part(acct_client, acct_users):
    r = acct_client.post("/account/avatar", data={"x": "y"}, headers={**LEON, **SAME})
    assert r.status_code == 400 and r.json()["ok"] is False


def test_other_users_data_is_unaffected(acct_client, acct_users, acct_settings, conn):
    leon, eve = acct_users["leon"], acct_users["eve"]
    upload(acct_client, jpeg_with_exif())
    assert token_of(conn, eve) is None and stored(acct_settings, eve) == []
    # eve cannot fetch leon's photo, and her own request only ever reads her own row
    assert acct_client.get("/media/avatar/256", headers=EVE).status_code == 404
    assert acct_client.get("/media/avatar/256", headers=LEON).status_code == 200
    # eve uploads: leon's files and token stay as they were
    leon_token = token_of(conn, leon)
    leon_files = stored(acct_settings, leon)
    r = upload(acct_client, png_bytes(), headers=EVE, name="e.png", ctype="image/png")
    assert r.status_code == 200
    assert token_of(conn, leon) == leon_token and stored(acct_settings, leon) == leon_files
    assert token_of(conn, eve) and token_of(conn, eve) != leon_token
    # eve removes hers: leon keeps his
    acct_client.post("/account/avatar/remove", headers={**EVE, **SAME})
    assert token_of(conn, eve) is None and token_of(conn, leon) == leon_token
    assert stored(acct_settings, leon) == leon_files


def test_no_identity_cannot_upload(acct_client, acct_users, acct_settings):
    r = acct_client.post("/account/avatar", files={"photo": ("a.png", png_bytes(), "image/png")},
                         headers=SAME)
    assert r.status_code == 403
    assert not acct_settings.web_avatar_dir.exists() or not list(acct_settings.web_avatar_dir.iterdir())
    assert acct_client.get("/media/avatar/256").status_code == 403


def test_cross_site_upload_and_remove_are_rejected(acct_client, acct_users, acct_settings, conn):
    png = png_bytes()
    bad_headers = [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "none"},
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {},  # neither header: refused
    ]
    for h in bad_headers:
        r = acct_client.post("/account/avatar", files={"photo": ("a.png", png, "image/png")},
                             headers={**LEON, **h})
        assert r.status_code == 403 and r.json()["ok"] is False, h
        r = acct_client.post("/account/avatar/remove", headers={**LEON, **h})
        assert r.status_code == 403, h
    assert token_of(conn, acct_users["leon"]) is None and stored(acct_settings, acct_users["leon"]) == []
    # a cross-site request cannot remove an existing photo either
    upload(acct_client, png)
    acct_client.post("/account/avatar/remove", headers={**LEON, "Sec-Fetch-Site": "cross-site"})
    assert token_of(conn, acct_users["leon"]) is not None


def test_same_origin_by_origin_header_when_no_fetch_metadata(acct_client, acct_users, conn):
    r = acct_client.post("/account/avatar", files={"photo": ("a.png", png_bytes(), "image/png")},
                         headers={**LEON, "Origin": "http://testserver"})
    assert r.status_code == 200
    r = acct_client.post("/account/avatar/remove",
                         headers={**LEON, "Origin": "http://testserver.evil.example"})
    assert r.status_code == 403
