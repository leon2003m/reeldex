"""Unit conversion and scaling of recipe quantities (reeldex/units.py): pure functions."""

import pytest

from reeldex.units import scale_servings, servings_count, transform


def metric(s, lang="en", **kw):
    return transform(s, metric=True, lang=lang, **kw)


@pytest.mark.parametrize("amount,want", [
    ("1 lb (450 g)", "450 g"),  # the parenthetical metric value wins, no second conversion
    ("1 tbsp (15 ml)", "1 tbsp (15 ml)"),  # spoons stay spoons
    ("1 tbsp", "1 tbsp"),
    ("1 cup (120 g)", "120 g"),  # cups of solids: the grams the recipe gives
    ("½ cup (50 g)", "50 g"),
    ("2 cups (60 g)", "60 g"),
    ("3 cloves", "3 cloves"),
    ("", ""),
    ("optional", "optional"),
    ("1 lb", "450 g"),
    ("1 cup", "240 ml"),  # no density guessing: ml
    ("8 fl oz", "240 ml"),
    ("2 oz", "55 g"),
    ("1 1/2 cups", "350 ml"),
    ("1½ cups", "350 ml"),
    ("2-3 cups", "470–710 ml"),
    ("2–3 lb", "910 g–1.35 kg"),
    ("1 gallon", "3.8 l"),
    ("2 inches", "5 cm"),
    ("450 g (1 lb)", "450 g"),
    ("1,000 g", "1,000 g"),
])
def test_amounts_to_metric(amount, want):
    assert metric(amount) == want


def test_rounding_is_sensible():
    assert metric("16 oz") == "450 g"  # 453.6
    assert metric("1 cup") == "240 ml"  # 236.6
    assert metric("350°F") == "175°C"
    assert metric("375°F") == "190°C"
    assert metric("400 °F") == "205°C"


def test_german_spoons_and_decimal_comma():
    assert metric("1 tbsp", "de") == "1 EL"
    assert metric("1½ tsp", "de") == "1 ½ TL"
    assert metric("1 tbsp (15 ml)", "de") == "1 EL (15 ml)"
    assert metric("1 gallon", "de") == "3,8 l"
    assert metric("1 tbsp", "en") == "1 tbsp"


def test_steps_fahrenheit_inches_and_untouched_text():
    s = "Heat olive oil and butter in a large pan over medium-high (375°F / 190°C)."
    assert metric(s, scale_bare=False) == (
        "Heat olive oil and butter in a large pan over medium-high (190°C).")
    assert metric("Bake at 350°F for 20 minutes.", scale_bare=False) == \
        "Bake at 175°C for 20 minutes."
    assert metric("Cut into 1/2 inch cubes.", scale_bare=False) == "Cut into 1.5 cm cubes."
    keep = "...cook until golden (5–6 minutes)..."
    assert metric(keep, scale_bare=False) == keep
    assert metric("Bake at 180°C for 20 minutes.") == "Bake at 180°C for 20 minutes."


@pytest.mark.parametrize("junk", ["", "   ", "½½", "1//2 cups", "9" * 400 + " lb", "°F", "1/0 cup",
                                  "(((", "lb lb 1", "\x00‮ 3 oz", "a–b to c"])
def test_garbage_never_crashes(junk):
    assert isinstance(metric(junk), str)
    assert isinstance(transform(junk, factor=3.0), str)
    for bad in (None, 5, ["x"]):
        assert isinstance(transform(bad, metric=True), str)


@pytest.mark.parametrize("junk", ["", "optional", "to taste", "foo bar", "a handful"])
def test_unknown_text_is_unchanged(junk):
    assert metric(junk) == junk
    assert transform(junk, factor=2.0) == junk


def test_scaling_counts_fractions_ranges():
    assert transform("3 cloves", factor=2.0) == "6 cloves"
    assert transform("1 cup", factor=0.5) == "½ cup"
    assert transform("1 1/2 cups", factor=2.0) == "3 cups"
    assert transform("½ cup", factor=3.0) == "1 ½ cups"
    assert transform("2-3 cloves", factor=2.0) == "4–6 cloves"
    assert transform("1 tbsp", factor=0.5) == "½ tbsp"
    assert transform("optional", factor=3.0) == "optional"
    assert transform("", factor=3.0) == ""
    assert transform("salt", factor=3.0) == "salt"
    assert transform("1 lb (450 g)", factor=2.0) == "2 lb (900 g)"


def test_scaling_with_metric_and_never_scales_temperatures():
    assert metric("1 lb (450 g)", factor=2.0) == "900 g"
    assert metric("1 tbsp (15 ml)", factor=2.0) == "2 tbsp (30 ml)"
    assert transform("375°F", factor=2.0) == "375°F"
    assert transform("1 cup (240 ml)", factor=1.0) == "1 cup (240 ml)"


def test_servings():
    assert servings_count("2 servings") == 2
    assert servings_count("Serves 4-6") == 4
    assert servings_count("a few") is None
    assert servings_count("0 servings") is None
    assert scale_servings("2 servings", 2.0) == "4 servings"
    assert scale_servings("2 servings", 1.5) == "3 servings"
    assert scale_servings("a few", 2.0) == "a few"
    assert scale_servings("", 2.0) == ""
