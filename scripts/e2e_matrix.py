"""End-to-end test of the Matrix capture channel against the local test homeserver.

NOT part of the normal pytest run. Needs: the dev Postgres, the homeserver at
REELDEX_MATRIX_HOMESERVER (default http://127.0.0.1:18008), network for the platform downloads,
ffmpeg. Accounts are registered once with the registration token and cached in var/e2e/ (gitignored).

    E2E_REG_TOKEN_FILE=/path/to/reg_token .venv/bin/python scripts/e2e_matrix.py

It creates a throwaway database, runs `reeldex bot` and `reeldex worker --once` as subprocesses, and
plays the humans (tester = allowlisted, stranger = not) in ENCRYPTED DMs, printing everything the
tester decrypted from the bot.
"""

import asyncio
import io
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
from nio import (
    AsyncClient,
    AsyncClientConfig,
    EnableEncryptionBuilder,
    MegolmEvent,
    ReactionEvent,
    RedactionEvent,
    RoomCreateError,
    RoomMessageText,
    UploadResponse,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from reeldex import db  # noqa: E402
from reeldex.bot.client import load_credentials, register_account, write_credentials  # noqa: E402
from reeldex.config import Settings  # noqa: E402

HS = os.environ.get("REELDEX_MATRIX_HOMESERVER", "http://127.0.0.1:18008")
DOMAIN = "reeldex.local"
E2E = ROOT / "var" / "e2e"
BIN = Path(sys.executable).parent
BOT_MXID = f"@reeldex-prod-bot:{DOMAIN}"
TESTER_MXID = f"@reeldex-tester:{DOMAIN}"
STRANGER_MXID = f"@reeldex-stranger:{DOMAIN}"
HOURGLASS, CHECK, CROSS = "⏳", "✅", "❌"

TESTS = [
    ("yt", "text", "https://www.youtube.com/watch?v=jNQXAC9IVRw", "yt"),
    ("tiktok-short", "text", "https://vm.tiktok.com/ZGdXSkgbS/", "any"),
    ("ig-user-reel", "text", "https://www.instagram.com/reel/DfZ7l-OgIf0/?obrf=MTZnd2ZlanRrcXp6ZA==", "any"),
    ("ig-nonexistent", "text", "https://www.instagram.com/reel/C0000000000/", CROSS),
    ("file", "file", "clip.mp4", CHECK),
    ("yt-duplicate", "text", "https://www.youtube.com/watch?v=jNQXAC9IVRw", "dup"),
]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


async def get_creds(name: str) -> Path:
    path = E2E / f"{name}.json"
    if not path.exists():
        tok = Path(os.environ["E2E_REG_TOKEN_FILE"]).read_text().strip()
        write_credentials(path, await register_account(HS, name, tok))
        log("registered", name)
    return path


class Human:
    """A matrix-nio user that decrypts everything it receives and records it."""

    def __init__(self, name: str):
        self.name = name
        self.events: list[tuple[str, dict]] = []  # (kind, data) in arrival order
        self.pending: list[tuple[object, MegolmEvent]] = []

    async def start(self):
        creds = load_credentials(await get_creds(self.name))
        store = E2E / f"{self.name}-store"
        store.mkdir(parents=True, exist_ok=True)
        cfg = AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True)
        self.c = AsyncClient(HS, creds["user_id"], device_id=creds["device_id"],
                             store_path=str(store), config=cfg)  # fmt: skip
        self.c.restore_login(creds["user_id"], creds["device_id"], creds["access_token"])
        self.c.add_event_callback(self.on_event, (RoomMessageText, ReactionEvent, RedactionEvent))
        self.c.add_event_callback(self.on_bad, MegolmEvent)
        await self.c.sync(timeout=3000, full_state=True)
        if self.c.should_upload_keys:
            await self.c.keys_upload()

    def record(self, ev, room):
        if ev.sender != BOT_MXID:
            return
        if isinstance(ev, ReactionEvent):
            self.events.append(("react", {"id": ev.event_id, "to": ev.reacts_to, "key": ev.key}))
        elif isinstance(ev, RedactionEvent):
            self.events.append(("redact", {"id": ev.redacts}))
        else:
            rel = (ev.source["content"].get("m.relates_to") or {}).get("m.in_reply_to") or {}
            self.events.append(("text", {"to": rel.get("event_id"), "body": ev.body}))

    async def on_event(self, room, ev):
        self.record(ev, room)

    async def on_bad(self, room, ev):
        self.pending.append((room, ev))

    async def pump(self, timeout=2000):
        await self.c.sync(timeout=timeout)
        for room, ev in list(self.pending):
            try:
                dec = self.c.decrypt_event(ev)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(dec, MegolmEvent):
                continue
            self.pending.remove((room, ev))
            self.record(dec, room)

    async def ensure_keys(self, rid):
        if self.c.should_query_keys:
            await self.c.keys_query()
        if self.c.should_claim_keys:
            await self.c.keys_claim(self.c.get_users_for_key_claiming())
        await self.c.share_group_session(rid, ignore_unverified_devices=True)

    async def send(self, rid, content):
        await self.ensure_keys(rid)
        r = await self.c.room_send(rid, "m.room.message", content, ignore_unverified_devices=True)
        return r.event_id

    async def dm(self, other):
        r = await self.c.room_create(is_direct=True, invite=[other],
                                     initial_state=[EnableEncryptionBuilder().as_dict()],
                                     preset=None)  # fmt: skip
        if isinstance(r, RoomCreateError):
            raise SystemExit(r)
        return r.room_id

    async def wait_for(self, pred, timeout, what):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            await self.pump()
        log("TIMEOUT waiting for", what)
        return False

    def active_reactions(self, event_id):
        keys = {}
        for kind, d in self.events:
            if kind == "react" and d["to"] == event_id:
                keys[d["id"]] = d["key"]
            elif kind == "redact":
                keys.pop(d["id"], None)
        return sorted(keys.values())

    def replies(self, event_id):
        return [d["body"] for k, d in self.events if k == "text" and d["to"] == event_id]


