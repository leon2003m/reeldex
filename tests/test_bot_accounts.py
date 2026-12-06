"""Bots and web capture use the identity table: only linked, enabled users get in. The env
allowlists are a seed only."""

import asyncio
from types import SimpleNamespace

import pytest
from conftest import SAME
from fastapi.testclient import TestClient
from nio import InviteMemberEvent
from test_bot import LEON, ME, ROOM, YT, bot, count, run_event, text_event  # noqa: F401
from test_telegram import TOKEN, UID, run_update, tbot, tg, update  # noqa: F401

from reeldex import accounts, cli
from reeldex.config import Settings
from reeldex.pipeline import ingest
from reeldex.web.app import create_app

pytestmark = pytest.mark.portable


def disable(conn, name):
    accounts.set_disabled(conn, name, True)
    conn.commit()


def test_matrix_disabled_user_is_refused_like_a_stranger(bot, conn):  # noqa: F811
    disable(conn, "leon")
    run_event(bot, text_event(LEON, YT))
    assert bot.client.sent == [] and count(conn, "sources") == 0
    accounts.set_disabled(conn, "leon", False)
    conn.commit()
    run_event(bot, text_event(LEON, YT))
    assert count(conn, "sources") == 1


def test_matrix_unlinked_user_is_refused_even_if_the_env_names_them(settings, conn):
    from test_bot import FakeClient

    from reeldex.bot.core import Bot

    s = settings.model_copy(update={"matrix_allowed_users": f"{LEON}=leon"})
    b = Bot(FakeClient(), s)
    b.started = True
    run_event(b, text_event(LEON, YT))  # the env is a seed (done at start), not a check
    assert b.client.sent == [] and count(conn, "sources") == 0


def test_matrix_disabled_user_cannot_invite(bot, conn):  # noqa: F811
    disable(conn, "leon")
    ev = InviteMemberEvent.from_dict({
        "type": "m.room.member", "event_id": "$i", "sender": LEON, "origin_server_ts": 1,
        "state_key": ME, "content": {"membership": "invite"},
    })  # fmt: skip
    asyncio.run(bot.on_invite(SimpleNamespace(room_id="!a"), ev))
    assert bot.client.joined == []


def test_telegram_disabled_user_is_refused(tbot, conn):  # noqa: F811
    disable(conn, "leon")
    run_update(tbot, update("https://www.youtube.com/watch?v=jNQXAC9IVRw"))
    assert count(conn, "sources") == 0
    accounts.set_disabled(conn, "leon", False)
    conn.commit()
    run_update(tbot, update("https://www.youtube.com/watch?v=jNQXAC9IVRw", uupdate=2, mid=11))
    assert count(conn, "sources") == 1


def test_telegram_unlinked_id_is_refused(tbot, conn):  # noqa: F811
    run_update(tbot, update("https://www.youtube.com/watch?v=jNQXAC9IVRw", uid=999))
    assert count(conn, "sources") == 0


def test_web_capture_refused_for_a_disabled_user(settings, conn):
    accounts.link(conn, "leon", "web", "sub-leon")
    conn.commit()
    disable(conn, "leon")
    c = TestClient(create_app(settings.model_copy(update={"web_semantic_search": False})))
    r = c.post("/share/capture", json={"url": YT},
               headers={"X-Forwarded-User": "sub-leon", **SAME, "Accept": "application/json"})
    assert r.status_code == 403
    assert count(conn, "sources") == 0


def test_ingest_refuses_disabled_and_deleted_users_on_any_channel(settings, conn):
    accounts.link(conn, "leon", "web", "sub-leon")
    disable(conn, "leon")
    for create in (True, False):
        with pytest.raises(accounts.AccountError):
            ingest(conn, settings, YT, "leon", create_user=create)
    conn.rollback()
    assert count(conn, "sources") == 0
    # a user that is gone is not recreated by a request that was already on its way
    with pytest.raises(accounts.AccountError):
        ingest(conn, settings, YT, "ghost", create_user=False)
    conn.rollback()
    assert accounts.find_by_name(conn, "ghost") is None
    assert ingest(conn, settings, YT, "ghost").created  # the operator CLI still creates


