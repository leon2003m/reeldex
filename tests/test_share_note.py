"""A note typed while sharing a link: it is the owner's web note of the source (as the source note
route), appended below an existing one, bounded by NOTE_MAX, per user, and never delivered as
confirmed when it could not be stored."""

import pytest
from conftest import link_web
from fastapi.testclient import TestClient

from reeldex.bot.format import NOTE_MAX
from reeldex.pipeline import get_or_create_user
from reeldex.web.app import create_app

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


def post(client, body, headers=LEON | SAME | JSON):
    return client.post("/share/capture", json=body, headers=headers)


def notes_of(conn, name="leon"):
    rows = conn.execute(
        "SELECT n.body, n.channel, n.room_id, n.event_id FROM source_notes n "
        "JOIN users u ON u.id = n.user_id WHERE u.name = %s", (name,)).fetchall()
    conn.commit()
    return rows


def bodies(conn, name="leon"):
    return [n["body"] for n in notes_of(conn, name)]


def test_note_with_the_link_is_the_owners_web_note(client, conn):
    r = post(client, {"url": VIDEO, "note": "  try the bakery\r\nnear the station "})
    assert r.status_code == 200 and r.json()["status"] == "saved"
    (n,) = notes_of(conn)
    assert n["body"] == "try the bakery\nnear the station"
    assert (n["channel"], n["room_id"], n["event_id"]) == ("web", "web", "note")
    sid = conn.execute("SELECT id FROM sources").fetchone()["id"]
    conn.commit()
    assert "try the bakery" in client.get(f"/sources/{sid}", headers=LEON).text


def test_note_on_duplicate_is_appended(client, conn):
    post(client, {"url": VIDEO, "note": "first"})
    r = post(client, {"url": VIDEO, "note": "second"})
    assert r.json()["status"] == "duplicate"
    assert bodies(conn) == ["first\nsecond"]


def test_existing_note_from_the_source_route_is_kept(client, conn):
    post(client, {"url": VIDEO})
    sid = conn.execute("SELECT id FROM sources").fetchone()["id"]
    conn.commit()
    client.post(f"/sources/{sid}/note", data={"body": "mine"}, headers=LEON | SAME)
    post(client, {"url": VIDEO, "note": "more"})
    assert bodies(conn) == ["mine\nmore"]


def test_retried_note_is_not_doubled(client, conn):
    for _ in range(3):
        post(client, {"url": VIDEO, "note": "same words"})
    assert bodies(conn) == ["same words"]


def test_note_is_cut_at_note_max_and_old_text_survives(client, conn):
    post(client, {"url": VIDEO, "note": "x" * (NOTE_MAX + 500)})
    assert [len(b) for b in bodies(conn)] == [NOTE_MAX]
    post(client, {"url": VIDEO, "note": "tail"})
    (body,) = bodies(conn)
    assert len(body) == NOTE_MAX and body == "x" * NOTE_MAX


def test_note_appended_up_to_the_limit(client, conn):
    post(client, {"url": VIDEO, "note": "x" * (NOTE_MAX - 10)})
    post(client, {"url": VIDEO, "note": "y" * 50})
    (body,) = bodies(conn)
    assert len(body) == NOTE_MAX and body.startswith("x" * (NOTE_MAX - 10) + "\n")


def test_empty_or_wrong_typed_note_adds_nothing(client, conn):
    for note in ("", "   \n ", None, 5, ["a"]):
        assert post(client, {"url": VIDEO, "note": note}).status_code == 200
    assert notes_of(conn) == []


def test_title_and_text_still_never_become_a_note(client, conn):
    post(client, {"title": "a title", "text": f"words {VIDEO}", "note": ""})
    assert notes_of(conn) == []


def test_note_goes_to_the_callers_source_only(client, conn):
    post(client, {"url": VIDEO, "note": "leon's"})
    post(client, {"url": VIDEO, "note": "eve's"}, EVE | SAME | JSON)
    assert bodies(conn, "leon") == ["leon's"]
    assert bodies(conn, "eve") == ["eve's"]


def test_no_js_form_carries_a_note(client, conn):
    page = client.get("/share", params={"url": VIDEO}, headers=LEON).text
    assert 'name="note"' in page
    r = client.post("/share/capture", data={"url": VIDEO, "note": "from the form"},
                    headers=LEON | SAME)
    assert r.status_code == 200 and "Note saved" in r.text
    assert bodies(conn) == ["from the form"]
    # without a note the result page offers one, as a form that posts the link again
    r2 = client.post("/share/capture", data={"url": VIDEO}, headers=LEON | SAME)
    assert "data-share-note" in r2.text and 'name="note"' in r2.text


def test_a_note_that_cannot_be_stored_is_not_confirmed(client, conn, monkeypatch):
    from reeldex.web import notes

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(notes, "append_source_note", boom)
    c = TestClient(client.app, raise_server_exceptions=False)
    r = c.post("/share/capture", json={"url": VIDEO, "note": "keep me"},
               headers=LEON | SAME | JSON)
    assert r.status_code == 500 and r.headers.get("content-type", "").startswith("text") or \
        r.json().get("ok") is not True


def test_note_can_be_dictated(client):
    page = client.get("/share", params={"url": VIDEO}, headers=LEON).text
    assert 'id="share-note-text"' in page and 'data-voice="share-note-text"' in page
    assert "voice.js" in page and "v_start" in page  # the script and its strings
