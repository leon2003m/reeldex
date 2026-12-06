"""AI link: signing, the export listener's user scoping, the web endpoint and the CLI."""

import base64
import hashlib
import http.client
import threading
import uuid
from http.server import ThreadingHTTPServer

import pytest
from conftest import SAME
from fastapi.testclient import TestClient

from reeldex import accounts, aiexport, ailink, cli
from reeldex.web.app import create_app

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}
EVE = {"X-Forwarded-User": "sub-eve", **SAME}
SECRET = "ab" * 32
NOW = 1_800_000_000


# ---- signing ---------------------------------------------------------------------------------

def test_signed_path_matches_the_nginx_formula():
    uid = uuid.uuid4()
    out = ailink.signed_path(uid, ["rx-k3f9qa", "rx-p2m7wd"], SECRET, 900, now=NOW)
    path, _, query = out.partition("?")
    assert path == f"/api/retrieve/{uid}/rx-k3f9qa,rx-p2m7wd"
    expires = NOW + 900
    digest = hashlib.md5(f"{expires}{path} {SECRET}".encode()).digest()
    sig = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert query == f"e={expires}&s={sig}"
    assert "=" not in sig


@pytest.mark.parametrize("refs", [[], ["k3f9qa"], ["rx-K3F9QA"], ["rx-k3f9qa,rx-p2m7wd"],
                                  [f"rx-{i:06d}" for i in range(21)]])
def test_signed_path_rejects_bad_refs(refs):
    with pytest.raises(ValueError):
        ailink.signed_path(uuid.uuid4(), refs, SECRET, 900)


def test_signed_path_rejects_bad_ttl_and_accepts_twenty():
    with pytest.raises(ValueError):
        ailink.signed_path(uuid.uuid4(), ["rx-k3f9qa"], SECRET, 0)
    refs = [f"rx-{i:06d}" for i in range(20)]
    assert ailink.signed_path(uuid.uuid4(), refs, SECRET, 60).count("rx-") == 20


def test_secret_file_round_trip(tmp_path):
    p = tmp_path / "s.conf"
    ailink.new_secret_file(p)
    assert p.stat().st_mode & 0o777 == 0o600
    assert len(ailink.read_secret(p)) == 64
    p.write_text("nonsense")
    with pytest.raises(ValueError):
        ailink.read_secret(p)


# ---- export listener -------------------------------------------------------------------------

@pytest.fixture
def server(settings, acct_users):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), aiexport.make_handler(settings))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def fetch(port, path, method="GET"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path)
    r = c.getresponse()
    body = r.read().decode()
    headers = dict(r.getheaders())
    c.close()
    return r.status, headers, body


def test_own_refs_are_exported_with_header(server, acct_users):
    leon = acct_users["leon"]
    refs = ",".join(s["ref"] for s in leon["sources"])
    status, h, body = fetch(server, f"/api/retrieve/{leon['id']}/{refs}?e=1&s=x")
    assert status == 200
    assert h["Content-Type"] == "text/plain; charset=utf-8"
    assert h["Cache-Control"] == "no-store"
    assert body.startswith("This is a read-only export of the owner's saved videos")
    assert "Leon one" in body and "Leon two" in body
    assert "<<<UNTRUSTED" in body


def test_foreign_ref_is_an_unknown_ref(server, acct_users):
    leon, eve = acct_users["leon"], acct_users["eve"]
    foreign, own = eve["sources"][0]["ref"], leon["sources"][0]["ref"]
    status, _, body = fetch(server, f"/api/retrieve/{leon['id']}/{foreign}")
    unknown = fetch(server, f"/api/retrieve/{leon['id']}/rx-zzzzzz")
    assert status == 404 and (status, body) == (unknown[0], unknown[2])
    assert "Eve private" not in body
    status, _, body = fetch(server, f"/api/retrieve/{leon['id']}/{foreign},{own}")
    assert status == 200 and "Leon one" in body and "Eve private" not in body


def test_bad_paths_methods_and_disabled_user(server, settings, acct_users, conn):
    leon = acct_users["leon"]
    ref = leon["sources"][0]["ref"]
    base = f"/api/retrieve/{leon['id']}/"
    for path in ("/", f"/api/retrieve/not-a-uuid/{ref}", base, base + "k3f9qa",
                 base + f"{ref}/x", base + ",".join([ref] * 21), f"/ai/{leon['id']}/{ref}"):
        assert fetch(server, path)[0] == 404, path
    assert fetch(server, f"/api/retrieve/{leon['id']}/{ref}", "HEAD")[0] == 200
    for m in ("POST", "PUT", "DELETE"):
        assert fetch(server, f"/api/retrieve/{leon['id']}/{ref}", m)[0] == 405
    accounts.set_disabled(conn, "leon", True)
    conn.commit()
    assert fetch(server, f"/api/retrieve/{leon['id']}/{ref}")[0] == 404


