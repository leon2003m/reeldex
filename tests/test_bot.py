import asyncio
import uuid
from types import SimpleNamespace

import pytest
from nio import InviteMemberEvent, RoomMessageText, RoomSendResponse

from reeldex import accounts
from reeldex.bot.core import Bot, check_upload, final_reaction
from reeldex.bot.format import (
    HELP_TEXT,
    extract_urls,
    format_done,
    format_duplicate,
    format_failed,
    format_status,
    note_from_text,
    parse_command,
    strip_reply_fallback,
)
from reeldex.config import parse_allowlist
from reeldex.outbox import enqueue_notification
from reeldex.pipeline import ingest

pytestmark = pytest.mark.portable

YT = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
YT2 = "https://youtu.be/dQw4w9WgXcQ"
ME, LEON, STRANGER = "@bot:hs", "@leon:hs", "@mallory:hs"
ROOM = "!room:hs"
HOURGLASS, CHECK, CROSS = "⏳", "✅", "❌"


# ---- pure helpers -------------------------------------------------------------------------


def test_parse_allowlist():
    assert parse_allowlist("@leon:hs=leon, @a:b=alice,") == {"@leon:hs": "leon", "@a:b": "alice"}
    assert parse_allowlist("") == {}
    for bad in ("leon=leon", "@leon:hs", "@leon:hs=", "@leon=x"):
        with pytest.raises(ValueError):
            parse_allowlist(bad)


def test_extract_urls():
    t = "see https://youtu.be/abc, and (https://www.tiktok.com/@a/video/123456789). http://x.y/z!"
    assert extract_urls(t) == [
        "https://youtu.be/abc",
        "https://www.tiktok.com/@a/video/123456789",
        "http://x.y/z",
    ]
    assert extract_urls("no link here, ftp://nope") == []
    assert extract_urls("https://a.b/c https://a.b/c") == ["https://a.b/c"]


def test_parse_command():
    assert parse_command(" Status ") == "status"
    assert parse_command("!help") == "help"
    assert parse_command("status please") is None
    assert parse_command("https://x") is None


def test_check_upload():
    mb = 2**20
    assert check_upload("a.mp4", "video/mp4", 5, 10 * mb) == (None, ".mp4")
    assert check_upload("a.bin", "video/webm", 5, 10 * mb) == (None, ".webm")
    assert check_upload("a.mkv", "application/octet-stream", None, mb) == (None, ".mkv")
    assert check_upload("a.pdf", "application/pdf", 5, mb)[0].startswith("not a video")
    assert check_upload("a.txt", None, 5, mb)[0].startswith("not a video")
    assert "too large" in check_upload("a.mp4", "video/mp4", 11 * mb, 10 * mb)[0]


def test_final_reaction():
    def s(*st):
        return [{"source_status": x} for x in st]

    assert final_reaction(s("done")) == CHECK
    assert final_reaction(s("done", "failed")) == CROSS
    assert final_reaction(s("done", "processing")) is None
    assert final_reaction([]) is None


def test_formatting():
    src = {"id": uuid.uuid4(), "title": "Cool tools", "url": "u", "summary": "A summary.",
           "status": "done", "error": None}  # fmt: skip
    entries = [
        {"type": "tool", "natural_key": "k1", "payload": {"title": "ripgrep", "summary": "fast"}},
        {"type": "place", "natural_key": "k2", "payload": {"title": "Berlin"},
         "other_sources": 2},
        {"type": "idea", "natural_key": "k3", "payload": {}},
    ]
    out = format_done(src, entries)
    assert out.splitlines()[0] == f"{CHECK} Cool tools"
    assert "A summary." in out
    assert "Indexed 3 entries (2 new, 1 already known):" in out
    assert "\U0001f6e0️ Tools (1)" in out and "1. ripgrep: fast (new)" in out
    assert "\U0001f4cd Places (1)" in out and "2. Berlin (also in 2 other videos)" in out
    assert "\U0001f4a1 Ideas (1)" in out and "3. k3 (new)" in out
    assert out.index("Tools") < out.index("Places") < out.index("Ideas")
    assert "(no entries extracted)" in format_done({**src, "summary": None}, [])
    assert "A summary" not in format_done({**src, "summary": None}, entries)
    failed = format_failed({**src, "status": "failed", "error": "fetch: login required"})
    assert failed.startswith(f"{CROSS} Cool tools") and "login required" in failed
    assert "more" in format_done(src, entries[:1] * 40)
    assert str(src["id"]) in format_duplicate(src)
    assert "https://r.example/sources/" in format_duplicate(src, "https://r.example/")
    assert format_status([]) == "No sources yet."
    assert "done: Cool tools" in format_status([src])


