"""reeldex Matrix bot (matrix-nio + vodozemac E2EE). Joins invites, reacts+replies to URLs, reports files."""
import asyncio, logging, pathlib, re, sys
from nio import (InviteMemberEvent, RoomMessageText, RoomMessageFile, RoomMessageVideo,
                 RoomEncryptedFile, RoomEncryptedVideo, MegolmEvent, KeyVerificationEvent)
from common import make_client

URL_RE = re.compile(r"https?://\S+")
log = logging.getLogger("bot")
STORE = pathlib.Path(__file__).resolve().parent / "store"


async def main():
    client = await make_client("reeldexbot1", STORE)
    started = {"v": False}

    async def ensure_keys(room_id):
        # nio does not query/claim keys by itself; without this the megolm key is never shared with the user's devices
        if client.should_query_keys:
            log.info("keys_query -> %s", type(await client.keys_query()).__name__)
        if client.should_claim_keys:
            log.info("keys_claim -> %s", type(await client.keys_claim(client.get_users_for_key_claiming())).__name__)
        r = await client.share_group_session(room_id, ignore_unverified_devices=True)
        log.info("share_group_session -> %s %s", type(r).__name__, getattr(r, "message", ""))

    async def send(room_id, body, **kw):
        await ensure_keys(room_id)
        await client.room_send(room_id, "m.room.message", {"msgtype": "m.text", "body": body},
                               ignore_unverified_devices=True, **kw)

    async def on_invite(room, ev):
        if ev.membership == "invite" and ev.state_key == client.user_id:
            log.info("invite to %s from %s -> joining", room.room_id, ev.sender)
            await client.join(room.room_id)

    async def on_text(room, ev):
        if ev.sender == client.user_id or not started["v"]:
            return
        m = URL_RE.search(ev.body)
        log.info("text in %s from %s: %r", room.room_id, ev.sender, ev.body)
        if m:
            await ensure_keys(room.room_id)
            await client.room_send(room.room_id, "m.reaction",
                {"m.relates_to": {"rel_type": "m.annotation", "event_id": ev.event_id, "key": "\U0001F44D"}},
                ignore_unverified_devices=True)
            await send(room.room_id, f"got: {m.group(0)}")

    async def on_file(room, ev):
        if ev.sender == client.user_id or not started["v"]:
            return
        size = (getattr(ev, "source", {}).get("content", {}).get("info") or {}).get("size")
        log.info("file in %s: %s (%s bytes) encrypted=%s", room.room_id, ev.body, size, isinstance(ev, (RoomEncryptedFile, RoomEncryptedVideo)))
        await send(room.room_id, f"file: {ev.body} ({size} bytes)")

    async def on_undecryptable(room, ev):
        log.warning("cannot decrypt %s in %s (session %s); requesting keys", ev.event_id, room.room_id, ev.session_id)
        try:
            await client.request_room_key(ev)
        except Exception as e:
            log.warning("request_room_key: %s", e)

    client.add_event_callback(on_invite, InviteMemberEvent)
    client.add_event_callback(on_text, RoomMessageText)
    client.add_event_callback(on_file, (RoomMessageFile, RoomMessageVideo, RoomEncryptedFile, RoomEncryptedVideo))
    client.add_event_callback(on_undecryptable, MegolmEvent)

    log.info("bot %s device %s starting", client.user_id, client.device_id)
    await client.sync(timeout=3000, full_state=True)   # skip backlog
    started["v"] = True
    log.info("initial sync done, ready")
    await client.sync_forever(timeout=30000, full_state=False)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
asyncio.run(main())
