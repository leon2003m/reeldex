"""The processing card: counted by jobs, scoped to the account, calm when idle."""

from pathlib import Path

import pytest
from conftest import SAME

from reeldex import db
from reeldex.stages.base import STAGE_ORDER
from reeldex.web import i18n, progress

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}
EVE = {"X-Forwarded-User": "sub-eve", **SAME}
STATIC = Path(__file__).resolve().parent.parent / "src" / "reeldex" / "web" / "static"


def add_job(conn, uid, sid, stage, state, error=None, age_h=0):
    conn.execute(
        "INSERT INTO jobs (id, user_id, source_id, stage, state, last_error, locked_at, "
        "  created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, CASE WHEN %s = 'running' "
        "THEN now() - interval '95 seconds' END, now() - make_interval(hours => %s), "
        "now() - make_interval(hours => %s))",
        (db.new_id(), uid, sid, stage, state, error, state, age_h, age_h),
    )
    conn.commit()


def add_source(conn, uid, title, status="done"):
    sid = db.new_id()
    conn.execute(
        "INSERT INTO sources (id, user_id, source_key, url, platform, title, status) "
        "VALUES (%s, %s, %s, 'https://example.com/v', 'youtube', %s, %s)",
        (sid, uid, f"yt:{sid}", title, status),
    )
    conn.commit()
    return sid


@pytest.fixture
def leon(acct_users):
    return acct_users["leon"]


def test_idle_renders_no_card_and_no_script_work(acct_client, leon):
    for path in ("/", "/entries"):
        r = acct_client.get(path, headers=LEON)
        assert r.status_code == 200 and "data-progress" not in r.text
        assert "progress.js" in r.text  # loaded, but it finds no card and does nothing
    r = acct_client.get("/progress", headers=LEON)
    assert r.status_code == 200 and r.text.strip() == ""


def test_reindexed_done_source_counts_as_unfinished(acct_client, conn, leon):
    a, b = leon["sources"]
    c = add_source(conn, leon["id"], "Third video")  # finished in this batch
    add_job(conn, leon["id"], c, "render", "done")
    add_job(conn, leon["id"], a["id"], "asr", "running")  # status stays 'done' (re-index)
    add_job(conn, leon["id"], b["id"], "fetch", "queued")
    s = progress.snapshot(conn, leon["id"])
    assert (s["total"], s["open"], s["done"], s["failed"]) == (3, 2, 1, 0)
    assert s["waiting"] == 1 and s["model"] == 0 and len(s["running"]) == 1
    r = acct_client.get("/progress", headers=LEON)
    assert "1 of 3 videos done" in r.text
    assert "Recognising speech" in r.text and "Leon one" in r.text
    assert f'href="/sources/{a["id"]}"' in r.text and "1 min" in r.text
    assert "1 waiting" in r.text and "Leon two" not in r.text  # waiting ones are only counted
    assert c  # (third source stays out of every list)
    page = acct_client.get("/", headers=LEON)
    assert 'data-progress' in page.text and "1 of 3 videos done" in page.text


def test_only_the_current_batch_is_counted(conn, leon):
    a, b = leon["sources"]
    old = add_source(conn, leon["id"], "Saved last week")
    add_job(conn, leon["id"], old, "render", "done", age_h=24 * 7)
    add_source(conn, leon["id"], "Never processed")  # no jobs at all
    add_job(conn, leon["id"], a["id"], "render", "done")  # finished in this batch
    add_job(conn, leon["id"], b["id"], "fetch", "queued")
    s = progress.snapshot(conn, leon["id"])
    assert (s["total"], s["open"], s["done"]) == (2, 1, 1)


def test_reindexing_an_old_video_does_not_pull_in_old_work(conn, leon):
    a, b = leon["sources"]
    add_job(conn, leon["id"], b["id"], "render", "done", age_h=48)  # finished long ago
    add_job(conn, leon["id"], a["id"], "fetch", "done", age_h=48)  # old stage of the re-index
    add_job(conn, leon["id"], a["id"], "extract", "queued")  # re-queued now
    s = progress.snapshot(conn, leon["id"])
    assert (s["total"], s["open"], s["done"]) == (1, 1, 0)


