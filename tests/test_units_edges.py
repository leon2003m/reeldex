"""Edge cases of recipe quantity parsing, scaling and servings (reeldex/units.py)."""

import pytest

from reeldex.units import parse_number, scale_servings, servings_count, transform


@pytest.mark.parametrize("s,want", [
    ("2", 2.0), ("2.5", 2.5), ("2,5", 2.5), ("3/4", 0.75), ("1 1/2", 1.5), ("½", 0.5),
    ("1½", 1.5), ("1 ½", 1.5), ("¾", 0.75), ("  4  ", 4.0), ("1,000", 1000.0),
    ("1,000.5", 1000.5), ("0", 0.0),
])
def test_parse_number_ok(s, want):
    assert parse_number(s) == pytest.approx(want)


@pytest.mark.parametrize("s", ["", "  ", "abc", "1/0", "1 1/0", "1//2", "x½", "1.2.3"])
def test_parse_number_none_for_garbage(s):
    assert parse_number(s) is None


@pytest.mark.parametrize("text,want", [
    ("2 servings", 2), ("Serves 4", 4), ("4-6 portions", 4), ("makes 12 cookies", 12),
    ("0 servings", None), ("1000 servings", None), ("a few", None), ("", None), (None, None),
    ("999", 999),
])
def test_servings_count(text, want):
    assert servings_count(text) == want


@pytest.mark.parametrize("text,factor,want", [
    ("2 servings", 2.0, "4 servings"),
    ("4 servings", 0.5, "2 servings"),
    ("2 servings", 1.0, "2 servings"),
    ("a few servings", 3.0, "a few servings"),
    ("", 2.0, ""),
    (None, 2.0, ""),
])
def test_scale_servings(text, factor, want):
    assert scale_servings(text, factor) == want


def test_transform_is_identity_without_work():
    assert transform("1 cup flour") == "1 cup flour"
    assert transform("") == ""
    assert transform(None) == ""
    assert transform("no numbers at all", factor=3.0) == "no numbers at all"
    assert transform("1 cup flour", metric=False, factor=1.0) == "1 cup flour"


def test_scaling_multiplies_amounts_but_not_temperatures_or_lengths():
    s = "2 cups flour, bake at 350°F in a 9 inch pan"
    out = transform(s, factor=2.0)
    assert out.startswith("4 cups flour")
    assert "350°F" in out
    assert "9 inch" in out


def test_scale_bare_controls_unitless_counts():
    assert transform("3 cloves garlic", factor=2.0) == "6 cloves garlic"
    assert transform("3 cloves garlic", factor=2.0, scale_bare=False) == "3 cloves garlic"


def test_parenthetical_numbers_are_not_scaled():
    out = transform("Stir in the sauce (about 3 minutes later)", factor=4.0)
    assert "3 minutes" in out


def test_scaling_a_spoon_carries_its_metric_twin():
    out = transform("1 tbsp (15 ml) oil", factor=2.0)
    assert out.startswith("2 tbsp (30 ml)")


def test_metric_and_scaling_combine():
    assert transform("1 lb flour", metric=True, factor=2.0).startswith("910 g")


def test_fractions_are_rendered_as_kitchen_fractions():
    assert transform("1 tsp salt", factor=0.5) == "½ tsp salt"
    assert transform("1 tsp salt", factor=1.5) == "1 ½ tsp salt"
    assert transform("1 tsp salt", factor=0.25) == "¼ tsp salt"


def test_german_decimal_comma_in_scaled_metric():
    assert transform("1 gallon", metric=True, lang="de") == "3,8 l"
    assert transform("1 lb", metric=True, factor=1.5, lang="de") == "680 g"


def test_range_with_to_keeps_word_style():
    assert transform("2 to 3 cups", metric=True) == "470 to 710 ml"


def test_degrees_spelled_out_and_celsius_input_untouched():
    assert transform("350 degrees F", metric=True) == "175°C"
    assert transform("180°C", metric=True) == "180°C"
    assert transform("450 g", metric=True) == "450 g"


def test_large_values_switch_to_kg_and_litres():
    assert transform("5 lb", metric=True) == "2.25 kg"
    assert transform("2 gallons", metric=True) == "7.55 l"


def test_garbage_never_raises():
    for s in ["∞ cups", "1/0 cup", "9" * 400 + " lb", "1 cup (", "()", "½½ cup"]:
        assert isinstance(transform(s, metric=True, factor=2.0), str)
