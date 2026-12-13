"""Entry status (triage): the setter, the route, list filter, pipeline and merge behaviour, Ask."""

import pytest
from conftest import SAME
from test_ask import lib  # noqa: F401  (fixture)
from test_entry_images import EVE, LEON, web  # noqa: F401  (fixture)
from test_entry_merge import add_entry, add_evidence
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import db, sqlite_db
from reeldex.config import Settings
from reeldex.merge import merge_entries
from reeldex.web import ask, ask_status, entry_status, messages_de, queries

pytestmark = pytest.mark.portable


def status_of(conn, eid):
    conn.rollback()
    return conn.execute("SELECT status FROM entries WHERE id = %s", (eid,)).fetchone()["status"]


def post_status(client, eid, value, who=LEON, headers=None):
    return client.post(f"/entries/{eid}/status", data={"status": value},
                       headers={**who, **(SAME if headers is None else headers)},
                       follow_redirects=False)


# ---- the field and the route -------------------------------------------------------------------


def test_default_is_new_and_the_check_constraint_holds(conn):
    uid = db.get_or_create_user(conn, "st-a")
    eid = add_entry(conn, uid, "thing")
    assert status_of(conn, eid) == "new"
    with pytest.raises(Exception):  # noqa: B017, PT011  (psycopg or sqlite3 error)
        conn.execute("UPDATE entries SET status = 'bogus' WHERE id = %s", (eid,))
    conn.rollback()


def test_done_label_depends_on_the_entry_type():
    assert entry_status.label("done", "place") == "Visited"
    assert entry_status.label("done", "tool") == "Tried"
    assert entry_status.label("done", "recipe") == "Cooked"
    assert entry_status.label("to_evaluate", "place") == "To evaluate"
    assert [v for v, _ in entry_status.options("tool")] == list(entry_status.STATUSES)


def test_route_sets_the_status_and_the_page_shows_it(web, conn):  # noqa: F811
    client, ids, users = web
    eid = ids["leon_place"]
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert f'action="/entries/{eid}/status"' in page and ">Visited<" in page
    r = post_status(client, eid, "done")
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{eid}#status"
    assert status_of(conn, eid) == "done"
    page = client.get(f"/entries/{eid}", headers=LEON).text
    assert 'value="done" class="btn primary" aria-pressed="true"' in page
    assert post_status(client, eid, "new").status_code == 303
    assert status_of(conn, eid) == "new"