# ---- bot with a fake nio client ------------------------------------------------------------


class FakeClient:
    user_id = ME
    device_id = "DEV"
    should_query_keys = False
    should_claim_keys = False

    def __init__(self):
        self.sent, self.redacted, self.joined = [], [], []
        self.rooms = {ROOM: SimpleNamespace(encrypted=False)}
        self._n = 0

    async def room_send(self, room_id, msg_type, content, **kw):
        self._n += 1
        self.sent.append((room_id, msg_type, content))
        return RoomSendResponse(f"$ev{self._n}", room_id)

    async def room_redact(self, room_id, event_id, reason=None):
        self.redacted.append(event_id)

    async def join(self, room_id):
        self.joined.append(room_id)

    async def request_room_key(self, ev):
        pass


def text_event(sender, body, event_id="$orig"):
    return RoomMessageText.from_dict(
        {
            "type": "m.room.message",
            "event_id": event_id,
            "sender": sender,
            "origin_server_ts": 1,
            "content": {"msgtype": "m.text", "body": body},
        }  # fmt: skip
    )


@pytest.fixture
def bot(settings, conn):
    accounts.link(conn, "leon", accounts.MATRIX, LEON)
    conn.commit()
    b = Bot(FakeClient(), settings)
    b.started = True
    return b


def run_event(bot, ev):
    async def go():
        await bot.on_event(SimpleNamespace(room_id=ROOM), ev)
        while bot._tasks:
            await asyncio.gather(*list(bot._tasks))

    asyncio.run(go())


def reactions(client):
    return [c["m.relates_to"]["key"] for _r, t, c in client.sent if t == "m.reaction"]


def replies(client):
    return [c["body"] for _r, t, c in client.sent if t == "m.room.message"]


def count(conn, table):
    return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]  # noqa: S608


def test_stranger_is_ignored(bot, conn):
    run_event(bot, text_event(STRANGER, YT))
    assert bot.client.sent == []
    assert count(conn, "sources") == 0


def test_own_events_and_pre_start_events_ignored(bot, conn):
    run_event(bot, text_event(ME, YT))
    bot.started = False
    run_event(bot, text_event(LEON, YT))
    assert bot.client.sent == []
    assert count(conn, "sources") == 0


def test_invites_only_from_allowlisted(bot):
    def invite(sender):
        return InviteMemberEvent.from_dict(
            {
                "type": "m.room.member",
                "event_id": "$i",
                "sender": sender,
                "origin_server_ts": 1,
                "state_key": ME,
                "content": {"membership": "invite"},
            }  # fmt: skip
        )

    async def go():
        await bot.on_invite(SimpleNamespace(room_id="!a"), invite(STRANGER))
        await bot.on_invite(SimpleNamespace(room_id="!b"), invite(LEON))

    asyncio.run(go())
    assert bot.client.joined == ["!b"]


def test_url_ingests_reacts_and_records_origin(bot, conn):
    run_event(bot, text_event(LEON, f"look {YT}"))
    assert reactions(bot.client) == [HOURGLASS]
    src = conn.execute("SELECT * FROM sources").fetchone()
    assert src["source_key"] == "youtube:jNQXAC9IVRw"
    user = conn.execute("SELECT name FROM users WHERE id = %s", (src["user_id"],)).fetchone()
    assert user["name"] == "leon"
    o = conn.execute("SELECT * FROM capture_origins").fetchone()
    assert (o["room_id"], o["event_id"], o["reaction_key"]) == (ROOM, "$orig", HOURGLASS)
    assert o["reaction_event_id"] == "$ev1"
    assert replies(bot.client) == []