def test_env_seed_adds_missing_links_and_never_overwrites(conn):
    accounts.link(conn, "leon", "matrix", LEON)
    accounts.link(conn, "anna", "telegram", "5")
    conn.commit()
    added = accounts.seed_identities(conn, "matrix", {LEON: "eve", "@new:hs": "newbie"})
    assert added == 1  # leon's link is kept, even though the env says eve
    assert accounts.find_identity(conn, "matrix", LEON)["name"] == "leon"
    assert accounts.find_identity(conn, "matrix", "@new:hs")["name"] == "newbie"
    # repeating the seed changes nothing; a conflicting entry is skipped, not fatal
    assert accounts.seed_identities(conn, "matrix", {LEON: "eve", "@new:hs": "newbie"}) == 0
    assert accounts.seed_identities(conn, "telegram", {5: "eve", 6: "eve"}) == 1
    assert accounts.find_identity(conn, "telegram", "5")["name"] == "anna"
    assert accounts.find_identity(conn, "telegram", "6")["name"] == "eve"


def test_env_seed_does_not_bring_back_a_deleted_user(conn):
    assert accounts.seed_identities(conn, "matrix", {"@gone:hs": "gone"}) == 1
    uid = accounts.find_by_name(conn, "gone")["id"]
    assert accounts.delete_account(conn, uid)
    conn.commit()
    # the next bot start seeds the same env again: the deleted user stays deleted
    assert accounts.seed_identities(conn, "matrix", {"@gone:hs": "gone"}) == 0
    assert accounts.find_by_name(conn, "gone") is None
    assert accounts.find_identity(conn, "matrix", "@gone:hs") is None
    # the marker holds no plain identity and no user reference
    keys = [r["key_hash"] for r in conn.execute("SELECT key_hash FROM seeded_identities")]
    assert keys and all("gone" not in k for k in keys)


def test_env_seed_marks_identities_that_were_linked_before(conn):
    accounts.link(conn, "leon", "matrix", LEON)
    conn.commit()
    assert accounts.seed_identities(conn, "matrix", {LEON: "leon"}) == 0
    uid = accounts.find_by_name(conn, "leon")["id"]
    accounts.delete_account(conn, uid)
    conn.commit()
    assert accounts.seed_identities(conn, "matrix", {LEON: "leon"}) == 0
    assert accounts.find_by_name(conn, "leon") is None


def test_seed_does_not_enable_a_disabled_user(conn):
    accounts.link(conn, "leon", "matrix", LEON)
    disable(conn, "leon")
    accounts.seed_identities(conn, "matrix", {LEON: "leon"})
    assert accounts.active_name(conn, "matrix", LEON) is None


def test_telegram_starts_with_an_empty_allowlist_and_seeds_the_env(settings, monkeypatch, conn,
                                                                    tmp_path):
    import logging

    httpx_log = logging.getLogger("httpx")
    monkeypatch.setattr(httpx_log, "level", httpx_log.level)  # cmd_telegram silences it
    (tmp_path / "telegram_bot_token").write_text(TOKEN)
    s = settings.model_copy(update={"secrets_dir": tmp_path,
                                    "telegram_allowed_users": f"{UID}=leon"})
    started = []

    async def fake_run(self):
        started.append(self)

    monkeypatch.setattr("reeldex.telegram.core.TelegramBot.run", fake_run)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["telegram"]) == 0 and started
    assert accounts.find_identity(conn, "telegram", str(UID))["name"] == "leon"
    # and with nothing configured at all it still starts
    started.clear()
    monkeypatch.setattr(cli, "get_settings",
                        lambda: s.model_copy(update={"telegram_allowed_users": ""}))
    assert cli.main(["telegram"]) == 0 and started


def test_settings_no_longer_need_an_allowlist():
    assert Settings(_env_file=None).matrix_allowlist == {}