def test_route_refuses_unknown_status_foreign_entry_and_foreign_origin(web, conn):  # noqa: F811
    client, ids, users = web
    eid = ids["leon_place"]
    assert post_status(client, eid, "bogus").status_code == 400
    assert post_status(client, eid, "done", who=EVE).status_code == 404  # not eve's entry
    assert post_status(client, db.new_id(), "done").status_code == 404
    r = post_status(client, eid, "done", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = post_status(client, eid, "done", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert status_of(conn, eid) == "new"


# ---- list filter, scoped per user --------------------------------------------------------------


def test_list_filter_is_scoped_per_user(conn):
    a = db.get_or_create_user(conn, "st-leon")
    b = db.get_or_create_user(conn, "st-eve")
    mine = add_entry(conn, a, "mine")
    mine_done = add_entry(conn, a, "mine done")
    theirs = add_entry(conn, b, "theirs")
    conn.execute("UPDATE entries SET status = 'done' WHERE id = ANY(%s)", ([mine_done, theirs],))
    conn.commit()
    rows, total = queries.list_entries(conn, a, None, None, None, 50, 0, status="done")
    assert [r["id"] for r in rows] == [mine_done] and total == 1
    rows, total = queries.list_entries(conn, a, None, None, None, 50, 0, status="new")
    assert [r["id"] for r in rows] == [mine]
    rows, _ = queries.list_entries(conn, b, None, None, None, 50, 0, status="done")
    assert [r["id"] for r in rows] == [theirs]
    assert queries.shell_counts(conn, a)["estatus"] == {"new": 1, "done": 1}
    assert queries.shell_counts(conn, b)["estatus"] == {"done": 1}


def test_entries_page_filters_by_status(web, conn):  # noqa: F811
    client, ids, users = web
    post_status(client, ids["leon_place"], "to_evaluate")
    page = client.get("/entries?status=to_evaluate", headers=LEON).text
    assert f"/entries/{ids['leon_place']}" in page
    frag = client.get("/entries/fragment?status=done", headers=LEON).text
    assert f"/entries/{ids['leon_place']}" not in frag
    # an unknown value is ignored, not an error
    assert client.get("/entries?status=zzz", headers=LEON).status_code == 200


# ---- pipeline, re-index, merge -----------------------------------------------------------------


def test_status_survives_reprocess_and_an_entry_with_status_is_not_deleted(conn, settings):
    src = make_source(conn, settings)
    extraction(conn, src, [entry(title="One"), entry(title="Two")])
    run_stage(conn, settings, src, "upsert")
    conn.execute("UPDATE entries SET status = 'done' WHERE natural_key IN ('one', 'two')")
    conn.commit()
    extraction(conn, src, [entry(title="One", summary="changed", confidence=0.9)])
    run_stage(conn, settings, src, "upsert")  # reprocess; "two" is no longer extracted
    run_stage(conn, settings, src, "upsert")
    got = {r["natural_key"]: r["status"] for r in conn.execute(
        "SELECT natural_key, status FROM entries")}
    assert got == {"one": "done", "two": "done"}


def test_status_survives_reindex(conn, settings, fake_services):
    src = make_source(conn, settings)
    extraction(conn, src, [entry(title="One")])
    run_stage(conn, settings, src, "upsert")
    conn.execute("UPDATE entries SET status = 'dropped'")
    conn.execute("UPDATE entries SET embedding = NULL") if not db.is_sqlite(conn) else None
    conn.commit()
    run_stage(conn, settings, src, "upsert")  # an entry without a vector is embedded again
    assert [r["status"] for r in conn.execute("SELECT status FROM entries")] == ["dropped"]


def two_entries(conn, settings, kept_status, gone_status):
    a = make_source(conn, settings, key="aaaaaaaaaaa")
    b = make_source(conn, settings, key="bbbbbbbbbbb")
    uid = a["user_id"]
    keep, gone = add_entry(conn, uid, "k one"), add_entry(conn, uid, "k two")
    add_evidence(conn, uid, keep, a["id"])
    add_evidence(conn, uid, gone, b["id"])
    conn.execute("UPDATE entries SET status = %s WHERE id = %s", (kept_status, keep))
    conn.execute("UPDATE entries SET status = %s WHERE id = %s", (gone_status, gone))
    conn.commit()
    return uid, keep, gone


@pytest.mark.parametrize(("kept", "gone", "want"), [
    ("to_evaluate", "done", "to_evaluate"),  # the kept entry's status wins
    ("dropped", "done", "dropped"),
    ("new", "done", "done"),  # a kept `new` takes the merged one's work
    ("new", "new", "new"),
    ("done", "new", "done"),
])
def test_merge_status_rule(conn, settings, kept, gone, want):
    uid, keep, gone_id = two_entries(conn, settings, kept, gone)
    merge_entries(conn, settings, uid, keep, [gone_id])
    assert status_of(conn, keep) == want


# ---- export and vault note ---------------------------------------------------------------------


def test_status_is_in_the_vault_note_and_the_export(conn, settings):
    from reeldex import export

    src = make_source(conn, settings)
    extraction(conn, src, [entry(title="One")])
    run_stage(conn, settings, src, "upsert")
    assert "owner status" not in export._entries_text(conn, src["id"])
    conn.execute("UPDATE entries SET status = 'to_evaluate'")
    conn.commit()
    assert "owner status: to_evaluate" in export._entries_text(conn, src["id"])
    run_stage(conn, settings, src, "render")
    notes = list(settings.vault_dir.rglob("*.md"))
    assert any("status: to_evaluate" in p.read_text() for p in notes)


def test_setting_the_status_queues_render_again(conn, settings):
    src = make_source(conn, settings)
    extraction(conn, src, [entry(title="One")])
    run_stage(conn, settings, src, "upsert")
    eid = conn.execute("SELECT id FROM entries").fetchone()["id"]
    conn.execute("INSERT INTO jobs (id, user_id, source_id, stage, state) "
                 "VALUES (%s, %s, %s, 'render', 'done')", (db.new_id(), src["user_id"], src["id"]))
    conn.commit()
    assert entry_status.set_status(conn, src["user_id"], eid, "done")
    assert conn.execute("SELECT state FROM jobs WHERE stage = 'render'").fetchone()["state"] == (
        "queued")


# ---- Ask ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("q", "statuses", "etype"), [
    ("which tools did I not evaluate yet?", ("new", "to_evaluate"), "tool"),
    ("Welche Skills habe ich noch nicht geprüft?", ("new", "to_evaluate"), "tool"),
    ("places I did not visit", ("new", "to_evaluate"), "place"),
    ("Orte, die ich noch nicht besucht habe", ("new", "to_evaluate"), "place"),
    ("which recipes have I already cooked", ("done",), "recipe"),
    ("show tools to evaluate", ("to_evaluate",), "tool"),
])
def test_status_questions_are_recognised(q, statuses, etype):
    sq = ask_status.parse(q)
    assert sq and sq.statuses == statuses and sq.entry_type == etype


@pytest.mark.parametrize(("q", "statuses", "etype"), [
    ("Which recipes have I already cooked?", ("done",), "recipe"),
    ("What is still open?", ("new", "to_evaluate"), None),
    ("What is still open / to evaluate?", ("new", "to_evaluate"), None),
    ("Welche Rezepte habe ich schon gekocht?", ("done",), "recipe"),
    ("Was ist noch offen?", ("new", "to_evaluate"), None),
])
def test_more_status_questions_are_recognised(q, statuses, etype):
    sq = ask_status.parse(q)
    assert sq and sq.statuses == statuses and sq.entry_type == etype