def test_duplicate_replies_with_link_and_done_reaction(bot, conn):
    run_event(bot, text_event(LEON, YT, "$e1"))
    conn.execute("UPDATE sources SET status = 'done', title = 'Me at the zoo'")
    conn.commit()
    bot.client.sent.clear()
    run_event(bot, text_event(LEON, YT, "$e2"))
    assert count(conn, "sources") == 1
    assert count(conn, "capture_origins") == 2
    assert any("Already known (already processed): Me at the zoo" in r for r in replies(bot.client))
    assert reactions(bot.client)[-1] == CHECK


def test_unsupported_url_gets_cross_and_reason(bot, conn):
    run_event(bot, text_event(LEON, "https://localhost/video"))
    assert reactions(bot.client) == [HOURGLASS, CROSS]
    assert bot.client.redacted == ["$ev1"]  # the hourglass was removed
    assert "no usable host" in replies(bot.client)[0]
    assert count(conn, "sources") == 0


def test_commands(bot, conn):
    run_event(bot, text_event(LEON, "help"))
    assert "Commands" in replies(bot.client)[-1]
    run_event(bot, text_event(LEON, "status"))
    assert replies(bot.client)[-1] == "No sources yet."
    run_event(bot, text_event(LEON, YT))
    run_event(bot, text_event(LEON, "status"))
    assert replies(bot.client)[-1].startswith(f"{HOURGLASS} queued")


def test_malformed_event_never_crashes(bot):
    ev = text_event(LEON, YT)
    ev.body = None  # malformed
    run_event(bot, ev)  # must not raise
    run_event(bot, SimpleNamespace(sender=LEON, source={}))  # unknown type: ignored


def _finish(conn, status, error=None):
    sid = conn.execute("SELECT id, user_id FROM sources").fetchone()
    conn.execute(
        "UPDATE sources SET status = %s, error = %s, title = 'T', summary = 'Sum' WHERE id = %s",
        (status, error, sid["id"]),
    )
    kind = "done" if status == "done" else "failed"
    nid = enqueue_notification(conn, sid["user_id"], sid["id"], kind)
    conn.commit()
    return sid["id"], nid


def flush(bot):
    return asyncio.run(bot.flush_outbox())


def test_outbox_done_swaps_reaction_replies_and_is_idempotent(bot, conn):
    run_event(bot, text_event(LEON, YT))
    sid, _nid = _finish(conn, "done")
    payload = '{"title": "ripgrep", "summary": "fast"}'
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload) "
        "SELECT gen_random_uuid(), user_id, 'tool', 'rg', %s FROM sources",
        (payload,),
    )
    conn.execute(
        "INSERT INTO evidence (id, user_id, entry_id, source_id) "
        "SELECT gen_random_uuid(), user_id, id, %s FROM entries",
        (sid,),
    )
    conn.commit()
    bot.client.sent.clear()
    assert flush(bot) == 1
    assert bot.client.redacted == ["$ev1"]
    assert reactions(bot.client) == [CHECK]
    body = replies(bot.client)[0]
    assert "T" in body and "Sum" in body and "ripgrep: fast" in body
    content = [c for _r, t, c in bot.client.sent if t == "m.room.message"][0]
    assert content["m.relates_to"]["m.in_reply_to"]["event_id"] == "$orig"
    assert conn.execute("SELECT sent_at FROM notifications").fetchone()["sent_at"] is not None
    n = len(bot.client.sent)
    assert flush(bot) == 0  # nothing left
    assert len(bot.client.sent) == n