def test_find_source_user_scope(conn, acct_users):
    from reeldex import export

    leon, eve = acct_users["leon"], acct_users["eve"]
    ref = eve["sources"][0]["ref"]
    assert export.find_source(conn, ref)["id"] == eve["sources"][0]["id"]
    assert export.find_source(conn, ref, leon["id"]) is None
    assert export.find_source(conn, str(eve["sources"][0]["id"]), leon["id"]) is None
    assert export.find_source(conn, ref, eve["id"]) is not None


# ---- web endpoint ----------------------------------------------------------------------------

@pytest.fixture
def on(acct_settings, tmp_path):
    p = tmp_path / "ai.conf"
    ailink.new_secret_file(p)
    return acct_settings.model_copy(update={
        "ai_link_secret_file": p, "public_base_url": "https://rx.example/", "ai_link_ttl_s": 600})


@pytest.fixture
def web(on, acct_users):
    return TestClient(create_app(on))


def post(client, headers, refs):
    body = "&".join(f"ref={r}" for r in refs)
    return client.post("/ai-link", content=body, headers={
        **headers, "Content-Type": "application/x-www-form-urlencoded"})


def test_web_signs_own_refs(web, on, acct_users):
    leon = acct_users["leon"]
    refs = [s["ref"] for s in leon["sources"]]
    r = post(web, LEON, refs)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    url = r.json()["url"]
    assert url.startswith(f"https://rx.example/api/retrieve/{leon['id']}/{','.join(refs)}?e=")
    secret = ailink.read_secret(on.ai_link_secret_file)
    path, _, q = url.removeprefix("https://rx.example").partition("?")
    e = q.split("&")[0].removeprefix("e=")
    d = hashlib.md5(f"{e}{path} {secret}".encode()).digest()
    assert q.endswith("s=" + base64.urlsafe_b64encode(d).decode().rstrip("="))


def test_web_refuses_foreign_missing_and_too_many(web, acct_users):
    own = acct_users["leon"]["sources"][0]["ref"]
    foreign = acct_users["eve"]["sources"][0]["ref"]
    assert post(web, LEON, [own, foreign]).status_code == 404
    assert post(web, LEON, []).status_code == 400
    assert post(web, LEON, ["nonsense!"]).status_code == 400
    assert post(web, LEON, [f"rx-{i:06d}" for i in range(21)]).status_code == 400


def test_web_needs_login_and_same_origin(web, acct_users):
    own = acct_users["leon"]["sources"][0]["ref"]
    assert post(web, SAME, [own]).status_code == 403  # no identity
    cross = {"X-Forwarded-User": "sub-leon", "Sec-Fetch-Site": "cross-site"}
    assert post(web, cross, [own]).status_code == 403


def test_web_feature_off_without_secret(acct_settings, acct_users, tmp_path):
    off = acct_settings.model_copy(update={
        "ai_link_secret_file": tmp_path / "missing.conf", "public_base_url": "https://rx.example/"})
    client = TestClient(create_app(off))
    own = acct_users["leon"]["sources"][0]["ref"]
    assert post(client, LEON, [own]).status_code == 404
    assert "data-ai-link" not in client.get("/", headers=LEON).text


def test_buttons_shown_when_on(web, acct_users):
    page = web.get("/", headers=LEON).text
    assert "data-ai-link=" in page and "data-select-ai-link" in page
    assert "10 minutes" in page
    ref = acct_users["leon"]["sources"][0]
    assert f'data-ai-link="{ref["ref"]}"' in web.get(f"/sources/{ref['id']}", headers=LEON).text


# ---- CLI -------------------------------------------------------------------------------------

def run_cli(monkeypatch, settings, *argv):
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    return cli.main(list(argv))


def test_secret_cli_refuses_overwrite(monkeypatch, settings, tmp_path, capsys):
    p = tmp_path / "sec.conf"
    s = settings.model_copy(update={"ai_link_secret_file": p})
    assert run_cli(monkeypatch, s, "ai-link-secret") == 0
    out = capsys.readouterr().out
    assert out.strip() == str(p) and ailink.read_secret(p) not in out
    first = p.read_text()
    assert run_cli(monkeypatch, s, "ai-link-secret") == 1
    assert p.read_text() == first
    assert run_cli(monkeypatch, s, "ai-link-secret", "--force") == 0
    assert p.read_text() != first


def test_link_cli_signs_only_own_refs(monkeypatch, on, acct_users, capsys):
    own = acct_users["leon"]["sources"][0]["ref"]
    foreign = acct_users["eve"]["sources"][0]["ref"]
    assert run_cli(monkeypatch, on, "ai-link", "--user", "leon", own.upper()) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith(f"https://rx.example/api/retrieve/{acct_users['leon']['id']}/{own}?e=")
    assert run_cli(monkeypatch, on, "ai-link", "--user", "leon", own, foreign) == 1
    assert run_cli(monkeypatch, on, "ai-link", "--user", "nobody", own) == 1
