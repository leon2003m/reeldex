"""Drinks card versus food menu, and menus shipped as data inside the page (made-up data only)."""

import json

import pytest
from test_homepage import HERE, MENU_TEXT, PLACE, FakeWeb, pg

from reeldex import autophoto, embedded, homepage
from reeldex.datecheck import Page
from reeldex.web.menu_parse import parse_menu

pytestmark = pytest.mark.portable

BASE = "https://trattoria-rossa.de"
DRINKS_TEXT = ("Weine\nRiesling 0,2 l 6,50 €\nGrauburgunder 0,2 l 7,00 €\nBier\n"
               "Helles 0,5 l 4,80 €\nWeizen 0,5 l 4,90 €\nCocktails\nAperol Spritz 8,50 €\n"
               "Mojito 9,50 €\n")


@pytest.fixture
def s(settings, monkeypatch):
    settings.search_url = "http://search.test"
    settings.homepage_agent = False
    monkeypatch.setattr(autophoto, "osm_pois", lambda *a, **k: [])
    return settings


@pytest.fixture
def pages(monkeypatch):
    book: dict[str, Page | None] = {}
    monkeypatch.setattr(homepage, "load_page", lambda s, url: book.get(url))
    return book


def _find(s, web):
    return homepage.find(web, s, PLACE, HERE, [], homepage=BASE + "/")


def _drinks_pdf(monkeypatch):
    monkeypatch.setattr(homepage, "pdf_text", lambda data, cap, ocr=None, **k: DRINKS_TEXT)


# ---- drinks card versus food menu -----------------------------------------------------------


def test_food_page_wins_over_a_drinks_pdf_found_first(s, pages, monkeypatch):
    pages[BASE + "/"] = pg("Trattoria Rossa", "Klenzestraße 51", [
        ("Getränke (PDF)", BASE + "/files/drinks.pdf"), ("Speisekarte", BASE + "/speisekarte")])
    pages[BASE + "/speisekarte"] = pg("Speisekarte", MENU_TEXT)
    _drinks_pdf(monkeypatch)
    res = _find(s, FakeWeb(s, files={BASE + "/files/drinks.pdf": b"%PDF-1.4 x"}))
    assert res.menu.kind == "html" and "Carpaccio" in res.menu.text and not res.menu.drinks


def test_drinks_pdf_with_a_menu_label_still_loses_to_food(s, pages, monkeypatch):
    pages[BASE + "/"] = pg("Trattoria Rossa", "Klenzestraße 51", [
        ("Speisekarte", BASE + "/files/karte.pdf"), ("Unser Essen", BASE + "/essen")])
    pages[BASE + "/essen"] = pg("Essen", MENU_TEXT)
    _drinks_pdf(monkeypatch)  # the label lies, the text says drinks
    res = _find(s, FakeWeb(s, files={BASE + "/files/karte.pdf": b"%PDF-1.4 x"}))
    assert "Carpaccio" in res.menu.text


def test_drinks_card_is_the_fallback_when_there_is_no_food_menu(s, pages, monkeypatch):
    pages[BASE + "/"] = pg("Trattoria Rossa", "Klenzestraße 51", [
        ("Getränkekarte", BASE + "/files/drinks.pdf")])
    _drinks_pdf(monkeypatch)
    res = _find(s, FakeWeb(s, files={BASE + "/files/drinks.pdf": b"%PDF-1.4 x"}))
    assert res.menu.kind == "pdf" and res.menu.drinks


def test_drinks_search_stays_within_the_page_budget(s, pages, monkeypatch):
    s.menu_max_pages = 2
    pages[BASE + "/"] = pg("Trattoria Rossa", "Klenzestraße 51", [
        (f"Getränke {i}", f"{BASE}/files/d{i}.pdf") for i in range(5)])
    _drinks_pdf(monkeypatch)
    web = FakeWeb(s, files={f"{BASE}/files/d{i}.pdf": b"%PDF-1.4 x" for i in range(5)})
    res = _find(s, web)
    assert res.menu.drinks and len(web.got) == 2


def test_drinks_only_judges_text_first_and_label_as_a_fallback():
    assert homepage.drinks_only(DRINKS_TEXT)
    assert not homepage.drinks_only(MENU_TEXT)
    assert not homepage.drinks_only(MENU_TEXT + DRINKS_TEXT)  # a full card
    assert homepage.drinks_only("", "Getränkekarte", "https://x.de/a.pdf")  # a scan: label only
    assert not homepage.drinks_only("", "Speisen und Getränke", "https://x.de/a.pdf")
    assert not homepage.drinks_only("", "Karte", "https://x.de/karte.pdf")
    assert not homepage.drinks_only(MENU_TEXT, "Bar", "https://x.de/bar")  # text beats label


# ---- menus shipped as data inside the page --------------------------------------------------


def ld(obj, kind="application/ld+json"):
    return f'<script type="{kind}">{json.dumps(obj)}</script>'


