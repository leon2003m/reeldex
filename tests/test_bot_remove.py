"""Numbered bot reply and `weg N` removal (fake nio client, real test database)."""

import pytest
from psycopg.types.json import Jsonb
from test_bot import (
    LEON,
    STRANGER,
    YT,
    FakeClient,
    _finish,
    flush,
    replies,
    reply_event,
    run_event,
    text_event,
)

from reeldex import accounts
from reeldex.bot.core import Bot
from reeldex.bot.format import format_done, numbered_entries, parse_remove
from reeldex.db import get_or_create_user, new_id
from reeldex.stages.render import PROTECTED_HEADING, Vault

pytestmark = pytest.mark.portable

PLACE = {"title": "Frau im Mond", "summary": "A Swiss restaurant.", "name": "Frau im Mond",
         "kind": "restaurant", "highlights": ["Mini-Schnitzel", "Fondue"],
         "maps_url": "https://www.google.com/maps/search/?api=1&query=Frau+im+Mond"}  # fmt: skip
RECIPE = {"title": "Pasta", "summary": "Quick.",
          "ingredients": [{"item": "a", "amount": "1"}, {"item": "b", "amount": ""}]}


def add_entry(conn, user_id, sid, type_, key, payload):
    eid = new_id()
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload) VALUES (%s,%s,%s,%s,%s)",
        (eid, user_id, type_, key, Jsonb(payload)),
    )
    conn.execute(
        "INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s,%s,%s,%s)",
        (new_id(), user_id, eid, sid),
    )
    conn.commit()
    return eid


@pytest.fixture
def bot(settings, conn):
    accounts.link(conn, "leon", accounts.MATRIX, LEON)
    conn.commit()
    b = Bot(FakeClient(), settings)
    b.started = True
    return b


@pytest.fixture
def done(bot, conn):
    """A finished source with four entries (tool, place, idea, recipe), reply delivered."""
    run_event(bot, text_event(LEON, YT))
    sid, _ = _finish(conn, "done")
    uid = conn.execute("SELECT user_id FROM sources").fetchone()["user_id"]
    ids = {
        "tool": add_entry(conn, uid, sid, "tool", "rg", {"title": "ripgrep", "summary": "fast"}),
        "place": add_entry(conn, uid, sid, "place", "fim", PLACE),
        "idea": add_entry(conn, uid, sid, "idea", "tip", {"title": "A tip", "summary": "s"}),
        "recipe": add_entry(conn, uid, sid, "recipe", "pasta", RECIPE),
    }
    bot.client.sent.clear()
    assert flush(bot) == 1
    row = conn.execute("SELECT * FROM reply_entry_maps").fetchone()
    return {"sid": sid, "uid": uid, "ids": ids, "event": row["event_id"], "map": row}