@pytest.mark.parametrize("q", [
    "which kebab places did I save in Berlin?", "best hammer?", "what is a tool",
    "Which tools do I have to test for X?", "How is carbonara done?",
    "Is the sauce done when it thickens?",
    "What do I have to check before buying a used bike?",
    "Welche Tools muss ich für X testen?", "Wann ist die Carbonara fertig?",
    "Was muss ich vor dem Kauf prüfen?"])
def test_ordinary_questions_are_not_status_questions(q):
    assert ask_status.parse(q) is None


def test_ask_answers_not_evaluated_yet_from_the_status(settings, conn, lib):  # noqa: F811
    s = settings.model_copy(update={"web_semantic_search": False})
    uid = lib["leon"]
    saw = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'tool', 'saw', %s)",
                 (saw, uid, db.Jsonb({"title": "Saw", "summary": "Cuts wood"})))
    conn.execute("UPDATE entries SET status = 'done' WHERE id = %s", (saw,))
    conn.execute("UPDATE entries SET status = 'to_evaluate' WHERE id = %s", (lib["tool"],))
    conn.commit()
    r = ask.retrieve(conn, s, uid, "Which tools did I not evaluate yet?")
    ids = {str(x["id"]) for x in r.entries.values()}
    assert ids == {str(lib["tool"])}  # the done tool, places and eve's entries are out
    assert "owner status: to evaluate" in r.context and "Saw" not in r.context
    head = ask.build_messages("Which tools did I not evaluate yet?", r, [])[-1]["content"]
    assert "selected by the system" in head and "new (not triaged yet) or to evaluate" in head
    assert "STATUS:" in ask.SYSTEM_PROMPT
    # the same question finds the done tool when asked for what was tried, and is user-scoped
    r = ask.retrieve(conn, s, uid, "which tools have I already tried?")
    assert {str(x["id"]) for x in r.entries.values()} == {str(saw)}
    other = ask.retrieve(conn, s, lib["eve"], "Which tools did I not evaluate yet?")
    assert other.entries == {}


def test_ordinary_entry_context_carries_the_status_line(settings, conn, lib):  # noqa: F811
    s = settings.model_copy(update={"web_semantic_search": False})
    r = ask.retrieve(conn, s, lib["leon"], "kebab berlin")
    assert "owner status: new" in r.context


def test_ask_keeps_the_search_hits_after_the_status_matches(settings, conn, lib):  # noqa: F811
    s = settings.model_copy(update={"web_semantic_search": False})
    uid = lib["leon"]
    made = {}
    for key, status in (("plane", "to_evaluate"), ("saw", "done")):
        made[key] = db.new_id()
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload, status) "
                     "VALUES (%s, %s, 'tool', %s, %s, %s)",
                     (made[key], uid, key, db.Jsonb({"title": key, "summary": "Cuts wood"}),
                      status))
    conn.commit()
    r = ask.retrieve(conn, s, uid, "Which tools did I not evaluate yet, about wood?")
    ids = [str(x["id"]) for x in r.entries.values()]
    assert ids[0] == str(made["plane"])  # the status match is first
    assert str(made["saw"]) in ids  # the keyword hit stays, after it
    assert len(ids) == len(set(ids))


# ---- no sources left ---------------------------------------------------------------------------


def test_triaged_entry_without_sources_shows_the_hint(web, conn):  # noqa: F811
    client, ids, users = web
    eid = ids["leon_place"]
    conn.execute("DELETE FROM evidence WHERE entry_id = %s", (eid,))
    conn.commit()
    assert "0 sources" not in client.get(f"/entries/{eid}", headers=LEON).text  # status new
    assert post_status(client, eid, "done").status_code == 303
    assert "0 sources" in client.get(f"/entries/{eid}", headers=LEON).text
    assert "0 sources" in client.get("/entries/fragment?status=done", headers=LEON).text
    assert "0 Quellen" == messages_de.DE["0 sources"]


# ---- the ANY(%s) filter on SQLite --------------------------------------------------------------


def test_status_list_filter_runs_on_sqlite(tmp_path):
    url = f"sqlite:///{tmp_path / 'st.db'}"
    db.migrate(Settings(_env_file=None, database_url=url))
    conn = db.connect(Settings(_env_file=None, database_url=url))
    try:
        uid = db.get_or_create_user(conn, "st-lite")
        other = db.get_or_create_user(conn, "st-other")
        a, b, c = (add_entry(conn, uid, k) for k in ("a", "b", "c"))
        o = add_entry(conn, other, "o")
        for eid, st in ((a, "done"), (b, "to_evaluate"), (o, "done")):
            conn.execute("UPDATE entries SET status = %s WHERE id = %s", (st, eid))
        conn.commit()
        w, params = queries.entry_filters(None, None, None, True, status=["done", "to_evaluate"])
        assert "json_each" in sqlite_db.translate(w)
        got = {r["id"] for r in conn.execute(f"SELECT e.id FROM entries e WHERE {w}",
                                              [uid, *params])}
        assert got == {a, b}  # not c (new), not the other user's
        rows, total = queries.list_entries(conn, uid, None, None, None, 50, 0, status="done")
        assert [r["id"] for r in rows] == [a] and total == 1
    finally:
        conn.close()
