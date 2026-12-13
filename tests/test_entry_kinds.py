"""Kinds of entries (entrykinds.py): label matching, the per-user registry, coin-then-match in
upsert, how-to entries, the kind filter and the recipe tools. Names are invented."""

import json
from types import SimpleNamespace

import pytest
from conftest import SAME, SQLITE
from psycopg.types.json import Jsonb
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import db, entrykinds, extract_eval
from reeldex.knowledge import EntryModel, extraction_json_schema, validate_entries
from reeldex.llm import LLMUnavailable
from reeldex.stages.extract import parse_output, system_prompt
from reeldex.web import queries

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}
EVE = {"X-Forwarded-User": "sub-eve", **SAME}
STEPS = ["Squat ten times.", "Rest one minute.", "Squat ten times again."]


def seeded(label, shape="howto"):
    return {"label": label, "label_key": entrykinds.key_of(label), "shape": shape}


KNOWN = [seeded(s, sh) for s, sh in entrykinds.SEEDS]


# ---- label rules (pure) ----------------------------------------------------------------------


@pytest.mark.parametrize("raw", [
    "", "   ", None, 7, "x" * 41, "one two three four five", "<b>Tool</b>", 'a "quoted" word',
    "line\nbreak", "{json}", "12345", "thing", "Sonstiges", "Other", "Eintrag",
])
def test_unusable_labels_are_rejected(raw):
    assert entrykinds.normalise(raw) is None


@pytest.mark.parametrize("raw,want", [
    ("  workout   routine. ", "workout routine"), ("'Paper'", "Paper"),
    ("Trainingsplan!", "Trainingsplan"), ("a" * 40, "a" * 40), ("Rezept", "Rezept"),
])
def test_usable_labels_are_cleaned(raw, want):
    assert entrykinds.normalise(raw) == want


def test_fold_ignores_case_accents_dashes_and_spaces():
    assert entrykinds.fold("  How-To ") == entrykinds.fold("how to") == "how to"
    assert entrykinds.fold("Übungsroutine") == "ubungsroutine"
    assert entrykinds.fold("Straße") == entrykinds.fold("STRASSE")
    assert entrykinds.fold(entrykinds.fold("A_b-C")) == entrykinds.fold("A_b-C")


@pytest.mark.parametrize("label,want", [
    ("Routine", "routine"), ("ROUTINES", "routine"), ("routine ", "routine"),  # case, plural
    ("Tools", "tool"), ("Rezepte", "recipe"), ("Rezept", "recipe"),  # German
    ("Workout", "routine"), ("Trainingsplan", "routine"), ("Anleitung", "how-to"),
    ("how to", "how-to"), ("HowTo", "how-to"), ("Tutorial", "how-to"),  # separators
    ("Technik", "technique"), ("Tipp", "idea"), ("Gerät", "hardware"),  # accents
    ("Hardwear", "hardware"), ("techniqe", "technique"), ("prodcut", "product"),  # spelling
])
def test_labels_match_the_seed_kinds(label, want):
    hit = entrykinds.match(label, KNOWN)
    assert hit and hit["label"] == want


@pytest.mark.parametrize("label", [
    "Paper", "Cocktail", "Film", "Gym",  # no relation
    "tol", "idea1", "mod",  # one letter off, but too short for a spelling match
    "Werkstatt", "Rezeptur",  # related, not the same
])
def test_unrelated_labels_do_not_match(label):
    assert entrykinds.match(label, KNOWN) is None


def test_a_users_own_kind_matches_by_case_plural_and_spelling():
    known = [*KNOWN, seeded("Research paper", "thing")]
    assert entrykinds.match("research papers", known)["label"] == "Research paper"
    assert entrykinds.match("Research-Paper", known)["label"] == "Research paper"
    assert entrykinds.match("Reserach paper", known)["label"] == "Research paper"
    assert entrykinds.match("Paper", known) is None  # narrower or broader: not the same


# ---- the registry ----------------------------------------------------------------------------


def kinds_of(conn, uid):
    """The user's active kinds: label key -> shape."""
    return {r["label_key"]: r["shape"] for r in conn.execute(
        "SELECT label_key, shape FROM kinds WHERE user_id = %s AND state = 'active'",
        (uid,)).fetchall()}


def pending_of(conn, uid):
    return {r["label_key"]: r["shape"] for r in conn.execute(
        "SELECT label_key, shape FROM kinds WHERE user_id = %s AND state = 'pending'",
        (uid,)).fetchall()}


def coin(conn, settings, uid, shape, label):
    """Make `label` an active kind: it takes two proposals (the recurrence gate)."""
    entrykinds.resolve(conn, settings, uid, shape, label)
    return entrykinds.resolve(conn, settings, uid, shape, label)


