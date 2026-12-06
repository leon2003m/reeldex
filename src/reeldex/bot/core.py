"""The Matrix bot: allowlisted capture (URLs, video files), reactions, replies, outbox delivery.

Gotchas from the dev/matrix spike that are kept on purpose:
- sync_forever() uploads device keys (plain sync() does not).
- nio does not query/claim keys by itself: keys_query/keys_claim/share_group_session run
  before every send in an encrypted room, otherwise the user's devices never get the megolm key.
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime
from pathlib import Path

from nio import (
    AsyncClient,
    ForwardedRoomKeyEvent,
    InviteMemberEvent,
    MegolmEvent,
    RoomEncryptedAudio,
    RoomEncryptedFile,
    RoomEncryptedMedia,
    RoomEncryptedVideo,
    RoomKeyEvent,
    RoomMessageAudio,
    RoomMessageFile,
    RoomMessageText,
    RoomMessageVideo,
    RoomSendResponse,
    SyncError,
    SyncResponse,
)
from nio.crypto import decrypt_attachment

from .. import accounts, db
from ..config import Settings
from ..outbox import sweep_interval
from ..removal import remove_entries
from ..urls import ResolveError
from . import store
from .common import (
    check_upload,
    final_reaction,
    ingest_blocking,
    pick_burst,
    pick_last,
    transcribe_voice,
)
from .format import (
    CLAUDE_MAX,
    HELP_TEXT,
    NOTE_MAX,
    REACT_FAILED,
    REACT_NOTE,
    REACT_PENDING,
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
    strip_reply_fallback,
)

log = logging.getLogger("reeldex.bot")

MAX_DELIVERY_ATTEMPTS = 5  # failed deliveries to one room before the outbox gives up on it

FILE_EVENTS = (RoomMessageFile, RoomMessageVideo, RoomEncryptedFile, RoomEncryptedVideo,
               RoomMessageAudio, RoomEncryptedAudio)  # fmt: skip
AUDIO_EVENTS = (RoomMessageAudio, RoomEncryptedAudio)
VOICE_KEYS = ("org.matrix.msc3245.voice", "m.voice")
PENDING_TTL_S = 600
PENDING_MAX = 100


def is_voice(ev) -> bool:
    """An m.audio event flagged as a voice message (MSC3245) by the sending client."""
    if not isinstance(ev, AUDIO_EVENTS):
        return False
    content = (getattr(ev, "source", None) or {}).get("content") or {}
    return any(k in content for k in VOICE_KEYS)


def _is_edit(ev) -> bool:
    content = (getattr(ev, "source", None) or {}).get("content") or {}
    return (content.get("m.relates_to") or {}).get("rel_type") == "m.replace"


class Bot:
    def __init__(self, client: AsyncClient, settings: Settings):
        self.client = client
        self.settings = settings
        self.started = False
        self.wake = asyncio.Event()  # set by LISTEN / on startup to trigger an outbox flush
        self._send_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._pending: dict[str, tuple[object, MegolmEvent, float]] = {}
        # Text events are dispatched as concurrent tasks. A per-room FIFO lock (asyncio.Lock is
        # fair and tasks start in event order) makes a follow-up note wait until the link
        # message before it has recorded its origin.
        self._room_locks: dict[str, asyncio.Lock] = {}

    # ---- plumbing -------------------------------------------------------------------------

    async def _db(self, fn, *args):
        def call():
            conn = db.connect(self.settings)
            try:
                return fn(conn, *args)
            finally:
                conn.close()

        return await asyncio.to_thread(call)

    async def _account(self, mxid: str) -> str | None:
        """The user name a Matrix ID is linked to; None when unknown, disabled or the lookup
        fails (a database outage must not let anybody in, nor crash the sync loop)."""
        try:
            return await self._db(accounts.active_name, accounts.MATRIX, mxid)
        except Exception:  # noqa: BLE001
            log.exception("account lookup failed; ignoring the event")
            return None

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _safe(self, coro, what: str) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001 - a bad event must never take the bot down
            log.exception("error while handling %s", what)

    def register_callbacks(self) -> None:
        c = self.client
        c.add_event_callback(self.on_invite, InviteMemberEvent)
        c.add_event_callback(self.on_event, (RoomMessageText, *FILE_EVENTS))
        c.add_event_callback(self.on_undecryptable, MegolmEvent)
        c.add_to_device_callback(self.on_room_key, (RoomKeyEvent, ForwardedRoomKeyEvent))
        c.add_response_callback(self.on_sync_error, SyncError)

    async def on_sync_error(self, resp: SyncError) -> None:
        if getattr(resp, "status_code", None) == "M_UNKNOWN_TOKEN":
            log.critical("access token rejected by the homeserver; log in again and restart")
            raise SystemExit(1)

    # ---- matrix sending -------------------------------------------------------------------

    async def _ensure_keys(self, room_id: str) -> None:
        room = self.client.rooms.get(room_id)
        if room is None or not room.encrypted:
            return
        c = self.client
        if c.should_query_keys:
            await c.keys_query()
        if c.should_claim_keys:
            await c.keys_claim(c.get_users_for_key_claiming())
        await c.share_group_session(room_id, ignore_unverified_devices=True)

    async def _send(self, room_id: str, msg_type: str, content: dict) -> str | None:
        async with self._send_lock:
            await self._ensure_keys(room_id)
            resp = await self.client.room_send(
                room_id, msg_type, content, ignore_unverified_devices=True
            )
        if isinstance(resp, RoomSendResponse):
            return resp.event_id
        log.warning("send to %s failed: %s", room_id, getattr(resp, "message", resp))
        return None

    async def reply(self, room_id: str, to_event_id: str | None, body: str) -> str | None:
        content = {"msgtype": "m.text", "body": body}
        if to_event_id:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": to_event_id}}
        return await self._send(room_id, "m.room.message", content)

    async def react(self, room_id: str, event_id: str, key: str) -> str | None:
        rel = {"rel_type": "m.annotation", "event_id": event_id, "key": key}
        return await self._send(room_id, "m.reaction", {"m.relates_to": rel})

    async def redact(self, room_id: str, event_id: str) -> None:
        try:
            await self.client.room_redact(room_id, event_id, reason="status changed")
        except Exception as e:  # noqa: BLE001
            log.warning("redact failed: %s", e)

    # ---- reaction state -------------------------------------------------------------------

    async def settle_reaction(self, origin: dict) -> None:
        """Swap ⏳ for ✅/❌ once every source of the original message is terminal."""
        sibs = await self._db(store.siblings, origin["room_id"], origin["event_id"])
        key = final_reaction(sibs)
        if key is None or any(s["reaction_key"] == key for s in sibs):
            return
        for s in sibs:
            if s["reaction_event_id"]:
                await self.redact(s["room_id"], s["reaction_event_id"])
                await self._db(store.set_reaction, s["id"], None, None)
        rid = await self.react(origin["room_id"], origin["event_id"], key)
        if rid:
            await self._db(store.set_reaction, origin["id"], rid, key)

    # ---- incoming events ------------------------------------------------------------------

    async def on_invite(self, room, ev: InviteMemberEvent) -> None:
        if ev.membership != "invite" or ev.state_key != self.client.user_id:
            return
        if await self._account(ev.sender) is None:
            log.info("ignoring invite to %s from unlinked or disabled %s", room.room_id, ev.sender)
            return
        log.info("invite to %s from %s: joining", room.room_id, ev.sender)
        await self._safe(self.client.join(room.room_id), "join")

    async def on_event(self, room, ev) -> None:
        if not self.started or ev.sender == self.client.user_id:
            return
        user = await self._account(ev.sender)
        if user is None:
            log.info("ignoring event from unlinked or disabled %s in %s", ev.sender, room.room_id)
            return
        if _is_edit(ev):
            return
        if isinstance(ev, RoomMessageText):
            self._spawn(self._safe(self.handle_text(room, ev, user), "text event"))
        elif is_voice(ev):
            self._spawn(self._safe(self.handle_voice(room, ev, user), "voice event"))
        elif isinstance(ev, FILE_EVENTS):
            self._spawn(self._safe(self.handle_file(room, ev, user), "file event"))

    async def on_undecryptable(self, room, ev: MegolmEvent) -> None:
        log.warning("cannot decrypt %s in %s (session %s)", ev.event_id, room.room_id,
                    ev.session_id)  # fmt: skip
        try:
            await self.client.request_room_key(ev)
        except Exception as e:  # noqa: BLE001
            log.warning("request_room_key: %s", e)
        if self.started:
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items() if now - v[2] < PENDING_TTL_S}
            if len(self._pending) < PENDING_MAX:
                self._pending[ev.event_id] = (room, ev, now)

    async def on_room_key(self, _ev) -> None:
        """A megolm key arrived: retry events that could not be decrypted earlier."""
        for event_id, (room, ev, _t) in list(self._pending.items()):
            try:
                dec = self.client.decrypt_event(ev)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(dec, MegolmEvent):
                continue
            self._pending.pop(event_id, None)
            await self.on_event(room, dec)

    # ---- handlers -------------------------------------------------------------------------

    async def handle_text(self, room, ev, user: str) -> None:
        lock = self._room_locks.setdefault(room.room_id, asyncio.Lock())
        async with lock:
            await self._handle_text(room, ev, user)

    async def _handle_text(self, room, ev, user: str) -> None:
        body = ev.body or ""
        content = (getattr(ev, "source", None) or {}).get("content") or {}
        if ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id"):
            # The reply fallback quotes the replied-to message (often a link or command).
            body = strip_reply_fallback(body)
        cmd = parse_command(body)
        if cmd == "help":
            await self.reply(room.room_id, ev.event_id, HELP_TEXT)
            return
        if cmd == "status":
            rows = await self._db(store.recent_sources, user, 5)
            await self.reply(room.room_id, ev.event_id, format_status(rows))
            return
        if cmd == "claude":
            await self._handle_claude(room, ev, user, body)
            return
        nums = parse_remove(body)
        if nums:
            await self._handle_remove(room, ev, user, nums)
            return
        urls = extract_urls(body)
        if not urls:
            await self._handle_note(room, ev, user, body)
            return
        note = note_from_text(body)
        ack = await self.react(room.room_id, ev.event_id, REACT_PENDING)
        captured = 0
        for url in urls:
            try:
                res = await asyncio.to_thread(self._ingest, url, user)
            except ResolveError as e:
                await self.reply(room.room_id, ev.event_id, f"Cannot process {url[:100]}: {e}")
                continue
            except Exception:  # noqa: BLE001
                log.exception("ingest failed for %s", url)
                await self.reply(room.room_id, ev.event_id, "Internal error while queueing that.")
                continue
            ack = await self._capture(room.room_id, ev.event_id, res, ack, note)
            captured += 1
        if ack and not captured:  # nothing usable in the message
            await self.redact(room.room_id, ack)
            await self.react(room.room_id, ev.event_id, REACT_FAILED)

    async def _handle_claude(self, room, ev, user: str, body: str) -> None:
        """Reply with a `reeldex rx-... rx-...` line to paste into Claude."""
        content = (getattr(ev, "source", None) or {}).get("content") or {}
        reply_to = ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id")
        if reply_to:
            origins = await self._db(store.origins_for_event, room.room_id, reply_to,
                                     "matrix", user)  # fmt: skip
            sources = []
            for sid in dict.fromkeys(o["source_id"] for o in origins):
                src = await self._db(store.get_source, sid)
                if src is not None:
                    sources.append(src)
            what, sources = "that message", sources[:CLAUDE_MAX]
        else:
            rows = await self._db(store.recent_capture_rows, user, room.room_id)
            n = claude_count(body)
            if n is not None:
                sources = pick_last(rows, n)
                what = f"your last {n}"
            else:
                sources = pick_burst(rows, self.settings.matrix_note_window_s)
                what = "your latest batch"
        await self.reply(room.room_id, ev.event_id, format_claude(sources, what))

    async def _handle_remove(self, room, ev, user: str, nums: list[int]) -> None:
        """`weg 2 4`: delete entries of the user, by the numbering of one of my result replies
        (reply target, else the latest reply for the user's last link message within the
        follow-up window). Numbers are only ever resolved through the stored mapping."""
        content = (getattr(ev, "source", None) or {}).get("content") or {}
        reply_to = ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id")
        if reply_to:
            mapping = await self._db(store.reply_map_for_event, room.room_id, reply_to, user)
        else:
            window = self.settings.matrix_note_window_s
            origins = await self._db(store.last_link_origins, user, room.room_id, window)
            sids = list(dict.fromkeys(o["source_id"] for o in origins))
            mapping = (await self._db(store.latest_reply_map, room.room_id, sids, user)
                       if sids else None)  # fmt: skip
        if mapping is None:
            await self.reply(room.room_id, ev.event_id,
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
        await self.reply(room.room_id, ev.event_id, "\n".join(parts))

    def _remove(self, conn, user_id, entry_ids) -> list[str]:
        return remove_entries(conn, self.settings, user_id, entry_ids)

    async def _handle_note(self, room, ev, user: str, body: str) -> None:
        """A text without link: a reply to a captured message, or a follow-up within the window."""
        content = (getattr(ev, "source", None) or {}).get("content") or {}
        reply_to = ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id")
        if reply_to:
            origins = await self._db(store.origins_for_event, room.room_id, reply_to,
                                     "matrix", user)  # fmt: skip
            text = body.strip()  # the fallback is already stripped in _handle_text
        else:
            window = self.settings.matrix_note_window_s
            origins = await self._db(store.last_link_origins, user, room.room_id, window)
            text = body.strip()
        text = text[:NOTE_MAX]
        if not origins or not any(ch.isalnum() for ch in text):
            return
        await self._attach_note(room.room_id, ev.event_id, origins, text)

    async def _attach_note(
        self, room_id: str, event_id: str, origins: list[dict], text: str
    ) -> None:
        added = False
        for sid in dict.fromkeys(o["source_id"] for o in origins):
            source = await self._db(store.get_source, sid)
            if source is not None:
                added |= await self._db(store.add_note, source, room_id, event_id, text)
        if added:
            log.info("note captured for %d source(s) in %s", len(origins), room_id)
            await self.react(room_id, event_id, REACT_NOTE)

    async def handle_voice(self, room, ev, user: str) -> None:
        """A voice message: the owner note of a captured message (reply, or within the
        follow-up window like a text note), otherwise its own capture. Runs under the per-room
        lock so it is ordered with the link/text messages around it."""
        lock = self._room_locks.setdefault(room.room_id, asyncio.Lock())
        async with lock:
            content = (getattr(ev, "source", None) or {}).get("content") or {}
            rel = content.get("m.relates_to") or {}
            reply_to = (rel.get("m.in_reply_to") or {}).get("event_id")
            if reply_to:
                origins = await self._db(store.origins_for_event, room.room_id, reply_to,
                                     "matrix", user)  # fmt: skip
            else:
                window = self.settings.matrix_note_window_s
                origins = await self._db(store.last_link_origins, user, room.room_id, window)
            if origins:
                await self._voice_note(room, ev, origins)
            else:
                await self.handle_file(room, ev, user, voice=True)

    async def _voice_note(self, room, ev, origins: list[dict]) -> None:
        content = (getattr(ev, "source", None) or {}).get("content") or {}
        info = content.get("info") or {}
        max_bytes = self.settings.matrix_max_upload_mb * 2**20
        mime = getattr(ev, "mimetype", None) or info.get("mimetype") or "audio/ogg"
        err, ext = check_upload(ev.body or "", mime, info.get("size"), max_bytes)
        if err:
            await self.reply(room.room_id, ev.event_id, f"Cannot process voice message: {err}")
            await self.react(room.room_id, ev.event_id, REACT_FAILED)
            return
        inbox = self.settings.media_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        stem = uuid.uuid4().hex
        part, final, wav = inbox / f"{stem}.part", inbox / f"{stem}{ext}", inbox / f"{stem}.wav"
        try:
            await self._download(ev, part, final, max_bytes)
            text = await asyncio.to_thread(self._transcribe_voice, final, wav)
        except Exception as e:  # noqa: BLE001
            log.warning("voice note transcription failed: %s", e)
            await self.reply(room.room_id, ev.event_id, "Could not transcribe that voice message.")
            await self.react(room.room_id, ev.event_id, REACT_FAILED)
            return
        finally:  # the audio is never kept
            for f in (part, final, wav):
                f.unlink(missing_ok=True)
        text = text[:NOTE_MAX]
        if not any(ch.isalnum() for ch in text):
            await self.reply(room.room_id, ev.event_id, "No speech recognised in that message.")
            await self.react(room.room_id, ev.event_id, REACT_FAILED)
            return
        await self._attach_note(room.room_id, ev.event_id, origins, text)

    def _transcribe_voice(self, audio: Path, wav: Path) -> str:
        return transcribe_voice(self.settings, audio, wav)

    def _ingest(self, raw: str, user: str, filename: str | None = None):
        return ingest_blocking(self.settings, raw, user, filename)

    async def _capture(
        self, room_id: str, event_id: str, res, ack: str | None, note: str = ""
    ) -> str | None:
        """Record the origin; reply for duplicates. Returns the unused ack reaction id."""
        source = await self._db(store.get_source, res.source_id)
        origin = await self._db(store.record_origin, res.source_id, source["user_id"], room_id,
                                event_id)  # fmt: skip
        if note:
            await self._db(store.add_note, source, room_id, event_id, note)
        if ack:
            await self._db(store.set_reaction, origin["id"], ack, REACT_PENDING)
            ack = None
        if not res.created:
            base = self.settings.public_base_url
            await self.reply(room_id, event_id, format_duplicate(source, base))
        if source["status"] in ("done", "failed"):
            await self.settle_reaction(origin)
            if res.created:  # raced with a very fast worker: the outbox row may be sent already
                await self._deliver_origin(origin, source, source["status"])
        return ack

    async def _download(self, ev, part: Path, final: Path, max_bytes: int) -> None:
        """Download (and decrypt) the attachment of `ev` to `final`; `part` is scratch."""
        resp = await self.client.download(mxc=ev.url, save_to=part)
        if not hasattr(resp, "body") or not part.is_file():
            raise RuntimeError(f"download failed: {getattr(resp, 'message', resp)}")
        if part.stat().st_size > max_bytes:
            raise ValueError("file too large")
        if isinstance(ev, RoomEncryptedMedia):
            clear = await asyncio.to_thread(
                decrypt_attachment, part.read_bytes(), ev.key["k"], ev.hashes["sha256"], ev.iv
            )
            final.write_bytes(clear)
            del clear
        else:
            part.replace(final)

    async def handle_file(self, room, ev, user: str, voice: bool = False) -> None:
        content = (ev.source or {}).get("content") or {}
        info = content.get("info") or {}
        max_bytes = self.settings.matrix_max_upload_mb * 2**20
        mime = getattr(ev, "mimetype", None) or info.get("mimetype")
        err, ext = check_upload(
            ev.body or "", mime or ("audio/ogg" if voice else None), info.get("size"), max_bytes
        )
        if err:
            await self.reply(room.room_id, ev.event_id, f"Cannot process file: {err}")
            await self.react(room.room_id, ev.event_id, REACT_FAILED)
            return
        # a voice message has no real filename: the title becomes "Voice memo <local time>"
        name = ev.body or None
        if voice:
            name = f"Voice memo {datetime.now().astimezone():%Y-%m-%d %H:%M}{ext}"
        ack = await self.react(room.room_id, ev.event_id, REACT_PENDING)
        inbox = self.settings.media_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        stem = uuid.uuid4().hex
        part, final = inbox / f"{stem}.part", inbox / f"{stem}{ext}"
        try:
            await self._download(ev, part, final, max_bytes)
            res = await asyncio.to_thread(self._ingest, str(final), user, name)
        except Exception as e:  # noqa: BLE001
            log.warning("file capture failed: %s", e)
            final.unlink(missing_ok=True)
            if ack:
                await self.redact(room.room_id, ack)
            await self.reply(room.room_id, ev.event_id, "Could not process that file.")
            await self.react(room.room_id, ev.event_id, REACT_FAILED)
            return
        finally:
            part.unlink(missing_ok=True)
        if not res.created:
            final.unlink(missing_ok=True)  # duplicate content: keep the existing copy
        await self._capture(room.room_id, ev.event_id, res, ack)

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
        event_id = await self.reply(origin["room_id"], origin["event_id"], body)
        if event_id is None:  # not delivered: keep the notification unsent for the next sweep
            raise RuntimeError(f"result reply to {origin['room_id']} was not sent")
        if kind == "done" and entries:
            ids = [e["id"] for e in numbered_entries(entries)]
            await self._db(store.save_reply_map, origin["room_id"], event_id,
                           source["user_id"], source["id"], ids)  # fmt: skip

    async def deliver(self, n: dict) -> bool:
        source = await self._db(store.get_source, n["source_id"])
        ok = True
        if source is not None:
            for o in await self._db(store.origins_for_source, source["id"], "matrix"):
                if o["notified_notification_id"] == n["id"]:
                    continue  # already delivered before a restart
                try:
                    await self._deliver_origin(o, source, n["kind"])
                    await self._db(store.mark_origin_notified, o["id"], n["id"])
                except Exception:  # noqa: BLE001
                    log.exception("delivering notification %s to %s failed", n["id"], o["room_id"])
                    attempts = await self._db(store.record_origin_failure, o["id"])
                    if attempts >= MAX_DELIVERY_ATTEMPTS:
                        # Dead room (kicked, gone): stop retrying, or it blocks the outbox page.
                        log.error("giving up on notification %s to %s after %d attempts",
                                  n["id"], o["room_id"], attempts)  # fmt: skip
                        await self._db(store.mark_origin_notified, o["id"], n["id"])
                    else:
                        ok = False
        if ok:
            await self._db(store.mark_sent, n["id"])
        return ok

    async def flush_outbox(self) -> int:
        """Deliver all unsent notifications. Safe to call concurrently and repeatedly."""
        if not self.started:
            return 0
        sent = 0
        async with self._flush_lock:
            for n in await self._db(store.unsent_notifications, 20, "matrix"):
                sent += await self.deliver(n)
        return sent

    async def outbox_loop(self) -> None:
        while True:
            try:
                delay = sweep_interval(self.settings, self.settings.matrix_sweep_s)
                await asyncio.wait_for(self.wake.wait(), delay)
            except TimeoutError:
                pass
            self.wake.clear()
            await self._safe(self.flush_outbox(), "outbox flush")

    async def listen_loop(self) -> None:
        """LISTEN reeldex_outbox; reconnects on error. The sweep covers anything missed."""
        from ..outbox import CHANNEL

        if db.is_sqlite_url(self.settings.database_url):
            return  # no LISTEN/NOTIFY: the (short) sweep delivers
        import psycopg

        while True:
            try:
                conn = await psycopg.AsyncConnection.connect(
                    self.settings.database_url, autocommit=True
                )
                async with conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    async for _ in conn.notifies():
                        self.wake.set()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("outbox listener lost (%s); retrying", e)
                await asyncio.sleep(5)

    # ---- main loop ------------------------------------------------------------------------

    async def run(self) -> None:
        self.register_callbacks()
        log.info("bot %s device %s starting", self.client.user_id, self.client.device_id)
        delay = 2.0
        while True:  # initial sync (full state), skipping backlog; retry while HS is down
            try:
                r = await self.client.sync(timeout=3000, full_state=True)
                if isinstance(r, SyncResponse):
                    break
                log.warning("initial sync failed: %s", getattr(r, "message", r))
            except Exception as e:  # noqa: BLE001
                log.warning("initial sync error: %s", e)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
        self.started = True
        self.wake.set()
        log.info("initial sync done, ready")
        bg = [asyncio.create_task(self.outbox_loop()), asyncio.create_task(self.listen_loop())]
        delay = 2.0
        try:
            while True:
                try:
                    await self.client.sync_forever(timeout=30000, full_state=False)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - homeserver restart etc.
                    log.warning("sync loop error (%s); reconnecting in %.0fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
        finally:
            for t in bg:
                t.cancel()
            await self.client.close()
