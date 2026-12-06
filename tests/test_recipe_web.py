"""Recipe entry page: metric units, servings scaling, translation (cached, validated, owner)."""

import json

import pytest
from conftest import SAME
from psycopg.types.json import Jsonb

from reeldex import db

pytestmark = pytest.mark.portable

LEON = {"X-Forwarded-User": "sub-leon", **SAME}
EVE = {"X-Forwarded-User": "sub-eve", **SAME}

RECIPE = {
    "title": "Creamy spinach chicken",
    "summary": "A quick one pan dinner with the chicken and the spinach.",
    "servings": "2 servings",
    "ingredients": [
        {"item": "chicken breast, cut into bite-size pieces", "amount": "1 lb (450 g)"},
        {"item": "olive oil", "amount": "1 tbsp (15 ml)"},
        {"item": "butter", "amount": "1 tbsp"},
        {"item": "garlic, minced", "amount": "3 cloves"},
        {"item": "fresh spinach", "amount": "2 cups"},
        {"item": "salt & <b>pepper</b>", "amount": ""},
    ],
    "steps": ["Heat olive oil and butter in a large pan over medium-high (375°F / 190°C).",
              "Cook until golden (5–6 minutes) and serve with the spinach."],
}
GERMAN = {
    "title": "Cremiges Spinat-Hähnchen",
    "summary": "Ein schnelles Pfannengericht.",
    "servings": "2 Portionen",
    "ingredients": [{"item": "Hähnchenbrust", "amount": "1 lb (450 g)"},
                    {"item": "Olivenöl", "amount": "1 EL"},
                    {"item": "Butter", "amount": "1 EL"},
                    {"item": "Knoblauch", "amount": "3 Zehen"},
                    {"item": "Spinat", "amount": "2 Tassen"},
                    {"item": "Salz & Pfeffer", "amount": ""}],
    "steps": ["Öl und Butter in einer Pfanne erhitzen.", "Goldbraun braten."],
}


@pytest.fixture
def recipe(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    eid = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'recipe', 'creamy', %s)", (eid, uid, Jsonb(RECIPE)))
    conn.commit()
    return eid


def page(client, eid, qs="", headers=LEON):
    r = client.get(f"/entries/{eid}{qs}", headers=headers)
    assert r.status_code == 200
    return r.text


def set_lang(conn, uid, lang):
    conn.execute("UPDATE users SET language = %s WHERE id = %s", (lang, uid))
    conn.commit()


def llm_calls(fake_services):
    return [c for c in fake_services.chat_calls if "response_format" in c]


def test_default_view_is_the_original_with_the_controls(acct_client, acct_users, conn, recipe):
    h = page(acct_client, recipe)
    assert "1 lb (450 g)" in h and "375°F" in h
    assert "Metric units" in h and "½×" in h and 'name="servings"' in h
    assert ">Translate<" not in h  # an English recipe for an English reader
    set_lang(conn, acct_users["leon"]["id"], "de")
    h = page(acct_client, recipe)
    assert "Metrische Einheiten" in h and ">Übersetzen<" in h  # small fallback, no cache yet
    assert 'class="btn"' not in h.split("Übersetzen")[0].rsplit("<form", 1)[-1]


def test_metric_view_converts_and_shows_the_original_amount(acct_client, recipe):
    h = page(acct_client, recipe, "?units=metric")
    assert "450 g" in h and "190°C" in h and "375°F" not in h
    assert "orig. 1 lb (450 g)" in h  # what the recipe said, small next to it
    assert "orig. 1 tbsp (15 ml)" not in h  # unchanged amounts are not shown twice
    assert "480 ml" in h or "470 ml" in h  # 2 cups, no density guessing
    assert "orig. 2 cups" in h


def test_scaling_by_factor_and_by_target_servings(acct_client, recipe):
    h = page(acct_client, recipe, "?scale=2")
    assert "6 cloves" in h and "4 servings" in h and "2 lb (900 g)" in h
    h = page(acct_client, recipe, "?servings=3")  # 1.5x
    assert "4 ½ cloves" in h
    h = page(acct_client, recipe, "?scale=0.5&units=metric")
    assert "225 g" in h and "1 ½ cloves" in h


