"""Filters in Search and Ask: type, kind, status, collection, country. They narrow the text
search, the semantic list, the live fragment and the Ask retrieval, per user."""

import pytest
from conftest import fake_vector, jmerge
from fastapi.testclient import TestClient
from test_ask import EVE, LEON, lib  # noqa: F401  (the two-user library fixture)
from test_ask_web import app, ask_send, client, done_of, events, llm  # noqa: F401
from test_entry_merge import add_evidence

from reeldex import db, entrykinds
from reeldex.web import ask, collection_store, library_filter, queries
from reeldex.web.app import create_app

pytestmark = pytest.mark.portable


@pytest.fixture
def fl(conn, lib):  # noqa: F811
    """Leon's kebab place is done, German, a restaurant, in the collection Food. The Rome place
    is Italian and new; the tool is to_evaluate. Every entry has an embedding of its title."""
    leon, eve = lib["leon"], lib["eve"]
    s2 = db.new_id()
    conn.execute(
        "INSERT INTO sources (id, user_id, source_key, url, platform, title, author, status, "
        "summary, duration_s) VALUES (%s, %s, %s, 'https://www.youtube.com/watch?v=y', "
        "'youtube', 'Rome food', 'Auth', 'done', 'A video.', 60)", (s2, leon, f"k:{s2}"))
    lib["rome"] = db.new_id()
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload) VALUES (%s, %s, 'place', "
        "'rome', %s)", (lib["rome"], leon, db.Jsonb({
            "title": "Rome Kebab", "summary": "Kebab in Rome", "country": "Italy"})))
    kid = db.new_id()
    conn.execute("INSERT INTO kinds (id, user_id, label, label_key, shape) "
                 "VALUES (%s, %s, 'Restaurant', %s, 'thing')",
                 (kid, leon, entrykinds.key_of("Restaurant")))
    ekid = db.new_id()  # eve has a kind of the same key: it must never match leon's entries
    conn.execute("INSERT INTO kinds (id, user_id, label, label_key, shape) "
                 "VALUES (%s, %s, 'Restaurant', %s, 'thing')",
                 (ekid, eve, entrykinds.key_of("Restaurant")))
    conn.execute("UPDATE entries SET status = 'done', kind_id = %s, "
                 f"payload = {jmerge(conn)} WHERE id = %s",
                 (kid, db.Jsonb({"country": "Germany"}), lib["kebab"]))
    conn.execute(f"UPDATE entries SET payload = {jmerge(conn)} WHERE id = %s",
                 (db.Jsonb({"country": "germany"}), lib["park"]))  # letter case does not matter
    conn.execute("UPDATE entries SET status = 'to_evaluate' WHERE id = %s", (lib["tool"],))
    conn.commit()
    add_evidence(conn, leon, lib["kebab"], lib["s1"])
    add_evidence(conn, leon, lib["rome"], s2)
    lib["s2"] = s2
    lib["food"] = collection_store.create(conn, leon, "Food")
    collection_store.add_entry(conn, leon, lib["food"], lib["kebab"])
    lib["eve_coll"] = collection_store.create(conn, eve, "Eve food")
    collection_store.add_entry(conn, eve, lib["eve_coll"], lib["eve_kebab"])
    for eid, title in ((lib["kebab"], "Kebab Palace"), (lib["park"], "Green park"),
                       (lib["tool"], "Hammer"), (lib["rome"], "Rome Kebab"),
                       (lib["eve_kebab"], "Eve Kebab")):
        conn.execute("UPDATE entries SET embedding = %s::vector WHERE id = %s",
                     (db.vector_param(conn, fake_vector(title)), eid))
    conn.commit()
    lib["kind_key"] = entrykinds.key_of("Restaurant")
    return lib


def sem_settings(settings, on=True):
    return settings.model_copy(update={"web_semantic_search": on})


def entry_ids(res) -> set:
    return {r["id"] for r in res["entries"]}


def cases(fl):
    """(filters, the ids of leon's entries that must remain, of those that match 'kebab')."""
    return [
        ({"type": "tool"}, set()),
        ({"type": "place"}, {fl["kebab"], fl["park"], fl["rome"]}),
        ({"status": "done"}, {fl["kebab"]}),
        ({"kind": fl["kind_key"]}, {fl["kebab"]}),
        ({"collection": str(fl["food"])}, {fl["kebab"]}),
        ({"country": "Italy"}, {fl["rome"]}),
        ({"country": "GERMANY"}, {fl["kebab"], fl["park"]}),
        ({"country": "Germany", "status": "done"}, {fl["kebab"]}),
        ({"country": "Italy", "status": "done"}, set()),
    ]


