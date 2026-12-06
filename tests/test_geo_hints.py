"""Place accuracy: venue hints in a name, markets named after their site, list neighbours must not
leak their venues into an entry, districts and shops are not sites (Photon, SearXNG, LLM faked)."""

import json

import pytest
from test_geo_resolve import (  # noqa: F401 - fixtures
    geocoded,
    gs,
    make_place,
    mk,
    net,
    says,
)
from test_geocode import feat
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import geocode, site
from reeldex.db import new_id

pytestmark = pytest.mark.portable

HARRAS = (48.1170, 11.5396)
KALTENBERG = (48.1317, 10.9938)  # about 43 km west of Munich
PAYLOAD = {"city": "Munich", "country": "Germany"}


def square(name, lat, lon, **kw):
    return mk(name, lat, lon, type="locality", osm_key="place", osm_value="square", **kw)


def district(name, lat, lon, **kw):
    return mk(name, lat, lon, type="district", osm_key="boundary", osm_value="administrative", **kw)


def make_list(conn, settings, lines, names):
    """One source whose OCR is `lines` and one place entry per name (like a list video)."""
    src = make_source(conn, settings)
    extraction(conn, src, [entry("place", title=n, name=n, city="Munich", country="Germany",
                                 kind="other", summary="A market.") for n in names])
    run_stage(conn, settings, src, "upsert")
    conn.execute("INSERT INTO ocr_texts (id, user_id, source_id, text) VALUES (%s, %s, %s, %s)",
                 (new_id(), src["user_id"], src["id"], "\n".join(lines)))
    conn.commit()
    rows = conn.execute("SELECT id, payload FROM entries WHERE type = 'place'").fetchall()
    return src, {r["payload"]["name"]: r for r in rows}


LIST = ["NEUHAUSER WEIHNACHTSMARKT (ROTKREUZPLATZ)", "20.11.-23.12.", "BLUTENBURGER WEIHNACHT",
        "03.12.-06.12.", "MÄRCHENBAZAR (OLYMPIAPARK)", "26.11.-28.12.", "MOOSACHER HÜTTENZAUBER",
        "16.11.-22.12.", "WINTERWORLD (MOTORWORLD)", "07.11.-20.12."]
NAMES = ["Neuhauser Weihnachtsmarkt (Rotkreuzplatz)", "Blutenburger Weihnacht",
         "Märchenbazar (Olympiapark)", "Moosacher Hüttenzauber", "Winterworld (Motorworld)"]


# ---------------------------------------------------------------------------- name hints


def test_name_hints_parenthesis_and_market_words():
    h = geocode.name_hints
    assert h("Sendlinger Bergweihnacht (Harras)", "Munich") == [("Harras", False)]
    assert h("Schloss Kaltenberg Weihnachtsmarkt", "Munich") == [("Schloss Kaltenberg", True)]
    assert h("Weihnachts- und Wintermarkt Flughafen München", "Munich") == [
        ("Flughafen München", True)]
    assert h("Winterrausch (Gans Woanders)") == [("Gans Woanders", False)]
    assert h("Pink Christmas", "Munich") == []  # an event's own name is not a market word
    assert h("Weihnachtsmarkt", "Munich") == []  # nothing left of the name
    assert h("Foo (20.11.-23.12.)") == [] and h("Foo (2026)") == []  # a date is no venue
    assert h("Christkindlmarkt München", "München") == []  # the city is not a venue


def test_a_named_square_is_a_place_a_district_is_not():
    assert not geocode.is_area(square("Harras", 1, 1)["properties"])
    assert geocode.is_area(district("Haidhausen", 1, 1)["properties"])


def test_parenthesis_venue_is_found_without_the_model(conn, gs, net, fake_services):  # noqa: F811
    net.places["Harras"] = [square("Harras", *HARRAS),
                            mk("Am Harras", 48.1166, 11.5391, type="street", osm_key="highway")]
    fake_services.chat_json = {"site": "", "reason": "unclear"}
    row, src = make_place(conn, gs, "Sendlinger Bergweihnacht (Harras)")
    e = geocoded(conn, gs, src)
    assert e["geo_confidence"] == "exact" and e["geo_source"] == "site"
    assert (e["lat"], e["lon"]) == pytest.approx(HARRAS) and "Harras" in e["geo_label"]


