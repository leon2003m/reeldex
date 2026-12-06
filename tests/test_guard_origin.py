"""Both browser origin signals must agree before an account setting can change."""

import pytest

from reeldex.web import account


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
def test_same_origin_fetch_metadata_cannot_override_foreign_origin(origin):
    headers = {"host": "reeldex.int", "sec-fetch-site": "same-origin", "origin": origin}
    assert not account.same_origin(headers, account.own_hosts(headers))
    headers["origin"] = "https://reeldex.int"
    assert account.same_origin(headers, account.own_hosts(headers))


def test_conflicting_origin_cannot_change_language(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    headers = {
        "X-Forwarded-User": "sub-leon", "Sec-Fetch-Site": "same-origin",
        "Origin": "https://evil.example", "Accept": "application/json",
    }
    before = conn.execute("SELECT language FROM users WHERE id = %s", (uid,)).fetchone()
    conn.rollback()
    response = acct_client.post("/account/language", data={"language": "de"}, headers=headers)
    assert response.status_code == 403
    assert conn.execute("SELECT language FROM users WHERE id = %s", (uid,)).fetchone() == before
    conn.rollback()
    headers["Origin"] = "http://testserver"
    response = acct_client.post("/account/language", data={"language": "de"}, headers=headers)
    assert response.status_code == 200
    assert conn.execute("SELECT language FROM users WHERE id = %s", (uid,)).fetchone() == {
        "language": "de",
    }