def file_entry(conn, uid, shape, label, key):
    """An entry filed the way the pipeline does it: `assign` with the extraction's label."""
    eid = db.new_id()
    etype = {"thing": "tool", "howto": "recipe", "note": "idea"}[shape]
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, %s, %s, '{}')", (eid, uid, etype, key))
    entrykinds.assign(conn, None, uid, eid, etype, etype, label)
    return eid


def entry_row(conn, eid):
    return conn.execute(
        "SELECT k.label, p.label AS proposal FROM entries e LEFT JOIN kinds k ON k.id = e.kind_id "
        "LEFT JOIN kinds p ON p.id = e.kind_proposal_id WHERE e.id = %s", (eid,)).fetchone()


def test_seeds_are_given_once_per_user(conn):
    a = db.get_or_create_user(conn, "ka")
    entrykinds.ensure_seeds(conn, a)
    entrykinds.ensure_seeds(conn, a)
    assert set(kinds_of(conn, a)) == {entrykinds.key_of(s) for s, _ in entrykinds.SEEDS}
    assert kinds_of(conn, a)["routine"] == "howto"


def test_resolve_matches_before_it_coins(conn, settings):
    a = db.get_or_create_user(conn, "ka")
    entrykinds.ensure_seeds(conn, a)
    assert entrykinds.resolve(conn, settings, a, "howto", "Workouts")["label"] == "routine"
    n = len(kinds_of(conn, a))
    first = entrykinds.resolve(conn, settings, a, "thing", "Research paper")
    assert first["label"] == "tool" and len(kinds_of(conn, a)) == n  # first proposal: pending
    paper = entrykinds.resolve(conn, settings, a, "thing", "research PAPERS")
    assert paper["label"] == "Research paper" and len(kinds_of(conn, a)) == n + 1
    again = entrykinds.resolve(conn, settings, a, "thing", "Research paper")
    assert again["id"] == paper["id"] and len(kinds_of(conn, a)) == n + 1


def test_unusable_label_gets_the_default_kind_of_the_shape(conn, settings):
    a = db.get_or_create_user(conn, "ka")
    entrykinds.ensure_seeds(conn, a)
    assert entrykinds.resolve(conn, settings, a, "thing", "<script>")["label"] == "tool"
    assert entrykinds.resolve(conn, settings, a, "howto", "")["label"] == "how-to"
    assert entrykinds.resolve(conn, settings, a, "note", "thing")["label"] == "idea"


def test_a_kind_never_changes_the_shape(conn, settings):
    a = db.get_or_create_user(conn, "ka")
    entrykinds.ensure_seeds(conn, a)
    # "Routine" is a how-to kind: a thing called that is filed under the default thing kind
    assert entrykinds.resolve(conn, settings, a, "thing", "Routine")["label"] == "tool"


def test_registry_is_per_user(conn, settings):
    a = db.get_or_create_user(conn, "ka")
    b = db.get_or_create_user(conn, "kb")
    entrykinds.ensure_seeds(conn, a)
    entrykinds.ensure_seeds(conn, b)
    coin(conn, settings, a, "thing", "Research paper")
    assert "research paper" in kinds_of(conn, a)
    assert "research paper" not in kinds_of(conn, b)
    other = coin(conn, settings, b, "thing", "Research paper")
    assert str(other["id"]) not in {str(k["id"]) for k in entrykinds.known_kinds(conn, a)}


def test_a_full_registry_files_under_the_default_kind(conn, settings, monkeypatch):
    a = db.get_or_create_user(conn, "ka")
    entrykinds.ensure_seeds(conn, a)
    monkeypatch.setattr(entrykinds, "MAX_KINDS", len(entrykinds.SEEDS))
    assert coin(conn, settings, a, "thing", "Research paper")["label"] == "tool"


def test_the_model_is_asked_only_about_the_users_own_kinds(conn, settings, monkeypatch):
    a = db.get_or_create_user(conn, "ka")
    entrykinds.ensure_seeds(conn, a)
    asked = []

    def fake(_s, msgs, **kw):
        asked.append(json.loads(msgs[1]["content"]))
        return SimpleNamespace(text=json.dumps({"same_as": "Research paper"}))

    monkeypatch.setattr(entrykinds, "chat", fake)
    coin(conn, settings, a, "thing", "Research paper")
    assert asked == []  # only seeds known: no question
    hit = entrykinds.resolve(conn, settings, a, "thing", "Scientific study")
    assert asked == [{"new_label": "Scientific study", "labels": ["Research paper"]}]
    assert hit["label"] == "Research paper" and len(kinds_of(conn, a)) == len(entrykinds.SEEDS) + 1


