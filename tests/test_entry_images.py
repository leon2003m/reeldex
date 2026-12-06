"""Own photos on entries: processing, routes, isolation, cleanup on every delete path."""

import io

import pytest
from conftest import SAME
from PIL import Image
from psycopg.types.json import Jsonb
from test_avatar import GPS_MARK, jpeg_with_exif, png_bytes
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import accounts, db, purge
from reeldex.removal import remove_entries
from reeldex.web import entry_images

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}


# ---- processing (unit) ---------------------------------------------------------------------


def test_process_makes_two_webp_sizes_keeping_the_aspect_ratio():
    files, dims = entry_images.process(png_bytes((3200, 1600)))
    assert set(files) == {1600, 400} and dims == (1600, 800)
    big = Image.open(io.BytesIO(files[1600]))
    small = Image.open(io.BytesIO(files[400]))
    assert big.format == "WEBP" and big.size == (1600, 800) and small.size == (400, 200)


def test_process_never_upscales():
    files, dims = entry_images.process(png_bytes((300, 200)))
    assert dims == (300, 200) and Image.open(io.BytesIO(files[400])).size == (300, 200)


def test_process_strips_exif_gps_comment_and_icc():
    files, _ = entry_images.process(jpeg_with_exif((800, 600)))
    for blob in files.values():
        assert GPS_MARK not in blob and b"Exif" not in blob and b"ICCP" not in blob
        im = Image.open(io.BytesIO(blob))
        assert not im.getexif() and "exif" not in im.info and "icc_profile" not in im.info


@pytest.mark.parametrize("blob", [
    b"hello, not an image",
    b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
    jpeg_with_exif()[:200],
])
def test_process_rejects_non_images(blob):
    with pytest.raises(entry_images.AvatarError) as e:
        entry_images.process(blob)
    assert e.value.code == "not_image"


def test_process_rejects_empty_oversized_and_bombs():
    for blob, code in ((b"", "empty"),
                       (b"\xff\xd8" + b"0" * entry_images.MAX_BYTES, "too_large"),
                       (png_bytes((8000, 8000), "1"), "too_big_pixels")):
        with pytest.raises(entry_images.AvatarError) as e:
            entry_images.process(blob)
        assert e.value.code == code


def test_paths_only_for_tokens_we_could_have_written(tmp_path):
    uid = db.new_id()
    assert entry_images.image_path(tmp_path, uid, "../" * 4 + "etc", 400) is None
    assert entry_images.image_path(tmp_path, uid, "a" * 32, 999) is None
    assert entry_images.image_path(tmp_path, uid, "a" * 32, 400) == tmp_path / str(uid) / (
        "a" * 32 + "-400.webp")


# ---- web ------------------------------------------------------------------------------------


@pytest.fixture
def web(acct_client, acct_users, conn):
    """leon owns a place and a tool; eve owns a tool."""
    ids = {}
    for name, typ in (("leon", "place"), ("leon", "tool"), ("eve", "tool")):
        eid = db.new_id()
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload) "
            "VALUES (%s, %s, %s, %s, %s)",
            (eid, acct_users[name]["id"], typ, f"{typ}:{name}",
             Jsonb({"title": f"{name} {typ}"})),
        )
        ids[f"{name}_{typ}"] = eid
    conn.commit()
    return acct_client, ids, acct_users


def upload(client, eid, data, who=LEON, accept="application/json", name="a.jpg"):
    return client.post(f"/entries/{eid}/images", files={"photo": (name, data, "image/jpeg")},
                       headers={**who, **SAME, "Accept": accept}, follow_redirects=False)


def stored(settings, user) -> list[str]:
    d = settings.web_entry_image_dir / str(user["id"])
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def rows_of(conn, eid):
    return conn.execute("SELECT * FROM entry_images WHERE entry_id = %s ORDER BY created_at",
                        (eid,)).fetchall()


