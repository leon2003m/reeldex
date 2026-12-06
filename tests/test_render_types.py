"""Vault rendering of the richer place entries and of recipes."""

import pytest
from test_knowledge_stages import entry, extraction, make_source, run_stage

pytestmark = pytest.mark.portable


def render(conn, settings, entries):
    src = make_source(conn, settings)
    extraction(conn, src, entries)
    run_stage(conn, settings, src, "upsert")
    run_stage(conn, settings, src, "geocode")  # sets maps_url
    run_stage(conn, settings, src, "render")
    return src


def test_place_note_has_kind_summary_highlights_and_maps_link(conn, settings):
    render(conn, settings, [entry(
        "place", "Frau im Mond", city="Zürich", country="Switzerland", kind="restaurant",
        address="Langstrasse 1", summary="A Swiss restaurant with an ice-stock lane.",
        highlights=["Mini-Schnitzel", "truffle cheese fondue"])])  # fmt: skip
    text = (settings.vault_dir / "places" / "frau-im-mond.md").read_text()
    assert 'kind: "restaurant"' in text
    assert "A Swiss restaurant with an ice-stock lane." in text
    assert "**Kind:** restaurant" in text
    assert "## Highlights\n\n- Mini-Schnitzel\n- truffle cheese fondue" in text
    assert "[map](https://www.google.com/maps/search/?api=1&query=Frau+im+Mond" in text
    source_note = next((settings.vault_dir / "sources").glob("*.md")).read_text()
    assert "Highlights: Mini-Schnitzel, truffle cheese fondue" in source_note


def test_recipe_note_has_ingredients_and_steps(conn, settings):
    render(conn, settings, [entry(
        "recipe", "Spaghetti Carbonara", name="", servings="2", summary="Classic.",
        ingredients=[{"item": "Spaghetti", "amount": "200 g"}, {"item": "Eier", "amount": ""}],
        steps=["Pasta kochen", "Mit Ei mischen"])])  # fmt: skip
    text = (settings.vault_dir / "recipes" / "spaghetti-carbonara.md").read_text()
    assert "**Servings:** 2" in text
    assert "## Ingredients\n\n- 200 g Spaghetti\n- Eier" in text
    assert "## Steps\n\n1. Pasta kochen\n2. Mit Ei mischen" in text
    assert "type: recipe" in text and "tags: [reeldex, recipe]" in text


def test_html_in_transcript_quotes_and_captions_is_escaped(conn, settings):
    tracker = '<img src="https://tracker.example/p.png">'
    render(conn, settings, [entry(
        "tool", "ripgrep", summary=tracker,
        evidence=[{"t_start": 12.0, "t_end": 20.0, "frame_index": None, "quote": tracker}])])
    for path in settings.vault_dir.rglob("*.md"):
        assert "<img" not in path.read_text()
    assert "&lt;img" in next((settings.vault_dir / "sources").glob("*.md")).read_text()