def test_unavailable_model_files_under_the_default_kind(conn, settings, monkeypatch):
    a = db.get_or_create_user(conn, "ka")
    entrykinds.ensure_seeds(conn, a)
    coin(conn, settings, a, "thing", "Research paper")

    def down(*_a, **_k):
        raise LLMUnavailable("down")

    monkeypatch.setattr(entrykinds, "chat", down)
    n = len(kinds_of(conn, a))
    assert entrykinds.resolve(conn, settings, a, "thing", "Scientific study")["label"] == "tool"
    assert len(kinds_of(conn, a)) == n  # nothing coined while the match is unknown


# ---- extraction parsing (fixture model outputs, no live model) ---------------------------------

MODEL_OUTPUT = json.dumps({"source_summary": "A leg workout.", "entries": [
    entry("howto", "Leg day", kind_label=" Stretch   sequence ", steps=STEPS,
          ingredients=[{"item": "Squats", "amount": "3 x 10"}], servings=""),
    entry("recipe", "Soup", kind_label="Suppe", steps=["Boil."]),
    entry("tool", "ripgrep", kind_label=["not", "a", "string"]),
    entry("gizmo", "Unknown type"),
]})


def test_howto_output_parses_with_steps_items_and_kind_label():
    parsed = parse_output(MODEL_OUTPUT)
    ok, dropped = validate_entries(parsed.entries, 10)
    assert dropped == 1 and [e.type for e in ok] == ["howto", "recipe", "tool"]
    howto = ok[0]
    assert howto.kind_label == "Stretch sequence" and howto.stored_type == "recipe"
    p = howto.payload()
    assert p["steps"] == STEPS and p["ingredients"] == [{"item": "Squats", "amount": "3 x 10"}]
    assert ok[2].kind_label == ""  # untrusted junk becomes nothing
    assert "kind_label" not in p  # the label is stored in the extraction, not in the payload


def test_schema_offers_howto_and_the_prompt_describes_it(settings):
    enum = extraction_json_schema()["properties"]["entries"]["items"]["properties"]["type"]["enum"]
    assert "howto" in enum and "recipe" in enum
    text = system_prompt(settings, "n0nce", label_language="de")
    assert '"howto"' in text and "kind_label" in text
    assert "one or two everyday words in German" in " ".join(text.split())


def test_a_howto_and_a_recipe_of_one_name_share_the_stored_type_and_key():
    a = EntryModel.model_validate(entry("howto", "Pasta", steps=["x"]))
    b = EntryModel.model_validate(entry("recipe", "Pasta", steps=["x"]))
    assert a.stored_type == b.stored_type == "recipe"


# ---- upsert ------------------------------------------------------------------------------------


def stored(conn, key):
    return conn.execute(
        "SELECT e.type, e.payload, k.label, k.shape FROM entries e "
        "LEFT JOIN kinds k ON k.id = e.kind_id WHERE e.natural_key = %s", (key,)).fetchone()


def test_upsert_stores_a_howto_with_its_steps_and_files_it_under_a_kind(conn, settings):
    src = make_source(conn, settings)
    extraction(conn, src, parse_output(MODEL_OUTPUT).model_dump()["entries"])
    run_stage(conn, settings, src, "upsert")
    leg = stored(conn, "leg day")
    assert leg["type"] == "recipe" and leg["payload"]["steps"] == STEPS
    assert leg["label"] == "how-to" and leg["shape"] == "howto"  # first proposal: pending
    soup = stored(conn, "soup")
    assert soup["label"] == "recipe"  # a food recipe is always the seed kind
    assert stored(conn, "ripgrep")["label"] == "tool"  # unusable (non-string) label: default kind


def test_a_second_video_reuses_the_kind_and_a_set_kind_is_kept(conn, settings):
    a = make_source(conn, settings, key="aaaaaaaaaaa")
    b = make_source(conn, settings, key="bbbbbbbbbbb")
    extraction(conn, a, [entry("howto", "Leg day", kind_label="Stretch sequence", steps=STEPS)])
    run_stage(conn, settings, a, "upsert")
    extraction(conn, b, [entry("howto", "Arm day", kind_label="stretch sequences", steps=STEPS),
                         entry("howto", "Leg day", kind_label="Technique", steps=STEPS)])
    run_stage(conn, settings, b, "upsert")
    assert stored(conn, "arm day")["label"] == "Stretch sequence"
    assert stored(conn, "leg day")["label"] == "Stretch sequence"  # filed back at the second
    n = conn.execute("SELECT count(*) AS n FROM kinds WHERE label_key = 'stretch sequence'"
                     ).fetchone()["n"]
    assert n == 1


def test_places_get_no_kind_row(conn, settings):
    src = make_source(conn, settings)
    extraction(conn, src, [entry("place", "Cafe Luna", kind="cafe", kind_label="Cafe")])
    run_stage(conn, settings, src, "upsert")
    assert conn.execute("SELECT kind_id FROM entries WHERE natural_key = 'cafe luna'"
                        ).fetchone()["kind_id"] is None


# ---- web: filter, list rows, entry page ----------------------------------------------------------