def test_upload_view_and_delete(web, acct_settings, conn):
    client, ids, users = web
    eid = ids["leon_place"]
    r = upload(client, eid, jpeg_with_exif((1200, 900)))
    assert r.status_code == 200 and r.json()["ok"] is True
    img = r.json()["image"]
    (row,) = rows_of(conn, eid)
    assert img["id"] == str(row["id"]) and (row["width"], row["height"]) == (1200, 900)
    assert stored(acct_settings, users["leon"]) == [f"{row['token']}-1600.webp",
                                                    f"{row['token']}-400.webp"]
    for size, longest in ((1600, 1200), (400, 400)):
        got = client.get(f"/media/entry-image/{row['id']}/{size}", headers=LEON)
        assert got.status_code == 200 and got.headers["content-type"] == "image/webp"
        assert "private" in got.headers["cache-control"]
        assert GPS_MARK not in got.content and b"Exif" not in got.content  # EXIF is gone
        assert max(Image.open(io.BytesIO(got.content)).size) == longest
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert f"/media/entry-image/{row['id']}/400" in page and "Your photos" in page
    # the upload form is on the other entry types as well
    assert 'data-photos' in client.get(f"/entries/{ids['leon_tool']}", headers=LEON).text
    r = client.post(f"/entries/{eid}/images/{row['id']}/delete", headers={**LEON, **SAME},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#photos"
    assert rows_of(conn, eid) == [] and stored(acct_settings, users["leon"]) == []
    assert client.get(f"/media/entry-image/{row['id']}/400", headers=LEON).status_code == 404


def test_plain_form_post_without_javascript_redirects_back(web, conn):
    client, ids, _ = web
    eid = ids["leon_place"]
    r = upload(client, eid, png_bytes(), accept="text/html", name="a.png")
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#photos"
    assert len(rows_of(conn, eid)) == 1
    r = upload(client, eid, b"not an image", accept="text/html")
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}?img=not_image#photos"
    assert "not a supported image" in client.get(r.headers["location"], headers=LEON).text
    assert len(rows_of(conn, eid)) == 1


def test_non_images_and_oversize_are_rejected_and_leave_nothing(web, acct_settings, conn):
    client, ids, users = web
    eid = ids["leon_place"]
    r = upload(client, eid, b"<svg><script>alert(1)</script></svg>", name="x.svg")
    assert r.status_code == 415 and r.json()["ok"] is False
    r = upload(client, eid, b"")
    assert r.status_code == 400
    big = b"\xff\xd8" + b"0" * (entry_images.MAX_BYTES - 1)  # just over the file cap
    r = upload(client, eid, big)
    assert r.status_code == 413 and "10 MB" in r.json()["error"]
    huge = b"0" * (entry_images.MAX_BYTES + 200 * 1024)  # over the body cap: refused unread
    r = upload(client, eid, huge)
    assert r.status_code == 413 and "10 MB" in r.json()["error"]
    r = upload(client, eid, png_bytes((8000, 8000), "1"))
    assert r.status_code == 413
    assert rows_of(conn, eid) == [] and stored(acct_settings, users["leon"]) == []


def test_at_most_twelve_per_entry(web, acct_settings, conn):
    client, ids, users = web
    eid = ids["leon_place"]
    assert entry_images.MAX_PER_ENTRY == 12  # the message names this number
    for _ in range(12):
        assert upload(client, eid, png_bytes((20, 20))).status_code == 200
    r = upload(client, eid, png_bytes((20, 20)))
    assert r.status_code == 409 and "12 photos" in r.json()["error"]
    assert len(rows_of(conn, eid)) == 12 and len(stored(acct_settings, users["leon"])) == 24
    assert "photo-file" not in client.get(f"/entries/{eid}", headers=LEON).text  # no form at cap
    assert upload(client, ids["leon_tool"], png_bytes((20, 20))).status_code == 200  # per entry


def test_another_user_gets_the_answer_for_a_missing_entry_on_every_route(web, acct_settings, conn):
    client, ids, users = web
    eid = ids["leon_place"]
    assert upload(client, eid, png_bytes()).status_code == 200
    (row,) = rows_of(conn, eid)
    missing_entry, missing_image = db.new_id(), db.new_id()
    post = {**EVE, **SAME}

    def attempts(entry_id, image_id):
        return [
            upload(client, entry_id, png_bytes(), who=EVE),
            upload(client, entry_id, b"junk", who=EVE),
            client.post(f"/entries/{entry_id}/images/{image_id}/delete", headers=post,
                        follow_redirects=False),
            client.get(f"/media/entry-image/{image_id}/400", headers=EVE),
            client.get(f"/media/entry-image/{image_id}/1600", headers=EVE),
        ]

    # a foreign entry with a foreign image against a missing entry with a missing image
    for a, b in zip(attempts(eid, row["id"]), attempts(missing_entry, missing_image), strict=True):
        assert a.status_code == b.status_code, (a.status_code, b.status_code)
        assert a.text == b.text
    # eve's own entry with leon's image id: not deletable either
    r = client.post(f"/entries/{ids['eve_tool']}/images/{row['id']}/delete", headers=post)
    assert r.status_code == 404
    assert len(rows_of(conn, eid)) == 1 and len(stored(acct_settings, users["leon"])) == 2
    assert stored(acct_settings, users["eve"]) == []
    # without an identity nothing is served either
    assert client.get(f"/media/entry-image/{row['id']}/400").status_code == 403


