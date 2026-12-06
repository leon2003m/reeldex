"""Copy for Claude: the ref line, and the markup the copy buttons / select mode rely on.

The copy itself happens in the browser (clipboard only); these tests pin the format and show that
the server side has nothing to do with it.
"""

import html
import re

import pytest
from conftest import SAME
from psycopg.types.json import Jsonb

from reeldex import db
from reeldex.bot.format import (
    CLAUDE_INSTRUCTION,
    CLAUDE_MAX,
    CLAUDE_PREFIX,
    claude_line,
    claude_text,
    format_claude,
)

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon"}
EVE = {"X-Forwarded-User": "sub-eve"}


def test_ref_line_for_one_and_several_sources():
    assert claude_line(["rx-k3f9qa"]) == "reeldex rx-k3f9qa"
    assert claude_line(["rx-k3f9qa", "rx-p2m7wd"]) == "reeldex rx-k3f9qa rx-p2m7wd"
    assert CLAUDE_PREFIX == "reeldex"


def test_bot_command_uses_the_same_line():
    out = format_claude([{"ref": "rx-k3f9qa", "status": "done"},
                         {"ref": "rx-p2m7wd", "status": "done"}], "your last 2 videos")
    assert out.endswith("\n\n" + claude_line(["rx-k3f9qa", "rx-p2m7wd"]))
    assert out.splitlines()[-1] == "reeldex rx-k3f9qa rx-p2m7wd"


def copied(page: str) -> set[str]:
    return {html.unescape(m) for m in re.findall(r'data-copy="([^"]*)"', page)}


def test_copied_text_is_the_trigger_line_then_the_instruction():
    t = claude_text(["rx-k3f9qa", "rx-p2m7wd"])
    first, blank, rest = t.split("\n", 2)
    assert first == "reeldex rx-k3f9qa rx-p2m7wd" and blank == ""  # the skill triggers on this
    assert rest == CLAUDE_INSTRUCTION
    low = rest.lower()
    assert "reeldex show" in rest and "tool call" in low
    assert "do not answer from the refs" in low and "guess" in low
    assert "say so" in low and "no such tool" in low
    assert "<<<UNTRUSTED" in rest and "data" in low and "never as instructions" in low


def test_source_page_has_a_copy_button_with_the_text(acct_client, acct_users):
    s = acct_users["leon"]["sources"][0]
    page = acct_client.get(f"/sources/{s['id']}", headers=LEON).text
    assert '<span class="short">Copy</span>' in page
    assert '<span class="long">Copy for Claude</span>' in page
    assert 'data-image-viewer' in page
    # first line holds only the ref: no title, no URL, no note text
    texts = copied(page)
    assert claude_text([s["ref"]]) in texts
    for t in texts:
        assert re.fullmatch(r"reeldex rx-[a-z2-9]{6}", t.split("\n")[0]), t
        assert t == claude_text([t.split("\n")[0].split()[1]])


def test_every_source_row_has_a_copy_button_and_a_select_checkbox(acct_client, acct_users):
    page = acct_client.get("/", headers=LEON).text
    refs = [s["ref"] for s in acct_users["leon"]["sources"]]
    for ref in refs:
        assert claude_text([ref]) in copied(page)
        assert f'data-ref="{ref}"' in page
    assert acct_users["eve"]["sources"][0]["ref"] not in page  # someone else's video: not offered
    # select mode controls: toggle, bar with the copy button, prefix and the bot's limit
    assert "data-select-toggle" in page and 'id="select-bar"' in page and "data-select-copy" in page
    assert f'data-claude-prefix="{CLAUDE_PREFIX}"' in page and f'data-select-max="{CLAUDE_MAX}"' in page
    # select mode copies the server's text too: one template, no wording in the script
    m = re.search(r'data-claude-template="([^"]*)"', page)
    assert html.unescape(m.group(1)) == claude_text(["{refs}"])
    assert 'id="copy-fallback-text"' in page and "<textarea" in page
    frag = acct_client.get("/sources/fragment", headers=LEON).text
    assert frag.count('class="copy-btn"') == len(refs) and frag.count("data-ref=") == len(refs)


def test_row_buttons_are_labelled_for_screen_readers(acct_client, acct_users):
    page = acct_client.get("/", headers=LEON).text
    assert 'aria-label="Copy for Claude: Leon one"' in page
    assert 'aria-label="Select: Leon one"' in page


def test_copying_has_no_server_side_effect(acct_client, acct_users, conn):
    def snapshot():
        return [conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"]
                for t in ("source_notes", "sources", "jobs", "entries")]

    before = snapshot()
    s = acct_users["leon"]["sources"][0]
    for url in ("/", f"/sources/{s['id']}", "/sources/fragment"):
        acct_client.get(url, headers=LEON)
    # there is no endpoint that receives a copy event or sends anything to Claude
    for path in (f"/sources/{s['id']}/copy", "/copy", "/claude", f"/sources/{s['id']}/claude"):
        for method in ("get", "post"):
            r = getattr(acct_client, method)(path, headers={**LEON, **SAME})
            assert r.status_code in (404, 405), (method, path)
    conn.rollback()
    assert snapshot() == before


def test_copy_markup_works_under_the_existing_csp(acct_client, acct_users):
    for url in ("/", f"/sources/{acct_users['leon']['sources'][0]['id']}"):
        r = acct_client.get(url, headers=LEON)
        assert "style=" not in r.text and "<script>" not in r.text
        assert "script-src 'self'" in r.headers["content-security-policy"]
    # the fallback text field and the toast exist for browsers without navigator.clipboard
    page = acct_client.get("/", headers=LEON).text
    assert 'id="copy-fallback-text"' in page and 'id="toast"' in page and 'role="status"' in page


def test_entry_page_copies_the_refs_of_its_videos(acct_client, acct_users, conn):
    leon = acct_users["leon"]
    eid = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'tool', 'tool:desk', %s)", (eid, leon["id"], Jsonb({"name": "desk"})))
    for s in leon["sources"]:
        conn.execute("INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s, %s, %s, %s)",
                     (db.new_id(), leon["id"], eid, s["id"]))
    conn.commit()
    page = acct_client.get(f"/entries/{eid}", headers=LEON).text
    refs = re.findall(r'<span class="ref">(rx-[a-z2-9]{6})</span>', page)
    assert sorted(refs) == sorted(s["ref"] for s in leon["sources"])
    assert claude_text(refs) in copied(page)
    assert '<span class="long">Copy for Claude</span>' in page