JSONLD_MENU = {
    "@context": "https://schema.org", "@type": "Restaurant", "name": "Trattoria Rossa",
    "hasMenu": {"@type": "Menu", "hasMenuSection": [
        {"@type": "MenuSection", "name": "Vorspeisen", "hasMenuItem": [
            {"@type": "MenuItem", "name": "Bruschetta", "description": "mit Tomaten",
             "offers": {"@type": "Offer", "price": "7.50", "priceCurrency": "EUR"}},
            {"@type": "MenuItem", "name": "Carpaccio",
             "offers": {"price": 12.9, "priceCurrency": "EUR"}}]},
        {"@type": "MenuSection", "name": "Pizza", "hasMenuItem": [
            {"@type": "MenuItem", "name": "Margherita", "offers": [{"price": 9.5}]},
            {"@type": "MenuItem", "name": "Salami", "offers": {"price": "10,50"}}]}]}}


def test_jsonld_menu_becomes_menu_lines():
    text = embedded.menu_text(embedded.blocks(f"<html>{ld(JSONLD_MENU)}</html>"))
    assert "Vorspeisen\n" in text and "Bruschetta, mit Tomaten … 7,50 €" in text
    assert "Margherita … 9,50" in text
    assert homepage.looks_like_menu(text, False)
    names = [r["name"] for r in parse_menu(text)]
    assert names[0].startswith("Bruschetta") and names[1] == "Carpaccio"


def test_menu_page_without_text_is_read_from_jsonld(s, pages):
    pages[BASE + "/"] = pg("Trattoria Rossa", "Klenzestraße 51", [
        ("Speisekarte", BASE + "/speisekarte")])
    page = pg("Speisekarte", "Lädt …")
    page.data = [json.dumps(JSONLD_MENU)]
    pages[BASE + "/speisekarte"] = page
    res = _find(s, FakeWeb(s))
    assert res.menu.kind == "html" and "Carpaccio … 12,90 €" in res.menu.text


def test_embedded_json_state_is_read_by_the_generic_walk():
    state = {"props": {"pageProps": {"menu": {"categories": [
        {"title": "Burger", "items": [{"name": "Classic Burger", "price": 11.9},
                                      {"name": "Veggie Burger", "price": "12,50"},
                                      {"name": "Fritten", "price": 4.5}]}]}}}}
    html = (f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(state)}</script>'
            + ld({"a": [{"name": "Nur Name"}]}, "application/json"))
    text = embedded.menu_text(embedded.blocks(html))
    assert "Classic Burger … 11,90" in text and "Fritten … 4,50" in text
    assert "Nur Name" not in text


def test_hasmenu_url_is_offered_as_a_link():
    blk = [json.dumps({"@type": "Restaurant", "hasMenu": "/karte"})]
    assert embedded.menu_urls(blk, "https://x.de/") == ["https://x.de/karte"]
    blk = [json.dumps({"hasMenu": [{"url": "javascript:alert(1)"}, {"url": "https://x.de/m"}]})]
    assert embedded.menu_urls(blk, "https://x.de/") == ["https://x.de/m"]


def test_malformed_or_huge_embedded_json_is_ignored():
    assert embedded.menu_text(["{not json", "[" * 100_000, "null", "[1,2,3]"]) == ""
    assert embedded.menu_text(["[" * 5000 + "]" * 5000]) == ""
    huge = '{"a": "' + "x" * (embedded.MAX_BLOCK_CHARS + 10) + '"}'
    assert embedded.blocks(f'<script type="application/json">{huge}</script>') == []
    assert embedded.menu_text([huge]) == ""
    odd = [{"name": "Gratis", "price": 0}, {"name": "Cents", "price": 950},
           {"name": "X", "price": 5}]
    assert embedded.menu_text([json.dumps(odd)]) == ""


def test_embedded_caps_are_respected():
    items = [{"name": f"Gericht {i}", "price": 5 + i % 7} for i in range(2000)]
    text = embedded.menu_text([json.dumps(items)])
    assert len([ln for ln in text.split("\n") if "…" in ln]) <= embedded.MAX_ITEMS
    many = "".join(ld({"x": i}) for i in range(40))
    assert len(embedded.blocks(many)) == embedded.MAX_SCRIPTS


def test_recipe_and_shop_json_never_become_a_menu():
    recipe = {"@type": "Recipe", "name": "Reis",
              "recipeIngredient": [{"name": "Rice", "amount": 2}, {"name": "Eggs", "amount": 3}],
              "ingredients": [{"name": "Milk", "amount": 1}]}
    state = {"props": {"items": [{"name": "Rice", "amount": 2}, {"name": "Eggs", "cost": 3},
                                 {"name": "Milk", "amount": 1}]}}
    assert embedded.menu_text([json.dumps(recipe), json.dumps(state)]) == ""
    # the same keys inside a menu context still count
    menu = {"menu": {"items": [{"name": "Pasta", "amount": "9,50"}]}}
    assert "Pasta … 9,50" in embedded.menu_text([json.dumps(menu)])