def test_outbox_failed_and_restart_does_not_duplicate(bot, conn):
    run_event(bot, text_event(LEON, YT))
    _sid, nid = _finish(conn, "failed", "fetch: instagram needs login cookies")
    # simulate a crash after delivery to the origin but before marking the row sent
    conn.execute("UPDATE capture_origins SET notified_notification_id = %s", (nid,))
    conn.commit()
    bot.client.sent.clear()
    assert flush(bot) == 1
    assert bot.client.sent == []
    conn.execute("UPDATE capture_origins SET notified_notification_id = NULL")
    conn.execute("UPDATE notifications SET sent_at = NULL")
    conn.commit()
    flush(bot)
    assert reactions(bot.client) == [CROSS]
    assert "login cookies" in replies(bot.client)[0]


def test_notification_without_origin_is_just_marked_sent(bot, conn):
    ingest(conn, bot.settings, YT, "leon")
    _finish(conn, "done")
    assert flush(bot) == 1
    assert bot.client.sent == []


def test_multi_url_message_reaction_waits_for_all(bot, conn):
    run_event(bot, text_event(LEON, f"{YT} {YT2}"))
    assert reactions(bot.client) == [HOURGLASS]  # one hourglass for the message
    rows = conn.execute("SELECT id, user_id FROM sources ORDER BY source_key").fetchall()
    assert len(rows) == 2
    conn.execute("UPDATE sources SET status = 'done' WHERE id = %s", (rows[0]["id"],))
    enqueue_notification(conn, rows[0]["user_id"], rows[0]["id"], "done")
    conn.commit()
    flush(bot)
    assert reactions(bot.client) == [HOURGLASS]  # second source still running
    conn.execute(
        "UPDATE sources SET status = 'failed', error = 'x' WHERE id = %s", (rows[1]["id"],)
    )
    enqueue_notification(conn, rows[1]["user_id"], rows[1]["id"], "failed")
    conn.commit()
    flush(bot)
    assert reactions(bot.client) == [HOURGLASS, CROSS]


# ---- notes ------------------------------------------------------------------------------------

NOTE = "📝"


def reply_event(sender, body, reply_to, event_id="$reply"):
    ev = text_event(sender, body, event_id)
    ev.source["content"]["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    return ev


def notes(conn):
    rows = conn.execute("SELECT body FROM source_notes ORDER BY created_at, id")
    return [r["body"] for r in rows]


def test_note_pure_helpers():
    assert note_from_text(f"{YT} nächstes jahr") == "nächstes jahr"
    assert note_from_text(f"a {YT} b {YT2} .") == "a b ."
    assert note_from_text(f"{YT} ... !") == ""
    assert note_from_text(YT) == ""
    assert len(note_from_text("x" * 5000)) == 2000
    assert strip_reply_fallback("> <@a:hs> quoted\n> more\n\nmy note") == "my note"
    assert strip_reply_fallback("plain") == "plain"
    assert "note" in HELP_TEXT


def test_note_in_same_message_attaches_to_every_source(bot, conn):
    run_event(bot, text_event(LEON, f"{YT} {YT2} unbedingt hin"))
    assert count(conn, "sources") == 2 and count(conn, "source_notes") == 2
    assert notes(conn) == ["unbedingt hin"] * 2
    assert NOTE not in reactions(bot.client)  # no extra reaction for case (a)
    run_event(bot, text_event(LEON, f"{YT} ?!", "$only-punct"))
    assert count(conn, "source_notes") == 2


def test_reply_to_link_message_adds_note_and_strips_fallback(bot, conn):
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, reply_event(LEON, "> <@leon:hs> link\n\nnächstes jahr", "$link", "$r1"))
    assert notes(conn) == ["nächstes jahr"]
    assert reactions(bot.client)[-1] == NOTE
    n = conn.execute("SELECT * FROM source_notes").fetchone()
    assert (n["room_id"], n["event_id"]) == (ROOM, "$r1")
    run_event(bot, reply_event(LEON, "to something else", "$unknown", "$r2"))
    assert count(conn, "source_notes") == 1


