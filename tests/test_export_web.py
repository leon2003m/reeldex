"""Export routes and buttons: answer download / copy text, transcript SRT and text."""

import html as htmllib
import re

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_ask import EVE, LEON, lib  # noqa: F401  (the two-user library fixture)

from reeldex import db
from reeldex.web.app import create_app

pytestmark = pytest.mark.portable


@pytest.fixture
def client(settings, lib):  # noqa: F811
    s = settings.model_copy(update={"web_semantic_search": False,
                                    "public_base_url": "https://rx.example/"})  # fmt: skip
    return TestClient(create_app(s))


@pytest.fixture
def answer(conn, lib):  # noqa: F811
    """Leon's chat with one question and one stored answer citing his entry and source."""
    chat = db.new_id()
    conn.execute("INSERT INTO ask_chats (id, user_id, title) VALUES (%s, %s, 'Kebab: where?')",
                 (chat, lib["leon"]))  # fmt: skip
    for role, content in (
        ("user", {"text": "Where is the best kebab?"}),
        ("assistant", {"parts": [
            {"kind": "library", "text": "Go to **Kebab Palace** [E1].",
             "entries": [str(lib["kebab"])], "sources": [{"id": str(lib["s1"]), "t": 12.0}]},
            {"kind": "general", "text": "Kebab is nice.", "entries": [], "sources": []},
        ]}),
    ):
        conn.execute("INSERT INTO ask_messages (id, chat_id, user_id, role, content) "
                     "VALUES (%s, %s, %s, %s, %s)",
                     (db.new_id(), chat, lib["leon"], role, Jsonb(content)))  # fmt: skip
    conn.commit()
    mid = conn.execute("SELECT id FROM ask_messages WHERE chat_id = %s AND role = 'assistant'",
                       (chat,)).fetchone()["id"]
    return chat, mid


def test_answer_download_is_markdown_attachment(client, answer):
    chat, mid = answer
    r = client.get(f"/ask/{chat}/answers/{mid}/answer.md", headers=LEON)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert re.fullmatch(r'attachment; filename="reeldex-ask-where-is-the-best-kebab-'
                        r'\d{4}-\d\d-\d\d\.md"', r.headers["content-disposition"])  # fmt: skip
    body = r.text
    assert body.startswith("# Where is the best kebab?\n")
    assert "Go to **Kebab Palace** [E1]." in body
    assert "1. [Kebab Palace](https://rx.example/entries/" in body
    assert "&lt;" not in body  # plain text, not HTML-escaped
    assert "(0:12)](https://www.youtube.com/watch?v=x&t=12s)" in body
    assert "_Not from your library_" in body


def test_answer_download_links_are_absolute_without_public_url(settings, answer):
    s = settings.model_copy(update={"web_semantic_search": False, "public_base_url": ""})
    chat, mid = answer
    r = TestClient(create_app(s)).get(f"/ask/{chat}/answers/{mid}/answer.md", headers=LEON)
    assert "1. [Kebab Palace](http://testserver/entries/" in r.text
    assert "](/" not in r.text


def test_answer_download_is_user_scoped(client, answer):
    chat, mid = answer
    r = client.get(f"/ask/{chat}/answers/{mid}/answer.md", headers=EVE)
    assert r.status_code == 404
    assert client.get(f"/ask/{chat}/answers/{mid}/answer.md").status_code == 403
    assert client.get(f"/ask/{chat}/answers/{db.new_id()}/answer.md",
                      headers=LEON).status_code == 404  # fmt: skip


def test_ask_page_offers_the_three_exports(client, answer):
    chat, mid = answer
    page = client.get(f"/ask/{chat}", headers=LEON).text
    assert f'href="/ask/{chat}/answers/{mid}/answer.md" download><i class="i i-entries"' in page
    assert "Copy as Markdown" in page and "Copy as text" in page
    copies = [htmllib.unescape(c) for c in re.findall(r'data-copy="([^"]*)"', page)]
    wa = next(c for c in copies if "\n*Sources*\n" in c)
    assert "Go to *Kebab Palace* [E1]." in wa and "**" not in wa and "](" not in wa
    assert "https://www.youtube.com/watch?v=x&t=12s" in wa
    md = next(c for c in copies if "**Sources**" in c)
    assert "](https://" in md


def test_ask_page_exports_in_german(client, answer, conn, lib):  # noqa: F811
    chat, mid = answer
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (lib["leon"],))
    conn.commit()
    page = client.get(f"/ask/{chat}", headers=LEON).text
    assert "Als Markdown kopieren" in page and "Als Text kopieren" in page
    md = client.get(f"/ask/{chat}/answers/{mid}/answer.md", headers=LEON).text
    assert "_Nicht aus deiner Bibliothek_" in md and "**Quellen**" in md


def test_transcript_downloads(client, lib):  # noqa: F811
    sid = lib["s1"]
    srt = client.get(f"/sources/{sid}/transcript.srt", headers=LEON)
    assert srt.status_code == 200
    assert srt.headers["content-type"].startswith("application/x-subrip")
    cd = srt.headers["content-disposition"]
    assert cd.startswith('attachment; filename="Berlin-food-') and cd.endswith('.srt"')
    assert re.fullmatch(r'attachment; filename="[A-Za-z0-9._-]+"', cd)
    assert srt.text == ("1\n00:00:12,000 --> 00:00:15,000\nthe best kebab in Berlin is here\n\n"
                        "2\n00:00:40,000 --> 00:00:44,000\nunrelated chatter\n")
    txt = client.get(f"/sources/{sid}/transcript.txt", headers=LEON)
    assert txt.status_code == 200 and txt.headers["content-type"].startswith("text/plain")
    assert txt.text == "the best kebab in Berlin is here\nunrelated chatter\n"
    assert txt.headers["content-disposition"].endswith('.txt"')


def test_transcript_downloads_are_user_scoped(client, lib):  # noqa: F811
    for ext in ("srt", "txt"):
        assert client.get(f"/sources/{lib['s1']}/transcript.{ext}",
                          headers=EVE).status_code == 404  # fmt: skip
        assert client.get(f"/sources/{lib['s_eve']}/transcript.{ext}",
                          headers=LEON).status_code == 404  # fmt: skip
        assert client.get(f"/sources/{db.new_id()}/transcript.{ext}",
                          headers=LEON).status_code == 404  # fmt: skip


def test_source_without_transcript_has_no_download(client, lib, conn):  # noqa: F811
    conn.execute("DELETE FROM transcripts WHERE source_id = %s AND user_id = %s",
                 (lib["s1"], lib["leon"]))  # fmt: skip
    conn.commit()
    assert client.get(f"/sources/{lib['s1']}/transcript.srt", headers=LEON).status_code == 404
    page = client.get(f"/sources/{lib['s1']}", headers=LEON).text
    assert "transcript.srt" not in page and "Copy text" not in page


def test_source_page_offers_transcript_exports(client, lib):  # noqa: F811
    page = client.get(f"/sources/{lib['s1']}", headers=LEON).text
    assert f'href="/sources/{lib["s1"]}/transcript.srt" download' in page
    assert f'href="/sources/{lib["s1"]}/transcript.txt" download' in page
    m = re.search(r'data-copy="(the best kebab[^"]*)"', page)
    assert m and htmllib.unescape(m.group(1)) == (
        "the best kebab in Berlin is here\nunrelated chatter\n")
