"""Account settings: UI language (save, cookie, rendering in both languages) and cross-site POSTs."""

import re
import shutil
from datetime import UTC, datetime

import bcrypt
import pytest
from conftest import SAME

from reeldex import calaccess, worker
from reeldex.web import account, i18n

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}
JSON = {"Accept": "application/json"}


def lang_of(conn, user) -> str:
    return conn.execute("SELECT language FROM users WHERE id = %s", (user["id"],)).fetchone()["language"]


def set_lang(client, lang, headers=None):
    return client.post("/account/language", data={"language": lang},
                       headers={**LEON, **SAME, **JSON, **(headers or {})})  # fmt: skip


# ---- the cross-site rule ----------------------------------------------------------------------


@pytest.mark.parametrize(("headers", "ok"), [
    ({"sec-fetch-site": "same-origin"}, True),
    ({"sec-fetch-site": "cross-site"}, False),
    ({"sec-fetch-site": "same-site"}, False),
    ({"sec-fetch-site": "none"}, False),
    # Sec-Fetch-Site wins over a matching Origin
    ({"sec-fetch-site": "cross-site", "origin": "https://reeldex.int"}, False),
    ({"origin": "https://reeldex.int"}, True),
    ({"origin": "https://evil.example"}, False),
    ({"origin": "https://reeldex.int.evil.example"}, False),
    ({"origin": "null"}, False),
    ({}, False),
])
def test_same_origin_rule(headers, ok):
    headers = {**headers, "host": "reeldex.int"}
    assert account.same_origin(headers, account.own_hosts(headers)) is ok


def test_origin_may_match_the_proxys_forwarded_host():
    h = {"origin": "https://reeldex.example.com", "host": "web:18170",
         "x-forwarded-host": "reeldex.example.com"}
    assert account.same_origin(h, account.own_hosts(h))


def test_every_post_without_same_origin_is_refused_everywhere(acct_client, acct_users):
    r = acct_client.post("/account/language", data={"language": "de"},
                         headers={**LEON, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and r.json()["ok"] is False


def test_cross_site_language_change_is_rejected_and_changes_nothing(acct_client, acct_users, conn):
    for h in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}, {}):
        r = acct_client.post("/account/language", data={"language": "de"}, headers={**LEON, **h})
        assert r.status_code == 403
        assert i18n.LANG_COOKIE not in r.cookies
    assert lang_of(conn, acct_users["leon"]) == "en"


def test_unknown_routes_keep_their_405(acct_client, acct_users):
    assert acct_client.post("/", headers=LEON).status_code == 405


# ---- saving the language ----------------------------------------------------------------------


def test_language_is_saved_on_the_user_and_in_a_cookie(acct_client, acct_users, conn):
    assert lang_of(conn, acct_users["leon"]) == "en"
    r = set_lang(acct_client, "de")
    assert r.status_code == 200 and r.json() == {"ok": True, "language": "de"}
    assert lang_of(conn, acct_users["leon"]) == "de"
    cookie = r.headers["set-cookie"]
    assert f"{i18n.LANG_COOKIE}=de" in cookie and "SameSite=lax" in cookie
    assert "HttpOnly" in cookie and "Max-Age=31536000" in cookie
    assert set_lang(acct_client, "en").status_code == 200
    assert lang_of(conn, acct_users["leon"]) == "en"


def test_language_only_changes_the_callers_own_setting(acct_client, acct_users, conn):
    set_lang(acct_client, "de")
    assert lang_of(conn, acct_users["leon"]) == "de" and lang_of(conn, acct_users["eve"]) == "en"
    # eve (other identity) still gets English, even though the client sent leon's cookie before
    acct_client.cookies.clear()
    page = acct_client.get("/", headers=EVE).text
    assert '<html lang="en">' in page and "Log out" in page
    # a body field cannot name another user: there is none, extra fields are ignored
    r = acct_client.post("/account/language", data={"language": "de", "user": "eve", "id": "x"},
                         headers={**EVE, **SAME, **JSON})
    assert lang_of(conn, acct_users["eve"]) == "de"
    assert r.status_code == 200