def test_text_search_applies_every_filter(conn, fl):
    leon = fl["leon"]
    assert entry_ids(queries.search(conn, leon, "kebab")) == {fl["kebab"], fl["park"], fl["rome"]}
    for f, want in cases(fl):
        got = entry_ids(queries.search(conn, leon, "kebab", filters=f))
        assert got == want & {fl["kebab"], fl["park"], fl["rome"]}, f


def test_search_without_filters_is_unchanged(conn, fl):
    a = queries.search(conn, fl["leon"], "kebab")
    b = queries.search(conn, fl["leon"], "kebab", filters={})
    assert {k: [r.get("id") or r["source_id"] for r in v] for k, v in a.items()} == {
        k: [r.get("id") or r["source_id"] for r in v] for k, v in b.items()}


def test_sources_notes_and_transcripts_follow_their_entries(conn, fl):
    leon = fl["leon"]
    conn.execute("INSERT INTO source_notes (id, user_id, source_id, room_id, event_id, body) "
                 "VALUES (%s, %s, %s, '!r', '$e', %s)",
                 (db.new_id(), leon, fl["s1"], "my kebab note"))
    conn.commit()
    # the Berlin source holds the German kebab entry; the Rome source holds the Italian one
    de = queries.search(conn, leon, "berlin", filters={"country": "Germany"})
    it = queries.search(conn, leon, "berlin", filters={"country": "Italy"})
    assert {r["id"] for r in de["sources"]} == {fl["s1"]}
    assert it["sources"] == [] and it["entries"] == []
    assert {r["source_id"] for r in queries.search(
        conn, leon, "kebab", filters={"country": "Germany"})["transcripts"]} == {fl["s1"]}
    assert queries.search(conn, leon, "kebab", filters={"country": "Italy"})["transcripts"] == []
    notes = queries.search(conn, leon, "note", filters={"country": "Italy"})["notes"]
    assert notes == []
    assert len(queries.search(conn, leon, "note", filters={"country": "Germany"})["notes"]) == 1


@pytest.mark.parametrize("f", [{"type": "tool"}, {"status": "to_evaluate"}, {"country": "Italy"}])
def test_semantic_search_never_returns_a_filtered_out_entry(conn, settings, fl, f):
    s = sem_settings(settings)
    rows, notice = queries.semantic_entries(conn, s, fl["leon"], "Kebab Palace", filters=f)
    assert notice is None
    ids = {r["id"] for r in rows}
    assert fl["kebab"] not in ids  # the best match by distance, but not in the filter
    want = {i for i in cases_ids(conn, fl["leon"], f)}
    assert ids == want
    assert fl["eve_kebab"] not in ids


def cases_ids(conn, uid, f) -> set:
    sql, params = queries.facet_sql(f)
    return {r["id"] for r in conn.execute(
        f"SELECT e.id FROM entries e WHERE e.user_id = %s AND e.embedding IS NOT NULL{sql}",
        (uid, *params))}


def test_semantic_search_keeps_the_best_match_inside_the_filter(conn, settings, fl):
    s = sem_settings(settings)
    rows, _ = queries.semantic_entries(conn, s, fl["leon"], "Kebab Palace",
                                       filters={"country": "Germany"})
    assert rows[0]["id"] == fl["kebab"] and {r["id"] for r in rows} == {fl["kebab"], fl["park"]}
    rows, _ = queries.semantic_entries(conn, s, fl["leon"], "Kebab Palace")
    assert rows[0]["id"] == fl["kebab"] and len(rows) == 4


def test_count_entries_takes_the_filters(conn, fl):
    assert queries.count_entries(conn, fl["leon"], "kebab") == 3
    assert queries.count_entries(conn, fl["leon"], "kebab", filters={"country": "Italy"}) == 1


# ---- clean: invalid values are ignored, other users' values too -------------------------------