def add_entry(conn, uid, type_, key, payload, kind=None):
    eid = db.new_id()
    kid = None
    if kind:
        entrykinds.ensure_seeds(conn, uid)
        kid = coin(conn, None, uid, entrykinds.SHAPE_OF_TYPE[type_], kind)["id"]
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload, kind_id) "
                 "VALUES (%s, %s, %s, %s, %s, %s)", (eid, uid, type_, key, Jsonb(payload), kid))
    conn.commit()
    return eid


ROUTINE = {"title": "Leg day", "summary": "Squats and rest.", "steps": STEPS,
           "ingredients": [{"item": "Squats", "amount": "3 x 10"}]}
OLD_RECIPE = {"title": "Old soup", "summary": "Soup.", "servings": "2",
              "ingredients": [{"item": "water", "amount": "1 cup"}], "steps": ["Boil."]}


def test_filter_by_kind_is_scoped_to_the_user(conn):
    a = db.get_or_create_user(conn, "fa")
    b = db.get_or_create_user(conn, "fb")
    mine = add_entry(conn, a, "recipe", "leg", ROUTINE, "Stretch sequence")
    add_entry(conn, a, "recipe", "soup", OLD_RECIPE, "recipe")
    theirs = add_entry(conn, b, "recipe", "leg", ROUTINE, "Stretch sequence")
    rows, total = queries.list_entries(conn, a, None, None, None, 20, 0, kind="stretch sequence")
    assert [r["id"] for r in rows] == [mine] and total == 1
    assert rows[0]["kind_label"] == "Stretch sequence"
    rows_b, _ = queries.list_entries(conn, b, None, None, None, 20, 0, kind="stretch sequence")
    assert [r["id"] for r in rows_b] == [theirs]
    assert queries.list_entries(conn, b, None, None, None, 20, 0, kind="recipe")[1] == 0
    assert {f["key"]: f["n"] for f in queries.kind_facets(conn, a)} == {
        "stretch sequence": 1, "recipe": 1}
    assert queries.get_entry(conn, b, mine) is None
    assert queries.get_entry(conn, a, mine)["kind_label"] == "Stretch sequence"


@pytest.fixture
def lib(acct_client, acct_users, conn):
    leon, eve = acct_users["leon"]["id"], acct_users["eve"]["id"]
    return {"leg": add_entry(conn, leon, "recipe", "leg", ROUTINE, "Stretch sequence"),
            "soup": add_entry(conn, leon, "recipe", "soup", OLD_RECIPE, "recipe"),
            "eve": add_entry(conn, eve, "recipe", "eves", ROUTINE | {"title": "Eve secret"},
                             "Evekind")}


def test_list_filters_by_kind_and_shows_the_kind(acct_client, lib):
    r = acct_client.get("/entries?kind=stretch+sequence", headers=LEON)
    assert r.status_code == 200
    assert "Leg day" in r.text and "Old soup" not in r.text and "Eve secret" not in r.text
    assert "Stretch sequence" in r.text
    r = acct_client.get("/entries/fragment?kind=Stretch%20Sequence", headers=LEON)
    assert "Leg day" in r.text and "Old soup" not in r.text
    assert "Evekind" not in acct_client.get("/entries", headers=LEON).text  # not even as a chip
    r = acct_client.get("/entries?kind=evekind", headers=LEON)
    assert "Eve secret" not in r.text


def test_a_howto_page_shows_its_steps_without_the_recipe_tools(acct_client, lib):
    r = acct_client.get(f"/entries/{lib['leg']}", headers=LEON)
    assert r.status_code == 200
    assert all(s in r.text for s in STEPS) and "Squats" in r.text and "3 x 10" in r.text
    assert 'id="recipe"' not in r.text and "Metric units" not in r.text
    assert "Stretch sequence" in r.text and "Servings" not in r.text


def test_an_old_recipe_keeps_the_recipe_tools(acct_client, lib, conn):
    r = acct_client.get(f"/entries/{lib['soup']}", headers=LEON)
    assert 'id="recipe"' in r.text and "Metric units" in r.text and "Boil." in r.text
    # a recipe from before the kinds (no kind at all) works the same
    conn.execute("UPDATE entries SET kind_id = NULL WHERE id = %s", (lib["soup"],))
    conn.commit()
    r = acct_client.get(f"/entries/{lib['soup']}", headers=LEON)
    assert 'id="recipe"' in r.text and "Boil." in r.text and "Old soup" in r.text


def test_another_users_entry_stays_hidden(acct_client, lib):
    assert acct_client.get(f"/entries/{lib['eve']}", headers=LEON).status_code == 404


# ---- extract-eval reports the labels ------------------------------------------------------------


