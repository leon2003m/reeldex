"""Ask "show more": the matching entries the answer did not cite, listed from the database."""

import pytest
from psycopg.types.json import Jsonb
from test_ask import LEON, lib  # noqa: F401
from test_ask_web import app, ask_send, client, done_of, llm  # noqa: F401

from reeldex import db
from reeldex.web import ask

pytestmark = pytest.mark.portable


def add_kebabs(conn, uid, n):
    ids = []
    for i in range(n):
        eid = db.new_id()
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload) "
            "VALUES (%s, %s, 'place', %s, %s)",
            (eid, uid, f"k:{eid}", Jsonb({"title": f"Extra Kebab {i:02d}", "summary": "kebab"})))
        ids.append(eid)
    conn.commit()
    return ids


def stored(conn, chat_id):
    row = conn.execute("SELECT content FROM ask_messages WHERE chat_id = %s AND "
                       "role = 'assistant'", (chat_id,)).fetchone()
    return row["content"]


def test_uncited_matches_are_stored_and_rendered(client, llm, lib, conn):  # noqa: F811
    add_kebabs(conn, lib["leon"], 10)  # 12 kebab entries in all: 8 reach the prompt
    llm.reply = "LIBRARY: Try **Kebab Palace** [E1] and the park [E2]."
    d = done_of(ask_send(client))
    html = d["message_html"]
    content = stored(conn, d["chat_id"])
    more = content["more"]
    cited = {e for p in content["parts"] for e in p["entries"]}
    assert len(cited) == 2  # which two the aliases map to depends on the ranking
    assert len(more) == len(set(more)) and not cited & set(more)
    assert len(more) == 10 and str(lib["eve_kebab"]) not in more
    assert "Show 10 more" in html and '<details class="ask-more">' in html
    assert all(f"/entries/{i}" in html for i in more)
    assert html.count('class="ask-num') == 2  # the extra rows carry no answer numbers
    page = client.get(f"/ask/{d['chat_id']}", headers=LEON)  # reload of the stored chat
    assert "Show 10 more" in page.text


def test_nothing_shown_when_everything_was_cited(client, llm, lib, conn):  # noqa: F811
    llm.reply = "LIBRARY: Both [E1] [E2]."
    d = done_of(ask_send(client))
    assert "more" not in stored(conn, d["chat_id"])
    assert "ask-more" not in d["message_html"]


def test_other_users_ids_never_resolve_and_old_answers_are_unchanged(conn, lib):  # noqa: F811
    base = {"parts": [{"kind": "library", "text": "x", "entries": [str(lib["kebab"])],
                       "sources": []}], "followups": [], "checked": {"entries": 1}}
    old = ask.resolve_answer(conn, lib["leon"], base)
    assert old["more"] == []
    mixed = {**base, "more": [str(lib["eve_kebab"]), str(lib["kebab"]), str(lib["park"]),
                              "not-a-uuid"]}
    v = ask.resolve_answer(conn, lib["leon"], mixed)
    assert [str(r["id"]) for r in v["more"]] == [str(lib["park"])]  # cited one and Eve's: gone
    assert {k: x for k, x in v.items() if k != "more"} == {k: x for k, x in old.items()
                                                           if k != "more"}