@pytest.mark.parametrize("value", ["fr", "", "DE ", "de-AT", "english", "de;drop"])
def test_invalid_language_is_rejected(acct_client, acct_users, conn, value):
    r = set_lang(acct_client, value)
    if value.strip().lower() == "de":  # case and padding are normalised only for the exact code
        assert r.status_code == 200
        return
    assert r.status_code == 400 and r.json()["ok"] is False
    assert lang_of(conn, acct_users["leon"]) == "en"


def test_language_needs_an_identity(acct_client, acct_users, conn):
    r = acct_client.post("/account/language", data={"language": "de"}, headers={**SAME, **JSON})
    assert r.status_code == 403
    assert lang_of(conn, acct_users["leon"]) == "en"


def test_plain_form_post_redirects_back_to_the_page(acct_client, acct_users, conn):
    r = acct_client.post("/account/language", data={"language": "de"}, follow_redirects=False,
                         headers={**LEON, **SAME, "Referer": "http://testserver/entries?type=tool"})
    assert r.status_code == 303 and r.headers["location"] == "/entries?type=tool"
    r = acct_client.post("/account/language", data={"language": "de"}, follow_redirects=False,
                         headers={**LEON, **SAME, "Referer": "https://evil.example/x"})
    assert r.headers["location"] == "/"


# ---- rendering --------------------------------------------------------------------------------


def test_english_is_the_default(acct_client, acct_users):
    page = acct_client.get("/", headers=LEON).text
    assert '<html lang="en">' in page
    assert "Sources" in page and "Log out" in page and "Appearance" in page
    assert "Quellen" not in page and "Abmelden" not in page


def test_german_pages_after_choosing_deutsch(acct_client, acct_users):
    set_lang(acct_client, "de")
    for url in ("/", "/entries", "/map", "/search?q=Leon", f"/sources/{acct_users['leon']['sources'][0]['id']}"):
        page = acct_client.get(url, headers=LEON).text
        assert '<html lang="de">' in page, url
        assert "Abmelden" in page and "Darstellung" in page and "Sprache" in page, url
        assert "Quellen" in page and "Einträge" in page and "Karte" in page, url
        assert "Log out" not in page and "Skip to content" not in page, url
    # the select shows Deutsch as the current value
    assert '<option value="de" selected>Deutsch</option>' in acct_client.get("/", headers=LEON).text


def test_content_is_never_translated(acct_client, acct_users):
    set_lang(acct_client, "de")
    page = acct_client.get("/", headers=LEON).text
    assert "Leon one" in page and "Leon two" in page and "A summary." not in page  # as stored
    detail = acct_client.get(f"/sources/{acct_users['leon']['sources'][0]['id']}", headers=LEON).text
    assert "A summary." in detail  # the stored summary, untouched
    assert "Original öffnen" in detail and "Open original" not in detail


def test_language_applies_to_fragments_and_js_strings(acct_client, acct_users):
    set_lang(acct_client, "de")
    frag = acct_client.get("/sources/fragment?q=zzzzqq", headers=LEON).text
    assert "Keine Quellen passen zu „zzzzqq“." in frag
    page = acct_client.get("/", headers=LEON).text
    assert "data-msgs=" in page and "Karte konnte nicht gestartet" in page  # JS strings: data attr
    assert "%(n)s" not in page


def test_user_language_survives_without_the_cookie_and_cookie_covers_error_pages(
        acct_client, acct_users):
    set_lang(acct_client, "de")
    acct_client.cookies.clear()
    assert '<html lang="de">' in acct_client.get("/", headers=LEON).text  # saved on the user
    # no identity: the 403 page follows the cookie
    acct_client.cookies.set(i18n.LANG_COOKIE, "de")
    r = acct_client.get("/")
    assert r.status_code == 403 and '<html lang="de">' in r.text and "Das darfst du nicht sehen" in r.text
    acct_client.cookies.set(i18n.LANG_COOKIE, "xx")  # junk falls back to English
    r = acct_client.get("/")
    assert '<html lang="en">' in r.text and "This isn&#39;t yours to see" in r.text
    r = acct_client.get("/offline")
    assert "You're offline" in r.text