def test_extract_eval_reports_kind_labels():
    result = {"entries": [
        {"type": "howto", "title": "a", "kind_label": "Stretch Sequence"},
        {"type": "howto", "title": "b", "kind_label": "stretch  sequence."},
        {"type": "tool", "title": "c", "kind_label": ""},
        {"type": "tool", "title": "d", "kind_label": "thing"},
        {"type": "idea", "title": "e"},
    ]}
    m = extract_eval.metrics(result, "", [])
    assert m["by_kind"] == {"stretch sequence": 2, "(none)": 2, "(unusable)": 1}
    assert extract_eval.total([m, m])["by_kind"]["stretch sequence"] == 4
    table = "\n".join(extract_eval.metric_table({"new": m}))
    assert "| kind: stretch sequence | 2 |" in table


# ---- migration: existing users and entries need no hand edit -------------------------------


def test_sqlite_migration_seeds_existing_users_and_files_old_entries(tmp_path):
    from reeldex import sqlite_db

    conn = sqlite_db.connect(f"sqlite:///{tmp_path / 'old.db'}", autocommit=True)
    files = sqlite_db.migration_files()
    for version, sql in files:
        if version.startswith(("0013", "0014")):
            continue
        for stmt in sqlite_db.split_statements(sql):
            conn.execute(stmt)
    uid, other = db.new_id(), db.new_id()
    for u in (uid, other):
        conn.execute("INSERT INTO users (id, name) VALUES (%s, %s)", (u, f"u{u}"))
    for t in ("tool", "recipe", "idea", "place"):
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                     "VALUES (%s, %s, %s, %s, '{}')", (db.new_id(), uid, t, t))
    sql = dict(files)["0013_entry_kinds"]
    for stmt in sqlite_db.split_statements(sql):
        conn.execute(stmt)
    got = {r["type"]: r["label"] for r in conn.execute(
        "SELECT e.type, k.label FROM entries e LEFT JOIN kinds k ON k.id = e.kind_id "
        "WHERE e.user_id = %s", (uid,)).fetchall()}
    assert got == {"tool": "tool", "recipe": "recipe", "idea": "idea", "place": None}
    n = conn.execute("SELECT count(*) AS n FROM kinds WHERE user_id = %s", (other,)).fetchone()["n"]
    assert n == len(entrykinds.SEEDS)
    conn.close()


# ---- a how-to is not a food recipe ---------------------------------------------------------------


def test_is_food_by_kind_and_by_ingredients_without_a_kind():
    assert entrykinds.is_food("recipe") and not entrykinds.is_food("how to")
    assert not entrykinds.is_food("routine", OLD_RECIPE)  # a set kind decides
    assert entrykinds.is_food(None, OLD_RECIPE) and entrykinds.is_food("", OLD_RECIPE)
    assert not entrykinds.is_food(None, {"steps": STEPS}) and not entrykinds.is_food(None)


def test_a_howto_gets_no_card_no_share_button_and_no_translate(acct_client, lib):
    r = acct_client.get(f"/entries/{lib['leg']}", headers=LEON)
    assert r.status_code == 200 and "Share card" not in r.text
    assert acct_client.get(f"/entries/{lib['leg']}/card", headers=LEON).status_code == 404
    assert acct_client.get(f"/entries/{lib['leg']}/card.json", headers=LEON).status_code == 404
    assert acct_client.get(f"/entries/{lib['soup']}/card", headers=LEON).status_code == 200
    assert "Share card" in acct_client.get(f"/entries/{lib['soup']}", headers=LEON).text


def test_a_howto_gets_no_recipe_photo_path(conn, settings, monkeypatch):
    from test_photo import frame

    from reeldex import photo

    src = make_source(conn, settings)
    frame(conn, settings, src, 1, 3.0, "A pan with pasta and cheese sauce on the stove.")
    called = []
    monkeypatch.setattr(photo, "choose_photo_frame", lambda *a, **k: called.append(a))
    eid = add_entry(conn, src["user_id"], "recipe", "leg", ROUTINE, "Stretch sequence")
    food = add_entry(conn, src["user_id"], "recipe", "soup", OLD_RECIPE, "recipe")
    photo.assign_photos(conn, settings, src["id"], {eid: "recipe", food: "recipe"})
    assert [a[3] for a in called] == [food]  # only the food recipe is looked at


def test_the_bot_lists_a_howto_apart_from_recipes():
    from reeldex.bot.format import format_done, numbered_entries

    howto = {"id": 1, "type": "recipe", "kind_key": "how to", "natural_key": "leg",
             "payload": ROUTINE}
    soup = {"id": 2, "type": "recipe", "kind_key": "recipe", "natural_key": "soup",
            "payload": OLD_RECIPE}
    assert [e["id"] for e in numbered_entries([howto, soup])] == [2, 1]
    text = format_done({"id": 0, "meta": {}}, [howto, soup], [])
    assert "Recipes (1)" in text and "How-tos (1)" in text
    leg_line = next(ln for ln in text.splitlines() if "Leg day" in ln)
    assert "ingredient" not in leg_line
    assert "(1 ingredient)" in next(ln for ln in text.splitlines() if "Old soup" in ln)


