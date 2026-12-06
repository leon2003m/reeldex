import pytest

from reeldex.web import present
from reeldex.web.present import clean_title, dedupe_highlights

pytestmark = pytest.mark.portable


@pytest.mark.parametrize("raw,text,ad", [
    ("Anzeige | American Breakfast wie im Diner", "American Breakfast wie im Diner", True),
    ("Werbung: Neue Schuhe  \U0001f45f  jetzt", "Neue Schuhe \U0001f45f jetzt", True),
    ("#ad Best bar in town", "Best bar in town", True),
    ("#Anzeige   Foo", "Foo", True),
    ("Sponsored | Foo", "Foo", True),
    ("Advice for bars", "Advice for bars", False),
    ("#advice for bars", "#advice for bars", False),
    ("Anzeigenpreis steigt", "Anzeigenpreis steigt", False),
    ("  lots   of\n space ", "lots of space", False),
])  # fmt: skip
def test_clean_title(raw, text, ad):
    c = clean_title(raw, "someone")
    assert c["text"] == text and c["ad"] is ad and c["generic"] is False


def test_clean_title_video_by_falls_back_to_author():
    c = clean_title("Video by itstundeanthony", "Tunde Alao")
    assert c == {"text": "Tunde Alao", "ad": False, "raw": "Video by itstundeanthony",
                 "generic": True}  # fmt: skip
    c = clean_title("Video by aliengineerss", None)
    assert c["text"] == "aliengineerss" and c["generic"]
    assert clean_title("", "x")["text"] == "x"
    assert clean_title(None, None)["text"] == "(untitled)"
    c = clean_title("Anzeige | Video by foo", "Foo")  # label first, then the fallback
    assert c["text"] == "Foo" and c["ad"] and c["generic"]


@pytest.mark.parametrize("items,expected", [
    (["Coffias (Coffee)", "Coffee"], ["Coffee"]),
    (["Kicker (foosball)", "Kicker"], ["Kicker (foosball)"]),
    (["Kicker", "Kicker (foosball)"], ["Kicker (foosball)"]),
    (["Beer", "Augustiner Helles Beer", "Pizza"], ["Augustiner Helles Beer", "Pizza"]),
    (["Coffee", "coffee", "COFFEE"], ["Coffee"]),
    (["Bar", "Barbecue"], ["Bar", "Barbecue"]),  # whole words only
    (["Shrimp & Grits", "Bloody Mary"], ["Shrimp & Grits", "Bloody Mary"]),
    ([], []),
    (["", "  ", "Tea"], ["Tea"]),
])  # fmt: skip
def test_dedupe_highlights(items, expected):
    assert dedupe_highlights(items) == expected


def test_labels_and_meta():
    place = {"type": "place", "payload": {"kind": "restaurant", "address": "Heßstraße 74",
                                          "city": "Munich"}}  # fmt: skip
    assert present.entry_meta(place) == "Restaurant · Heßstraße 74"
    city_only = {"type": "place", "payload": {"kind": "bar", "city": "Munich"}}
    assert present.entry_meta(city_only) == "Bar · Munich"
    tool = {"type": "tool", "payload": {"category": "AI technique"}}
    assert present.entry_meta(tool) == "AI technique"
    assert present.entry_type_line(place) == "Place · Restaurant"
    assert present.initial("/brag") == "/" and present.initial("") == "?"
    assert present.category_label("bar", "place") == "Bars"
    assert present.category_label("software", "tool") == "Software"
    assert present.qurl("/x", a="1", b="", c=None, d="a b") == "/x?a=1&d=a+b"
    assert present.qurl("", t="p") == "?t=p"
