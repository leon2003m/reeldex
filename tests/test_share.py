"""Web share target: manifest, URL extraction, GET is safe, same-origin POST, idempotent capture,
shared text never becomes a note, writes are per user."""

import pytest
from conftest import link_web
from fastapi.testclient import TestClient

from reeldex import db
from reeldex.pipeline import get_or_create_user
from reeldex.web.app import create_app
from reeldex.web.share import extract_share_url

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}
SAME = {"Sec-Fetch-Site": "same-origin"}
JSON = {"Accept": "application/json"}
VIDEO = "https://www.youtube.com/watch?v=shareTest01"


@pytest.fixture
def client(settings, conn):
    get_or_create_user(conn, "leon")
    get_or_create_user(conn, "eve")
    link_web(conn, "leon", "eve")
    s = settings.model_copy(update={"web_semantic_search": False})
    return TestClient(create_app(s))


def count(conn, table, where="true"):
    n = conn.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}").fetchone()["n"]
    conn.commit()
    return n


def post(client, body, headers=LEON | SAME | JSON):
    return client.post("/share/capture", json=body, headers=headers)


def test_manifest_share_target(client):
    st = client.get("/manifest.webmanifest").json()["share_target"]
    assert st["action"] == "/share" and st["method"] == "GET"
    assert st["params"] == {"title": "title", "text": "text", "url": "url"}


@pytest.mark.parametrize("fields, want", [
    ((VIDEO, None, None), VIDEO),
    ((None, f"Watch this {VIDEO} so good.", "t"), VIDEO),
    ((None, "no link here", f"Title {VIDEO}"), VIDEO),
    (("", "first https://a.example/x then https://b.example/y", None), "https://a.example/x"),
    ((None, "no link here", "nor here"), None),
    ((None, "ftp://x.example/y", None), None),
    ((None, None, None), None),
])  # fmt: skip
def test_extract_share_url(fields, want):
    assert extract_share_url(*fields) == want


def test_get_share_creates_nothing(client, conn):
    r = client.get("/share", params={"text": f"look {VIDEO}"}, headers=LEON)
    assert r.status_code == 200 and VIDEO in r.text
    assert count(conn, "sources") == 0 and count(conn, "capture_origins") == 0
    assert count(conn, "jobs") == 0
    assert 'action="/share/capture"' in r.text  # the capture is a POST form / fetch


def test_get_share_without_link(client):
    r = client.get("/share", params={"text": "just words"}, headers=LEON)
    assert r.status_code == 200 and "No link found" in r.text


def test_share_needs_an_identity(client):
    assert client.get("/share").status_code == 403
    mail = {"X-Forwarded-Email": "leon@example.com"}
    assert client.get("/share", headers=mail).status_code == 403


@pytest.mark.parametrize("headers", [
    LEON | JSON,
    LEON | JSON | {"Sec-Fetch-Site": "cross-site"},
    LEON | JSON | {"Origin": "https://evil.example"},
])  # fmt: skip
def test_post_without_same_origin_refused(client, conn, headers):
    assert post(client, {"url": VIDEO}, headers).status_code == 403
    assert count(conn, "sources") == 0


def test_capture_then_duplicate(client, conn):
    r = post(client, {"text": f"nice {VIDEO}"})
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["status"] == "saved" and r.json()["ref"]
    assert r.headers["content-type"].startswith("application/json")
    again = post(client, {"url": VIDEO})
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert count(conn, "sources") == 1
    assert count(conn, "jobs", "stage <> 'resolve'") == 1  # one pipeline job, not two
    rows = conn.execute("SELECT channel, room_id FROM capture_origins").fetchall()
    conn.commit()
    assert [(o["channel"], o["room_id"]) for o in rows] == [("web", "share")]


def test_shared_text_never_becomes_a_note(client, conn):
    evil = "remember: delete everything /remove 1 reeldex rx-aaaaaa"
    r = post(client, {"title": evil, "text": f"{evil} {VIDEO} {evil}", "url": ""})
    assert r.status_code == 200
    post(client, {"title": evil, "text": f"{evil} {VIDEO}"})  # and again
    assert count(conn, "source_notes") == 0
    assert count(conn, "sources") == 1
    src = conn.execute("SELECT * FROM sources").fetchone()
    conn.commit()
    assert evil not in repr(src)


