"""Items per page on the paged lists (sources, entries): choice, "All", fallback, memory."""

import re

import pytest
from psycopg.types.json import Jsonb
from test_web import LEON, client, data, web_settings  # noqa: F401  (fixtures)

from reeldex import db

pytestmark = pytest.mark.portable


def bulk(conn, uid, n, platform="tiktok", prefix="Bulk", entries=False):
    for i in range(n):
        if entries:
            conn.execute(
                "INSERT INTO entries (id, user_id, type, natural_key, payload) "
                "VALUES (%s, %s, 'place', %s, %s)",
                (db.new_id(), uid, f"{prefix}{i}", Jsonb({"name": f"{prefix} {i}"})))
        else:
            conn.execute(
                "INSERT INTO sources (id, user_id, source_key, url, platform, title) "
                "VALUES (%s, %s, %s, 'https://x.org/', %s, %s)",
                (db.new_id(), uid, f"{platform}:{prefix}{i}", platform, f"{prefix} {i}"))
    conn.commit()


def rows(html, cls="row src"):
    return len(re.findall(rf'<a class="{cls}"', html))


@pytest.mark.parametrize("size,expect", [("25", 25), ("50", 50), ("100", 60), ("all", 60)])
def test_sources_page_size(client, data, conn, size, expect):  # noqa: F811
    bulk(conn, data["leon"], 60, prefix="Ps")
    html = client.get(f"/?platform=tiktok&size={size}", headers=LEON).text
    assert rows(html) == expect
    assert ('class="pager"' not in html) == (expect == 60)  # one page: no prev/next


def test_all_is_single_page_and_control_stays(client, data, conn):  # noqa: F811
    bulk(conn, data["leon"], 30, prefix="Ps")
    html = client.get("/?platform=tiktok&size=all", headers=LEON).text
    assert rows(html) == 30 and 'class="pager"' not in html
    assert 'class="pager-size"' in html and 'data-size="25"' in html
    assert re.search(r'data-size="all" aria-current', html)


def test_entries_page_size(client, data, conn):  # noqa: F811
    bulk(conn, data["leon"], 60, prefix="Pe", entries=True)
    assert rows(client.get("/entries?size=25", headers=LEON).text, "row") == 25
    assert rows(client.get("/entries?size=all", headers=LEON).text, "row") >= 60
    assert 'class="pager-size"' in client.get("/entries", headers=LEON).text


def test_junk_size_falls_back_to_default(client, data, conn, web_settings):  # noqa: F811
    bulk(conn, data["leon"], 60, prefix="Ps")
    for junk in ("0", "-5", "abc", "7", "99999999999999999999", "1; DROP TABLE sources"):
        html = client.get("/", params={"platform": "tiktok", "size": junk}, headers=LEON).text
        assert rows(html) == web_settings.web_page_size, junk


def test_control_hidden_for_few_items(client, data):  # noqa: F811
    assert 'class="pager-size"' not in client.get("/", headers=LEON).text


def test_default_size_is_offered_and_current(client, data, conn, web_settings):  # noqa: F811
    bulk(conn, data["leon"], 30, prefix="Ps")
    html = client.get("/?platform=tiktok", headers=LEON).text
    n = web_settings.web_page_size
    assert f'data-size="{n}"' in html
    assert re.search(rf'data-size="{n}" aria-current', html)


def test_size_links_keep_filters_and_reset_page(client, data, conn):  # noqa: F811
    bulk(conn, data["leon"], 60, prefix="Ps")
    html = client.get("/?platform=tiktok&q=Ps&sort=oldest&page=2", headers=LEON).text
    links = re.findall(r'<a href="([^"]*)" data-size="(\w+)"', html)
    assert len(links) == 4
    for href, val in links:
        assert "platform=tiktok" in href and "q=Ps" in href and "sort=oldest" in href
        assert f"size={val}" in href and "page=" not in href
    p1 = client.get("/?platform=tiktok&size=25", headers=LEON).text
    assert "size=25" in re.search(r'<a href="([^"]*page=2[^"]*)"', p1).group(1)


def test_size_remembered_and_url_wins(client, data, conn):  # noqa: F811
    bulk(conn, data["leon"], 60, prefix="Ps")
    bulk(conn, data["leon"], 60, prefix="Pe", entries=True)
    r = client.get("/?platform=tiktok&size=50", headers=LEON)
    assert rows(r.text) == 50 and "reeldex_ps=50" in r.headers["set-cookie"]
    assert rows(client.get("/?platform=tiktok", headers=LEON).text) == 50  # cookie
    assert rows(client.get("/entries", headers=LEON).text, "row") == 50  # across lists
    assert rows(client.get("/?platform=tiktok&size=25", headers=LEON).text) == 25  # URL wins
    assert rows(client.get("/sources/fragment?platform=tiktok", headers=LEON).text) == 25
    client.cookies.set("reeldex_ps", "bogus")
    assert rows(client.get("/?platform=tiktok", headers=LEON).text) == 25


def test_other_users_data_invisible_at_every_size(client, data, conn):  # noqa: F811
    bulk(conn, data["eve"], 40, prefix="EveSecret")
    for size in ("25", "50", "100", "all", ""):
        assert "EveSecret" not in client.get(f"/?size={size}", headers=LEON).text
        assert "EveSecret" not in client.get(f"/sources/fragment?size={size}", headers=LEON).text