def remaining(conn):
    return {r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")}


def test_parse_remove():
    assert parse_remove("weg 2 4") == [2, 4]
    assert parse_remove("  Weg 2, 4 ") == [2, 4]
    assert parse_remove("remove 3,3,1") == [3, 1]
    assert parse_remove("!rm 7") == [7]
    assert parse_remove("> <@bot> quoted\n\nweg 2") == [2]
    for t in ("weg", "weg damit", "weg 2 und 4", "remove all", "wegen 2", "weg 2 4 foo"):
        assert parse_remove(t) is None


def test_reply_is_numbered_with_kind_highlights_maps_and_hint(done, bot):
    body = replies(bot.client)[0]
    assert "1. ripgrep: fast (new)" in body
    assert "2. Frau im Mond [restaurant]: A Swiss restaurant. (new)" in body
    assert "Mini-Schnitzel, Fondue" in body
    assert "https://www.google.com/maps/search/?api=1&query=Frau+im+Mond" in body
    assert "Pasta: Quick. (2 ingredients)" in body
    assert body.rstrip().endswith("Entfernen: antworte „weg 2 4“")
    # mapping: position in the numbered list -> entry id
    ids = [str(done["ids"][t]) for t in ("tool", "place", "idea", "recipe")]
    assert sorted(done["map"]["entry_ids"]) == sorted(ids)
    entries = [{"id": i, "type": t, "natural_key": t, "payload": {}} for t, i in
               zip(("recipe", "idea", "tool", "place"), "abcd", strict=True)]
    assert [e["type"] for e in numbered_entries(entries)] == ["tool", "place", "idea", "recipe"]
    assert "weg" not in format_done({"id": 1, "title": "t"}, [])


def numbering(done, conn):
    return done["map"]["entry_ids"]


def test_weg_in_reply_removes_exactly_those_entries(done, bot, conn, settings):
    vault = Vault(settings.vault_dir)
    notes = {}
    for t, title in (("tool", "ripgrep"), ("place", "Frau im Mond")):
        rel = vault.name_for(t, done["ids"][t], title)
        vault.write(rel, f"---\nreeldex_id: {done['ids'][t]}\n---\n# {title}\n")
        notes[t] = vault.root / f"{rel}.md"
    ids = numbering(done, conn)
    n_tool = ids.index(str(done["ids"]["tool"])) + 1
    n_place = ids.index(str(done["ids"]["place"])) + 1
    conn.execute("UPDATE jobs SET state = 'done'")  # as after a finished pipeline
    conn.commit()
    bot.client.sent.clear()
    run_event(bot, reply_event(LEON, f"weg {n_tool} {n_place}", done["event"]))
    assert remaining(conn) == {"tip", "pasta"}
    assert conn.execute("SELECT count(*) AS n FROM evidence").fetchone()["n"] == 2
    assert not notes["tool"].exists() and not notes["place"].exists()
    out = replies(bot.client)[-1]
    assert "Entfernt" in out and "ripgrep" in out and "Frau im Mond" in out


def test_weg_without_reply_uses_followup_window(done, bot, conn):
    ids = numbering(done, conn)
    run_event(bot, text_event(LEON, "weg 1", "$later"))
    assert str(done["ids"]["tool"]) == ids[0]
    assert "rg" not in remaining(conn) and len(remaining(conn)) == 3


def test_numbers_resolve_only_through_the_mapping(done, bot, conn):
    run_event(bot, reply_event(LEON, "weg 9", done["event"]))
    assert len(remaining(conn)) == 4
    assert "Ungültige Nummer: 9" in replies(bot.client)[-1]
    # a reply to some other message has no mapping: nothing is deleted
    run_event(bot, reply_event(LEON, "weg 1", "$unrelated", "$r2"))
    assert len(remaining(conn)) == 4
    assert "Nothing to remove" in replies(bot.client)[-1]


def test_other_users_entries_and_maps_are_untouchable(done, bot, conn):
    other = get_or_create_user(conn, "mallory")
    theirs = add_entry(conn, other, done["sid"], "tool", "theirs", {"title": "Theirs"})
    # tampered mapping of leon's reply that points at a foreign entry
    conn.execute("UPDATE reply_entry_maps SET entry_ids = %s", (Jsonb([str(theirs)]),))
    conn.commit()
    run_event(bot, reply_event(LEON, "weg 1", done["event"]))
    assert "theirs" in remaining(conn)
    # a map owned by another user is not usable by leon
    conn.execute("UPDATE reply_entry_maps SET user_id = %s", (other,))
    conn.commit()
    run_event(bot, reply_event(LEON, "weg 1", done["event"], "$r3"))
    assert "theirs" in remaining(conn) and "Nothing to remove" in replies(bot.client)[-1]


def test_stranger_cannot_remove(done, bot, conn):
    run_event(bot, reply_event(STRANGER, "weg 1 2 3 4", done["event"]))
    assert len(remaining(conn)) == 4


def test_vault_note_with_owner_notes_is_kept(done, bot, conn, settings):
    vault = Vault(settings.vault_dir)
    rel = vault.name_for("tool", done["ids"]["tool"], "ripgrep")
    vault.write(rel, f"---\nreeldex_id: {done['ids']['tool']}\n---\n# ripgrep\n")
    path = vault.root / f"{rel}.md"
    text = path.read_text().replace(PROTECTED_HEADING, f"{PROTECTED_HEADING}\n\nmy thoughts")
    path.write_text(text)
    n = numbering(done, conn).index(str(done["ids"]["tool"])) + 1
    run_event(bot, reply_event(LEON, f"weg {n}", done["event"]))
    assert "rg" not in remaining(conn) and path.exists()


def test_text_that_is_not_a_command_is_still_a_note(done, bot, conn):
    run_event(bot, text_event(LEON, "weg damit, ich will das nicht mehr", "$n1"))
    assert len(remaining(conn)) == 4
    assert conn.execute("SELECT count(*) AS n FROM source_notes").fetchone()["n"] == 1