def test_dates_follow_the_language(acct_client, acct_users, conn):
    year = datetime.now(UTC).year
    conn.execute("UPDATE sources SET created_at = make_timestamptz(%s, 11, 8, 12, 0, 0, 'UTC')",
                 (year,))
    conn.commit()
    en = acct_client.get("/sources/fragment", headers=LEON).text
    assert "8 Nov" in en and "8. Nov." not in en
    set_lang(acct_client, "de")
    de = acct_client.get("/sources/fragment", headers=LEON).text
    assert "8. Nov." in de and ">8 Nov" not in de and " 8 Nov" not in de
    detail = acct_client.get(f"/sources/{acct_users['leon']['sources'][0]['id']}", headers=LEON).text
    assert "8. Nov." in detail


def test_pages_without_inline_styles_or_handlers(acct_client, acct_users):
    set_lang(acct_client, "de")
    for url in ("/", "/entries", "/search?q=x", "/map", "/offline"):
        html = acct_client.get(url, headers=LEON).text
        assert "style=" not in html and "<style" not in html and " onclick=" not in html, url


# ---- deleting the account --------------------------------------------------------------------


def rows(conn, table, uid):
    conn.rollback()
    return conn.execute(f"SELECT count(*) AS n FROM {table} WHERE user_id = %s",  # noqa: S608
                        (uid,)).fetchone()["n"]


def test_settings_page_has_the_danger_section(acct_client, acct_users):
    r = acct_client.get("/account", headers=LEON)
    assert r.status_code == 200
    assert 'action="/account/delete"' in r.text and "Delete my account" in r.text
    assert "does not delete your login account" in r.text
    set_lang(acct_client, "de")
    assert "Mein Konto löschen" in acct_client.get("/account", headers=LEON).text
    assert acct_client.get("/account").status_code == 403


def test_wrong_confirmation_changes_nothing(acct_client, acct_users, conn):
    leon = acct_users["leon"]["id"]
    for body in ({}, {"confirm": ""}, {"confirm": "yes"}, {"confirm": "delet"},
                 {"confirm": "delete me"}):  # fmt: skip
        r = acct_client.post("/account/delete", data=body, headers={**LEON, **SAME})
        assert r.status_code == 400 and "Nothing was deleted" in r.text
        assert "delete-confirm" in r.text
    assert conn.execute("SELECT 1 FROM users WHERE id = %s", (leon,)).fetchone()
    assert rows(conn, "sources", leon) == 2
    assert conn.execute("SELECT count(*) AS n FROM purge_items").fetchone()["n"] == 0


def test_delete_needs_same_origin_and_an_identity(acct_client, acct_users, conn):
    body = {"confirm": "delete"}
    for h in (LEON, {**LEON, "Sec-Fetch-Site": "cross-site"}, {**LEON, "Origin": "https://x.example"}):
        assert acct_client.post("/account/delete", data=body, headers=h).status_code == 403
    assert acct_client.post("/account/delete", data=body, headers=SAME).status_code == 403
    assert rows(conn, "sources", acct_users["leon"]["id"]) == 2


