"""AGPL-3.0 section 13: every signed-in user can reach the source of the running version."""

import pytest
from conftest import SAME

from reeldex.web.app import create_app
from reeldex.web.sourceinfo import package_version

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
SHA = "3b1ada0f2c9d4e5a6b7c8d9e0f1a2b3c4d5e6f70"


def client_for(acct_settings, **update):
    from fastapi.testclient import TestClient

    return TestClient(create_app(acct_settings.model_copy(update=update)))


def test_link_is_in_the_shell_and_the_settings_page(acct_client, acct_users):
    for path in ("/", "/account"):
        html = acct_client.get(path, headers=LEON).text
        assert 'href="/source"' in html and "Source code (AGPL-3.0)" in html


def test_link_is_german_in_german(acct_client, acct_users):
    acct_client.post("/account/language", data={"language": "de"}, headers={**LEON, **SAME})
    assert "Quellcode (AGPL-3.0)" in acct_client.get("/account", headers=LEON).text


def test_source_page_needs_a_signed_in_user(acct_client, acct_users):
    assert acct_client.get("/source").status_code == 403


def test_without_a_url_the_page_explains_and_shows_the_version(acct_client, acct_users):
    r = acct_client.get("/source", headers=LEON)
    assert r.status_code == 200
    assert package_version() in r.text
    assert "not set on this server" in r.text and "noopener" not in r.text


def test_configured_url_is_linked_safely(acct_settings, acct_users):
    c = client_for(acct_settings, web_source_url="https://git.example/me/reeldex/")
    html = c.get("/source", headers=LEON).text
    assert 'href="https://git.example/me/reeldex"' in html
    assert "noopener noreferrer" in html and "not set on this server" not in html


def test_commit_is_shown_and_links_to_the_tree(acct_settings, acct_users):
    c = client_for(acct_settings, web_source_url="https://git.example/me/reeldex",
                   git_commit=SHA)  # fmt: skip
    html = c.get("/source", headers=LEON).text
    assert SHA in html and f"https://git.example/me/reeldex/src/commit/{SHA}" in html
    c = client_for(acct_settings, web_source_url="https://github.com/me/reeldex", git_commit=SHA)
    assert f"https://github.com/me/reeldex/tree/{SHA}" in c.get("/source", headers=LEON).text


def test_bad_commit_or_url_is_not_rendered(acct_settings, acct_users):
    c = client_for(acct_settings, web_source_url="javascript:alert(1)", git_commit="<b>x</b>")
    html = c.get("/source", headers=LEON).text
    assert "javascript:" not in html and "<b>x</b>" not in html