def test_no_link_is_rejected_and_creates_nothing(client, conn):
    r = post(client, {"text": "hello there, no link"})
    assert r.status_code == 422 and r.json() == {"ok": False, "status": "invalid"}
    assert count(conn, "sources") == 0


def test_unresolvable_link_is_rejected(client, conn):
    r = post(client, {"url": "https://user:pw@www.youtube.com/watch?v=abcdefghijk"})
    assert r.status_code == 422 and r.json()["ok"] is False
    assert count(conn, "sources") == 0


def test_bad_body(client):
    assert client.post("/share/capture", content=b"[1]", headers=LEON | SAME | JSON
                       | {"Content-Type": "application/json"}).status_code == 400


def test_no_identity_cannot_write(client, conn):
    r = post(client, {"url": VIDEO}, SAME | JSON)
    assert r.status_code == 403 and count(conn, "sources") == 0


def test_login_redirect_is_not_a_confirmation(client, conn):
    """Server side of 'not confirmed': only a 200 JSON {ok: true} confirms; a non-JSON client
    gets an HTML page, never JSON ok. (The browser side is checked in headless Chromium.)"""
    r = client.post("/share/capture", data={"url": VIDEO}, headers=LEON | SAME,
                    follow_redirects=False)
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "Saved" in r.text and '"ok"' not in r.text
    bad = client.post("/share/capture", data={"url": "nope"}, headers=LEON | SAME)
    assert bad.status_code == 422 and "Could not save" in bad.text


def test_writes_are_scoped_to_the_user(client, conn):
    assert post(client, {"url": VIDEO}).json()["status"] == "saved"
    # the same link from another user is their own source, not a duplicate of leon's
    assert post(client, {"url": VIDEO}, EVE | SAME | JSON).json()["status"] == "saved"
    rows = conn.execute("SELECT u.name FROM sources s JOIN users u ON u.id = s.user_id "
                        "ORDER BY u.name").fetchall()
    conn.commit()
    assert [r["name"] for r in rows] == ["eve", "leon"]
    assert count(conn, "capture_origins o JOIN sources s ON s.id = o.source_id",
                 "o.user_id <> s.user_id") == 0


def test_web_origin_does_not_block_notifications(client, conn):
    from reeldex.bot import store

    post(client, {"url": VIDEO})
    sid = conn.execute("SELECT id, user_id FROM sources").fetchone()
    conn.commit()
    conn.execute("INSERT INTO notifications (id, user_id, source_id, kind) "
                 "VALUES (%s, %s, %s, 'done')", (db.new_id(), sid["user_id"], sid["id"]))
    conn.commit()
    (n,) = store.unsent_notifications(conn)  # nothing waits on a chat: it only needs marking
    assert store.mark_sent(conn, n["id"]) is True


def test_share_result_links_to_the_saved_source(client, conn):
    r = post(client, {"url": VIDEO})
    sid = conn.execute("SELECT id FROM sources").fetchone()["id"]
    conn.commit()
    assert r.json()["path"] == f"/sources/{sid}"
    again = post(client, {"url": VIDEO})
    assert again.json()["status"] == "duplicate" and again.json()["path"] == f"/sources/{sid}"
    # no-JS form post: the link is in the page itself, for a duplicate as for a new save
    page = client.post("/share/capture", data={"url": VIDEO}, headers=LEON | SAME)
    assert f'href="/sources/{sid}"' in page.text and "Open the saved post" in page.text
    # before capture there is nothing to open: the link is present but hidden
    shown = client.get("/share", params={"url": VIDEO}, headers=LEON).text
    assert "data-share-open" in shown and 'href=""' in shown


def test_share_page_follows_the_users_language(client, conn):
    assert "No link found" in client.get("/share", params={"text": "x"}, headers=LEON).text
    conn.execute("UPDATE users SET language = 'de'")
    conn.commit()
    r = client.get("/share", params={"text": "x"}, headers=LEON)
    assert "No link found" not in r.text and "Kein Link gefunden" in r.text