def test_junk_params_are_ignored(acct_client, recipe):
    for qs in ("?scale=abc", "?scale=-4", "?scale=1e9", "?servings=zzz", "?units=<script>"):
        h = page(acct_client, recipe, qs)
        assert "3 cloves" in h and "<script>" not in h


def test_recipe_text_is_escaped_in_every_view(acct_client, recipe):
    for qs in ("", "?units=metric", "?scale=2"):
        h = page(acct_client, recipe, qs)
        assert "<b>pepper</b>" not in h and "&lt;b&gt;pepper&lt;/b&gt;" in h


def test_translate_validates_caches_and_shows_both_views(acct_client, acct_users, conn, recipe,
                                                         fake_services):
    set_lang(conn, acct_users["leon"]["id"], "de")
    fake_services.chat_json = GERMAN
    r = acct_client.post(f"/entries/{recipe}/translate?units=metric", headers=LEON,
                         follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/entries/{recipe}?units=metric#recipe"
    h = page(acct_client, recipe, "?units=metric")
    assert "Cremiges Spinat-Hähnchen" in h and "1 EL" in h and "Hähnchenbrust" in h
    assert "orig. 1 lb (450 g)" in h  # the original amount is shown next to the converted one
    assert "Originaltext" in h and "tr=0" in h and "Original anzeigen" not in h
    assert "Heat olive oil" not in h  # the original steps are not shown
    assert "Cremiges Spinat" in page(acct_client, recipe, "?tr=1")  # tr=1 = default
    # the original is untouched and one small link away
    o = page(acct_client, recipe, "?tr=0")
    assert "Creamy spinach chicken" in o and "Cremiges" not in o
    assert ">Übersetzung<" in o
    # cache hit: no second model call, also not after a second POST
    assert len(llm_calls(fake_services)) == 1
    acct_client.post(f"/entries/{recipe}/translate", headers=LEON, follow_redirects=False)
    assert len(llm_calls(fake_services)) == 1
    # the entry itself was never modified
    row = conn.execute("SELECT payload FROM entries WHERE id = %s", (recipe,)).fetchone()
    assert row["payload"]["title"] == "Creamy spinach chicken"
    # the prompt carries the recipe as marked data
    body = json.dumps(llm_calls(fake_services)[0]["messages"])
    assert "<<<DATA" in body and "<<<END" in body and "German" in body


def test_edited_recipe_is_translated_again(acct_client, acct_users, conn, recipe, fake_services):
    set_lang(conn, acct_users["leon"]["id"], "de")
    fake_services.chat_json = GERMAN
    acct_client.post(f"/entries/{recipe}/translate", headers=LEON, follow_redirects=False)
    edited = {**RECIPE, "title": "Creamy spinach chicken v2"}
    conn.execute("UPDATE entries SET payload = %s WHERE id = %s", (Jsonb(edited), recipe))
    conn.commit()
    assert "Cremiges" not in page(acct_client, recipe)  # stale cache is not shown
    acct_client.post(f"/entries/{recipe}/translate", headers=LEON, follow_redirects=False)
    assert len(llm_calls(fake_services)) == 2
    n = conn.execute("SELECT count(*) AS n FROM recipe_translations").fetchone()["n"]
    assert n == 1


@pytest.mark.parametrize("bad", [
    {**GERMAN, "steps": ["nur einer"]},  # wrong step count
    {**GERMAN, "ingredients": GERMAN["ingredients"][:2]},  # wrong ingredient count
    {**GERMAN, "title": 7},  # not a string
    {**GERMAN, "ingredients": [{"item": "x"}] * 6},  # missing key
    "not json at all",
    ["a list"],
])
def test_bad_answer_keeps_the_original(acct_client, acct_users, conn, recipe, fake_services,
                                       bad):
    set_lang(conn, acct_users["leon"]["id"], "de")
    fake_services.chat_json = bad
    r = acct_client.post(f"/entries/{recipe}/translate", headers=LEON, follow_redirects=False)
    assert r.status_code == 303 and "trerr=bad" in r.headers["location"]
    assert "tr=1" not in r.headers["location"].replace("trerr", "")
    h = acct_client.get(r.headers["location"], headers=LEON).text
    assert "Creamy spinach chicken" in h and "hat nicht geklappt" in h
    assert conn.execute("SELECT count(*) AS n FROM recipe_translations").fetchone()["n"] == 0


def test_llm_outage_shows_an_error(acct_client, acct_users, conn, recipe, monkeypatch):
    from reeldex.llm import LLMError
    from reeldex.web import recipe_translate

    def boom(*a, **k):
        raise LLMError("down")

    set_lang(conn, acct_users["leon"]["id"], "de")
    monkeypatch.setattr(recipe_translate, "chat", boom)
    r = acct_client.post(f"/entries/{recipe}/translate", headers=LEON, follow_redirects=False)
    assert r.status_code == 303 and "trerr=down" in r.headers["location"]
    h = acct_client.get(r.headers["location"], headers=LEON).text
    assert "Creamy spinach chicken" in h and "nicht verfügbar" in h


def test_recipe_already_in_the_language_has_no_translate_button(acct_client, acct_users, conn,
                                                                recipe, fake_services):
    set_lang(conn, acct_users["leon"]["id"], "de")
    german = {**GERMAN, "summary": "Ein schnelles Gericht für den Abend und das ist gut.",
              "title": "Hähnchen mit Spinat"}
    conn.execute("UPDATE entries SET payload = %s WHERE id = %s", (Jsonb(german), recipe))
    conn.commit()
    h = page(acct_client, recipe)
    assert ">Übersetzen<" not in h
    r = acct_client.post(f"/entries/{recipe}/translate", headers=LEON, follow_redirects=False)
    assert r.status_code == 303 and "tr=" not in r.headers["location"]
    assert llm_calls(fake_services) == []


def test_other_users_recipe_is_404_and_nothing_is_stored(acct_client, conn, recipe,
                                                         fake_services):
    assert acct_client.get(f"/entries/{recipe}", headers=EVE).status_code == 404
    r = acct_client.post(f"/entries/{recipe}/translate", headers=EVE, follow_redirects=False)
    assert r.status_code == 404
    assert llm_calls(fake_services) == []
    assert conn.execute("SELECT count(*) AS n FROM recipe_translations").fetchone()["n"] == 0


def test_translate_is_same_origin_only(acct_client, recipe, fake_services):
    r = acct_client.post(f"/entries/{recipe}/translate",
                         headers={"X-Forwarded-User": "sub-leon", "Sec-Fetch-Site": "cross-site"},
                         follow_redirects=False)
    assert r.status_code == 403 and llm_calls(fake_services) == []


def test_translate_needs_a_recipe(acct_client, acct_users, conn):
    uid = acct_users["leon"]["id"]
    eid = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'tool', 'x', %s)", (eid, uid, Jsonb({"title": "x"})))
    conn.commit()
    r = acct_client.post(f"/entries/{eid}/translate", headers=LEON, follow_redirects=False)
    assert r.status_code == 404


