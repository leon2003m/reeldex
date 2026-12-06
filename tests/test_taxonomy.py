"""Entry taxonomy: place kind/summary/highlights, recipes, dedup merge, extract prompt."""

import pytest
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex.knowledge import (
    EntryModel,
    extraction_json_schema,
    validate_entries,
)
from reeldex.stages.extract import system_prompt

pytestmark = pytest.mark.portable


def place_entry(title="Frau im Mond", **kw):
    base = entry("place", title, city="Zürich", country="Switzerland", kind="restaurant",
                 summary="A Swiss restaurant with an ice-stock lane.",
                 highlights=["Mini-Schnitzel", "truffle cheese fondue"])  # fmt: skip
    base.update(kw)
    return base


def test_place_payload_has_kind_summary_highlights():
    e = EntryModel.model_validate(place_entry())
    p = e.payload()
    assert p["kind"] == "restaurant" and p["summary"].startswith("A Swiss")
    assert p["highlights"] == ["Mini-Schnitzel", "truffle cheese fondue"]
    assert p["name"] == "Frau im Mond" and p["city"] == "Zürich"


def test_place_kind_is_clamped_and_highlights_are_lenient():
    e = EntryModel.model_validate(
        place_entry(kind="Gastropub", highlights=["a", " a ", "", 5, None, {"x": 1}, "b" * 500])
    )
    assert e.kind == "other"
    assert e.highlights[:2] == ["a", "5"] and len(e.highlights[2]) == 120 and len(e.highlights) == 3
    assert EntryModel.model_validate(place_entry(highlights="oops")).highlights == []
    assert EntryModel.model_validate(place_entry(kind="")).payload()["kind"] == "other"


def test_recipe_validation_and_payload():
    raw = entry("recipe", "Spaghetti Carbonara", servings=2, name="",
                ingredients=[{"item": "Spaghetti", "amount": "200 g"}, "Eier",
                             {"nope": 1}, {"item": "", "amount": "1"}],
                steps=["Pasta kochen", "Mischen"])  # fmt: skip
    e = EntryModel.model_validate(raw)
    p = e.payload()
    assert e.natural_name() == "Spaghetti Carbonara"
    assert p["servings"] == "2" and p["steps"] == ["Pasta kochen", "Mischen"]
    assert p["ingredients"] == [{"item": "Spaghetti", "amount": "200 g"},
                                {"item": "Eier", "amount": ""}]  # fmt: skip
    assert "name" not in p


def test_many_places_are_kept_and_bad_type_dropped():
    raw = [place_entry(f"Bar {i}") for i in range(10)] + [entry("gadget")]
    ok, dropped = validate_entries(raw, 25)
    assert len(ok) == 10 and dropped == 1


def test_schema_and_prompt_describe_new_types(settings):
    schema = extraction_json_schema()
    props = schema["properties"]["entries"]["items"]["properties"]
    assert "recipe" in props["type"]["enum"]
    assert {"kind", "highlights", "servings", "ingredients", "steps"} <= set(props)
    assert set(schema["properties"]["entries"]["items"]["required"]) >= set(props)
    prompt = system_prompt(settings, "abc")
    for needle in ("recipe", "highlights", "one separate", "AT this place", "on-screen"):
        assert needle in prompt
    assert settings.extract_max_entries >= 20


def test_upsert_merges_highlights_and_keeps_better_summary(conn, settings):
    a = make_source(conn, settings, key="aaaaaaaaaaa")
    b = make_source(conn, settings, key="bbbbbbbbbbb")
    extraction(conn, a, [place_entry(kind="other", summary="Short.", highlights=[])])
    run_stage(conn, settings, a, "upsert")
    extraction(conn, b, [place_entry(highlights=["truffle cheese fondue", "Eistockbahn"],
                                     summary="A much longer and better summary of the venue.")])
    run_stage(conn, settings, b, "upsert")
    rows = conn.execute("SELECT * FROM entries WHERE type = 'place'").fetchall()
    assert len(rows) == 1
    p = rows[0]["payload"]
    assert p["highlights"] == ["truffle cheese fondue", "Eistockbahn"]
    assert p["summary"].startswith("A much longer")
    assert p["kind"] == "restaurant"
    # re-running the same source is idempotent
    run_stage(conn, settings, b, "upsert")
    again = conn.execute("SELECT payload FROM entries WHERE type = 'place'").fetchone()
    assert again["payload"] == p


def test_upsert_merge_unions_existing_highlights(conn, settings):
    a = make_source(conn, settings, key="aaaaaaaaaaa")
    b = make_source(conn, settings, key="bbbbbbbbbbb")
    extraction(conn, a, [place_entry(highlights=["Mini-Schnitzel", "Fondue"])])
    run_stage(conn, settings, a, "upsert")
    extraction(conn, b, [place_entry(highlights=["mini-schnitzel", "Eistockbahn"])])
    run_stage(conn, settings, b, "upsert")
    p = conn.execute("SELECT payload FROM entries WHERE type = 'place'").fetchone()["payload"]
    assert p["highlights"] == ["Mini-Schnitzel", "Fondue", "Eistockbahn"]


def test_recipe_upsert_roundtrip(conn, settings):
    a = make_source(conn, settings)
    extraction(conn, a, [entry("recipe", "Pancakes", name="", ingredients=[
        {"item": "Mehl", "amount": "200 g"}], steps=["Mixen"])])  # fmt: skip
    run_stage(conn, settings, a, "upsert")
    row = conn.execute("SELECT * FROM entries WHERE type = 'recipe'").fetchone()
    assert row["payload"]["ingredients"][0]["item"] == "Mehl"
    assert row["embedding"] is not None