def test_waiting_for_the_model_is_said_plainly(acct_client, conn, leon):
    a, _ = leon["sources"]
    add_job(conn, leon["id"], a["id"], "extract", "queued",
            "waiting for model server: connection refused")
    s = progress.snapshot(conn, leon["id"])
    assert s["model"] == 1 and s["waiting"] == 0 and s["running"] == []
    r = acct_client.get("/progress", headers=LEON)
    assert "waits for the language model" in r.text and 'class="pg-run"' not in r.text


def test_failed_for_good_links_to_the_failed_filter(acct_client, conn, leon):
    broken = add_source(conn, leon["id"], "Broken one", "failed")
    add_job(conn, leon["id"], broken, "fetch", "failed")
    add_job(conn, leon["id"], leon["sources"][0]["id"], "fetch", "running")
    s = progress.snapshot(conn, leon["id"])
    assert (s["total"], s["failed"], s["done"]) == (2, 1, 0)  # batch: 1 open, 1 failed
    assert 'href="/?status=failed"' in acct_client.get("/progress", headers=LEON).text
    # failed alone (nothing unfinished) shows no card
    conn.execute("DELETE FROM jobs")
    conn.commit()
    assert acct_client.get("/progress", headers=LEON).text.strip() == ""


def test_other_accounts_see_nothing_of_it(acct_client, conn, acct_users):
    leon, eve = acct_users["leon"], acct_users["eve"]
    add_job(conn, leon["id"], leon["sources"][0]["id"], "fetch", "running")
    add_job(conn, leon["id"], leon["sources"][1]["id"], "asr", "queued",
            "waiting for model server: x")
    add_source(conn, leon["id"], "Leon failed", "failed")
    r = acct_client.get("/progress", headers=EVE)
    assert r.status_code == 200 and r.text.strip() == ""
    for path in ("/", "/entries"):
        page = acct_client.get(path, headers=EVE)
        assert "data-progress" not in page.text and "Leon one" not in page.text
    # eve has her own work: only hers is counted and named
    add_job(conn, eve["id"], eve["sources"][0]["id"], "ocr", "running")
    r = acct_client.get("/progress", headers=EVE)
    assert "1 of 1 video done" not in r.text and "0 of 1 video done" in r.text
    assert "Eve private" in r.text and "Leon" not in r.text
    assert "language model" not in r.text and "failed for good" not in r.text
    assert "Eve private" not in acct_client.get("/progress", headers=LEON).text


def test_progress_needs_an_account_and_is_never_stored(acct_client, conn, leon):
    add_job(conn, leon["id"], leon["sources"][0]["id"], "fetch", "running")
    assert acct_client.get("/progress").status_code == 403
    r = acct_client.get("/progress", headers=LEON)
    assert r.headers["cache-control"] == "no-store"
    assert r.headers.get("x-reeldex-account")
    # the poll URL is no static file and the worker has no rule that keeps it
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert "/progress" not in sw


def test_every_stage_has_a_label_in_both_languages():
    assert set(progress.STAGE_LABEL) == set(STAGE_ORDER)
    with i18n.use_lang("de"):
        assert progress.stage_label("asr") == "Sprache erkennen"
        assert progress.stage_label("geocode") == "Orte suchen"
        assert all(progress.stage_label(s) != s for s in STAGE_ORDER)
    with i18n.use_lang("en"):
        assert progress.stage_label("fetch") == "Loading the video"
    assert [progress.elapsed_text(x) for x in (4, 95, 3900)] == ["4 s", "1 min", "1 h 5 min"]


def test_the_card_speaks_the_accounts_language(acct_client, conn, leon):
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s", (leon["id"],))
    conn.commit()
    add_job(conn, leon["id"], leon["sources"][0]["id"], "asr", "running")
    add_job(conn, leon["id"], leon["sources"][1]["id"], "fetch", "queued")
    t = acct_client.get("/progress", headers=LEON).text
    assert "Sprache erkennen" in t and "von 2 Videos fertig" in t and "1 wartet" in t