def test_clean_keeps_only_what_the_user_has(conn, fl):
    leon, eve = fl["leon"], fl["eve"]
    ok = {"type": "place", "status": "done", "kind": "  RESTAURANT ", "country": "italy",
          "collection": str(fl["food"])}
    got = library_filter.clean(conn, leon, ok)
    assert got == {"type": "place", "status": "done", "kind": fl["kind_key"], "country": "italy",
                   "collection": str(fl["food"])}
    junk = {"type": "robot", "status": "bogus", "kind": "nothing", "country": "Atlantis",
            "collection": "not-a-uuid", "extra": "x"}
    assert library_filter.clean(conn, leon, junk) == {}
    for raw in (None, "x", [], 5, {"type": ["place"], "status": 3}):
        assert library_filter.clean(conn, leon, raw) == {}
    # another user's collection id, and a country only the other user has
    assert library_filter.clean(conn, leon, {"collection": str(fl["eve_coll"])}) == {}
    assert library_filter.clean(conn, eve, {"collection": str(fl["food"])}) == {}
    assert library_filter.clean(conn, eve, {"country": "Italy", "status": "done"}) == {
        "status": "done"}


def test_a_foreign_collection_id_never_matches_even_unchecked(conn, fl):
    # clean drops it; and if it got through, the SQL still joins on the entry's own user
    f = {"collection": str(fl["eve_coll"])}
    assert entry_ids(queries.search(conn, fl["leon"], "kebab", filters=f)) == set()
    assert entry_ids(queries.search(conn, fl["eve"], "kebab", filters=f)) == {fl["eve_kebab"]}
    assert entry_ids(queries.search(conn, fl["leon"], "eve", filters=f)) == set()


def test_a_deleted_collection_stays_a_filter_that_matches_nothing(conn, fl):
    import uuid
    gone = str(uuid.uuid4())
    raw = {"collection": gone, "type": "place"}
    assert library_filter.clean(conn, fl["leon"], raw) == {"type": "place"}
    f = library_filter.stored(conn, fl["leon"], raw)
    assert f == {"type": "place", "collection": gone}
    assert entry_ids(queries.search(conn, fl["leon"], "kebab", filters=f)) == set()
    assert library_filter.labels(conn, fl["leon"], f) == ["Places", "Deleted collection"]
    assert library_filter.stored(conn, fl["leon"], {"collection": "no-uuid"}) == {}
    assert library_filter.stored(conn, fl["leon"], None) == {}


def test_options_list_only_the_users_values(conn, fl):
    o = library_filter.options(conn, fl["leon"])
    assert [t for t, _, _ in o["types"]] == ["place", "tool"]
    assert o["kinds"] == [(fl["kind_key"], "Restaurant", 1)]
    assert {s: n for s, _, n in o["statuses"]} == {"new": 2, "done": 1, "to_evaluate": 1}
    assert o["collections"] == [(str(fl["food"]), "Food", 1)]
    assert {c.lower(): n for c, _, n in o["countries"]} == {"germany": 2, "italy": 1}
    assert library_filter.options(conn, fl["eve"])["collections"][0][1] == "Eve food"
    assert library_filter.labels(conn, fl["leon"], {"type": "place", "status": "done",
                                                    "country": "Italy"}) == [
        "Places", "Visited", "Italy"]


# ---- the routes ------------------------------------------------------------------------------


@pytest.fixture
def web(settings, fl):
    return TestClient(create_app(sem_settings(settings))), fl


def titles(html: str) -> set[str]:
    return {t for t in ("Kebab Palace", "Green park", "Hammer", "Rome Kebab", "Eve Kebab")
            if f">{t}<" in html}


def test_fragment_filters_text_and_similar_entries(web):
    http, fl = web
    h = http.get("/search/fragment?q=kebab", headers=LEON).text
    assert {"Kebab Palace", "Rome Kebab", "Green park"} <= titles(h)
    assert "Similar entries" in h and "Hammer" in h  # the vector list reaches everything
    h = http.get("/search/fragment?q=kebab&country=Italy", headers=LEON).text
    assert titles(h) == {"Rome Kebab"}  # not the German ones, not the tool, not eve's
    h = http.get("/search/fragment?q=kebab&status=to_evaluate", headers=LEON).text
    assert titles(h) == {"Hammer"}  # found by similarity only, and it matches the filter
    h = http.get(f"/search/fragment?q=kebab&collection={fl['food']}", headers=LEON).text
    assert titles(h) == {"Kebab Palace"}
    h = http.get(f"/search/fragment?q=kebab&kind={fl['kind_key']}&type=place", headers=LEON).text
    assert titles(h) == {"Kebab Palace"}
    h = http.get("/search/fragment?q=kebab&compact=1&country=Germany", headers=LEON).text
    assert titles(h) == {"Kebab Palace", "Green park"}


