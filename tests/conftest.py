import hashlib
import json
import os
import subprocess
import uuid
from urllib.parse import urlsplit, urlunsplit

import httpx
import psycopg
import pytest
import respx

from reeldex import calaccess, db, websearch
from reeldex.config import Settings

# Tests call cli.main() for long-running commands; never let that migrate a database on its own
# (the default database_url is the dev instance). Tests that want it set auto_migrate explicitly.
os.environ["REELDEX_AUTO_MIGRATE"] = "false"

LLM_URL = "http://llm.test:8086"
EMBED_URL = "http://embed.test:8087"
ASR_URL = "http://asr.test:18090"
SB_URL = "http://sb.test"


def fake_vector(text: str) -> list[float]:
    """Deterministic 1024d pseudo-embedding (identical text -> identical vector)."""
    h = hashlib.sha256(text.encode()).digest()
    return [(h[i % 32] - 127.5) / 127.5 for i in range(1024)]


class FakeServices:
    """In-process stand-ins for the llama.cpp chat and embedding servers (respx).

    Autouse, so no test ever talks to a real model. Override `chat_json` / `vision_text` /
    `has_vision` per test; `chat_calls` records every chat request body.
    """

    def __init__(self, router: respx.MockRouter):
        self.router = router
        self.chat_calls: list[dict] = []
        self.embed_calls: list[list[str]] = []
        self.has_vision = True
        self.chat_status = 200  # non-200: vision (non-schema) chat requests fail
        self.vision_text = "A terminal window showing text."
        self.chat_json: dict | str = {"source_summary": "A short video.", "entries": []}
        self.asr_calls: list[dict] = []
        self.sb_calls: list[httpx.Request] = []
        self.sb_status = 404  # SponsorBlock: no segments unless a test says otherwise
        self.sb_json: list | str = []
        self.asr_status = 200
        self.asr_json: dict = {
            "text": "Hello there.", "language": "en", "duration": 8.0,
            "segments": [{"id": 0, "start": 0.0, "end": 2.5, "text": " Hello there."}],
        }  # fmt: skip
        router.get(f"{LLM_URL}/props").mock(side_effect=self._props)
        router.post(f"{LLM_URL}/v1/chat/completions").mock(side_effect=self._chat)
        router.get(url__startswith=f"{SB_URL}/api/skipSegments/").mock(side_effect=self._sb)
        router.post(f"{ASR_URL}/asr").mock(side_effect=self._asr)
        router.post(f"{EMBED_URL}/v1/embeddings").mock(side_effect=self._embed)

    def _props(self, request):
        return httpx.Response(200, json={"modalities": {"vision": self.has_vision}})

    def _chat(self, request):
        body = json.loads(request.content)
        self.chat_calls.append(body)
        if self.chat_status != 200 and "response_format" not in body:
            return httpx.Response(self.chat_status, json={"error": "fake"})
        if "response_format" in body:
            out = self.chat_json if isinstance(self.chat_json, str) else json.dumps(self.chat_json)
        else:
            out = self.vision_text
        usage = {"prompt_tokens": 1, "completion_tokens": 1}
        return httpx.Response(200, json={"choices": [{"message": {"content": out}}],
                                         "usage": usage})

    def _sb(self, request):
        self.sb_calls.append(request)
        if isinstance(self.sb_status, Exception):
            raise self.sb_status
        return httpx.Response(self.sb_status, json=self.sb_json)

    def _asr(self, request):
        self.asr_calls.append({"query": dict(request.url.params), "body": request.content})
        if self.asr_status != 200:
            return httpx.Response(self.asr_status, json={"detail": "fake asr error"})
        return httpx.Response(200, json=self.asr_json)

    def _embed(self, request):
        texts = json.loads(request.content)["input"]
        self.embed_calls.append(texts)
        data = [{"index": i, "embedding": fake_vector(t)} for i, t in enumerate(texts)]
        return httpx.Response(200, json={"data": data})


@pytest.fixture(autouse=True)
def fresh_search_limits():
    websearch.reset_limits()
    yield
    websearch.reset_limits()


@pytest.fixture(autouse=True)
def fresh_vision_probe():
    from reeldex import llm

    llm._VISION_SEEN.clear()  # each test asks its fake server again
    yield
    llm._VISION_SEEN.clear()


@pytest.fixture(autouse=True)
def fake_services():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield FakeServices(router)