def test_delete_removes_only_the_callers_account(acct_client, acct_users, acct_settings, conn):
    leon, eve = acct_users["leon"]["id"], acct_users["eve"]["id"]
    avatar_dir = acct_settings.web_avatar_dir / str(leon)
    avatar_dir.mkdir(parents=True)
    (avatar_dir / ("a" * 32 + "-72.webp")).write_bytes(b"x")
    # an id in the request is ignored: the account is the one of the logged-in subject
    r = acct_client.post("/account/delete",
                         data={"confirm": " DELETE ", "user_id": str(eve), "id": str(eve)},
                         headers={**LEON, **SAME}, follow_redirects=False)
    # a page of its own: no redirect (the SSO session would just log the user back in)
    assert r.status_code == 200 and "location" not in r.headers
    assert r.headers["cache-control"] == "no-store" and "refresh" not in r.headers
    assert "Content-Security-Policy" in r.headers and "http-equiv" not in r.text
    assert "new, empty account" in r.text and "was not touched" in r.text
    conn.rollback()
    assert conn.execute("SELECT 1 FROM users WHERE id = %s", (leon,)).fetchone() is None
    assert conn.execute("SELECT 1 FROM users WHERE id = %s", (eve,)).fetchone()
    assert rows(conn, "sources", eve) == 1
    assert not avatar_dir.exists()
    kinds = {r["kind"] for r in conn.execute("SELECT kind FROM purge_items")}
    assert kinds == {"media_dir", "vault_note"}
    # logging in again (same subject) gives a new, empty account
    again = acct_client.get("/", headers=LEON)
    assert again.status_code == 200 and "Leon one" not in again.text
    conn.rollback()
    assert conn.execute("SELECT id FROM users u JOIN user_identities i ON i.user_id = u.id "
                        "WHERE i.identity = 'sub-leon'").fetchone()["id"] != leon


def test_goodbye_page_follows_the_language(acct_client, acct_users):
    set_lang(acct_client, "de")
    r = acct_client.post("/account/delete", data={"confirm": "delete"}, headers={**LEON, **SAME})
    assert r.status_code == 200 and "Dein Konto ist gelöscht" in r.text


def test_delete_without_any_sources(acct_client, conn):
    r = acct_client.get("/", headers={"X-Forwarded-User": "fresh-sub"})
    assert r.status_code == 200
    r = acct_client.post("/account/delete", data={"confirm": "delete"},
                         headers={"X-Forwarded-User": "fresh-sub", **SAME},
                         follow_redirects=False)
    assert r.status_code == 200 and "Your account is deleted" in r.text
    conn.rollback()
    assert conn.execute("SELECT 1 FROM user_identities WHERE identity = 'fresh-sub'"
                        ).fetchone() is None


