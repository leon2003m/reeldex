"""The Telegram bot: allowlisted capture over getUpdates long polling, reactions, replies and
outbox delivery for origins of the `telegram` channel.

Storage mapping: room_id = str(chat_id), event_id = str(message_id), channel = 'telegram'.
Everything external fails soft: a Telegram outage only delays this process's own deliveries.
"""

import asyncio
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path

from .. import accounts, db
from ..bot import format as fmt
from ..bot import store
from ..bot.common import (
    check_upload,
    final_reaction,
    ingest_blocking,
    pick_burst,
    pick_last,
    transcribe_voice,
)
from ..bot.format import (
    CLAUDE_MAX,
    NOTE_MAX,
    claude_count,
    extract_urls,
    format_claude,
    format_done,
    format_duplicate,
    format_failed,
    format_status,
    note_from_text,
    numbered_entries,
    parse_command,
    parse_remove,
)
from ..config import Settings
from ..outbox import sweep_interval
from ..removal import remove_entries
from ..urls import ResolveError
from .api import FileTooLarge, TelegramApi, TelegramError

log = logging.getLogger("reeldex.telegram")

CHANNEL = "telegram"
MAX_MESSAGE = 4096  # Telegram's limit, counted in UTF-16 code units
BOT_API_MAX_DOWNLOAD = 20 * 2**20  # getFile refuses anything larger

# setMessageReaction only accepts a fixed emoji set; these are in it.
REACT_PENDING = "👀"
REACT_DONE = "👍"
REACT_FAILED = "👎"
REACT_NOTE = "✍"
FINAL_REACTION = {fmt.REACT_DONE: REACT_DONE, fmt.REACT_FAILED: REACT_FAILED}

HELP_TEXT = (
    "reeldex: send me a TikTok, Instagram Reel or YouTube link (or a video or audio file) and "
    "I will process it.\nI react with 👀 while working, then 👍 or 👎, and reply with the "
    "result.\nNotes: add text to the link message, reply to it, or send a short follow-up "
    "message right after it (within a few minutes); I keep it with the video as your 📝 note "
    "and mark it with ✍."
    "\nVoice messages work too: sent as a reply to a link or right after it, one becomes your "
    "note (transcribed); otherwise it is saved as its own memo."
    "\nFiles: Telegram only lets bots download files up to 20 MB; for bigger videos send the "
    "link instead."
    "\nEvery saved video has a short ref (🔖 rx-xxxxxx)."
    "\nRemove entries: reply to my result message with `weg 2 4` (numbers as listed there)."
    "\nCommands: /status (your last 5 sources), /claude (a line to paste into Claude: reply to a "
    "link message for that video, `/claude 3` for your last 3, plain /claude for your latest "
    "batch), /help."
)
FILE_KINDS = ("audio", "video", "video_note", "document")


def _u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _cut(line: str, limit: int) -> int:
    """Length (in characters) of the longest prefix of `line` within `limit` UTF-16 units."""
    n = 0
    for i, ch in enumerate(line):
        n += 2 if ord(ch) > 0xFFFF else 1
        if n > limit:
            return i
    return len(line)


def split_message(text: str, limit: int = MAX_MESSAGE) -> list[str]:
    """Split on line boundaries into parts of at most `limit` UTF-16 units (a single line that
    is longer is cut hard). Parts that are only whitespace are dropped."""
    parts: list[str] = []
    cur: list[str] = []
    size = 0
    for line in text.split("\n"):
        while _u16(line) > limit:
            if cur:
                parts.append("\n".join(cur))
                cur, size = [], 0
            k = _cut(line, limit)
            parts.append(line[:k])
            line = line[k:]
        add = _u16(line) + (1 if cur else 0)
        if cur and size + add > limit:
            parts.append("\n".join(cur))
            cur, size, add = [], 0, _u16(line)
        cur.append(line)
        size += add
    if cur:
        parts.append("\n".join(cur))
    return [p for p in parts if p.strip()]