def test_dates_and_note_sit_above_the_recipe_tools(acct_client, recipe):
    h = page(acct_client, recipe)
    tools = h.index('class="recipe-tools"')
    assert h.index('class="owner-note"') < tools
    dates = [h.find(m) for m in ('class="date-grid"', 'class="date-form"') if m in h]
    assert dates and min(dates) < tools
    assert tools < h.index(">Ingredients<")


def test_one_times_is_marked_by_default_and_servings_mark_their_factor(acct_client, recipe):
    def current(h):
        return [lbl for lbl in ("½×", "1×", "2×", "3×")
                if f'aria-current="true">{lbl}<' in h]
    assert current(page(acct_client, recipe)) == ["1×"]
    assert current(page(acct_client, recipe, "?servings=4")) == ["2×"]  # base is 2
    assert current(page(acct_client, recipe, "?servings=3")) == []  # 1.5x has no button


def test_servings_text_is_not_doubled(acct_client, conn, recipe):
    h = page(acct_client, recipe)
    assert "Serves 2 servings" not in h and "2 servings" in h
    conn.execute("UPDATE entries SET payload = %s WHERE id = %s",
                 (Jsonb({**RECIPE, "servings": "4"}), recipe))
    conn.commit()
    assert "Serves 4" in page(acct_client, recipe)


def test_recipe_tools_have_a_divider():
    from pathlib import Path
    css = (Path(__file__).parents[1] / "src/reeldex/web/static/app.css").read_text()
    rule = css.split(".recipe-tools {", 1)[1].split("}", 1)[0]
    assert "border-top" in rule