# Test database backend: REELDEX_TEST_DB=sqlite runs the suite on SQLite (a temp file per session);
# anything else (default) is the dev Postgres. On SQLite, tests that need the database are skipped
# unless their module is ported and marked `pytestmark = pytest.mark.portable` (a single test that
# is Postgres-only even then takes `@pytest.mark.pg_only`); tests without a database run as usual.
SQLITE = os.environ.get("REELDEX_TEST_DB", "postgres").lower() == "sqlite"


def pytest_collection_modifyitems(config, items):
    if not SQLITE:
        return
    for item in items:
        if item.get_closest_marker("pg_only"):
            item.add_marker(pytest.mark.skip(reason="pg_only: needs Postgres"))
        elif "test_db_url" in item.fixturenames and not item.get_closest_marker("portable"):
            item.add_marker(pytest.mark.skip(
                reason="pg_only: module not ported to SQLite yet (mark it `portable` once it is)"))


@pytest.fixture(scope="session")
def pg_db_url():
    """Throwaway database on the dev Postgres, migrated, dropped at session end."""
    base = Settings()
    if db.is_sqlite_url(base.database_url):
        pytest.skip("REELDEX_DATABASE_URL points at SQLite: no dev Postgres")
    name = f"reeldex_test_{uuid.uuid4().hex[:10]}"
    parts = urlsplit(base.database_url)
    try:
        admin = psycopg.connect(base.database_url, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.skip(f"dev Postgres not reachable: {e}")
    admin.execute(f'CREATE DATABASE "{name}"')
    url = urlunsplit(parts._replace(path=f"/{name}"))
    db.migrate(Settings(database_url=url))
    yield url
    admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    admin.close()


@pytest.fixture(scope="session")
def test_db_url(request, tmp_path_factory):
    """The migrated throwaway database of the selected backend (see REELDEX_TEST_DB)."""
    if SQLITE:
        url = f"sqlite:///{tmp_path_factory.mktemp('sqlite') / 'reeldex-test.db'}"
        db.migrate(Settings(_env_file=None, database_url=url))
        return url
    return request.getfixturevalue("pg_db_url")


@pytest.fixture
def settings(test_db_url, tmp_path):
    s = Settings(
        _env_file=None,  # tests must not pick up deploy/dev/.env (LLM paths, allowlist, ...)
        database_url=test_db_url,
        media_dir=tmp_path / "media",
        secrets_dir=tmp_path / "secrets",
        vault_dir=tmp_path / "vault",
        web_entry_image_dir=tmp_path / "entry-images",
        output_language="en",
        llm_base_url=LLM_URL,
        llm_api_key="",
        embed_base_url=EMBED_URL,
        asr_base_url=ASR_URL,
        sponsorblock_url=SB_URL,
        search_min_interval_s=0,
        backoff_base_s=10,
        max_attempts=3,
        dedupe_after_geocode=False,  # stage tests expect their entries as extracted
    )
    conn = db.connect(s)
    if db.is_sqlite_url(s.database_url):
        conn.execute("DELETE FROM users")  # foreign keys cascade
        conn.execute("DELETE FROM purge_items")  # (the delete triggers queue some)
    else:
        conn.execute("TRUNCATE users, purge_items CASCADE")
    conn.commit()
    conn.close()
    return s


@pytest.fixture
def conn(settings):
    c = db.connect(settings)
    yield c
    c.close()


@pytest.fixture(scope="session")
def test_video(tmp_path_factory):
    """8s 320x240 test video: four distinct 2s scenes (hard cuts), plus a sine tone."""
    out = tmp_path_factory.mktemp("vid") / "test.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=2",
         "-f", "lavfi", "-i", "color=c=red:size=320x240:rate=15:duration=2",
         "-f", "lavfi", "-i", "smptebars=size=320x240:rate=15:duration=2",
         "-f", "lavfi", "-i", "rgbtestsrc=size=320x240:rate=15:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=8",
         "-filter_complex", "[0:v][1:v][2:v][3:v]concat=n=4:v=1:a=0[v]",
         "-map", "[v]", "-map", "4:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(out)],
        check=True,
    )  # fmt: skip
    return out


# ---- web account fixtures (language, avatar, copy buttons) -----------------------------------

SAME = {"Sec-Fetch-Site": "same-origin"}  # what a browser sends for our own pages' requests


def jmerge(conn, col: str = "payload") -> str:
    """SQL expression merging one bound JSON parameter into a jsonb column (PG `||`)."""
    return f"json_patch({col}, %s)" if db.is_sqlite(conn) else f"{col} || %s"