def test_market_named_after_its_site_is_found_without_the_model(conn, gs, net, fake_services):  # noqa: F811
    net.places["Marienplatz"] = [mk("Marienplatz", 48.13714, 11.5754)]
    fake_services.chat_json = {"site": "", "reason": "unclear"}
    row, src = make_place(conn, gs, "Marienplatz Christkindlmarkt")
    e = geocoded(conn, gs, src)
    assert e["geo_confidence"] == "exact" and e["lat"] == pytest.approx(48.13714)


def test_a_shop_with_the_themes_name_is_not_the_site(conn, gs, net, fake_services):  # noqa: F811
    net.places["Harry Potter"] = [mk("Harry Potter", 48.1392, 11.5656, osm_key="shop")]
    fake_services.chat_json = {"site": "", "reason": "unclear"}
    row, src = make_place(conn, gs, "Harry Potter Weihnachtsmarkt")
    e = geocoded(conn, gs, src)
    assert e["geo_confidence"] == "city"


def test_a_district_is_not_a_site_even_when_a_place_contains_its_name(gs, net):  # noqa: F811
    net.places["Bogenhausen"] = [
        district("Bogenhausen", 48.1585, 11.6367),
        mk("München Klinik Bogenhausen", 48.1552, 11.6247, osm_key="amenity")]
    payload = {"name": "Haidhauser Weihnachtsmarkt", **PAYLOAD}
    assert site._verify(gs, payload, "Bogenhausen") is None


# ---------------------------------------------------- venue outside the stated city (region)


def test_castle_outside_the_stated_city_is_found_and_the_city_corrected(
        conn, gs, net, fake_services):  # noqa: F811
    net.places["Schloss Kaltenberg"] = [
        feat("Arena Schloss Kaltenberg", 48.1306, 10.9936, city="Geltendorf"),
        feat("Schloss Kaltenberg", *KALTENBERG, city="Geltendorf")]
    fake_services.chat_json = {"site": "", "reason": "unclear"}
    row, src = make_place(conn, gs, "Schloss Kaltenberg Weihnachtsmarkt")
    e = geocoded(conn, gs, src)
    assert e["geo_confidence"] == "exact" and e["geo_source"] == "site"
    assert (e["lat"], e["lon"]) == pytest.approx(KALTENBERG)
    assert e["payload"]["city"] == "Geltendorf"  # the extraction's "Munich" was the heading
    assert e["geo_query"] == geocode.query_signature(e["payload"])


def test_region_limit_ambiguity_and_names_not_in_the_entry(gs, net):  # noqa: F811
    payload = {"name": "Schloss Kaltenberg Weihnachtsmarkt", **PAYLOAD}
    net.places["Schloss Kaltenberg"] = [feat("Schloss Kaltenberg", 48.13, 10.2, city="Fernort")]
    assert site._verify(gs, payload, "Schloss Kaltenberg") is None  # 100 km away
    net.places["Schloss Kaltenberg"] = [
        feat("Schloss Kaltenberg", *KALTENBERG, city="Geltendorf"),
        feat("Schloss Kaltenberg", 48.30, 11.2, city="Anderswo")]
    assert site._verify(gs, payload, "Schloss Kaltenberg") is None  # two places of that name
    net.places["Schloss Kaltenberg"] = [feat("Schloss Kaltenberg", *KALTENBERG, city="Geltendorf")]
    other = {"name": "Winterzauber", **PAYLOAD}  # the model's guess, not the entry's own words
    assert site._verify(gs, other, "Schloss Kaltenberg") is None
    assert site._verify(gs, payload, "Schloss Kaltenberg")["confidence"] == "exact"


# ------------------------------------------------------------------ list neighbours (C)


def test_list_entry_context_is_its_own_line_not_the_neighbours_venues(conn, gs):  # noqa: F811
    src, rows = make_list(conn, gs, LIST, NAMES)
    bl = rows["Blutenburger Weihnacht"]
    ctx = site.gather_context(conn, bl["id"], bl["payload"])
    assert "BLUTENBURGER WEIHNACHT" in ctx["ocr"] and "03.12.-06.12." in ctx["ocr"]
    assert "ROTKREUZPLATZ" not in ctx["ocr"] and "OLYMPIAPARK" not in ctx["ocr"]
    assert len(ctx["siblings"]) == 4
    # "Weihnacht" is in every line: it must not pull the whole list in
    mo = rows["Moosacher Hüttenzauber"]
    ctx = site.gather_context(conn, mo["id"], mo["payload"])
    assert "16.11.-22.12." in ctx["ocr"] and "MOTORWORLD" not in ctx["ocr"]  # kept date too