# ---- matching: shape first, close spelling only for longer labels --------------------------------


def test_match_filters_by_shape_before_it_matches():
    known = [seeded("Research paper", "thing"), seeded("Research papers", "note")]
    assert entrykinds.match("research paper", known, "note")["shape"] == "note"
    assert entrykinds.match("research paper", known, "howto") is None


def test_close_spelling_needs_six_letters_and_the_same_first_letter():
    assert entrykinds.match("stack", [seeded("snack", "thing")], "thing") is None
    assert entrykinds.match("Reserach", [seeded("Research", "thing")], "thing") is not None
    assert entrykinds.match("tecnique", [seeded("lecnique", "thing")], "thing") is None
    assert entrykinds.match("hobbies", [seeded("robbies", "thing")], "thing") is None


def test_a_hit_in_another_shape_does_not_hide_a_valid_kind(conn, settings):
    uid = db.get_or_create_user(conn, "shape-user")
    entrykinds.ensure_seeds(conn, uid)
    coin(conn, None, uid, "thing", "Research paper")
    note = coin(conn, None, uid, "note", "Research papers")  # plural of a thing
    assert note["shape"] == "note" and note["label"] == "Research papers"
    assert entrykinds.resolve(conn, None, uid, "note", "research paper")["id"] == note["id"]


# ---- head-noun match -----------------------------------------------------------------------------


@pytest.mark.parametrize("label,shape,want", [
    ("AI coding tool", "thing", "tool"),  # ai coding tool -> coding tool -> tool
    ("RAID controller card hardware", "thing", "hardware"),
    ("mobile app", "thing", "tool"),  # app is a synonym of tool
    ("workflow method", "howto", "technique"),  # method is a synonym of technique
    ("morning workout routines", "howto", "routine"),
    ("marketing technique", "howto", "technique"),
    ("Leg day tipp", "note", "idea"),
])
def test_head_noun_matches_a_known_kind(label, shape, want):
    assert entrykinds.match_head(label, KNOWN, shape)["label"] == want


@pytest.mark.parametrize("label,shape", [
    ("workflow method", "thing"),  # the head noun is a kind of another shape
    ("mobile app", "howto"),
    ("costume idea", "thing"),
    ("RAID controller", "thing"),  # no head noun is known
])
def test_head_noun_needs_the_shape_to_agree(label, shape):
    assert entrykinds.match_head(label, KNOWN, shape) is None


def test_head_noun_drops_leading_words_only():
    known = [*KNOWN, seeded("Coding tool", "thing")]
    assert entrykinds.match_head("AI coding tool", known, "thing")["label"] == "Coding tool"
    assert entrykinds.match_head("tool coding", known, "thing") is None  # the head is the last word


def test_resolve_uses_the_head_noun_before_it_proposes(conn, settings):
    a = db.get_or_create_user(conn, "hn")
    entrykinds.ensure_seeds(conn, a)
    assert entrykinds.resolve(conn, settings, a, "thing", "AI coding tool")["label"] == "tool"
    assert pending_of(conn, a) == {}  # a match is no proposal


def test_head_noun_runs_before_the_model_question(conn, settings, monkeypatch):
    a = db.get_or_create_user(conn, "hm")
    entrykinds.ensure_seeds(conn, a)
    coin(conn, settings, a, "thing", "Research paper")

    def fail(*_a, **_k):
        raise AssertionError("the model must not be asked")

    monkeypatch.setattr(entrykinds, "chat", fail)
    assert entrykinds.resolve(conn, settings, a, "thing", "Open source tool")["label"] == "tool"


# ---- recurrence gate -----------------------------------------------------------------------------


def test_a_first_proposal_is_pending_and_the_entry_keeps_the_default_kind(conn):
    a = db.get_or_create_user(conn, "rg1")
    entrykinds.ensure_seeds(conn, a)
    e1 = file_entry(conn, a, "thing", "Research paper", "p1")
    assert dict(entry_row(conn, e1)) == {"label": "tool", "proposal": "Research paper"}
    assert pending_of(conn, a) == {"research paper": "thing"}
    assert "research paper" not in kinds_of(conn, a)
    assert "research paper" not in {k["label_key"] for k in entrykinds.known_kinds(conn, a)}