def test_cross_site_requests_are_blocked(web, conn):
    client, ids, _ = web
    eid = ids["leon_place"]
    r = client.post(f"/entries/{eid}/images", files={"photo": ("a.png", png_bytes(), "image/png")},
                    headers={**LEON, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and rows_of(conn, eid) == []


# ---- cleanup on every path that deletes a photo ----------------------------------------------


def test_account_deletion_via_web_leaves_no_image_files(web, acct_settings, conn):
    client, ids, users = web
    for typ in ("leon_place", "leon_tool"):
        assert upload(client, ids[typ], png_bytes()).status_code == 200
    assert upload(client, ids["eve_tool"], png_bytes(), who=EVE).status_code == 200
    assert len(stored(acct_settings, users["leon"])) == 4
    r = client.post("/account/delete", data={"confirm": "delete"}, headers={**LEON, **SAME},
                    follow_redirects=False)
    assert r.status_code == 200  # the goodbye page
    assert not (acct_settings.web_entry_image_dir / str(users["leon"]["id"])).exists()
    assert len(stored(acct_settings, users["eve"])) == 2  # nobody else's
    conn.rollback()
    assert conn.execute("SELECT count(*) AS n FROM entry_images").fetchone()["n"] == 1


def test_account_deletion_without_web_code_is_cleaned_up_by_the_worker(web, acct_settings, conn):
    client, ids, users = web
    assert upload(client, ids["leon_place"], png_bytes()).status_code == 200
    accounts.delete_account(conn, users["leon"]["id"])  # what `reeldex user delete` does
    conn.commit()
    assert len(stored(acct_settings, users["leon"])) == 2  # still on disk until the worker runs
    purge.drain(conn, acct_settings)
    assert stored(acct_settings, users["leon"]) == []
    assert not (acct_settings.web_entry_image_dir / str(users["leon"]["id"])).exists()


def test_removing_an_entry_removes_its_image_files(web, acct_settings, conn):
    client, ids, users = web
    eid = ids["leon_place"]
    for _ in range(2):
        upload(client, eid, png_bytes())
    upload(client, ids["leon_tool"], png_bytes())
    assert remove_entries(conn, acct_settings, users["leon"]["id"], [eid]) != []
    assert rows_of(conn, eid) == []
    purge.drain(conn, acct_settings)
    assert len(stored(acct_settings, users["leon"])) == 2  # only the other entry's photo


def test_reprocessing_keeps_an_entry_that_carries_photos(web, acct_settings, conn):
    client, ids, users = web
    src = make_source(conn, acct_settings)
    extraction(conn, src, [entry("tool", "ripgrep"), entry("tool", "fd")])
    run_stage(conn, acct_settings, src, "upsert")
    keep, drop = (conn.execute("SELECT id FROM entries WHERE natural_key = %s AND user_id = %s",
                               (k, src["user_id"])).fetchone()["id"] for k in ("ripgrep", "fd"))
    conn.execute("INSERT INTO entry_images (id, user_id, entry_id, token, width, height) "
                 "VALUES (%s, %s, %s, %s, 4, 4)", (db.new_id(), src["user_id"], keep, "b" * 32))
    conn.commit()
    extraction(conn, src, [])  # the re-run found nothing any more
    run_stage(conn, acct_settings, src, "upsert")
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (keep,)).fetchone()  # has photos
    assert conn.execute("SELECT 1 FROM entries WHERE id = %s", (drop,)).fetchone() is None
    assert len(rows_of(conn, keep)) == 1
    # extracted again later: the same row, photos still attached
    extraction(conn, src, [entry("tool", "ripgrep")])
    run_stage(conn, acct_settings, src, "upsert")
    again = conn.execute("SELECT id FROM entries WHERE natural_key = 'ripgrep'").fetchone()
    assert again["id"] == keep
    assert len(rows_of(conn, keep)) == 1


def test_client_disconnect_mid_upload_is_quiet(web, acct_settings, conn, monkeypatch, caplog):
    from starlette.requests import ClientDisconnect, Request

    client, ids, users = web
    eid = ids["leon_place"]
    real = Request.body

    async def body(self):
        if self.url.path.endswith("/images"):
            raise ClientDisconnect()
        return await real(self)

    monkeypatch.setattr(Request, "body", body)
    with caplog.at_level("ERROR"):
        r = upload(client, eid, png_bytes(), name="a.png")
    assert r.status_code == 400
    assert not caplog.records
    assert rows_of(conn, eid) == [] and stored(acct_settings, users["leon"]) == []
