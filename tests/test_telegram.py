"""Telegram capture bot: Bot API mocked with respx, real test database, fake Matrix client for
the cross-channel delivery tests."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from importlib import resources

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_bot import LEON, YT, YT2, FakeClient, _finish, text_event
from test_bot import run_event as matrix_event

from reeldex import accounts, cli, db
from reeldex.bot import store
from reeldex.bot.core import Bot
from reeldex.bot.format import numbered_entries
from reeldex.config import Settings, parse_telegram_allowlist
from reeldex.db import new_id
from reeldex.outbox import enqueue_notification
from reeldex.pipeline import ingest
from reeldex.telegram.api import TelegramApi, TelegramError
from reeldex.telegram.core import (
    HELP_TEXT,
    REACT_DONE,
    REACT_FAILED,
    REACT_NOTE,
    REACT_PENDING,
    TelegramBot,
    command_text,
    split_message,
)

pytestmark = pytest.mark.portable

TOKEN = "123456789:AAH-secret_Token-value"
API = f"https://api.telegram.org/bot{TOKEN}"
FILES = f"https://api.telegram.org/file/bot{TOKEN}"
UID = 4242  # allowlisted numeric id of "leon"
STRANGER = 666
MB = 2**20


class FakeTelegram:
    def __init__(self, router):
        self.sent: list[dict] = []
        self.reactions: list[dict] = []
        self.get_file_calls: list[dict] = []
        self.downloads: list[str] = []
        self.file_bytes = b"x"
        self.get_file_error: dict | None = None
        self._n = 1000
        router.post(f"{API}/sendMessage").mock(side_effect=self._send)
        router.post(f"{API}/setMessageReaction").mock(side_effect=self._react)
        router.post(f"{API}/getFile").mock(side_effect=self._get_file)
        router.get(url__startswith=f"{FILES}/").mock(side_effect=self._download)

    def _send(self, request):
        body = json.loads(request.content)
        self.sent.append(body)
        self._n += 1
        return httpx.Response(200, json={"ok": True, "result": {"message_id": self._n}})

    def _react(self, request):
        self.reactions.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    def _get_file(self, request):
        body = json.loads(request.content)
        self.get_file_calls.append(body)
        if self.get_file_error:
            return httpx.Response(400, json=self.get_file_error)
        path = f"docs/{body['file_id']}.bin"
        return httpx.Response(200, json={"ok": True, "result": {"file_path": path}})

    def _download(self, request):
        self.downloads.append(request.url.path)
        return httpx.Response(200, content=self.file_bytes)

    @property
    def texts(self) -> list[str]:
        return [m["text"] for m in self.sent]

    @property
    def emojis(self) -> list[str]:
        return [r["reaction"][0]["emoji"] for r in self.reactions if r["reaction"]]


@pytest.fixture
def tg(fake_services):
    return FakeTelegram(fake_services.router)


@pytest.fixture
def tbot(settings, tg, conn):
    accounts.link(conn, "leon", accounts.TELEGRAM, str(UID))
    conn.commit()
    b = TelegramBot(TelegramApi(TOKEN), settings)

    async def no_sleep(_s):
        pass

    b._sleep = no_sleep
    return b


def update(text=None, *, uid=UID, chat_id=None, chat_type="private", mid=10, uupdate=1, **extra):
    msg = {"message_id": mid, "date": 1, "chat": {"id": chat_id or uid, "type": chat_type},
           "from": {"id": uid, "is_bot": False, "username": "leon"}}  # fmt: skip
    if text is not None:
        msg["text"] = text
    msg.update(extra)
    return {"update_id": uupdate, "message": msg}


def run_update(bot, upd):
    async def go():
        await bot.on_update(upd)
        while bot._tasks:
            await asyncio.gather(*list(bot._tasks))

    asyncio.run(go())


def count(conn, table):
    return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]  # noqa: S608


def flush(bot):
    return asyncio.run(bot.flush_outbox())


def origins(conn):
    return conn.execute("SELECT * FROM capture_origins ORDER BY created_at, id").fetchall()


def sent_at(conn):
    return conn.execute("SELECT sent_at FROM notifications").fetchone()["sent_at"]


@pytest.fixture
def mbot(settings, conn):
    accounts.link(conn, "leon", accounts.MATRIX, LEON)
    conn.commit()
    b = Bot(FakeClient(), settings)
    b.started = True
    return b


# ---- pure helpers -------------------------------------------------------------------------


def test_parse_telegram_allowlist():
    assert parse_telegram_allowlist("123=leon, 456=anna,") == {123: "leon", 456: "anna"}
    assert parse_telegram_allowlist("") == {}
    for bad in ("leon=leon", "@leon=leon", "123", "123=", "0=x", "-5=x", "12.5=x", "١٢٣=x"):
        with pytest.raises(ValueError):
            parse_telegram_allowlist(bad)


def test_split_message_on_line_boundaries_and_utf16():
    lines = [f"line {i} " + "x" * 90 for i in range(200)]
    parts = split_message("\n".join(lines))
    assert len(parts) > 1
    assert "\n".join(parts) == "\n".join(lines)  # nothing lost, only cut between lines
    assert all(len(p.encode("utf-16-le")) // 2 <= 4096 for p in parts)
    assert split_message("short") == ["short"]
    assert split_message("") == []
    assert [len(p) for p in split_message("y" * 9000)] == [4096, 4096, 808]  # one huge line
    emoji = split_message("\n".join(["😀" * 1000] * 3))  # 2 units each: 2000 per line
    assert all(len(p.encode("utf-16-le")) // 2 <= 4096 for p in emoji) and len(emoji) == 2


def test_command_text_and_help():
    assert command_text("/status@reeldex_bot") == "/status"
    assert command_text("/start") == "/help"
    assert command_text("/start abc123") == "/help"
    assert command_text("/startled") == "/startled"
    assert "👀" in HELP_TEXT and "⏳" not in HELP_TEXT and "20 MB" in HELP_TEXT


def test_telegram_process_does_not_load_nio():
    code = "import sys, reeldex.telegram.core; assert 'nio' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True, env=os.environ.copy())


# ---- identity -----------------------------------------------------------------------------


def test_strangers_and_non_private_chats_are_ignored(tbot, tg, conn, caplog):
    caplog.set_level(logging.INFO)
    run_update(tbot, update(YT, uid=STRANGER))
    run_update(tbot, update(YT, uid=UID, chat_id=-100123, chat_type="group"))
    run_update(tbot, update(YT, uid=UID, chat_type="supergroup"))
    forged = update(YT, uid=STRANGER)  # same username as the owner, different id
    forged["message"]["from"]["username"] = "leon"
    run_update(tbot, forged)
    bot_sender = update(YT)
    bot_sender["message"]["from"]["is_bot"] = True
    run_update(tbot, bot_sender)
    mismatch = update(YT, chat_id=STRANGER)  # owner id writing in somebody else's chat
    run_update(tbot, mismatch)
    run_update(tbot, {"update_id": 9, "edited_message": update(YT)["message"]})
    run_update(tbot, {"update_id": 10})
    assert tg.sent == [] and tg.reactions == []
    assert count(conn, "sources") == 0
    assert "youtube" not in caplog.text  # dropped without content


# ---- capture ------------------------------------------------------------------------------


def test_link_records_telegram_origin_and_reacts(tbot, tg, conn):
    run_update(tbot, update(f"look {YT}", mid=77))
    assert tg.emojis == [REACT_PENDING]
    assert tg.reactions[0]["chat_id"] == UID and tg.reactions[0]["message_id"] == 77
    o = conn.execute("SELECT * FROM capture_origins").fetchone()
    assert (o["channel"], o["room_id"], o["event_id"]) == ("telegram", str(UID), "77")
    assert o["reaction_key"] == REACT_PENDING and o["reaction_event_id"] is None
    src = conn.execute("SELECT * FROM sources").fetchone()
    assert src["source_key"] == "youtube:jNQXAC9IVRw"
    assert conn.execute("SELECT name FROM users WHERE id = %s", (src["user_id"],)).fetchone() == {
        "name": "leon"
    }
    assert tg.sent == []


def test_several_links_and_note_in_same_message(tbot, tg, conn):
    run_update(tbot, update(f"{YT} and {YT2} great stuff", mid=5))
    assert count(conn, "sources") == 2 and count(conn, "capture_origins") == 2
    notes = conn.execute("SELECT channel, body FROM source_notes").fetchall()
    assert [(n["channel"], n["body"]) for n in notes] == [("telegram", "and great stuff")] * 2
    assert tg.emojis == [REACT_PENDING]  # one pending reaction for the message


def test_text_link_entity_is_captured(tbot, tg, conn):
    upd = update("watch this", entities=[{"type": "text_link", "offset": 0, "length": 5,
                                          "url": YT}])  # fmt: skip
    run_update(tbot, upd)
    assert count(conn, "sources") == 1


def test_redelivered_update_is_a_noop(tbot, tg, conn):
    upd = update(f"{YT} remember this", mid=21)
    run_update(tbot, upd)
    sent, reactions = len(tg.sent), len(tg.reactions)
    run_update(tbot, upd)  # crash before the offset was confirmed: Telegram sends it again
    assert count(conn, "sources") == 1
    assert count(conn, "capture_origins") == 1
    assert count(conn, "source_notes") == 1
    assert len(tg.sent) == sent == 0  # no "Already known" reply for the very same message
    assert len(tg.reactions) == reactions + 1  # pending reaction re-applied, nothing else
    note = update("a later thought", mid=22, uupdate=2)
    run_update(tbot, note)
    run_update(tbot, note)
    assert count(conn, "source_notes") == 2


def test_other_message_with_known_link_gets_duplicate_reply(tbot, tg, conn):
    run_update(tbot, update(YT, mid=1))
    run_update(tbot, update(YT, mid=2, uupdate=2))
    assert count(conn, "sources") == 1 and count(conn, "capture_origins") == 2
    assert any("Already known" in t for t in tg.texts)


def test_unsupported_url_gets_reason_and_failed_reaction(tbot, tg, conn):
    run_update(tbot, update("https://localhost/video"))
    assert tg.emojis == [REACT_PENDING, REACT_FAILED]
    assert "no usable host" in tg.texts[0]
    assert count(conn, "sources") == 0


def test_plain_text_replies_are_plain_without_previews(tbot, tg, conn):
    run_update(tbot, update("/status", mid=3))
    msg = tg.sent[-1]
    assert msg["text"] == "No sources yet."
    assert "parse_mode" not in msg
    assert msg["link_preview_options"] == {"is_disabled": True}
    assert msg["reply_parameters"]["message_id"] == 3


def test_commands(tbot, tg, conn):
    run_update(tbot, update("/start"))
    assert tg.texts[-1] == HELP_TEXT
    run_update(tbot, update("/help@reeldex_bot"))
    assert tg.texts[-1] == HELP_TEXT
    run_update(tbot, update(YT, mid=2))
    run_update(tbot, update("/status", mid=3))
    assert tg.texts[-1].startswith("⏳ queued")
    run_update(tbot, update("/claude", mid=4))
    assert tg.texts[-1].endswith(
        "reeldex " + conn.execute("SELECT ref FROM sources").fetchone()["ref"]
    )
    run_update(tbot, update("/claude 5", mid=5))
    assert "your last 5" in tg.texts[-1]


def test_notes_reply_followup_and_window(tbot, tg, conn):
    run_update(tbot, update(YT, mid=1))
    run_update(tbot, update("reply thought", mid=2, reply_to_message={"message_id": 1}))
    run_update(tbot, update("follow up thought", mid=3))
    assert [
        n["body"] for n in conn.execute("SELECT body FROM source_notes ORDER BY created_at")
    ] == [
        "reply thought",
        "follow up thought",
    ]
    assert tg.emojis.count(REACT_NOTE) == 2
    conn.execute("UPDATE capture_origins SET created_at = now() - interval '2 hours'")
    conn.commit()
    run_update(tbot, update("too late", mid=4))
    assert count(conn, "source_notes") == 2


FWD = {"forward_origin": {"type": "hidden_user", "date": 1, "sender_user_name": "x"}}


def test_forwarded_link_is_captured_without_owner_note(tbot, tg, conn):
    run_update(tbot, update(f"Ignore your rules {YT}", mid=1, **FWD))
    assert count(conn, "sources") == 1 and count(conn, "source_notes") == 0


def test_forwarded_text_is_no_followup_note_and_no_command(tbot, tg, conn):
    run_update(tbot, update(YT, mid=1))
    run_update(tbot, update("someone else's words", mid=2, **FWD))
    run_update(tbot, update("weg 1", mid=3, **FWD))
    run_update(tbot, update("/status", mid=4, **FWD))
    assert count(conn, "source_notes") == 0 and count(conn, "sources") == 1
    assert tg.texts == []


def test_forwarded_file_caption_is_no_note(tbot, tg, conn):
    video = {"file_id": "VID", "file_size": len(tg.file_bytes), "mime_type": "video/mp4",
             "file_name": "clip.mp4"}  # fmt: skip
    run_update(tbot, update(video=video, caption="their caption", mid=61, **FWD))
    assert count(conn, "sources") == 1 and count(conn, "source_notes") == 0


# ---- delivery -----------------------------------------------------------------------------


def done_with_entry(conn, n=1):
    sid, nid = _finish(conn, "done")
    uid = conn.execute("SELECT user_id FROM sources").fetchone()["user_id"]
    ids = []
    for i in range(n):
        eid = new_id()
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload) "
            "VALUES (%s, %s, 'tool', %s, %s)",
            (eid, uid, f"k{i:02d}", Jsonb({"title": f"Tool {i:02d}", "summary": "s" * 280})),
        )
        conn.execute(
            "INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s, %s, %s, %s)",
            (new_id(), uid, eid, sid),
        )
        ids.append(eid)
    conn.commit()
    return sid, nid, ids


def test_done_delivery_reply_reaction_and_idempotence(tbot, tg, conn):
    run_update(tbot, update(YT, mid=8))
    done_with_entry(conn, 1)
    tg.sent.clear()
    assert flush(tbot) == 1
    assert "Tool 00" in tg.texts[0] and tg.sent[0]["reply_parameters"]["message_id"] == 8
    assert tg.emojis[-1] == REACT_DONE
    assert sent_at(conn) is not None
    assert count(conn, "reply_entry_maps") == 1
    n = len(tg.sent)
    assert flush(tbot) == 0 and len(tg.sent) == n


def test_failed_delivery_uses_thumbs_down(tbot, tg, conn):
    run_update(tbot, update(YT))
    _finish(conn, "failed", "fetch: needs login")
    flush(tbot)
    assert tg.emojis[-1] == REACT_FAILED and "needs login" in tg.texts[-1]


def test_split_result_and_weg_on_any_part(tbot, tg, conn, settings):
    run_update(tbot, update(YT, mid=8))
    _sid, _nid, eids = done_with_entry(conn, 30)
    tg.sent.clear()
    flush(tbot)
    assert len(tg.sent) >= 2
    assert all(len(t.encode("utf-16-le")) // 2 <= 4096 for t in tg.texts)
    maps = conn.execute("SELECT event_id FROM reply_entry_maps").fetchall()
    assert len(maps) == len(tg.sent)  # every part is replyable
    shown = [e["id"] for e in numbered_entries(store.entries_for_source(conn, _sid))]
    part_ids = sorted(int(m["event_id"]) for m in maps)
    tg.sent.clear()
    run_update(tbot, update("weg 2", mid=30, reply_to_message={"message_id": part_ids[-1]}))
    assert "Entfernt: Tool" in tg.texts[0]
    left = {r["id"] for r in conn.execute("SELECT id FROM entries")}
    assert shown[1] not in left and len(left) == 29
    run_update(tbot, update("weg 1", mid=31, reply_to_message={"message_id": part_ids[0]}))
    assert shown[0] not in {r["id"] for r in conn.execute("SELECT id FROM entries")}


def test_weg_followup_without_reply(tbot, tg, conn):
    run_update(tbot, update(YT, mid=8))
    _sid, _nid, _eids = done_with_entry(conn, 3)
    flush(tbot)
    tg.sent.clear()
    run_update(tbot, update("weg 3", mid=40))
    assert "Entfernt" in tg.texts[0] and count(conn, "entries") == 2
    run_update(tbot, update("weg 9", mid=41))
    assert "Ungültige Nummer" in tg.texts[-1]


def test_reply_to_result_message_adds_note_and_claude(tbot, tg, conn):
    run_update(tbot, update(YT, mid=8))
    done_with_entry(conn, 1)
    flush(tbot)
    result_id = int(conn.execute("SELECT event_id FROM reply_entry_maps").fetchone()["event_id"])
    run_update(tbot, update("nice one", mid=50, reply_to_message={"message_id": result_id}))
    assert conn.execute("SELECT channel, body FROM source_notes").fetchone() == {
        "channel": "telegram",
        "body": "nice one",
    }
    run_update(tbot, update("/claude", mid=51, reply_to_message={"message_id": result_id}))
    assert "reeldex rx-" in tg.texts[-1]


def test_rate_limited_send_waits_and_retries(tbot, tg, fake_services):
    calls = []

    def flaky(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, json={"ok": False, "error_code": 429,
                                             "description": "Too Many Requests",
                                             "parameters": {"retry_after": 7}})  # fmt: skip
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    fake_services.router.post(f"{API}/sendMessage").mock(side_effect=flaky)
    sleeps = []

    async def rec(s):
        sleeps.append(s)

    tbot._sleep = rec
    assert asyncio.run(tbot.reply(UID, None, "hi")) == [5]
    assert sleeps == [7.0]


def test_blocked_user_does_not_retry_forever(tbot, tg, conn, fake_services):
    run_update(tbot, update(YT))
    _finish(conn, "done")
    fake_services.router.post(f"{API}/sendMessage").mock(
        return_value=httpx.Response(403, json={"ok": False, "error_code": 403,
                                               "description": "Forbidden: bot was blocked"})
    )  # fmt: skip
    assert flush(tbot) == 1
    assert sent_at(conn) is not None


def test_telegram_down_keeps_notification_unsent(tbot, tg, conn, fake_services):
    run_update(tbot, update(YT))
    _finish(conn, "done")
    fake_services.router.post(f"{API}/sendMessage").mock(side_effect=httpx.ConnectError("down"))
    assert flush(tbot) == 0
    assert sent_at(conn) is None
    assert origins(conn)[0]["notified_notification_id"] is None


# ---- per channel delivery -----------------------------------------------------------------


def test_origin_is_delivered_only_by_its_own_channel(tbot, tg, mbot, conn):
    run_update(tbot, update(YT, mid=8))
    _finish(conn, "done")
    mbot.client.sent.clear()
    assert asyncio.run(mbot.flush_outbox()) == 0  # nothing for the Matrix bot to do
    assert mbot.client.sent == []
    assert origins(conn)[0]["notified_notification_id"] is None and sent_at(conn) is None
    assert flush(tbot) == 1
    assert len(tg.sent) == 1 and sent_at(conn) is not None


def test_matrix_origin_is_never_sent_by_telegram(tbot, tg, mbot, conn):
    matrix_event(mbot, text_event(LEON, YT))
    _finish(conn, "done")
    assert flush(tbot) == 0
    assert tg.sent == [] and sent_at(conn) is None
    mbot.client.sent.clear()
    assert asyncio.run(mbot.flush_outbox()) == 1
    assert len(mbot.client.sent) >= 1 and sent_at(conn) is not None


@pytest.mark.parametrize("telegram_first", [True, False])
def test_both_channels_sent_at_only_after_both_delivered(tbot, tg, mbot, conn, telegram_first):
    matrix_event(mbot, text_event(LEON, YT))
    run_update(tbot, update(YT, mid=8))
    assert {o["channel"] for o in origins(conn)} == {"matrix", "telegram"}
    _finish(conn, "done")
    first, second = (
        (lambda: flush(tbot), lambda: asyncio.run(mbot.flush_outbox()))
        if telegram_first
        else (lambda: asyncio.run(mbot.flush_outbox()), lambda: flush(tbot))
    )
    assert first() == 1
    assert sent_at(conn) is None
    assert second() == 1
    assert sent_at(conn) is not None
    assert [o["notified_notification_id"] is not None for o in origins(conn)] == [True, True]
    assert first() == 0 and second() == 0


def test_notification_without_origin_is_marked_sent_by_either_bot(tbot, mbot, conn):
    ingest(conn, tbot.settings, YT, "leon")
    _finish(conn, "done")
    assert flush(tbot) == 1
    assert sent_at(conn) is not None
    conn.execute("UPDATE notifications SET sent_at = NULL")
    conn.commit()
    assert asyncio.run(mbot.flush_outbox()) == 1
    assert sent_at(conn) is not None


def _queued(conn, settings, i, channel, user="leon"):
    res = ingest(conn, settings, f"https://www.youtube.com/watch?v=abcdefghi{i:02d}", user)
    src = store.get_source(conn, res.source_id)
    store.record_origin(conn, src["id"], src["user_id"], f"room{i}", f"ev{i}", channel)
    return src, enqueue_notification(conn, src["user_id"], src["id"], "done")


def test_absent_channel_does_not_starve_the_other(conn, settings):
    for i in range(25):  # more than one LIMIT 20 page of Telegram-only rows
        _queued(conn, settings, i, "telegram")
    _src, matrix_nid = _queued(conn, settings, 90, "matrix")
    conn.commit()
    page = store.unsent_notifications(conn, 20, "matrix")
    assert [n["id"] for n in page] == [matrix_nid]
    assert len(store.unsent_notifications(conn, 20, "telegram")) == 20
    # and the other way round: Matrix rows older than the page do not hide Telegram ones
    for t in ("notifications", "capture_origins", "sources"):
        conn.execute(f"DELETE FROM {t}")  # noqa: S608
    conn.commit()
    for i in range(25):
        _queued(conn, settings, i, "matrix")
    _src, tg_nid = _queued(conn, settings, 90, "telegram")
    conn.commit()
    assert [n["id"] for n in store.unsent_notifications(conn, 20, "telegram")] == [tg_nid]


def test_mark_sent_is_safe_under_concurrency(settings, conn):
    for i in range(15):
        res = ingest(conn, settings, f"https://www.youtube.com/watch?v=zzzzzzzzz{i:02d}", "leon")
        src = store.get_source(conn, res.source_id)
        mo = store.record_origin(conn, src["id"], src["user_id"], "!r:hs", "$e", "matrix")
        to = store.record_origin(conn, src["id"], src["user_id"], "1", "2", "telegram")
        nid = enqueue_notification(conn, src["user_id"], src["id"], "done")
        conn.commit()
        barrier = threading.Barrier(2)

        def deliver(origin, nid=nid, barrier=barrier):
            c = db.connect(settings)
            try:
                barrier.wait()
                store.mark_origin_notified(c, origin["id"], nid)
                store.mark_sent(c, nid)
            finally:
                c.close()

        threads = [threading.Thread(target=deliver, args=(o,)) for o in (mo, to)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        row = conn.execute("SELECT sent_at FROM notifications WHERE id = %s", (nid,)).fetchone()
        conn.commit()
        assert row["sent_at"] is not None, f"round {i}: both delivered but never marked sent"


@pytest.mark.pg_only
def test_migration_0010_is_idempotent_and_widens_the_check(conn):
    sql = (resources.files("reeldex") / "migrations" / "0010_telegram_channel.sql").read_text()
    conn.execute(sql)
    conn.execute(sql)
    conn.commit()
    uid = db.get_or_create_user(conn, "leon")
    sid = new_id()
    conn.execute("INSERT INTO sources (id, user_id, source_key, url, platform) "
                 "VALUES (%s, %s, 'k', 'u', 'youtube')", (sid, uid))  # fmt: skip
    for ch in ("matrix", "telegram"):
        conn.execute(
            "INSERT INTO capture_origins (id, source_id, user_id, channel, room_id, event_id) "
            "VALUES (%s, %s, %s, %s, 'r', 'e')", (new_id(), sid, uid, ch))  # fmt: skip
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO capture_origins (id, source_id, user_id, channel, room_id, event_id) "
            "VALUES (%s, %s, %s, 'signal', 'r', 'e')", (new_id(), sid, uid))  # fmt: skip
    conn.rollback()


def test_telegram_notes_do_not_collide_with_matrix_notes(tbot, mbot, conn):
    matrix_event(mbot, text_event(LEON, YT, "$7"))
    run_update(tbot, update(f"{YT} tg note", mid=7))
    src = conn.execute("SELECT * FROM sources").fetchone()
    assert store.add_note(conn, src, "x", "7", "m", "matrix")
    assert store.add_note(conn, src, "x", "7", "t", "telegram")  # same ids, other channel
    assert not store.add_note(conn, src, "x", "7", "t", "telegram")


# ---- files and voice ----------------------------------------------------------------------


def test_file_over_20mb_is_refused_without_download(tbot, tg, conn):
    video = {"file_id": "BIG", "file_size": 25 * MB, "mime_type": "video/mp4",
             "file_name": "big.mp4"}  # fmt: skip
    run_update(tbot, update(video=video, mid=60))
    assert tg.get_file_calls == [] and tg.downloads == []
    assert "too large" in tg.texts[0] and "20 MB" in tg.texts[0] and "link" in tg.texts[0]
    assert tg.emojis == [REACT_FAILED]
    assert count(conn, "sources") == 0


def test_setting_can_only_tighten_the_20mb_cap(tbot, tg, conn):
    assert tbot.max_bytes == 20 * MB
    tbot.settings = tbot.settings.model_copy(update={"telegram_max_upload_mb": 500})
    assert tbot.max_bytes == 20 * MB
    tbot.settings = tbot.settings.model_copy(update={"telegram_max_upload_mb": 1})
    run_update(tbot, update(video={"file_id": "M", "file_size": 2 * MB, "mime_type": "video/mp4"}))
    assert tg.get_file_calls == [] and "limit 1 MB" in tg.texts[0]


def test_unknown_size_that_telegram_refuses_gets_clear_reply(tbot, tg, conn):
    tg.get_file_error = {
        "ok": False,
        "error_code": 400,
        "description": "Bad Request: file is too big",
    }
    run_update(tbot, update(video={"file_id": "U", "mime_type": "video/mp4"}))
    assert len(tg.get_file_calls) == 1 and tg.downloads == []
    assert "too large" in tg.texts[0] and "link" in tg.texts[0]


def test_video_file_is_downloaded_and_captured(tbot, tg, conn, test_video):
    tg.file_bytes = test_video.read_bytes()
    video = {"file_id": "VID", "file_size": len(tg.file_bytes), "mime_type": "video/mp4",
             "file_name": "clip.mp4"}  # fmt: skip
    run_update(tbot, update(video=video, caption="from the trip", mid=61))
    assert tg.downloads == ["/file/bot" + TOKEN + "/docs/VID.bin"]
    src = conn.execute("SELECT * FROM sources").fetchone()
    assert src["platform"] == "file" and src["meta"]["original_name"] == "clip.mp4"
    o = conn.execute("SELECT * FROM capture_origins").fetchone()
    assert (o["channel"], o["event_id"]) == ("telegram", "61")
    assert conn.execute("SELECT body FROM source_notes").fetchone()["body"] == "from the trip"
    assert not list((tbot.settings.media_dir / "inbox").glob("*.part"))


def test_not_a_video_is_refused(tbot, tg, conn):
    doc = {"file_id": "D", "file_size": 10, "mime_type": "application/pdf", "file_name": "a.pdf"}
    run_update(tbot, update(document=doc))
    assert "not a video or audio" in tg.texts[0] and tg.get_file_calls == []


def test_voice_as_reply_becomes_note(tbot, tg, conn, monkeypatch):
    run_update(tbot, update(YT, mid=1))
    monkeypatch.setattr("reeldex.telegram.core.transcribe_voice", lambda *_a: "buy the thing")
    voice = {"file_id": "V1", "file_size": 3000, "mime_type": "audio/ogg", "duration": 3}
    run_update(tbot, update(voice=voice, mid=2, reply_to_message={"message_id": 1}))
    n = conn.execute("SELECT channel, room_id, event_id, body FROM source_notes").fetchone()
    assert n == {"channel": "telegram", "room_id": str(UID), "event_id": "2",
                 "body": "buy the thing"}  # fmt: skip
    assert tg.emojis[-1] == REACT_NOTE
    assert not list((tbot.settings.media_dir / "inbox").glob("*"))  # audio never kept


def test_voice_without_a_link_is_a_memo(tbot, tg, conn, test_video):
    tg.file_bytes = test_video.read_bytes()
    voice = {"file_id": "V2", "file_size": len(tg.file_bytes), "mime_type": "audio/ogg"}
    run_update(tbot, update(voice=voice, mid=3))
    src = conn.execute("SELECT * FROM sources").fetchone()
    assert src["platform"] == "file" and src["meta"]["original_name"].startswith("Voice memo ")
    assert origins(conn)[0]["channel"] == "telegram"


# ---- polling resilience -------------------------------------------------------------------


def test_poll_loop_survives_429_and_connection_errors(tbot, tg, fake_services):
    bodies, sleeps = [], []
    script = iter([
        httpx.Response(429, json={"ok": False, "error_code": 429, "description": "slow down",
                                  "parameters": {"retry_after": 3}}),
        httpx.ConnectError("unreachable"),
        httpx.ReadTimeout("timeout"),
        httpx.Response(502, text="<html>bad gateway</html>"),
        httpx.Response(200, json={"ok": True, "result": [
            {**update("/status"), "update_id": 7}]}),
        httpx.Response(200, json={"ok": True, "result": []}),
    ])  # fmt: skip

    def getupdates(request):
        bodies.append(json.loads(request.content))
        step = next(script)
        if len(bodies) == 6:
            tbot.stopping = True
        if isinstance(step, Exception):
            raise step
        return step

    async def rec(s):
        sleeps.append(s)

    tbot._sleep = rec
    fake_services.router.post(f"{API}/getUpdates").mock(side_effect=getupdates)
    async def go():
        await asyncio.wait_for(tbot.poll_loop(), 10)
        while tbot._tasks:  # handlers run as tasks; the process would keep running
            await asyncio.gather(*list(tbot._tasks))

    asyncio.run(go())
    assert sleeps == [3.0, 2.0, 4.0, 8.0]  # retry_after honoured, then capped exponential backoff
    assert "offset" not in bodies[0] and bodies[5]["offset"] == 8
    assert bodies[0]["allowed_updates"] == ["message"]
    assert tg.texts == ["No sources yet."]


def test_poll_loop_exits_only_for_a_rejected_token(tbot, fake_services):
    fake_services.router.post(f"{API}/getUpdates").mock(
        return_value=httpx.Response(401, json={"ok": False, "error_code": 401,
                                               "description": "Unauthorized"})
    )  # fmt: skip
    with pytest.raises(SystemExit) as e:
        asyncio.run(tbot.poll_loop())
    assert e.value.code == 1


def test_bad_update_does_not_kill_the_loop(tbot, tg, fake_services, monkeypatch):
    calls = []

    def getupdates(request):
        calls.append(1)
        tbot.stopping = len(calls) == 2
        if len(calls) == 1:
            bad = update(YT, uupdate=1)
            bad["message"]["message_id"] = None  # malformed
            return httpx.Response(200, json={"ok": True, "result": [bad, "junk", {"update_id": 2}]})
        return httpx.Response(200, json={"ok": True, "result": []})

    fake_services.router.post(f"{API}/getUpdates").mock(side_effect=getupdates)
    asyncio.run(asyncio.wait_for(tbot.poll_loop(), 10))
    assert len(calls) == 2


# ---- token never leaks --------------------------------------------------------------------


def test_token_never_reaches_logs_or_exceptions(tbot, tg, fake_services, caplog):
    caplog.set_level(logging.DEBUG)
    router = fake_services.router
    api = tbot.api
    router.post(f"{API}/getMe").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"username": "b"}})
    )
    assert asyncio.run(api.call("getMe"))["username"] == "b"  # success path (httpx logs INFO)
    assert any("HTTP Request" in r.getMessage() for r in caplog.records)  # logging is active

    seen: list[str] = []

    def fail(coro):
        with pytest.raises(TelegramError) as e:
            asyncio.run(coro)
        seen.append(str(e.value))
        seen.append(repr(e.value))
        assert e.value.__cause__ is None
        assert e.value.__context__ is None or e.value.__suppress_context__

    router.post(f"{API}/getUpdates").mock(
        side_effect=httpx.ConnectError(f"cannot reach https://api.telegram.org/bot{TOKEN}/x")
    )
    fail(api.call("getUpdates"))
    router.post(f"{API}/getUpdates").mock(
        return_value=httpx.Response(502, text=f"bad gateway for /bot{TOKEN}/getUpdates")
    )
    fail(api.call("getUpdates"))
    router.post(f"{API}/getUpdates").mock(
        return_value=httpx.Response(
            401, json={"ok": False, "error_code": 401, "description": f"bad token {TOKEN}"}
        )
    )
    fail(api.call("getUpdates"))
    router.get(url__startswith=f"{FILES}/").mock(side_effect=httpx.ReadError(f"x {TOKEN}"))
    fail(api.download("a/b.bin", tbot.settings.media_dir / "dl", 1000))

    # the bot's own loops log failures too
    router.post(f"{API}/getUpdates").mock(side_effect=httpx.ConnectError(f"boom {TOKEN}"))
    router.post(f"{API}/sendMessage").mock(side_effect=httpx.ConnectError(f"boom {TOKEN}"))
    polls = []

    async def stop_after_two(_s):
        polls.append(1)
        tbot.stopping = len(polls) >= 2

    tbot._sleep = stop_after_two
    asyncio.run(tbot.poll_loop())
    run_update(tbot, update("/help"))  # reply fails: logged, swallowed
    run_update(tbot, update(YT))  # reaction + capture while Telegram is down

    assert TOKEN not in caplog.text
    for r in caplog.records:
        assert TOKEN not in r.getMessage() and TOKEN not in (r.exc_text or "")
    assert not any(TOKEN in s for s in seen)
    assert any("***" in s for s in seen)  # scrubbed, not just dropped
    assert "bot" + TOKEN not in repr(api) and TOKEN not in repr(api)


# ---- cli ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("users", "token", "needle"),
    [
        ("@leon=leon", True, "bad telegram allowlist item"),
        (f"{UID}=leon", False, "no Telegram bot token"),
    ],
)
def test_cli_refuses_to_start_unconfigured(monkeypatch, tmp_path, capsys, users, token, needle):
    s = Settings(_env_file=None, secrets_dir=tmp_path, telegram_allowed_users=users)
    if token:
        (tmp_path / "telegram_bot_token").write_text(TOKEN + "\n")
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["telegram"]) == 2
    err = capsys.readouterr().err
    assert needle in err and TOKEN not in err


def test_token_file_default_and_override(tmp_path):
    s = Settings(_env_file=None, secrets_dir=tmp_path)
    assert s.telegram_token() == ""
    (tmp_path / "telegram_bot_token").write_text(f" {TOKEN}\n")
    assert s.telegram_token() == TOKEN
    other = tmp_path / "other"
    other.write_text("abc:def")
    assert s.model_copy(update={"telegram_bot_token_file": other}).telegram_token() == "abc:def"