def make_video(path: Path):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=size=160x120:rate=10:duration=2", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(path)], check=True)  # fmt: skip


async def main() -> int:
    E2E.mkdir(parents=True, exist_ok=True)
    base = Settings()
    name = f"reeldex_e2e_{uuid.uuid4().hex[:8]}"
    parts = urlsplit(base.database_url)
    admin = psycopg.connect(base.database_url, autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    url = urlunsplit(parts._replace(path=f"/{name}"))
    db.migrate(Settings(database_url=url))
    env = {
        **os.environ,
        "REELDEX_DATABASE_URL": url,
        "REELDEX_MATRIX_HOMESERVER": HS,
        "REELDEX_MATRIX_ALLOWED_USERS": f"{TESTER_MXID}=tester",
        "REELDEX_MATRIX_SECRETS_FILE": str(await get_creds("reeldex-prod-bot")),
        "REELDEX_MATRIX_STORE_DIR": str(E2E / "bot-store"),
        "REELDEX_MATRIX_SWEEP_S": "5",
        "REELDEX_MEDIA_DIR": str(E2E / "media"),
        "REELDEX_SECRETS_DIR": str(E2E / "no-cookies"),  # deliberately empty
        "REELDEX_BACKOFF_BASE_S": "0",
        "REELDEX_MAX_ATTEMPTS": "2",
        "REELDEX_LOG_JSON": "false",
    }
    bot_log = (E2E / "bot.log").open("w")
    bot = subprocess.Popen([str(BIN / "reeldex"), "bot"], env=env, stdout=bot_log, stderr=bot_log)
    ok = True
    try:
        tester, stranger = Human("reeldex-tester"), Human("reeldex-stranger")
        await tester.start()
        await stranger.start()
        # wait for the bot to be ready
        for _ in range(60):
            if "ready" in (E2E / "bot.log").read_text():
                break
            await asyncio.sleep(1)
        else:
            raise SystemExit("bot did not start; see var/e2e/bot.log")

        # --- stranger: DM gets no join, no reaction, no reply
        srid = await stranger.dm(BOT_MXID)
        await stranger.pump(1000)
        s_ev = await stranger.send(srid, {"msgtype": "m.text", "body": "https://youtu.be/dQw4w9WgXcQ"})

        # --- tester DM
        rid = await tester.dm(BOT_MXID)
        await tester.wait_for(lambda: rid in tester.c.rooms and BOT_MXID in tester.c.rooms[rid].users, 20, "bot to join")
        await tester.pump(500)
        log("bot joined tester DM:", BOT_MXID in tester.c.rooms[rid].users,
            "encrypted:", tester.c.rooms[rid].encrypted)  # fmt: skip
        sent: dict[str, str] = {}
        vid = E2E / "clip.mp4"
        make_video(vid)
        for label, kind, body, _exp in TESTS:
            if label == "yt-duplicate":
                break  # sent after the first batch is processed
            if kind == "text":
                sent[label] = await tester.send(rid, {"msgtype": "m.text", "body": body})
            else:
                data = vid.read_bytes()
                up, keys = await tester.c.upload(lambda *_: io.BytesIO(data), encrypt=True,
                                                 content_type="application/octet-stream",
                                                 filename=body, filesize=len(data))  # fmt: skip
                assert isinstance(up, UploadResponse), up
                sent[label] = await tester.send(rid, {
                    "msgtype": "m.file", "body": body,
                    "info": {"size": len(data), "mimetype": "video/mp4"},
                    "file": {"url": up.content_uri, "v": "v2", "key": keys["key"], "iv": keys["iv"],
                             "hashes": keys["hashes"], "mimetype": "video/mp4"},
                })  # fmt: skip
            log("sent", label)
        await tester.wait_for(lambda: all(HOURGLASS in tester.active_reactions(e)
                                          for e in sent.values()), 60, "all hourglasses")  # fmt: skip

        # --- run the worker until nothing is left (backoff 0, 2 attempts)
        conn = db.connect(Settings(database_url=url))
        for _ in range(8):
            p = await asyncio.create_subprocess_exec(str(BIN / "reeldex"), "worker", "--once", env=env)
            await asyncio.wait_for(p.wait(), 900)
            n = conn.execute("SELECT count(*) AS n FROM sources WHERE status IN "
                             "('queued','processing')").fetchone()["n"]  # fmt: skip
            conn.commit()
            await tester.pump(500)
            if n == 0:
                break
        # --- duplicate after the first source finished
        sent["yt-duplicate"] = await tester.send(rid, {"msgtype": "m.text", "body": TESTS[-1][2]})
        done = lambda: all(tester.active_reactions(sent[lb]) in ([CHECK], [CROSS])  # noqa: E731
                           for lb in sent)  # fmt: skip
        await tester.wait_for(done, 90, "final reactions")
        await tester.wait_for(lambda: all(tester.replies(sent[lb]) for lb in sent), 30, "replies")
        await tester.pump(3000)
        await stranger.pump(3000)

        # --- transcript + assertions
        print("\n=== TRANSCRIPT (decrypted by the tester; bot room encrypted) ===")
        for label, _k, body, exp in TESTS:
            e = sent[label]
            print(f"\n[{label}] sent: {body}")
            print(f"  reaction events in order: "
                  f"{[d['key'] for k, d in tester.events if k == 'react' and d['to'] == e]}")  # fmt: skip
            print(f"  final reactions: {tester.active_reactions(e)}")
            for r in tester.replies(e):
                print("  reply:", r.replace("\n", "\n         "))
            fin = tester.active_reactions(e)
            if exp == "yt":
                good = fin == [CHECK] and any("Me at the zoo" in r for r in tester.replies(e))
            elif exp == "dup":
                good = fin == [CHECK] and any("Already known" in r for r in tester.replies(e))
            elif exp == "any":
                good = fin in ([CHECK], [CROSS]) and bool(tester.replies(e))
            else:
                good = fin == [exp] and bool(tester.replies(e))
            if exp == CROSS and not any("cookies" in r or "login" in r.lower() or "not exist" in r.lower()
                                       or "unavailable" in r.lower() or "failed" in r.lower()
                                       for r in tester.replies(e)):
                good = False  # error reply must explain
            print("  =>", "PASS" if good else "FAIL")
            ok &= good
        stranger_got = [x for x in stranger.events] + [x for x in tester.events if x[1].get("to") == s_ev]
        print("\n[stranger] events from bot received by stranger:", stranger_got)
        sroom = stranger.c.rooms[srid]
        bot_joined = BOT_MXID in sroom.users and BOT_MXID not in sroom.invited_users
        print("[stranger] bot joined stranger's room:", bot_joined,
              "(still only invited:", BOT_MXID in sroom.invited_users, ")")
        n_src = conn.execute("SELECT count(*) AS n FROM sources s JOIN users u ON u.id = s.user_id "
                             "WHERE u.name <> 'tester'").fetchone()["n"]  # fmt: skip
        good = not stranger_got and not bot_joined and n_src == 0
        print("[stranger] =>", "PASS" if good else "FAIL")
        ok &= good
        rows = conn.execute("SELECT platform, status, title, left(error, 120) AS error "
                            "FROM sources ORDER BY created_at").fetchall()
        print("\nsources:", json.dumps(rows, default=str, indent=1))
        file_row = [r for r in rows if r["platform"] == "file"]
        good = bool(file_row) and file_row[0]["status"] == "done"
        print("[file ingested] =>", "PASS" if good else "FAIL")
        ok &= good
        conn.close()
    finally:
        bot.terminate()
        bot.wait(timeout=20)
        admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        admin.close()
    print("\nRESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
