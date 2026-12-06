"""Acts as a human user: creates an ENCRYPTED DM with the bot, sends URL + small file, prints decrypted replies."""
import asyncio, io, logging, pathlib, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "bot"))
from nio import (RoomMessageText, RoomEncryptedFile, RoomMessageFile, UnknownEvent, MegolmEvent, ReactionEvent,
                 EnableEncryptionBuilder, RoomCreateError, UploadResponse)
from common import make_client, DOMAIN

BOT = f"@reeldexbot1:{DOMAIN}"
STORE = pathlib.Path(__file__).resolve().parent / "test" / "store"
log = logging.getLogger("user")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
replies, reactions = [], []


async def main():
    c = await make_client("testuser5", STORE)
    async def on_text(room, ev):
        if ev.sender == BOT:
            log.info("DECRYPTED reply from bot: %r (room encrypted=%s)", ev.body, room.encrypted); replies.append(ev.body)
    async def on_unknown(room, ev):
        if ev.type == "m.reaction" and ev.sender == BOT:
            log.info("DECRYPTED reaction from bot: %s", ev.source["content"]["m.relates_to"]["key"]); reactions.append(1)
    pending = []
    async def on_bad(room, ev):
        log.warning("undecryptable event %s yet (keys may still be in flight), will retry", ev.event_id)
        pending.append((room, ev))
    c.add_event_callback(on_text, RoomMessageText)
    async def on_react(room, ev):
        if ev.sender == BOT:
            log.info("DECRYPTED reaction from bot: %s", ev.key); reactions.append(1)
    c.add_event_callback(on_react, ReactionEvent)
    c.add_event_callback(on_unknown, UnknownEvent)
    c.add_event_callback(on_bad, MegolmEvent)
    await c.sync(timeout=3000, full_state=True)
    if c.should_upload_keys:   # plain sync() does not upload device keys; sync_forever() does
        log.info("keys_upload -> %s", type(await c.keys_upload()).__name__)
    r = await c.room_create(is_direct=True, invite=[BOT], initial_state=[EnableEncryptionBuilder().as_dict()],
                            name=None, preset=None)
    if isinstance(r, RoomCreateError): raise SystemExit(r)
    rid = r.room_id
    log.info("created encrypted DM %s", rid)
    for _ in range(20):   # wait for bot to join
        await c.sync(timeout=2000)
        room = c.rooms.get(rid)
        if room and BOT in room.users and room.encrypted:
            break
    log.info("bot joined=%s encrypted=%s", BOT in c.rooms[rid].users, c.rooms[rid].encrypted)
    await c.keys_query() if c.should_query_keys else None
    await c.room_send(rid, "m.room.message", {"msgtype": "m.text", "body": "check https://www.tiktok.com/@x/video/123 please"},
                      ignore_unverified_devices=True)
    log.info("sent URL")
    data = b"hello reeldex, fake video bytes" * 10
    up, keys = await c.upload(lambda *_: io.BytesIO(data), content_type="application/octet-stream",
                              filename="clip.mp4", encrypt=True, filesize=len(data))
    assert isinstance(up, UploadResponse), up
    await c.room_send(rid, "m.room.message", {"msgtype": "m.file", "body": "clip.mp4",
        "info": {"size": len(data), "mimetype": "video/mp4"},
        "file": {"url": up.content_uri, "v": "v2", "key": keys["key"], "iv": keys["iv"],
                 "hashes": keys["hashes"], "mimetype": "video/mp4"}}, ignore_unverified_devices=True)
    log.info("sent encrypted file (%d bytes)", len(data))
    t = time.time()
    while time.time() - t < 40 and (len(replies) < 2 or not reactions):
        await c.sync(timeout=2000)
        for room, ev in list(pending):
            try:
                dec = c.decrypt_event(ev)
            except Exception:
                continue
            if hasattr(dec, "body") or getattr(dec, "type", "") == "m.reaction" or dec.__class__.__name__ == "ReactionEvent":
                pending.remove((room, ev))
                if hasattr(dec, "body") and dec.sender == BOT:
                    log.info("DECRYPTED (retry) reply from bot: %r", dec.body); replies.append(dec.body)
                elif dec.__class__.__name__ == "ReactionEvent":
                    log.info("DECRYPTED (retry) reaction from bot: %s", dec.key); reactions.append(1)
    await c.close()
    ok = len(replies) == 2 and any(r.startswith("got: https://www.tiktok.com") for r in replies) and any("clip.mp4" in r for r in replies)
    print("RESULT:", "PASS" if ok else "FAIL", replies, "reactions:", len(reactions))
    sys.exit(0 if ok else 1)
asyncio.run(main())