def test_followup_within_window_attaches_and_outside_is_ignored(bot, conn):
    run_event(bot, text_event(LEON, f"{YT} {YT2}", "$link"))
    run_event(bot, text_event(LEON, "nächstes jahr", "$n1"))
    assert count(conn, "source_notes") == 2  # both sources of the last link message
    assert reactions(bot.client)[-1] == NOTE
    n_sent = len(bot.client.sent)
    conn.execute("UPDATE capture_origins SET created_at = now() - interval '11 minutes'")
    conn.commit()
    run_event(bot, text_event(LEON, "viel zu spät", "$n2"))
    assert count(conn, "source_notes") == 2 and len(bot.client.sent) == n_sent


def test_followup_window_is_configurable(bot, conn):
    bot.settings.matrix_note_window_s = 5
    run_event(bot, text_event(LEON, YT, "$link"))
    conn.execute("UPDATE capture_origins SET created_at = now() - interval '6 seconds'")
    conn.commit()
    run_event(bot, text_event(LEON, "note", "$n1"))
    assert count(conn, "source_notes") == 0


def test_commands_are_not_notes_and_strangers_ignored(bot, conn):
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, text_event(LEON, "status", "$c1"))
    run_event(bot, text_event(LEON, "help", "$c2"))
    run_event(bot, reply_event(LEON, "status", "$link", "$c3"))
    run_event(bot, text_event(STRANGER, "sneaky", "$s1"))
    assert count(conn, "source_notes") == 0


def test_redelivered_note_event_is_deduplicated(bot, conn):
    run_event(bot, text_event(LEON, f"{YT} gemerkt", "$link"))
    run_event(bot, text_event(LEON, f"{YT} gemerkt", "$link"))
    run_event(bot, text_event(LEON, "second", "$n1"))
    n_react = reactions(bot.client).count(NOTE)
    run_event(bot, text_event(LEON, "second", "$n1"))
    assert notes(conn) == ["gemerkt", "second"]
    assert reactions(bot.client).count(NOTE) == n_react


def test_concurrent_events_keep_order(bot, conn):
    """Link and follow-up dispatched in one sync batch: the note must still find the origin."""

    async def go():
        room = SimpleNamespace(room_id=ROOM)
        await bot.on_event(room, text_event(LEON, YT, "$link"))
        await bot.on_event(room, text_event(LEON, "gleich dabei", "$n1"))
        while bot._tasks:
            await asyncio.gather(*list(bot._tasks))

    asyncio.run(go())
    assert notes(conn) == ["gleich dabei"]


def test_late_note_requeues_only_render(bot, conn, settings):
    from reeldex.worker import process_one

    run_event(bot, text_event(LEON, YT, "$link"))
    src = conn.execute("SELECT id, user_id FROM sources").fetchone()
    conn.execute("UPDATE jobs SET state = 'done' WHERE source_id = %s", (src["id"],))
    for stage in ("extract", "render", "notify"):
        conn.execute(
            "INSERT INTO jobs (id, user_id, source_id, stage, state) VALUES (%s, %s, %s, %s, "
            "'done') ON CONFLICT DO NOTHING",
            (uuid.uuid4(), src["user_id"], src["id"], stage),
        )
    conn.execute("UPDATE sources SET status = 'done'")
    conn.commit()
    run_event(bot, text_event(LEON, "spät dran", "$n1"))
    jobs = {r["stage"]: r["state"] for r in conn.execute("SELECT stage, state FROM jobs")}
    assert jobs["render"] == "queued" and jobs["extract"] == "done"
    job = process_one(conn, settings)
    assert job["stage"] == "render" and job["outcome"] == "done"
    while process_one(conn, settings):  # memory (sink none: no-op) is chained after render
        pass
    assert conn.execute("SELECT status FROM sources").fetchone()["status"] == "done"
    text = next(settings.vault_dir.glob("sources/*.md")).read_text()
    assert "spät dran" in text and text.index("spät dran") < text.index("\n## Meine Notizen")


def test_done_reply_shows_note(bot, conn):
    run_event(bot, text_event(LEON, f"{YT} nächstes jahr", "$link"))
    src = conn.execute("SELECT * FROM sources").fetchone()
    conn.execute("UPDATE sources SET status = 'done', summary = 'Sum.'")
    enqueue_notification(conn, src["user_id"], src["id"], "done")
    conn.commit()
    flush(bot)
    assert "Sum.\n\n📝 Your note: nächstes jahr" in replies(bot.client)[-1]
    assert "Your note" in format_done({"title": "t", "summary": "s"}, [], [{"body": "x"}])


