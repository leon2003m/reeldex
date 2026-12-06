"""Web identity: the Keycloak subject decides who somebody is, nothing else does."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from reeldex import accounts, db
from reeldex.web.app import create_app

pytestmark = pytest.mark.portable

SUB_A = "11111111-1111-4111-8111-111111111111"
SUB_B = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def web(acct_settings, acct_users):
    return TestClient(create_app(acct_settings))


def as_sub(sub, **extra):
    return {"X-Forwarded-User": sub, **extra}


def count_users(conn):
    conn.rollback()
    return conn.execute("SELECT count(*) AS n FROM users").fetchone()["n"]


def test_first_login_creates_one_empty_account(web, conn):
    before = count_users(conn)
    r = web.get("/", headers=as_sub(SUB_A, **{"X-Forwarded-Preferred-Username": "Ann"}))
    assert r.status_code == 200
    assert "Leon one" not in r.text
    assert web.get("/", headers=as_sub(SUB_A)).status_code == 200
    assert count_users(conn) == before + 1


def test_email_change_keeps_the_account_and_email_alone_is_nothing(web, conn):
    web.get("/", headers=as_sub(SUB_A, **{"X-Forwarded-Email": "a@example.com"}))
    n = count_users(conn)
    h = as_sub(SUB_A, **{"X-Forwarded-Email": "b@example.com"})
    assert web.get("/", headers=h).status_code == 200
    assert count_users(conn) == n
    assert web.get("/", headers={"X-Forwarded-Email": "a@example.com"}).status_code == 403


@pytest.mark.parametrize("bad", ["", "   ", "leon@example.com", "a b", "x" * 256])
def test_invalid_subject_is_refused_without_creating_anything(web, conn, bad):
    n = count_users(conn)
    assert web.get("/", headers=as_sub(bad)).status_code == 403
    assert count_users(conn) == n


def test_username_never_lands_on_an_existing_user(web, conn, acct_users):
    h = as_sub(SUB_A, **{"X-Forwarded-Preferred-Username": "leon"})
    assert "Leon one" not in web.get("/", headers=h).text
    conn.rollback()
    row = accounts.find_identity(conn, accounts.WEB, SUB_A)
    assert row["id"] != acct_users["leon"]["id"] and row["name"] != "leon"


def test_linked_subject_sees_its_library_and_others_do_not(web, conn, acct_users):
    conn.execute(
        "INSERT INTO user_identities (channel, identity, user_id) VALUES ('web', %s, %s)",
        (SUB_A, acct_users["leon"]["id"]),
    )
    conn.commit()
    assert "Leon one" in web.get("/", headers=as_sub(SUB_A)).text
    assert "Leon one" not in web.get("/", headers=as_sub(SUB_B)).text


def test_disabled_account_cannot_log_in_or_start_over(web, conn):
    web.get("/", headers=as_sub(SUB_A))
    conn.rollback()
    conn.execute(
        "UPDATE users SET disabled_at = now() WHERE id = %s",
        (accounts.find_identity(conn, accounts.WEB, SUB_A)["id"],),
    )
    conn.commit()
    n = count_users(conn)
    assert web.get("/", headers=as_sub(SUB_A)).status_code == 403
    assert count_users(conn) == n


def test_concurrent_first_requests_make_one_account(acct_settings, conn):
    def login(_):
        c = db.connect(acct_settings)
        try:
            return accounts.provision_web(c, SUB_A, "Ann")["id"]
        finally:
            c.close()

    with ThreadPoolExecutor(8) as ex:
        assert len(set(ex.map(login, range(16)))) == 1


def test_ui_shows_the_display_name_and_never_the_generated_slug(web, conn):
    h = as_sub(SUB_A, **{"X-Forwarded-Preferred-Username": "Ann Example"})
    page = web.get("/", headers=h)
    conn.rollback()
    slug = accounts.find_identity(conn, accounts.WEB, SUB_A)["name"]
    assert slug.startswith("ann-example-") and slug not in page.text
    assert "Ann Example" in page.text
    for url in ("/entries", "/account"):
        assert slug not in web.get(url, headers=h).text, url