def test_fragment_sources_follow_the_filter(web):
    http, fl = web
    h = http.get("/search/fragment?q=berlin&country=Germany", headers=LEON).text
    assert f"/sources/{fl['s1']}" in h
    h = http.get("/search/fragment?q=berlin&country=Italy", headers=LEON).text
    assert f"/sources/{fl['s1']}" not in h


def test_invalid_and_foreign_values_are_ignored_not_errors(web):
    http, fl = web
    plain = titles(http.get("/search/fragment?q=kebab", headers=LEON).text)
    for qs in ("status=bogus", "type=x&kind=%00&country=" + "a" * 500, "collection=zzz",
               f"collection={fl['eve_coll']}", "collection=" + "9" * 40, "country=Atlantis"):
        r = http.get(f"/search/fragment?q=kebab&{qs}", headers=LEON)
        assert r.status_code == 200, qs
        assert titles(r.text) == plain, qs
        assert http.get(f"/search?q=kebab&{qs}", headers=LEON).status_code == 200


def test_search_page_shows_the_selects_with_the_values_the_user_has(web):
    http, fl = web
    h = http.get("/search?q=kebab&country=Italy&status=done", headers=LEON).text
    assert 'id="search-form"' in h and 'form="search-form"' in h
    for name in ("type", "kind", "status", "collection", "country"):
        assert f'name="{name}"' in h
    assert '<option value="Italy" data-text="Italy" selected>Italy (1)</option>' in h
    assert '<option value="done" data-text="Done" selected>' in h
    assert "Eve food" not in h and "Atlantis" not in h  # nothing of another user
    assert titles(h) == set()  # Italy and done: nothing matches
    assert "Filters are on" in h
    h = http.get("/search", headers=EVE).text
    assert "Eve food" in h and "Italy" not in h


def test_german_strings_exist():
    from reeldex.web.messages_de import DE
    for s in ("All types", "All kinds", "All collections", "All countries", "Filters",
              "Deleted collection"):
        assert s in DE


# ---- Ask -------------------------------------------------------------------------------------


def test_retrieve_only_uses_matching_entries_and_their_sources(conn, settings, fl):
    s = sem_settings(settings, False)
    leon = fl["leon"]
    r = ask.retrieve(conn, s, leon, "kebab", filters={"country": "Italy"})
    assert {str(x["id"]) for x in r.entries.values()} == {str(fl["rome"])}
    assert {str(x["id"]) for x in r.sources.values()} <= {str(fl["s2"])}
    assert "Kebab Palace" not in r.context and "Green park" not in r.context
    assert str(fl["s1"]) not in {str(x["id"]) for x in r.sources.values()}
    assert r.filters == {"country": "Italy"}
    r = ask.retrieve(conn, s, leon, "kebab")
    assert len(r.entries) == 3  # no filter: as before
    assert ask.retrieve(conn, s, leon, "kebab", filters={"type": "tool"}).entries == {}


def test_retrieve_semantic_and_carry_respect_the_filters(conn, settings, fl):
    s = sem_settings(settings, True)
    leon = fl["leon"]
    r = ask.retrieve(conn, s, leon, "Kebab Palace", filters={"country": "Italy"})
    assert {str(x["id"]) for x in r.entries.values()} == {str(fl["rome"])}
    # the previous answer cited the German entry and its source: a filter drops both
    carry = ([str(fl["kebab"])], [str(fl["s1"])])
    r = ask.retrieve(conn, s, leon, "and what was that good for?", carry=carry,
                     filters={"country": "Italy"})
    assert str(fl["kebab"]) not in {str(x["id"]) for x in r.entries.values()}
    assert r.sources == {}


def test_chip_status_wins_over_the_status_words(conn, settings, fl):
    s = sem_settings(settings, False)
    leon = fl["leon"]
    conn.execute("UPDATE entries SET status = 'done' WHERE id = %s", (fl["tool"],))
    conn.commit()
    q = "Which tools did I not evaluate yet?"  # the words say new / to_evaluate
    assert ask.retrieve(conn, s, leon, q).entries == {}
    r = ask.retrieve(conn, s, leon, q, filters={"status": "done"})
    assert {str(x["id"]) for x in r.entries.values()} == {str(fl["tool"])}
    assert r.status_q.statuses == ("done",)
    # a status question plus the country chip: only entries of that country
    conn.execute("UPDATE entries SET status = 'to_evaluate'")
    conn.commit()
    q = "Which places did I not evaluate yet?"
    r = ask.retrieve(conn, s, leon, q, filters={"country": "Italy"})
    assert {str(x["id"]) for x in r.entries.values()} == {str(fl["rome"])}
    r = ask.retrieve(conn, s, leon, q, filters={"collection": str(fl["food"])})
    assert {str(x["id"]) for x in r.entries.values()} == {str(fl["kebab"])}