def command_text(text: str) -> str:
    """Text as the command parsers should see it: `/status@MyBot` -> `/status`, `/start` and
    `/start <payload>` -> `/help`."""
    t = re.sub(r"^(/\w+)@\w+", r"\1", (text or "").strip())
    return "/help" if re.fullmatch(r"/start(?:\s.*)?", t, re.I | re.S) else t


def is_forwarded(msg: dict) -> bool:
    """Someone else's words passed on: its links are captured, but its text is never an owner
    note and never a command."""
    return any(msg.get(k) for k in ("forward_origin", "forward_date", "forward_from",
                                    "forward_from_chat", "forward_sender_name"))  # fmt: skip


def message_text(msg: dict) -> str:
    """Text or caption, plus the targets of hidden `text_link` entities (a link behind words)."""
    text = msg.get("text") or msg.get("caption") or ""
    ents = msg.get("entities") or msg.get("caption_entities") or []
    hidden = [e["url"] for e in ents if isinstance(e, dict) and e.get("type") == "text_link"
              and isinstance(e.get("url"), str)]  # fmt: skip
    return " ".join([text, *hidden]) if hidden else text


def attachment_of(msg: dict) -> tuple[str, dict] | None:
    for kind in FILE_KINDS:
        obj = msg.get(kind)
        if isinstance(obj, dict) and obj.get("file_id"):
            return kind, obj
    return None