def test_the_second_proposal_activates_the_kind_and_files_the_first_entry_back(conn):
    a = db.get_or_create_user(conn, "rg2")
    entrykinds.ensure_seeds(conn, a)
    e1 = file_entry(conn, a, "thing", "Research paper", "p1")
    other = file_entry(conn, a, "thing", "Zine", "z1")  # another pending kind: stays untouched
    e2 = file_entry(conn, a, "thing", "research papers", "p2")
    assert dict(entry_row(conn, e1)) == {"label": "Research paper", "proposal": None}
    assert dict(entry_row(conn, e2)) == {"label": "Research paper", "proposal": None}
    assert dict(entry_row(conn, other)) == {"label": "tool", "proposal": "Zine"}
    assert kinds_of(conn, a)["research paper"] == "thing"
    assert pending_of(conn, a) == {"zine": "thing"}
    e3 = file_entry(conn, a, "thing", "Research paper", "p3")  # now a plain match
    assert entry_row(conn, e3)["label"] == "Research paper"


def test_the_head_noun_of_a_later_label_recurs_a_pending_kind(conn):
    a = db.get_or_create_user(conn, "rg3")
    entrykinds.ensure_seeds(conn, a)
    e1 = file_entry(conn, a, "thing", "coding agent", "c1")
    e2 = file_entry(conn, a, "thing", "AI coding agent", "c2")
    assert entry_row(conn, e1)["label"] == entry_row(conn, e2)["label"] == "coding agent"


def test_an_entry_whose_kind_changed_stays_unchanged(conn):
    a = db.get_or_create_user(conn, "rg4")
    entrykinds.ensure_seeds(conn, a)
    e1 = file_entry(conn, a, "thing", "Research paper", "p1")
    hw = conn.execute("SELECT id FROM kinds WHERE user_id = %s AND label_key = 'hardware'",
                      (a,)).fetchone()["id"]
    conn.execute("UPDATE entries SET kind_id = %s WHERE id = %s", (hw, e1))  # the owner moved it
    e2 = file_entry(conn, a, "thing", "Research paper", "p2")
    assert entry_row(conn, e1)["label"] == "hardware"
    assert entry_row(conn, e2)["label"] == "Research paper"


def test_a_full_registry_keeps_the_kind_pending(conn, monkeypatch):
    a = db.get_or_create_user(conn, "rg5")
    entrykinds.ensure_seeds(conn, a)
    monkeypatch.setattr(entrykinds, "MAX_KINDS", len(entrykinds.SEEDS))
    e1 = file_entry(conn, a, "thing", "Research paper", "p1")
    e2 = file_entry(conn, a, "thing", "Research paper", "p2")
    assert entry_row(conn, e1)["label"] == entry_row(conn, e2)["label"] == "tool"
    assert entry_row(conn, e2)["proposal"] == "Research paper"
    assert pending_of(conn, a) == {"research paper": "thing"}
    monkeypatch.setattr(entrykinds, "MAX_KINDS", len(entrykinds.SEEDS) + 1)  # room again
    file_entry(conn, a, "thing", "Research paper", "p3")
    assert entry_row(conn, e1)["label"] == "Research paper"


def test_pending_kinds_do_not_count_toward_the_limit(conn, monkeypatch):
    a = db.get_or_create_user(conn, "rg6")
    entrykinds.ensure_seeds(conn, a)
    monkeypatch.setattr(entrykinds, "MAX_KINDS", len(entrykinds.SEEDS) + 1)
    for i, label in enumerate(["Alpha", "Bravo", "Charlie"]):
        file_entry(conn, a, "thing", label, f"x{i}")
    assert len(pending_of(conn, a)) == 3 and len(kinds_of(conn, a)) == len(entrykinds.SEEDS)


def test_pending_kinds_are_bounded(conn, monkeypatch):
    a = db.get_or_create_user(conn, "rg7")
    entrykinds.ensure_seeds(conn, a)
    monkeypatch.setattr(entrykinds, "MAX_PENDING", 2)
    for i, label in enumerate(["Alpha", "Bravo", "Charlie"]):
        e = file_entry(conn, a, "thing", label, f"x{i}")
    assert len(pending_of(conn, a)) == 2
    assert dict(entry_row(conn, e)) == {"label": "tool", "proposal": None}


def test_shapes_do_not_share_proposals(conn):
    a = db.get_or_create_user(conn, "rg8")
    entrykinds.ensure_seeds(conn, a)
    file_entry(conn, a, "thing", "Research paper", "p1")
    e2 = file_entry(conn, a, "note", "Research paper", "p2")  # same key, another shape
    assert entry_row(conn, e2)["label"] == "idea"
    assert pending_of(conn, a) == {"research paper": "thing"}


def test_another_users_pending_kind_never_matches(conn):
    a = db.get_or_create_user(conn, "ua")
    b = db.get_or_create_user(conn, "ub")
    for u in (a, b):
        entrykinds.ensure_seeds(conn, u)
    ea = file_entry(conn, a, "thing", "Research paper", "p1")
    eb = file_entry(conn, b, "thing", "Research paper", "p1")
    assert entry_row(conn, ea)["label"] == entry_row(conn, eb)["label"] == "tool"
    assert "research paper" not in kinds_of(conn, a) and "research paper" not in kinds_of(conn, b)
    assert pending_of(conn, a) == pending_of(conn, b) == {"research paper": "thing"}