def test_get_never_calls_the_model_and_no_toggle_buttons(acct_client, acct_users, conn, recipe,
                                                          fake_services):
    set_lang(conn, acct_users["leon"]["id"], "de")
    for qs in ("", "?tr=0", "?tr=1", "?units=metric"):
        h = page(acct_client, recipe, qs)
        assert "Creamy spinach chicken" in h  # nothing cached yet: original
        assert "Show original" not in h and "Original anzeigen" not in h
    assert fake_services.chat_calls == []


# ---- the idle sweep ----------------------------------------------------------------------------


def _sweep(conn, settings, limit=5):
    from reeldex.web import recipe_translate
    recipe_translate._FAILED.clear()
    return recipe_translate.sweep(conn, settings, limit)


def _rows(conn):
    return conn.execute("SELECT entry_id, user_id, lang FROM recipe_translations").fetchall()


def test_sweep_translates_for_the_owner_and_the_default_view_shows_it(
        acct_client, acct_users, conn, settings, recipe, fake_services):
    set_lang(conn, acct_users["leon"]["id"], "de")
    fake_services.chat_json = GERMAN
    assert _sweep(conn, settings) == {"done": 1, "failed": 0}
    rows = _rows(conn)
    assert len(rows) == 1 and rows[0]["user_id"] == acct_users["leon"]["id"]
    assert rows[0]["lang"] == "de"
    n = len(fake_services.chat_calls)
    h = page(acct_client, recipe)
    assert "Cremiges Spinat-Hähnchen" in h and "Originaltext" in h
    assert "Creamy spinach chicken" in page(acct_client, recipe, "?tr=0")
    assert len(fake_services.chat_calls) == n  # GET: no model call
    assert _sweep(conn, settings) == {"done": 0, "failed": 0}  # cached now
    assert len(fake_services.chat_calls) == n


def test_sweep_skips_recipes_already_in_the_language(conn, settings, acct_users, recipe,
                                                     fake_services):
    # English owner, English recipe
    assert _sweep(conn, settings) == {"done": 0, "failed": 0}
    assert llm_calls(fake_services) == [] and _rows(conn) == []


def test_sweep_survives_errors_and_does_not_retry(conn, settings, acct_users, recipe,
                                                  monkeypatch, fake_services):
    from reeldex.llm import LLMError
    from reeldex.web import recipe_translate

    set_lang(conn, acct_users["leon"]["id"], "de")
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise LLMError("down")

    monkeypatch.setattr(recipe_translate, "chat", boom)
    recipe_translate._FAILED.clear()
    assert recipe_translate.sweep(conn, settings, 5) == {"done": 0, "failed": 1}
    assert recipe_translate.sweep(conn, settings, 5) == {"done": 0, "failed": 0}
    assert len(calls) == 1 and _rows(conn) == []
    fake_services.chat_json = {**GERMAN, "title": 7}  # a bad answer is skipped too
    monkeypatch.undo()
    recipe_translate._FAILED.clear()
    assert recipe_translate.sweep(conn, settings, 5) == {"done": 0, "failed": 1}


def test_sweep_uses_each_owners_language_and_never_crosses_users(
        conn, settings, acct_users, recipe, fake_services):
    set_lang(conn, acct_users["leon"]["id"], "en")  # Leon reads English: skipped
    eve = acct_users["eve"]["id"]
    set_lang(conn, eve, "de")
    other = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'recipe', 'eves', %s)", (other, eve, Jsonb(RECIPE)))
    conn.commit()
    fake_services.chat_json = GERMAN
    assert _sweep(conn, settings) == {"done": 1, "failed": 0}
    rows = _rows(conn)
    assert [(r["entry_id"], r["user_id"], r["lang"]) for r in rows] == [(other, eve, "de")]


def test_sweep_batch_limit(conn, settings, acct_users, recipe, fake_services):
    set_lang(conn, acct_users["leon"]["id"], "de")
    for i in range(3):
        conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                     "VALUES (%s, %s, 'recipe', %s, %s)",
                     (db.new_id(), acct_users["leon"]["id"], f"r{i}",
                      Jsonb({**RECIPE, "title": f"Chicken {i}"})))
    conn.commit()
    fake_services.chat_json = GERMAN
    assert _sweep(conn, settings, 2)["done"] == 2
    assert _sweep(conn, settings, 0) == {"done": 0, "failed": 0}