def test_more_entries_stay_inside_the_filters(conn, settings, fl):
    s = sem_settings(settings, False)
    r = ask.retrieve(conn, s, fl["leon"], "kebab", filters={"country": "Germany"})
    more = ask.more_entries(conn, fl["leon"], r, {"parts": []})
    assert set(more) <= {str(fl["kebab"]), str(fl["park"])}


def test_prompt_tells_the_model_about_the_filters(conn, settings, fl):
    s = sem_settings(settings, False)
    r = ask.retrieve(conn, s, fl["leon"], "kebab", filters={"country": "Italy"})
    head = ask.build_messages("kebab", r, [])[-1]["content"]
    assert "narrowed this question" in head and "country: Italy" in head
    assert "narrowed" not in ask.build_messages("kebab", ask.retrieve(
        conn, s, fl["leon"], "kebab"), [])[-1]["content"]


def stored_filters(conn, cid):
    rows = conn.execute("SELECT role, content FROM ask_messages WHERE chat_id = %s ORDER BY seq",
                        (cid,)).fetchall()
    return [(r["role"], (r["content"] or {}).get("filters")) for r in rows]


def test_ask_send_filters_citations_and_stored_filters(client, llm, conn, fl):  # noqa: F811
    llm.reply = (f"LIBRARY: Rome [E1] and a sneaky one [{fl['kebab']}] and [{fl['eve_kebab']}] "
                 "and [E2] and [S1@3].")
    r = ask_send(client, text="where can I eat kebab?",
                 filters={"country": "Italy", "status": "bogus", "collection": str(fl["eve_coll"])})
    d = done_of(r)
    html = d["message_html"]
    assert f"/entries/{fl['rome']}" in html
    assert str(fl["kebab"]) not in html and str(fl["eve_kebab"]) not in html
    assert f"/sources/{fl['s1']}" not in html
    prompt = llm.calls[0]["messages"][-1]["content"]
    assert "Rome Kebab" in prompt and "Kebab Palace" not in prompt
    cid = d["chat_id"]
    assert stored_filters(conn, cid)[0] == ("user", {"country": "Italy"})  # junk was dropped
    page = client.get(f"/ask/{cid}", headers=LEON).text
    assert '<span class="ask-fchip">Italy</span>' in page
    assert 'id="ask-facets"' in page and 'name="country"' in page and "Eve food" not in page


def test_retry_keeps_the_stored_filters(client, llm, conn, fl):  # noqa: F811
    import httpx
    llm.exc = httpx.ConnectError("down")
    ev = events(ask_send(client, text="where can I eat kebab?", filters={"country": "Italy"}))
    assert ev[-1] == ("error", {"kind": "llm"})
    cid = dict(ev)["start"]["chat_id"]
    assert stored_filters(conn, cid) == [("user", {"country": "Italy"})]
    page = client.get(f"/ask/{cid}", headers=LEON).text
    assert 'class="ask-fchip">Italy<' in page and "data-ask-retry" in page
    llm.exc = None
    llm.reply = "LIBRARY: Rome [E1] and [E2]."
    # the retry request sends no filters (or other ones): the stored ones are used
    d = done_of(ask_send(client, text="", chat_id=cid, retry=True, filters={"country": "Germany"}))
    html = d["message_html"]
    assert f"/entries/{fl['rome']}" in html and str(fl["kebab"]) not in html
    assert "Kebab Palace" not in llm.calls[-1]["messages"][-1]["content"]
    assert len(stored_filters(conn, cid)) == 2  # still one question stored


def test_ask_without_filters_and_bad_filter_bodies_still_work(client, llm, conn, fl):  # noqa: F811
    llm.reply = "LIBRARY: [E1] and [E2]."
    for bad in (None, "x", ["a"], {"country": 5}, {"type": {"a": 1}}):
        body = {"text": "kebab?"} if bad is None else {"text": "kebab?", "filters": bad}
        r = client.post("/ask/send", json=body, headers={**LEON, "Sec-Fetch-Site": "same-origin"})
        d = done_of(r)
        assert "Kebab Palace" in llm.calls[-1]["messages"][-1]["content"]
        assert stored_filters(conn, d["chat_id"])[0] == ("user", None)
        assert 'class="ask-fchip"' not in client.get(f"/ask/{d['chat_id']}", headers=LEON).text
