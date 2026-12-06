"""`reeldex user ...` and the account functions behind it."""

import pytest
from conftest import seed_account

from reeldex import accounts, cli, db

pytestmark = pytest.mark.portable

SUB = "33333333-3333-4333-8333-333333333333"
MX = "@leon:hs.example"


@pytest.fixture
def run(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    def go(*argv, stdin=None):
        if stdin is not None:
            monkeypatch.setattr("builtins.input", lambda _p="": stdin)
        rc = cli.main(["user", *argv])
        out = capsys.readouterr()
        return rc, out.out, out.err

    return go


def test_link_creates_the_user_and_is_idempotent(run, conn):
    assert run("link", "leon", "matrix", MX)[0] == 0
    assert accounts.find_identity(conn, "matrix", MX)["name"] == "leon"
    rc, out, _ = run("link", "leon", "matrix", MX)
    assert rc == 0 and "already linked" in out
    assert conn.execute("SELECT count(*) AS n FROM users").fetchone()["n"] == 1


def test_link_conflict_is_refused_and_changes_nothing(run, conn):
    run("link", "leon", "telegram", "4242")
    rc, _out, err = run("link", "eve", "telegram", "4242")
    assert rc == 1 and "already linked to leon" in err
    conn.rollback()
    assert accounts.find_identity(conn, "telegram", "4242")["name"] == "leon"
    assert accounts.find_by_name(conn, "eve") is None  # not even created


@pytest.mark.parametrize("channel, bad", [
    ("web", "leon@example.com"), ("web", ""), ("matrix", "leon"), ("matrix", "@x"),
    ("telegram", "leon"), ("telegram", "-5"), ("telegram", "0"),
])  # fmt: skip
def test_link_rejects_malformed_identities(run, conn, channel, bad):
    assert run("link", "leon", channel, bad)[0] == 1
    conn.rollback()
    assert accounts.find_by_name(conn, "leon") is None


def test_changing_a_link_is_unlink_then_link(run, conn):
    run("link", "leon", "web", SUB)
    assert run("link", "eve", "web", SUB)[0] == 1
    assert run("unlink", "web", SUB)[0] == 0
    assert run("unlink", "web", SUB)[0] == 1  # nothing left to remove
    assert run("link", "eve", "web", SUB)[0] == 0
    conn.rollback()
    assert accounts.find_identity(conn, "web", SUB)["name"] == "eve"
    assert accounts.find_by_name(conn, "leon")  # unlink keeps the user


def test_there_is_no_relink_command(run):
    with pytest.raises(SystemExit):
        run("relink", "leon", "web", SUB)


def test_list_shows_name_display_identities_state_and_sources(run, conn, settings):
    seed_account(conn, "ann")
    conn.execute("UPDATE users SET display_name = 'Ann A.' WHERE name = 'ann'")
    conn.commit()  # the CLI works on its own connection and would wait for this row lock
    run("link", "ann", "matrix", MX)
    run("link", "bob", "telegram", "7")
    run("disable", "bob")
    conn.commit()
    rc, out, _ = run("list")
    lines = {ln.split("\t")[0]: ln.split("\t") for ln in out.strip().splitlines()}
    assert rc == 0
    assert lines["ann"][1] == "Ann A." and "web:sub-ann" in lines["ann"][2]
    assert f"matrix:{MX}" in lines["ann"][2] and lines["ann"][3] == "active"
    assert lines["ann"][4] == "1 source(s)"
    assert lines["bob"][3] == "DISABLED" and lines["bob"][4] == "0 source(s)"


def test_disable_and_enable(run, conn):
    run("link", "leon", "web", SUB)
    assert run("disable", "leon")[0] == 0
    conn.rollback()
    assert accounts.active_name(conn, "web", SUB) is None
    assert accounts.find_identity(conn, "web", SUB)["disabled_at"] is not None
    assert run("enable", "leon")[0] == 0
    conn.rollback()
    assert accounts.active_name(conn, "web", SUB) == "leon"
    assert run("disable", "nobody")[0] == 1


def test_delete_asks_unless_yes(run, conn, settings):
    a = seed_account(conn, "ann", settings)
    rc, _o, err = run("delete", "ann", stdin="no")
    assert rc == 1 and "nothing was deleted" in err
    conn.rollback()
    assert accounts.find_by_name(conn, "ann")
    assert run("delete", "ann", stdin="ann")[0] == 0
    conn.rollback()
    assert accounts.find_by_name(conn, "ann") is None
    assert conn.execute("SELECT 1 FROM purge_items WHERE kind = 'media_dir' AND target = %s",
                        (str(a["source"]),)).fetchone()  # the same purge path as the web
    assert run("delete", "ann", "--yes")[0] == 1  # gone already


def test_delete_yes_does_not_ask(run, conn, monkeypatch):
    seed_account(conn, "ann")

    def no_prompt(_p=""):
        raise AssertionError("must not ask")

    monkeypatch.setattr("builtins.input", no_prompt)
    assert cli.main(["user", "delete", "ann", "--yes"]) == 0


def test_two_users_cannot_end_up_with_one_identity(conn):
    uid = db.get_or_create_user(conn, "leon")
    db.get_or_create_user(conn, "eve")
    accounts.link(conn, "leon", "web", SUB)
    conn.commit()
    with pytest.raises(accounts.AccountError):
        accounts.link(conn, "eve", "web", SUB)
    conn.rollback()
    assert accounts.find_identity(conn, "web", SUB)["id"] == uid


def _spy_migrate(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.db, "migrate", lambda s: calls.append(s) or [])
    monkeypatch.setattr(cli, "cmd_worker", lambda args: 0)
    return calls


def test_long_running_commands_migrate_on_start(monkeypatch, settings):
    calls = _spy_migrate(monkeypatch)
    s = settings.model_copy(update={"auto_migrate": True})
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["worker"]) == 0
    assert calls == [s]


def test_auto_migrate_off_and_one_shot_commands_do_not_migrate(monkeypatch, settings, capsys):
    calls = _spy_migrate(monkeypatch)
    monkeypatch.setattr(cli, "get_settings",
                        lambda: settings.model_copy(update={"auto_migrate": False}))
    assert cli.main(["worker"]) == 0
    monkeypatch.setattr(cli, "get_settings",
                        lambda: settings.model_copy(update={"auto_migrate": True}))
    cli.main(["user", "list"])
    assert calls == []


def test_tests_never_auto_migrate_by_default():
    from reeldex.config import Settings
    assert Settings(_env_file=None).auto_migrate is False  # conftest guard