ALICE = "@alice:hs"


def test_reply_note_and_claude_stay_in_the_senders_data(bot, conn):
    """Shared room: a reply by another allowlisted user to Leon's link message must not add a
    note to Leon's source, and `claude` must not show Leon's refs."""
    accounts.link(conn, "alice", accounts.MATRIX, ALICE)
    conn.commit()
    run_event(bot, text_event(LEON, YT, "$link"))
    run_event(bot, reply_event(ALICE, "my note on leon", "$link", "$a1"))
    assert count(conn, "source_notes") == 0
    run_event(bot, reply_event(ALICE, "claude", "$link", "$a2"))
    ref = conn.execute("SELECT ref FROM sources").fetchone()["ref"]
    assert ref not in replies(bot.client)[-1]
    assert replies(bot.client)[-1].startswith("Nothing to hand over")
    run_event(bot, reply_event(LEON, "my own note", "$link", "$l1"))
    assert notes(conn) == ["my own note"]


def test_failed_result_send_keeps_notification_unsent(bot, conn):
    run_event(bot, text_event(LEON, YT, "$link"))
    src = conn.execute("SELECT * FROM sources").fetchone()
    conn.execute("UPDATE sources SET status = 'done', summary = 'Sum.'")
    enqueue_notification(conn, src["user_id"], src["id"], "done")
    conn.commit()
    ok_send = bot.client.room_send

    async def failing(room_id, msg_type, content, **kw):
        if msg_type == "m.room.message":
            return SimpleNamespace(message="M_FORBIDDEN")
        return await ok_send(room_id, msg_type, content, **kw)

    bot.client.room_send = failing
    flush(bot)
    assert count(conn, "notifications") == 1
    assert conn.execute("SELECT sent_at FROM notifications").fetchone()["sent_at"] is None
    bot.client.room_send = ok_send
    flush(bot)
    assert conn.execute("SELECT sent_at FROM notifications").fetchone()["sent_at"] is not None


def test_outbox_gives_up_on_dead_room_and_does_not_block_newer(bot, conn):
    from reeldex.bot.core import MAX_DELIVERY_ATTEMPTS

    run_event(bot, text_event(LEON, YT, "$dead"))
    _sid, nid = _finish(conn, "failed", "boom")
    real_send = bot.client.room_send

    async def dead_room(room_id, *a, **kw):
        raise RuntimeError("M_FORBIDDEN: not in room")

    bot.client.room_send = dead_room
    def sent_at():
        return conn.execute("SELECT sent_at FROM notifications WHERE id = %s",
                            (nid,)).fetchone()["sent_at"]  # fmt: skip

    for _ in range(MAX_DELIVERY_ATTEMPTS - 1):
        flush(bot)
        assert sent_at() is None  # still retried
    flush(bot)
    assert sent_at() is not None  # gave up: finished, no longer blocks the outbox page
    bot.client.room_send = real_send
    bot.client.sent.clear()
    assert flush(bot) == 0 and bot.client.sent == []


def test_reply_fallback_link_is_not_captured_again(bot, conn):
    run_event(bot, text_event(LEON, YT, "$link"))
    assert count(conn, "sources") == 1
    run_event(bot, reply_event(LEON, f"> <@bot:hs> saved {YT2}\n\nthanks", "$link", "$r1"))
    assert count(conn, "sources") == 1
    assert notes(conn) == ["thanks"]
    # a quoted command is not run either
    n = len(bot.client.sent)
    run_event(bot, reply_event(LEON, "> <@bot:hs> status\n\nok", "$link", "$r2"))
    assert all("No sources" not in b and "done:" not in b for b in replies(bot.client)[n:])
    # a new link inside a reply is still captured
    run_event(bot, reply_event(LEON, f"> <@bot:hs> x\n\nand {YT2}", "$link", "$r3"))
    assert count(conn, "sources") == 2