def test_a_neighbours_venue_is_never_the_answer(conn, gs, net, fake_services):  # noqa: F811
    """The model names the venue of the line above; Photon knows it. It is refused."""
    net.places["Rotkreuzplatz"] = [mk("Rotkreuzplatz", 48.1540, 11.5330)]
    says(fake_services, "Rotkreuzplatz")
    src, rows = make_list(conn, gs, LIST, NAMES)
    row = rows["Blutenburger Weihnacht"]
    out = geocode.geocode_entries(conn, gs, [row["id"]])
    conn.commit()
    e = conn.execute("SELECT * FROM entries WHERE id = %s", (row["id"],)).fetchone()
    assert out["exact"] == 0 and e["geo_confidence"] != "exact"


def test_stem_of_an_adjective_in_the_data_grounds_the_site():
    payload = {"name": "Blutenburger Weihnacht", "city": "Munich"}
    shown = "name: Blutenburger Weihnacht\nBLUTENBURGER WEIHNACHT 03.12.-06.12."
    ok = site.parse_site(json.dumps({"site": "Blutenburg", "reason": "x"}), payload, shown)
    assert ok == "Blutenburg"
    assert site.parse_site(json.dumps({"site": "Rotkreuzplatz", "reason": "x"}), payload,
                           shown) is None
    assert site.parse_site(json.dumps({"site": "Blut", "reason": "x"}), payload, shown) is None


def test_site_in_the_right_district_only(gs, net):  # noqa: F811
    """"Moosacher ...": a hit at the other end of the city is not plausible."""
    net.places["Moosach"] = [district("Moosach", 48.1804, 11.5104)]
    payload = {"name": "Moosacher Hüttenzauber", **PAYLOAD}
    assert site._near_named_district(gs, payload, (48.1830, 11.5200))
    assert not site._near_named_district(gs, payload, (48.1172, 11.5885))  # Haidhausen side
    assert site._near_named_district(gs, {"name": "Foo Markt", **PAYLOAD}, (1.0, 1.0))  # no stem
    net.places.clear()
    assert site._near_named_district(gs, payload, (48.1172, 11.5885))  # district unknown


def test_neighbour_check_ignores_venues_the_entry_names_itself():
    ctx = {"siblings": ["Neuhauser Weihnachtsmarkt (Rotkreuzplatz)"]}
    own = {"name": "Rotkreuzplatz Eiszauber"}
    assert not site._neighbours_venue(ctx, own, "Rotkreuzplatz")
    assert site._neighbours_venue(ctx, {"name": "Blutenburger Weihnacht"}, "Rotkreuzplatz")
    assert not site._neighbours_venue(None, {"name": "x"}, "Rotkreuzplatz")


# ------------------------------------------------ city-level results are not pins (D)


def test_city_level_is_no_pin_unless_the_entry_is_the_city():
    assert geocode.is_pin("exact", {"name": "X"}) and geocode.is_pin(None, {"name": "X"})
    assert not geocode.is_pin("city", {"name": "Marienplatz Markt", "city": "Munich"})
    assert geocode.is_pin("city", {"name": "Berlin", "city": "Berlin", "kind": "other"})
    assert geocode.is_pin("city", {"name": "Bavaria", "kind": "city"})


def test_bot_reply_has_no_osm_link_for_a_city_centre():
    from reeldex.bot import format as bf

    base = {"type": "place", "payload": {"name": "Pink Christmas", "city": "Munich"}}
    city = "\n".join(bf._entry_lines(1, dict(base, lat=48.137, lon=11.575, geo_confidence="city")))
    exact = "\n".join(bf._entry_lines(1, dict(base, lat=48.13, lon=11.56, geo_confidence="exact")))
    assert "openstreetmap" not in city and "openstreetmap" in exact