def jdrop(conn, key: str) -> str:
    """SQL expression removing payload[key] (PG `payload - 'key'`)."""
    return (f"json_remove(payload, '$.{key}')" if db.is_sqlite(conn)
            else f"payload - '{key}'")


def jset(conn, key: str) -> str:
    """SQL expression setting payload[key] to one bound text parameter."""
    if db.is_sqlite(conn):
        return f"json_set(payload, '$.{key}', %s)"
    return f"jsonb_set(payload, '{{{key}}}', to_jsonb(%s::text))"


def link_web(conn, *names: str) -> None:
    """Give each named user a web identity (Keycloak subject `sub-<name>`) and commit."""
    for name in names:
        conn.execute(
            "INSERT INTO user_identities (channel, identity, user_id) "
            "SELECT 'web', %s, id FROM users WHERE name = %s ON CONFLICT DO NOTHING",
            (f"sub-{name}", name),
        )
    conn.commit()


def seed_account(conn, name: str, settings=None) -> dict:
    """A user with one row in every table that has a `user_id` column (test_deletion checks that
    none is missing, so a new table must be added here). With `settings`, the source also has a
    media dir and a vault note on disk. Commits."""
    from psycopg.types.json import Jsonb

    uid = db.get_or_create_user(conn, name)
    conn.execute(
        "INSERT INTO calendar_accounts (user_id, username, token_hash) VALUES (%s, %s, 'x')",
        (uid, calaccess.new_username()),
    )
    sid, eid, fid, chat = db.new_id(), db.new_id(), db.new_id(), db.new_id()

    def ins(table, **cols):
        names = ", ".join(cols)
        conn.execute(
            f"INSERT INTO {table} ({names}) VALUES ({', '.join(['%s'] * len(cols))})",  # noqa: S608
            list(cols.values()),
        )

    ins("sources", id=sid, user_id=uid, source_key=f"k:{name}", url="https://example.org/v",
        platform="web", title=f"{name} video", status="done")  # fmt: skip
    ins("media_assets", id=fid, user_id=uid, source_id=sid, kind="frame",
        path=f"sources/{sid}/frames/f.jpg")  # fmt: skip
    ins("transcripts", source_id=sid, user_id=uid, segments=Jsonb([]))
    ins("ocr_texts", id=db.new_id(), user_id=uid, source_id=sid, frame_id=fid, text="x")
    kid = db.new_id()
    ins("kinds", id=kid, user_id=uid, label="idea", label_key="idea", shape="note")
    ins("entries", id=eid, user_id=uid, type="idea", natural_key=f"idea:{name}", payload=Jsonb({}),
        kind_id=kid)  # fmt: skip
    ins("evidence", id=db.new_id(), user_id=uid, entry_id=eid, source_id=sid, frame_id=fid)
    ins("links", id=db.new_id(), user_id=uid, source_id=sid, url="https://a.b")
    ins("jobs", id=db.new_id(), user_id=uid, source_id=sid, stage="fetch", state="done")
    ins("memory_sync", user_id=uid, object_kind="source", object_id=sid, sink="supermemory",
        external_id=f"doc-{name}")  # fmt: skip
    ins("frame_descriptions", id=db.new_id(), user_id=uid, source_id=sid, frame_id=fid,
        description="d")  # fmt: skip
    ins("extractions", source_id=sid, user_id=uid, result=Jsonb({}))
    ins("capture_origins", id=db.new_id(), source_id=sid, user_id=uid, channel="matrix",
        room_id="!r", event_id=f"$e{name}")  # fmt: skip
    ins("notifications", id=db.new_id(), user_id=uid, source_id=sid, kind="done")
    ins("source_notes", id=db.new_id(), user_id=uid, source_id=sid, room_id="!r",
        event_id=f"$n{name}", body="note")  # fmt: skip
    ins("reply_entry_maps", room_id="!r", event_id=f"$m{name}", user_id=uid, source_id=sid,
        entry_ids=Jsonb([str(eid)]))  # fmt: skip
    ins("ask_chats", id=chat, user_id=uid, title="t")
    ins("ask_messages", id=db.new_id(), chat_id=chat, user_id=uid, role="user",
        content=Jsonb("hi"))  # fmt: skip
    ins("user_identities", channel="web", identity=f"sub-{name}", user_id=uid)
    token = uuid.uuid4().hex
    ins("entry_images", id=db.new_id(), user_id=uid, entry_id=eid, token=token, width=8, height=8)
    ins("entry_notes", user_id=uid, entry_id=eid, body="my note")
    coll = db.new_id()
    ins("collections", id=coll, user_id=uid, name="Seed list")
    ins("collection_entries", collection_id=coll, entry_id=eid, user_id=uid)
    ins("recipe_translations", entry_id=eid, user_id=uid, lang="de", src_hash="h",
        payload=Jsonb({}))  # fmt: skip
    auto_token = uuid.uuid4().hex
    ins("entry_auto_photos", entry_id=eid, user_id=uid, state="set", token=auto_token,
        width=8, height=8, source="wikidata")  # fmt: skip
    ins("entry_websites", entry_id=eid, user_id=uid, state="set", url="https://example.org/",
        source="osm", food=True, menu_state="set", menu_url="https://example.org/menu",
        menu_kind="html", menu_text="Soup 5,00 EUR")  # fmt: skip
    ins("entry_dates", id=db.new_id(), user_id=uid, entry_id=eid, starts_on="2026-12-01",
        ends_on="2026-12-24", origin="manual")  # fmt: skip
    ins("entry_aliases", user_id=uid, type="idea", natural_key=f"idea:{name}-old", entry_id=eid)
    ins("removed_entries", source_id=sid, user_id=uid, type="idea", natural_key="idea:gone")
    eid2 = db.new_id()  # a second entry only to hold a checked pair (its notes go with the user)
    ins("entries", id=eid2, user_id=uid, type="place", natural_key=f"place:{name}",
        payload=Jsonb({}))  # fmt: skip
    ea, eb = sorted([eid, eid2], key=str)
    ins("entry_pair_checks", user_id=uid, entry_a=ea, entry_b=eb, decision="different")
    ins("duplicate_candidates", user_id=uid, entry_a=ea, entry_b=eb)
    ins("auto_merges", id=db.new_id(), user_id=uid, kept_id=eid, kept_name="k", merged_id=eid2,
        merged_name="m", decided_by="rule")  # fmt: skip
    conn.commit()
    out = {"id": uid, "source": sid, "entry": eid, "entry2": eid2, "doc": f"doc-{name}",
           "image_token": token, "auto_token": auto_token}  # fmt: skip
    if settings is not None:
        img_dir = settings.web_entry_image_dir / str(uid)
        img_dir.mkdir(parents=True)
        for size in (1600, 400):
            for t in (token, auto_token):
                (img_dir / f"{t}-{size}.webp").write_bytes(b"webp")
        d = settings.media_dir / "sources" / str(sid) / "frames"
        d.mkdir(parents=True)
        (d / "f.jpg").write_bytes(b"jpg")
        note = settings.vault_dir / "sources" / f"{name}-video.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(f'---\nreeldex_id: "{sid}"\n---\ngenerated\n\n## Meine Notizen\n\n')
        out["note"] = note
    return out