class TelegramBot:
    def __init__(self, api: TelegramApi, settings: Settings):
        self.api = api
        self.settings = settings
        self.wake = asyncio.Event()  # set by LISTEN / on startup to trigger an outbox flush
        self.stopping = False  # lets tests end poll_loop
        self._flush_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        # per-chat FIFO lock: a follow-up note waits until the link message before it has
        # recorded its origin
        self._locks: dict[int, asyncio.Lock] = {}
        self._sleep = asyncio.sleep  # replaced in tests

    # ---- plumbing -------------------------------------------------------------------------

    @property
    def max_bytes(self) -> int:
        return min(self.settings.telegram_max_upload_mb * 2**20, BOT_API_MAX_DOWNLOAD)

    async def _db(self, fn, *args):
        def call():
            conn = db.connect(self.settings)
            try:
                return fn(conn, *args)
            finally:
                conn.close()

        return await asyncio.to_thread(call)

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _safe(self, coro, what: str) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001 - a bad update must never take the bot down
            log.exception("error while handling %s", what)

    # ---- telegram sending -----------------------------------------------------------------

    async def _call(self, method: str, params: dict) -> object:
        """A Bot API call that waits out rate limits (429 retry_after) a few times."""
        for attempt in range(3):
            try:
                return await self.api.call(method, params)
            except TelegramError as e:
                if e.status != 429 or attempt == 2:
                    raise
                await self._sleep(min(e.retry_after or 1.0, 60.0))
        raise AssertionError("unreachable")

    async def reply(self, chat_id: int, to_message_id: int | None, text: str) -> list[int]:
        """Send `text` as plain text (no parse_mode: captions cannot inject markup, no link
        previews), split below Telegram's size limit. Returns the ids of the sent parts."""
        ids: list[int] = []
        for part in split_message(text):
            params: dict = {"chat_id": chat_id, "text": part,
                            "link_preview_options": {"is_disabled": True}}  # fmt: skip
            if to_message_id:
                params["reply_parameters"] = {"message_id": to_message_id,
                                              "allow_sending_without_reply": True}  # fmt: skip
            sent = await self._call("sendMessage", params)
            ids.append(sent["message_id"])
        return ids

    async def _say(self, chat_id: int, to_message_id: int | None, text: str) -> None:
        """Interactive reply: a failure is logged, the capture itself is not affected."""
        try:
            await self.reply(chat_id, to_message_id, text)
        except TelegramError as e:
            log.warning("reply failed: %s", e)

    async def react(self, chat_id: int, message_id: int, emoji: str) -> bool:
        """Set the bot's reaction (replaces its previous one). Failures are only logged."""
        try:
            await self.api.call(
                "setMessageReaction",
                {"chat_id": chat_id, "message_id": message_id,
                 "reaction": [{"type": "emoji", "emoji": emoji}]},
            )  # fmt: skip
            return True
        except TelegramError as e:
            log.warning("reaction %s failed: %s", emoji, e)
            return False

    async def settle_reaction(self, origin: dict) -> None:
        """Replace 👀 by 👍/👎 once every source of the original message is terminal."""
        sibs = await self._db(store.siblings, origin["room_id"], origin["event_id"], CHANNEL)
        final = final_reaction(sibs)
        key = FINAL_REACTION.get(final) if final else None
        if key is None or any(s["reaction_key"] == key for s in sibs):
            return
        if await self.react(int(origin["room_id"]), int(origin["event_id"]), key):
            for s in sibs:
                if s["reaction_key"]:
                    await self._db(store.set_reaction, s["id"], None, None)
            await self._db(store.set_reaction, origin["id"], None, key)

    # ---- incoming updates -----------------------------------------------------------------

    async def on_update(self, update: dict) -> None:
        msg = update.get("message") if isinstance(update, dict) else None
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        if chat.get("type") != "private":
            log.info("ignoring message in a non-private chat (type %s)", chat.get("type"))
            return
        uid = sender.get("id")
        # identity is the numeric user id, never the (changeable) username
        user = None
        if type(uid) is int and not sender.get("is_bot") and chat.get("id") == uid:
            try:
                user = await self._db(accounts.active_name, accounts.TELEGRAM, str(uid))
            except Exception:  # noqa: BLE001  (a database outage lets nobody in)
                log.exception("account lookup failed; ignoring the message")
        if user is None:
            log.info("ignoring message from unlinked or disabled telegram user id %s", uid)
            return
        self._spawn(self._safe(self.handle_message(msg, user), "message"))

    async def handle_message(self, msg: dict, user: str) -> None:
        lock = self._locks.setdefault(msg["chat"]["id"], asyncio.Lock())
        async with lock:
            if isinstance(msg.get("voice"), dict):
                await self._handle_voice(msg, user)
            elif attachment_of(msg):
                await self._handle_file(msg, user)
            else:
                await self._handle_text(msg, user)

    # ---- handlers -------------------------------------------------------------------------

    async def _handle_text(self, msg: dict, user: str) -> None:
        chat_id, mid = msg["chat"]["id"], msg["message_id"]
        body = message_text(msg)
        forwarded = is_forwarded(msg)
        cmd_text = "" if forwarded else command_text(msg.get("text") or "")
        cmd = parse_command(cmd_text)
        if cmd == "help":
            await self._say(chat_id, mid, HELP_TEXT)
            return
        if cmd == "status":
            rows = await self._db(store.recent_sources, user, 5)
            await self._say(chat_id, mid, format_status(rows))
            return
        if cmd == "claude":
            await self._handle_claude(msg, user, cmd_text)
            return
        nums = parse_remove(cmd_text)
        if nums:
            await self._handle_remove(msg, user, nums)
            return
        urls = extract_urls(body)
        if not urls:
            if not forwarded:
                await self._handle_note(msg, user, body)
            return
        note = "" if forwarded else note_from_text(body)
        ack = await self.react(chat_id, mid, REACT_PENDING)
        captured = 0
        for url in urls:
            try:
                res = await asyncio.to_thread(ingest_blocking, self.settings, url, user)
            except ResolveError as e:
                await self._say(chat_id, mid, f"Cannot process {url[:100]}: {e}")
                continue
            except Exception:  # noqa: BLE001
                log.exception("ingest failed for %s", url)
                await self._say(chat_id, mid, "Internal error while queueing that.")
                continue
            ack = await self._capture(chat_id, mid, res, ack, note)
            captured += 1
        if ack and not captured:  # nothing usable in the message
            await self.react(chat_id, mid, REACT_FAILED)

    async def _origins_for_reply(self, room: str, reply_to: int, user: str) -> list[dict]:
        """Origins of the message replied to; for a reply to one of my result messages, the
        source that result was about."""
        origins = await self._db(store.origins_for_event, room, str(reply_to), CHANNEL, user)
        if not origins:
            mapping = await self._db(store.reply_map_for_event, room, str(reply_to), user)
            if mapping:
                origins = [{"source_id": mapping["source_id"]}]
        return origins

    async def _handle_claude(self, msg: dict, user: str, cmd_text: str) -> None:
        """Reply with a `reeldex rx-... rx-...` line to paste into Claude."""
        chat_id, mid, room = msg["chat"]["id"], msg["message_id"], str(msg["chat"]["id"])
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if reply_to:
            origins = await self._origins_for_reply(room, reply_to, user)
            sources = []
            for sid in dict.fromkeys(o["source_id"] for o in origins):
                src = await self._db(store.get_source, sid)
                if src is not None:
                    sources.append(src)
            what, sources = "that message", sources[:CLAUDE_MAX]
        else:
            rows = await self._db(store.recent_capture_rows, user, room, 500, CHANNEL)
            n = claude_count(cmd_text)
            if n is not None:
                sources = pick_last(rows, n)
                what = f"your last {n}"
            else:
                sources = pick_burst(rows, self.settings.matrix_note_window_s)
                what = "your latest batch"
        await self._say(chat_id, mid, format_claude(sources, what))

    async def _handle_remove(self, msg: dict, user: str, nums: list[int]) -> None:
        """`weg 2 4`: delete entries by the numbering of one of my result replies (the reply
        target, else the latest reply for the user's last link message within the follow-up
        window). Numbers are only ever resolved through the stored mapping."""
        chat_id, mid, room = msg["chat"]["id"], msg["message_id"], str(msg["chat"]["id"])
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if reply_to:
            mapping = await self._db(store.reply_map_for_event, room, str(reply_to), user)
        else:
            window = self.settings.matrix_note_window_s
            origins = await self._db(store.last_link_origins, user, room, window, CHANNEL)
            sids = list(dict.fromkeys(o["source_id"] for o in origins))
            mapping = (await self._db(store.latest_reply_map, room, sids, user)
                       if sids else None)  # fmt: skip
        if mapping is None:
            await self._say(chat_id, mid,
                            "Nothing to remove here: reply to my result message "
                            "(the one with the numbered entries) with `weg 2 4`.")  # fmt: skip
            return
        ids = mapping["entry_ids"]
        bad = [n for n in nums if not 1 <= n <= len(ids)]
        chosen = [uuid.UUID(ids[n - 1]) for n in nums if 1 <= n <= len(ids)]
        titles = (await self._db(self._remove, mapping["user_id"], chosen)) if chosen else []
        parts = []
        if titles:
            parts.append("🗑 Entfernt: " + ", ".join(titles))
        if len(titles) < len(chosen):
            parts.append("Schon entfernt oder nicht gefunden: "
                         f"{len(chosen) - len(titles)}")  # fmt: skip
        if bad:
            parts.append(f"Ungültige Nummer: {', '.join(map(str, bad))} (1-{len(ids)})")
        await self._say(chat_id, mid, "\n".join(parts))

    def _remove(self, conn, user_id, entry_ids) -> list[str]:
        return remove_entries(conn, self.settings, user_id, entry_ids)

    async def _handle_note(self, msg: dict, user: str, body: str) -> None:
        """A text without link: a reply to a captured message, or a follow-up within the window."""
        room = str(msg["chat"]["id"])
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if reply_to:
            origins = await self._origins_for_reply(room, reply_to, user)
        else:
            window = self.settings.matrix_note_window_s
            origins = await self._db(store.last_link_origins, user, room, window, CHANNEL)
        text = body.strip()[:NOTE_MAX]
        if not origins or not any(ch.isalnum() for ch in text):
            return
        await self._attach_note(msg["chat"]["id"], msg["message_id"], origins, text)

    async def _attach_note(
        self, chat_id: int, message_id: int, origins: list[dict], text: str
    ) -> None:
        added = False
        for sid in dict.fromkeys(o["source_id"] for o in origins):
            source = await self._db(store.get_source, sid)
            if source is not None:
                added |= await self._db(store.add_note, source, str(chat_id), str(message_id),
                                        text, CHANNEL)  # fmt: skip
        if added:
            log.info("note captured for %d source(s) in chat %s", len(origins), chat_id)
            await self.react(chat_id, message_id, REACT_NOTE)

    async def _handle_voice(self, msg: dict, user: str) -> None:
        """A voice message: the owner note of a captured message (reply, or within the
        follow-up window like a text note), otherwise its own capture."""
        room = str(msg["chat"]["id"])
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if reply_to:
            origins = await self._origins_for_reply(room, reply_to, user)
        else:
            window = self.settings.matrix_note_window_s
            origins = await self._db(store.last_link_origins, user, room, window, CHANNEL)
        if origins and not is_forwarded(msg):
            await self._voice_note(msg, origins)
        else:
            await self._handle_file(msg, user, voice=True)

    def _file_refusal(
        self, name: str, mime: str | None, size: int | None
    ) -> tuple[str | None, str]:
        err, ext = check_upload(name, mime, size, self.max_bytes)
        if err and "too large" in err:
            err += ("; Telegram bots cannot download files over "
                    f"{BOT_API_MAX_DOWNLOAD // 2**20} MB, send a link instead")  # fmt: skip
        return err, ext

    async def _voice_note(self, msg: dict, origins: list[dict]) -> None:
        chat_id, mid = msg["chat"]["id"], msg["message_id"]
        obj = msg["voice"]
        err, ext = self._file_refusal("", obj.get("mime_type") or "audio/ogg", obj.get("file_size"))
        if err:
            await self._say(chat_id, mid, f"Cannot process voice message: {err}")
            await self.react(chat_id, mid, REACT_FAILED)
            return
        inbox = self.settings.media_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        stem = uuid.uuid4().hex
        part, final, wav = inbox / f"{stem}.part", inbox / f"{stem}{ext}", inbox / f"{stem}.wav"
        try:
            await self._download(obj["file_id"], part, final)
            text = await asyncio.to_thread(transcribe_voice, self.settings, final, wav)
        except Exception as e:  # noqa: BLE001
            log.warning("voice note transcription failed: %s", e)
            reason = ("Could not transcribe that voice message."
                      if not isinstance(e, FileTooLarge) and "too big" not in str(e).lower()
                      else "Cannot process voice message: file too large for a Telegram bot "
                           "download (20 MB); send a link instead.")  # fmt: skip
            await self._say(chat_id, mid, reason)
            await self.react(chat_id, mid, REACT_FAILED)
            return
        finally:  # the audio is never kept
            for f in (part, final, wav):
                f.unlink(missing_ok=True)
        text = text[:NOTE_MAX]
        if not any(ch.isalnum() for ch in text):
            await self._say(chat_id, mid, "No speech recognised in that message.")
            await self.react(chat_id, mid, REACT_FAILED)
            return
        await self._attach_note(chat_id, mid, origins, text)

    async def _download(self, file_id: str, part: Path, final: Path) -> None:
        info = await self.api.call("getFile", {"file_id": file_id})
        file_path = (info or {}).get("file_path")
        if not file_path:
            raise TelegramError("getFile: no file_path")
        await self.api.download(file_path, part, self.max_bytes)
        part.replace(final)

    async def _handle_file(self, msg: dict, user: str, voice: bool = False) -> None:
        chat_id, mid = msg["chat"]["id"], msg["message_id"]
        kind, obj = ("voice", msg["voice"]) if voice else attachment_of(msg)
        name = obj.get("file_name") or obj.get("title") or ""
        mime = obj.get("mime_type") or {"voice": "audio/ogg", "video_note": "video/mp4"}.get(kind)
        err, ext = self._file_refusal(name, mime, obj.get("file_size"))
        if err:
            await self._say(chat_id, mid, f"Cannot process file: {err}")
            await self.react(chat_id, mid, REACT_FAILED)
            return
        # a voice message has no real filename: the title becomes "Voice memo <local time>"
        if voice:
            name = f"Voice memo {datetime.now().astimezone():%Y-%m-%d %H:%M}{ext}"
        ack = await self.react(chat_id, mid, REACT_PENDING)
        inbox = self.settings.media_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        stem = uuid.uuid4().hex
        part, final = inbox / f"{stem}.part", inbox / f"{stem}{ext}"
        caption_note = "" if is_forwarded(msg) else note_from_text(msg.get("caption") or "")
        try:
            await self._download(obj["file_id"], part, final)
            res = await asyncio.to_thread(ingest_blocking, self.settings, str(final), user,
                                          name or None)  # fmt: skip
        except Exception as e:  # noqa: BLE001
            log.warning("file capture failed: %s", e)
            final.unlink(missing_ok=True)
            too_big = isinstance(e, FileTooLarge) or "too big" in str(e).lower()
            await self._say(chat_id, mid,
                            "Cannot process file: too large for a Telegram bot download (20 MB); "
                            "send a link instead." if too_big
                            else "Could not process that file.")  # fmt: skip
            await self.react(chat_id, mid, REACT_FAILED)
            return
        finally:
            part.unlink(missing_ok=True)
        if not res.created:
            final.unlink(missing_ok=True)  # duplicate content: keep the existing copy
        await self._capture(chat_id, mid, res, ack, caption_note)

    async def _capture(
        self, chat_id: int, message_id: int, res, ack: bool, note: str = ""
    ) -> bool:
        """Record the origin; reply for duplicates. Returns whether the pending reaction is
        still unused."""
        room, event = str(chat_id), str(message_id)
        source = await self._db(store.get_source, res.source_id)
        known = await self._db(store.origins_for_event, room, event, CHANNEL)
        redelivered = any(o["source_id"] == res.source_id for o in known)
        origin = await self._db(store.record_origin, res.source_id, source["user_id"], room,
                                event, CHANNEL)  # fmt: skip
        if note:
            await self._db(store.add_note, source, room, event, note, CHANNEL)
        if ack:
            await self._db(store.set_reaction, origin["id"], None, REACT_PENDING)
            ack = False
        if not res.created and not redelivered:
            base = self.settings.public_base_url
            await self._say(chat_id, message_id, format_duplicate(source, base))
        if source["status"] in ("done", "failed"):
            await self.settle_reaction(origin)
            if res.created:  # raced with a very fast worker: the outbox row may be sent already
                await self._deliver_origin(origin, source, source["status"])
        return ack

    # ---- outbox delivery ------------------------------------------------------------------

    async def _deliver_origin(self, origin: dict, source: dict, kind: str) -> None:
        entries: list[dict] = []
        if kind == "done":
            entries = await self._db(store.entries_for_source, source["id"])
            notes = await self._db(store.notes_for_source, source["id"])
            body = format_done(source, entries, notes)
        else:
            body = format_failed(source)
        await self.settle_reaction(origin)
        ids = await self.reply(int(origin["room_id"]), int(origin["event_id"]), body)
        if kind == "done" and entries:
            entry_ids = [e["id"] for e in numbered_entries(entries)]
            for mid in ids:  # `weg` must work whichever part of a split result is replied to
                await self._db(store.save_reply_map, origin["room_id"], str(mid),
                               source["user_id"], source["id"], entry_ids)  # fmt: skip

    async def deliver(self, n: dict) -> bool:
        """Deliver notification `n` to this channel's origins of its source."""
        source = await self._db(store.get_source, n["source_id"])
        ok = True
        if source is not None:
            for o in await self._db(store.origins_for_source, source["id"], CHANNEL):
                if o["notified_notification_id"] == n["id"]:
                    continue  # already delivered before a restart
                try:
                    await self._deliver_origin(o, source, n["kind"])
                    await self._db(store.mark_origin_notified, o["id"], n["id"])
                except TelegramError as e:
                    if e.status in (400, 403):  # blocked / chat gone: retrying cannot help
                        log.warning("giving up on notification %s to chat %s: %s",
                                    n["id"], o["room_id"], e)  # fmt: skip
                        await self._db(store.mark_origin_notified, o["id"], n["id"])
                    else:
                        log.warning("delivering notification %s to chat %s failed: %s",
                                    n["id"], o["room_id"], e)  # fmt: skip
                        ok = False
                except Exception:  # noqa: BLE001
                    log.exception("delivering notification %s to chat %s failed", n["id"],
                                  o["room_id"])  # fmt: skip
                    ok = False
        if ok:
            await self._db(store.mark_sent, n["id"])
        return ok

    async def flush_outbox(self) -> int:
        """Deliver all unsent notifications of this channel. Safe to call repeatedly."""
        sent = 0
        async with self._flush_lock:
            for n in await self._db(store.unsent_notifications, 20, CHANNEL):
                sent += await self.deliver(n)
        return sent

    async def outbox_loop(self) -> None:
        while True:
            try:
                delay = sweep_interval(self.settings, self.settings.telegram_sweep_s)
                await asyncio.wait_for(self.wake.wait(), delay)
            except TimeoutError:
                pass
            self.wake.clear()
            await self._safe(self.flush_outbox(), "outbox flush")

    async def listen_loop(self) -> None:
        """LISTEN reeldex_outbox; reconnects on error. The sweep covers anything missed."""
        from ..outbox import CHANNEL as NOTIFY_CHANNEL

        if db.is_sqlite_url(self.settings.database_url):
            return  # no LISTEN/NOTIFY: the (short) sweep delivers
        import psycopg

        while True:
            try:
                conn = await psycopg.AsyncConnection.connect(
                    self.settings.database_url, autocommit=True
                )
                async with conn:
                    await conn.execute(f"LISTEN {NOTIFY_CHANNEL}")
                    async for _ in conn.notifies():
                        self.wake.set()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("outbox listener lost (%s); retrying", e)
                await asyncio.sleep(5)

    # ---- main loop ------------------------------------------------------------------------

    async def _failure_wait(self, e: TelegramError, delay: float) -> float:
        """Log a failed poll and sleep: `retry_after` on 429, capped exponential otherwise.
        Returns the next backoff delay. Exits only for a rejected token."""
        if e.status == 401:
            log.critical("telegram rejected the bot token; fix it and restart")
            raise SystemExit(1)
        if e.status == 409:
            log.error("telegram: %s (is a webhook set, or another instance polling?)", e)
        else:
            log.warning("telegram poll failed (%s); retrying", e)
        wait = min(e.retry_after, 300.0) if e.status == 429 and e.retry_after else delay
        await self._sleep(wait)
        return min(delay * 2, 60.0)

    async def poll_loop(self) -> None:
        """getUpdates long polling. The offset lives in memory only: after a restart Telegram
        redelivers unconfirmed updates, which is harmless (origins and notes are idempotent)."""
        offset: int | None = None
        delay = 1.0
        timeout = self.settings.telegram_poll_timeout_s
        while not self.stopping:
            params: dict = {"timeout": timeout, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            try:
                updates = await self.api.call("getUpdates", params, timeout=timeout + 15)
                if not isinstance(updates, list):
                    raise TelegramError("getUpdates: unexpected result")
            except TelegramError as e:
                delay = await self._failure_wait(e, delay)
                continue
            delay = 1.0
            for u in updates:
                if isinstance(u, dict) and isinstance(u.get("update_id"), int):
                    offset = max(offset or 0, u["update_id"] + 1)
                    await self._safe(self.on_update(u), "update")

    async def run(self) -> None:
        delay = 1.0
        while True:  # identity check; retried while Telegram is unreachable
            try:
                me = await self.api.call("getMe")
                break
            except TelegramError as e:
                delay = await self._failure_wait(e, delay)
        log.info("telegram bot @%s starting", me.get("username"))
        self.wake.set()
        bg = [asyncio.create_task(self.outbox_loop()), asyncio.create_task(self.listen_loop())]
        try:
            await self.poll_loop()
        finally:
            for t in bg:
                t.cancel()