def test_pending_kinds_are_hidden_from_lists_filters_and_the_model(conn, monkeypatch):
    a = db.get_or_create_user(conn, "hid")
    entrykinds.ensure_seeds(conn, a)
    file_entry(conn, a, "thing", "Research paper", "p1")
    conn.commit()
    assert "research paper" not in {f["key"] for f in queries.kind_facets(conn, a)}
    from reeldex.web import library_filter
    assert library_filter.clean(conn, a, {"kind": "research paper"}).get("kind") is None
    asked = []

    def fake(_s, msgs, **kw):
        asked.append(json.loads(msgs[1]["content"])["labels"])
        return SimpleNamespace(text=json.dumps({"same_as": ""}))

    monkeypatch.setattr(entrykinds, "chat", fake)
    coin(conn, SimpleNamespace(llm_timeout_s=5), a, "thing", "Zine")  # two proposals: now active
    entrykinds.resolve(conn, SimpleNamespace(llm_timeout_s=5), a, "thing", "Gadget box")
    assert asked and all("Research paper" not in labels for labels in asked)
    assert "Zine" in asked[-1]


# ---- migration 0041 / 0014: coined kinds with one entry go back to pending ----------------


def migration_data_statements(name):
    """The data statements of a kind-recurrence migration (the ALTER/CREATE part is already in
    the test database)."""
    from pathlib import Path

    root = Path(entrykinds.__file__).parent
    folder = "migrations_sqlite" if SQLITE else "migrations"
    text = next((root / folder).glob(name)).read_text()
    text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("--"))
    return [s.strip() for s in text.split(";") if s.strip()
            and not s.strip().startswith(("ALTER", "CREATE"))]


def _library(conn):
    uid, other = db.get_or_create_user(conn, "mg"), db.get_or_create_user(conn, "mg2")
    for u in (uid, other):
        entrykinds.ensure_seeds(conn, u)

    def kid(u, label, shape):
        k = db.new_id()
        conn.execute("INSERT INTO kinds (id, user_id, label, label_key, shape) "
                     "VALUES (%s, %s, %s, %s, %s)", (k, u, label, entrykinds.key_of(label), shape))
        return k

    def put(u, type_, key, kind_id):
        e = db.new_id()
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload, kind_id) "
                     "VALUES (%s, %s, %s, %s, '{}', %s)", (e, u, type_, key, kind_id))
        return e

    single, pair = kid(uid, "RAID controller", "thing"), kid(uid, "Research paper", "thing")
    _empty, note = kid(uid, "Unused", "thing"), kid(uid, "Costume idea", "note")
    seed = conn.execute("SELECT id FROM kinds WHERE user_id = %s AND label_key = 'recipe'",
                        (uid,)).fetchone()["id"]
    return uid, other, {
        "single": put(uid, "tool", "s", single), "p1": put(uid, "tool", "p1", pair),
        "p2": put(uid, "tool", "p2", pair), "seed": put(uid, "recipe", "r", seed),
        "note": put(uid, "idea", "n", note)}


def _check_cleaned(conn, uid, other, ids):
    got = {k: dict(entry_row(conn, e)) for k, e in ids.items()}
    assert got["single"] == {"label": "tool", "proposal": "RAID controller"}
    assert got["note"] == {"label": "idea", "proposal": "Costume idea"}  # default of its shape
    assert got["p1"] == got["p2"] == {"label": "Research paper", "proposal": None}
    assert got["seed"] == {"label": "recipe", "proposal": None}
    assert pending_of(conn, uid) == {"raid controller": "thing", "costume idea": "note"}
    assert {"research paper", "unused", *{entrykinds.key_of(s) for s, _ in entrykinds.SEEDS}
            } <= set(kinds_of(conn, uid))  # a kind with two entries, and seeds, stay active
    assert pending_of(conn, other) == {}


def test_the_migration_makes_single_entry_kinds_pending(conn):
    uid, other, ids = _library(conn)
    name = "*kind_recurrence.sql"
    for stmt in migration_data_statements(name):
        conn.execute(stmt)
    _check_cleaned(conn, uid, other, ids)


def test_the_sqlite_migration_on_an_old_database(tmp_path):
    from reeldex import sqlite_db

    conn = sqlite_db.connect(f"sqlite:///{tmp_path / 'old.db'}", autocommit=True)
    files = dict(sqlite_db.migration_files())
    for version, sql in sqlite_db.migration_files():
        if not version.startswith("0014"):
            for stmt in sqlite_db.split_statements(sql):
                conn.execute(stmt)
    uid, other, ids = _library(conn)
    for stmt in sqlite_db.split_statements(files["0014_kind_recurrence"]):
        conn.execute(stmt)
    _check_cleaned(conn, uid, other, ids)
    conn.close()