@pytest.fixture
def acct_settings(settings, tmp_path):
    return settings.model_copy(update={
        "web_tiles_file": tmp_path / "none.pmtiles",
        "web_avatar_dir": tmp_path / "avatars",
    })  # fmt: skip


@pytest.fixture
def acct_client(acct_settings, acct_users):
    from fastapi.testclient import TestClient

    from reeldex.web.app import create_app

    return TestClient(create_app(acct_settings))


@pytest.fixture
def acct_users(acct_settings, conn):
    """leon owns two done sources, eve one: {name: {"id", "sources": [{id, ref, title}]}}."""
    out = {}
    for name, titles in (("leon", ["Leon one", "Leon two"]), ("eve", ["Eve private"])):
        uid = db.get_or_create_user(conn, name)
        rows = []
        for i, title in enumerate(titles):
            sid = db.new_id()
            ref = conn.execute(
                "INSERT INTO sources (id, user_id, source_key, url, platform, title, author, "
                "status, summary) VALUES (%s, %s, %s, 'https://www.youtube.com/watch?v=abc', "
                "'youtube', %s, 'Auth', 'done', 'A summary.') RETURNING ref",
                (sid, uid, f"yt:{name}{i}", title),
            ).fetchone()["ref"]
            rows.append({"id": sid, "ref": ref, "title": title})
        out[name] = {"id": uid, "sources": rows}
    link_web(conn, "leon", "eve")
    return out


@pytest.fixture(autouse=True)
def _close_web_pools():
    yield
    from reeldex.web.app import close_pools

    close_pools()
