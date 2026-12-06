"""Ideas and recipes that only restate a place of the same extraction are dropped."""

import pytest

from reeldex.config import Settings
from reeldex.knowledge import EntryModel
from reeldex.stages import extract
from reeldex.stages.extract import drop_place_facets

pytestmark = pytest.mark.portable


def mk(type_, title, **kw):
    base = {"type": type_, "title": title, "summary": "x", "confidence": 0.8}
    base.update(kw)
    return EntryModel(**base)


def place(name, **kw):
    return mk("place", name, name=name, **kw)


def recipe(title, amounts=()):
    ings = [{"item": f"item{i}", "amount": a} for i, a in enumerate(amounts or ("",))]
    return mk("recipe", title, ingredients=ings)


def titles(entries):
    return [e.title for e in entries]


def test_idea_facet_dropped():
    out = drop_place_facets([place("Zorbas Taverna"), mk("idea", "Lamb special at Zorbas Taverna")])
    assert titles(out) == ["Zorbas Taverna"]


def test_recipe_facet_without_amounts_dropped():
    out = drop_place_facets([place("Zorbas Taverna"), recipe("Zorbas Taverna lamb special")])
    assert titles(out) == ["Zorbas Taverna"]


def test_recipe_facet_with_amounts_kept():
    out = drop_place_facets([place("Zorbas Taverna"),
                             recipe("Zorbas Taverna lamb special", ["200 g", ""])])
    assert len(out) == 2


def test_unrelated_entries_kept():
    ents = [place("Zorbas Taverna"), mk("idea", "Salt your pasta water"), recipe("Plain bread")]
    assert drop_place_facets(ents) == ents


def test_no_place_changes_nothing():
    ents = [mk("idea", "Lamb special at Zorbas Taverna"), recipe("Zorbas Taverna lamb special")]
    assert drop_place_facets(ents) == ents


def test_tool_untouched():
    ents = [place("Zorbas Taverna"), mk("tool", "Zorbas Taverna app")]
    assert drop_place_facets(ents) == ents


def test_timing_moves_only_when_place_has_none():
    idea = mk("idea", "Lamb special at Zorbas Taverna", when="every December")
    p = place("Zorbas Taverna")
    drop_place_facets([p, idea])
    assert p.when == "every December"

    p2 = place("Zorbas Taverna", when="weekends")
    drop_place_facets([p2, idea])
    assert p2.when == "weekends"


def test_dates_move_to_place():
    d = [{"start_day": 1, "start_month": 12, "end_day": 5, "end_month": 12}]
    rec = mk("recipe", "Zorbas Taverna lamb special", dates=d)
    p = place("Zorbas Taverna")
    out = drop_place_facets([p, rec])
    assert len(out) == 1 and len(p.dates) == 1


def test_partial_name_match_is_not_a_facet():
    ents = [place("Zorbas Taverna"), mk("idea", "Taverna etiquette tips")]
    assert drop_place_facets(ents) == ents


def test_whole_words_only():
    ents = [place("Rosa Bar"), mk("idea", "Rosaceae gardening and barrels")]
    assert drop_place_facets(ents) == ents


def test_umlauts_and_punctuation():
    out = drop_place_facets([place("Café Müller-Höfe"),
                             mk("idea", "Törtchen im CAFÉ MÜLLER, HÖFE!")])
    assert titles(out) == ["Café Müller-Höfe"]


def test_empty_name_ignored():
    ents = [mk("place", "Ab", name=""), mk("idea", "Anything at all")]
    assert drop_place_facets(ents) == ents


def test_prompt_has_no_removed_real_names():
    text = extract._system_prompt(Settings())
    for gone in ("MARIENPLATZ", "CHINESISCHER", "Weihnachtsmärkte", "Schnitzel", "fondue", "/ltt"):
        assert gone not in text


def test_generic_named_place_does_not_swallow_tip():
    tip = mk("idea", "Christmas market: go on a weekday to avoid crowds")
    ents = [place("Christmas Market"), tip]
    assert drop_place_facets(ents) == ents