def test_avatar_cleanup_failure_does_not_fail_the_deletion(acct_client, acct_users, conn,
                                                            monkeypatch):
    def boom(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr("reeldex.web.avatars.prune_files", boom)
    r = acct_client.post("/account/delete", data={"confirm": "delete"},
                         headers={**LEON, **SAME}, follow_redirects=False)
    assert r.status_code == 200
    conn.rollback()
    assert conn.execute("SELECT 1 FROM users WHERE id = %s",
                        (acct_users["leon"]["id"],)).fetchone() is None


def test_dev_user_mode_can_delete(acct_settings, acct_users, conn):
    from fastapi.testclient import TestClient

    from reeldex.web.app import create_app

    c = TestClient(create_app(acct_settings.model_copy(update={"web_dev_user": "leon"})))
    r = c.post("/account/delete", data={"confirm": "delete"}, headers=SAME,
               follow_redirects=False)
    assert r.status_code == 200
    conn.rollback()
    assert conn.execute("SELECT 1 FROM users WHERE name = 'leon'").fetchone() is None


# ---- offline reading: the account value for the service worker's cache -----------------------


def test_private_html_carries_an_opaque_account_value(acct_client, acct_users):
    import hashlib

    leon = acct_users["leon"]["id"]
    want = hashlib.sha256(str(leon).encode()).hexdigest()[:16]
    for url in ("/entries", "/", "/account"):
        r = acct_client.get(url, headers=LEON)
        assert r.headers["x-reeldex-account"] == want, url
    assert acct_client.get("/entries", headers=EVE).headers["x-reeldex-account"] != want
    assert want != str(leon) and len(want) == 16  # not the id itself, nor the login subject


def test_account_value_is_absent_from_non_private_responses(acct_client, acct_users):
    for url in ("/offline", "/manifest.webmanifest", "/sw.js", "/static/app.css"):
        r = acct_client.get(url, headers=LEON)
        assert "x-reeldex-account" not in r.headers, url
    assert "x-reeldex-account" not in acct_client.get("/entries").headers  # 403 page, no identity
    r = acct_client.get("/entries/fragment", headers=LEON)
    assert "x-reeldex-account" not in r.headers and "x-reeldex-purge" not in r.headers


def test_goodbye_response_tells_the_worker_to_empty_the_reading_cache(acct_client, acct_users):
    # a refused deletion (wrong word) leaves the cache alone
    r = acct_client.post("/account/delete", data={"confirm": "no"}, headers={**EVE, **SAME})
    assert r.status_code == 400 and "x-reeldex-purge" not in r.headers
    r = acct_client.post("/account/delete", data={"confirm": "delete"}, headers={**LEON, **SAME})
    assert r.status_code == 200 and r.headers["x-reeldex-purge"] == "reading"
    assert "x-reeldex-account" not in r.headers


# ---- calendar login ---------------------------------------------------------------------------

CAL_URL = "https://cal.example/"


@pytest.fixture
def cal(acct_settings, monkeypatch, tmp_path):
    """The calendar service is offered, with a logins folder of its own."""
    folder = tmp_path / "calendar-users"
    folder.mkdir()
    # acct_settings is the object the app holds, so this is what the routes see
    monkeypatch.setattr(acct_settings, "caldav_url", CAL_URL, raising=False)
    monkeypatch.setattr(acct_settings, "calendar_users_dir", folder, raising=False)
    return folder / "htpasswd"


def cal_post(client, action, headers=LEON):
    return client.post("/account/calendar", data={"action": action}, headers={**headers, **SAME})


def shown_token(html):
    m = re.search(r'data-copy="([A-Za-z0-9_-]{43})"', html)
    return m.group(1) if m else None


def users_file(path):
    return dict(line.split(":", 1) for line in path.read_text().splitlines())


def login_of(conn, user):
    return conn.execute("SELECT username, token_hash FROM calendar_accounts WHERE user_id = %s",
                        (user["id"],)).fetchone()  # fmt: skip


def test_calendar_card_is_hidden_when_the_service_is_not_offered(acct_client, acct_users):
    assert "/account/calendar" not in acct_client.get("/account", headers=LEON).text
    assert cal_post(acct_client, "create").status_code == 404


def test_calendar_create_shows_the_token_once_and_stores_only_the_hash(
    acct_client, acct_users, conn, cal
):
    r = cal_post(acct_client, "create")
    token = shown_token(r.text)
    assert r.status_code == 200 and token and r.headers["cache-control"] == "no-store"
    row = login_of(conn, acct_users["leon"])
    assert token not in row["token_hash"]
    assert bcrypt.checkpw(token.encode(), row["token_hash"].encode())
    assert users_file(cal) == {row["username"]: row["token_hash"]}
    again = acct_client.get("/account", headers=LEON)
    assert token not in again.text and row["username"] in again.text and CAL_URL in again.text


def test_calendar_second_create_does_not_replace_the_token(acct_client, acct_users, conn, cal):
    cal_post(acct_client, "create")
    before = login_of(conn, acct_users["leon"])
    r = cal_post(acct_client, "create")
    assert r.status_code == 200 and shown_token(r.text) is None
    assert login_of(conn, acct_users["leon"]) == before


def test_calendar_rotate_keeps_the_username_and_kills_the_old_token(
    acct_client, acct_users, conn, cal
):
    old = shown_token(cal_post(acct_client, "create").text)
    before = login_of(conn, acct_users["leon"])
    new = shown_token(cal_post(acct_client, "rotate").text)
    after = login_of(conn, acct_users["leon"])
    assert new and new != old and after["username"] == before["username"]
    stored = users_file(cal)[after["username"]].encode()
    assert bcrypt.checkpw(new.encode(), stored) and not bcrypt.checkpw(old.encode(), stored)


def test_calendar_rotate_without_a_login_makes_nothing(acct_client, acct_users, conn, cal):
    r = cal_post(acct_client, "rotate")
    assert r.status_code == 200 and shown_token(r.text) is None
    assert login_of(conn, acct_users["leon"]) is None


def test_calendar_remove_takes_only_the_callers_login(acct_client, acct_users, conn, cal):
    cal_post(acct_client, "create")
    cal_post(acct_client, "create", EVE)
    eve = login_of(conn, acct_users["eve"])
    # an id in the request is ignored, as everywhere
    acct_client.post("/account/calendar", headers={**LEON, **SAME},
                     data={"action": "remove", "user_id": str(acct_users["eve"]["id"])})  # fmt: skip
    assert login_of(conn, acct_users["leon"]) is None
    assert users_file(cal) == {eve["username"]: eve["token_hash"]}


def test_calendar_needs_same_origin_a_known_action_and_an_identity(
    acct_client, acct_users, conn, cal
):
    body = {"action": "create"}
    assert acct_client.post("/account/calendar", data=body, headers=LEON).status_code == 403
    assert acct_client.post("/account/calendar", data=body, headers=SAME).status_code == 403
    assert cal_post(acct_client, "drop").status_code == 400
    assert login_of(conn, acct_users["leon"]) is None and not cal.exists()


def test_calendar_disabled_person_is_left_out_of_the_logins_file(
    acct_client, acct_users, acct_settings, conn, cal
):
    cal_post(acct_client, "create")
    cal_post(acct_client, "create", EVE)
    eve = login_of(conn, acct_users["eve"])
    conn.execute("UPDATE users SET disabled_at = now() WHERE id = %s", (acct_users["leon"]["id"],))
    conn.commit()
    assert calaccess.write_users_file(conn, acct_settings) is True
    assert users_file(cal) == {eve["username"]: eve["token_hash"]}
    assert calaccess.write_users_file(conn, acct_settings) is False  # nothing to change


def test_calendar_deleted_account_loses_the_login(
    acct_client, acct_users, acct_settings, conn, cal
):
    cal_post(acct_client, "create")
    acct_client.post("/account/delete", data={"confirm": "delete"}, headers={**LEON, **SAME})
    conn.rollback()
    assert login_of(conn, acct_users["leon"]) is None
    calaccess.write_users_file(conn, acct_settings)
    assert users_file(cal) == {}


def test_calendar_login_file_write_failure_keeps_the_change(acct_client, acct_users, conn, cal):
    cal.parent.rmdir()  # the folder is gone: the worker writes it later
    r = cal_post(acct_client, "create")
    assert r.status_code == 200 and shown_token(r.text)
    assert login_of(conn, acct_users["leon"]) is not None


def test_calendar_usernames_and_tokens_have_the_expected_form():
    assert re.fullmatch(r"rx[a-z2-7]{12}", calaccess.new_username())
    assert len(calaccess.new_token().encode()) == 43


def test_calendar_worker_tick_takes_a_disabled_login_out_of_the_file(
    acct_client, acct_users, acct_settings, conn, cal
):
    cal_post(acct_client, "create")
    conn.execute("UPDATE users SET disabled_at = now() WHERE id = %s", (acct_users["leon"]["id"],))
    conn.commit()
    worker.calendar_tick(conn, acct_settings)
    assert users_file(cal) == {}


def test_calendar_worker_tick_survives_a_missing_logins_folder(
    acct_client, acct_users, acct_settings, conn, cal
):
    cal_post(acct_client, "create")
    shutil.rmtree(cal.parent)
    cal.parent.write_text("")  # a file where the folder should be: the logins cannot be written
    assert worker.calendar_tick(conn, acct_settings) is not None  # the feed still ran
