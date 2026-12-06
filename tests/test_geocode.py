"""geocode stage: Photon acceptance rules (respx fakes, no real geocoder)."""

import httpx
import pytest
import respx
from conftest import jmerge
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import geocode
from reeldex.stages import REGISTRY, STAGE_ORDER

pytestmark = pytest.mark.portable

PHOTON = "http://photon.test:2322"
BRANDENBURGER = (52.5163, 13.3777)


def feat(name, lat, lon, cc="DE", **props):
    p = {"name": name, "countrycode": cc, "country": "Deutschland", **props}
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": p}  # fmt: skip


def fc(*features):
    return httpx.Response(200, json={"type": "FeatureCollection", "features": list(features)})


@pytest.fixture
def geo_settings(settings):
    settings.geocoder = "photon"
    settings.photon_url = PHOTON
    settings.photon_countries = "de"
    settings.geocode_retries = 1
    settings.geocode_retry_delay_s = 0
    return settings


@pytest.fixture
def photon():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        yield r.get(f"{PHOTON}/api")


def place(conn, settings, **kw):
    """Run upsert + geocode for one place; return its entries row."""
    src = make_source(conn, settings)
    extraction(conn, src, [entry("place", **kw)])
    run_stage(conn, settings, src, "upsert")
    run_stage(conn, settings, src, "geocode")
    return conn.execute("SELECT * FROM entries WHERE type = 'place'").fetchone(), src


BERLIN = {"title": "Brandenburger Tor", "name": "Brandenburger Tor", "city": "Berlin",
          "country": "Germany", "address": "Pariser Platz"}  # fmt: skip


def test_stage_order_and_registration():
    assert STAGE_ORDER.index("upsert") < STAGE_ORDER.index("geocode") < STAGE_ORDER.index("render")
    assert "geocode" in REGISTRY


def test_exact_match_is_accepted(conn, geo_settings, photon):
    photon.mock(return_value=fc(
        feat("Brandenburger Tor", *BRANDENBURGER, city="Berlin", street="Pariser Platz",
             postcode="10117")))  # fmt: skip
    e, _ = place(conn, geo_settings, **BERLIN)
    assert (e["lat"], e["lon"]) == pytest.approx(BRANDENBURGER)
    assert e["geo_confidence"] == "exact" and e["geo_source"] == "photon"
    assert "Brandenburger Tor" in e["geo_label"] and "10117 Berlin" in e["geo_label"]
    assert e["geocoded_at"] is not None
    q = photon.calls.last.request.url.params["q"]
    assert q == "Brandenburger Tor, Pariser Platz, Berlin, Germany"  # only the place's own fields


def test_city_level_fallback(conn, geo_settings, photon):
    def answer(request):
        if request.url.params.get("layer") == "city":
            return fc(feat("Berlin", 52.5170, 13.3889, city="Berlin", osm_value="city"))
        return fc(feat("Café Nirgendwo", 48.1, 11.5, city="München"))  # unrelated hit

    photon.mock(side_effect=answer)
    e, _ = place(conn, geo_settings, **{**BERLIN, "title": "Café Xy", "name": "Café Xy"})
    assert e["geo_confidence"] == "city"
    assert (e["lat"], e["lon"]) == pytest.approx((52.517, 13.3889))


def test_country_mismatch_is_rejected(conn, geo_settings, photon):
    photon.mock(return_value=fc(
        feat("Brandenburger Tor", 46.0, 6.0, cc="FR", city="Berlin"),
        feat("Berlin", 46.0, 6.0, cc="FR", city="Berlin")))  # fmt: skip
    e, _ = place(conn, geo_settings, **BERLIN)
    assert e["lat"] is None and e["lon"] is None and e["geo_confidence"] is None
    assert e["geo_query"]  # attempted, so it is not retried until the payload changes


def test_unknown_country_or_no_city_gives_nothing(conn, geo_settings, photon):
    photon.mock(return_value=fc(feat("Brandenburger Tor", *BRANDENBURGER, city="Berlin")))
    e, _ = place(conn, geo_settings, **{**BERLIN, "country": "Atlantis"})
    assert e["lat"] is None
    assert photon.call_count == 0  # unknown country: not even asked

    conn.execute("DELETE FROM sources")
    conn.execute("DELETE FROM entries")
    conn.commit()
    e, _ = place(conn, geo_settings, **{**BERLIN, "city": "", "address": ""})
    assert e["lat"] is None  # name matches, but no city to confirm: ambiguous


def test_missing_country_is_inferred_from_city(conn, geo_settings, photon):
    photon.mock(return_value=fc(feat("Brandenburger Tor", *BRANDENBURGER, city="Berlin")))
    e, _ = place(conn, geo_settings, **{**BERLIN, "country": ""})
    assert e["lat"] is not None and e["payload"]["country"]


def test_ambiguous_same_name_far_apart_is_null(conn, geo_settings, photon):
    photon.mock(return_value=fc(
        feat("Hauptbahnhof", 52.525, 13.369, city="Berlin"),
        feat("Hauptbahnhof", 52.620, 13.500, city="Berlin")))  # fmt: skip
    e, _ = place(conn, geo_settings, title="Hauptbahnhof", name="Hauptbahnhof", city="Berlin",
                 country="Germany", address="")  # fmt: skip
    assert e["lat"] is None


def test_country_not_loaded_is_skipped_and_retried_later(conn, geo_settings, photon):
    e, _ = place(conn, geo_settings, **{**BERLIN, "country": "Brazil", "city": "São Paulo"})
    assert e["lat"] is None and e["geo_query"] is None  # not marked as tried
    assert photon.call_count == 0
    geo_settings.photon_urls = f"br={PHOTON}"  # country added later
    assert geo_settings.photon_url_for("br") == PHOTON


def test_photon_down_source_still_finishes(conn, geo_settings, photon, caplog):
    photon.mock(side_effect=httpx.ConnectError("refused"))
    with caplog.at_level("WARNING"):
        e, src = place(conn, geo_settings, **BERLIN)  # run_stage returns: stage did not raise
    assert e["lat"] is None and e["geo_query"] is None
    assert photon.call_count == 2  # one try + geocode_retries
    assert any("Photon unavailable" in r.message for r in caplog.records)


def test_server_error_counts_as_down(conn, geo_settings, photon):
    photon.mock(return_value=httpx.Response(503))
    e, _ = place(conn, geo_settings, **BERLIN)
    assert e["lat"] is None and e["geo_query"] is None


def test_not_regeocoded_unless_payload_changed(conn, geo_settings, photon):
    photon.mock(return_value=fc(feat("Brandenburger Tor", *BRANDENBURGER, city="Berlin")))
    e, src = place(conn, geo_settings, **BERLIN)
    assert photon.call_count == 1
    run_stage(conn, geo_settings, src, "geocode")
    assert photon.call_count == 1  # unchanged payload: skipped
    conn.execute(f"UPDATE entries SET payload = {jmerge(conn)}",
                 ('{"address": "Pariser Platz 1"}',))
    conn.commit()
    run_stage(conn, geo_settings, src, "geocode")
    assert photon.call_count == 2


def test_disabled_geocoder_does_nothing(conn, settings, photon):
    assert settings.geocoder == "none"
    e, _ = place(conn, settings, **BERLIN)
    assert e["lat"] is None and photon.call_count == 0


def test_helpers():
    assert geocode.country_code("Deutschland") == "de" and geocode.country_code("BR") == "br"
    assert geocode.country_code("Atlantis") is None
    assert geocode.similar("Brandenburger Tor", "Brandenburger Tor (Berlin)")
    assert not geocode.similar("Café Xy", "Café Nirgendwo")
    assert geocode.osm_url(52.5, 13.4) == (
        "https://www.openstreetmap.org/?mlat=52.500000&mlon=13.400000#map=16/52.500000/13.400000"
    )


def test_render_and_bot_reply_show_coordinates_and_osm_link(conn, geo_settings, photon):
    from reeldex.bot import format as fmt
    from reeldex.bot import store

    photon.mock(return_value=fc(feat("Brandenburger Tor", *BRANDENBURGER, city="Berlin")))
    geo_settings.output_language = "en"
    e, src = place(conn, geo_settings, **BERLIN)
    run_stage(conn, geo_settings, src, "render")
    url = "https://www.openstreetmap.org/?mlat=52.516300&mlon=13.377700#map=16/52.516300/13.377700"

    note = next(p for p in geo_settings.vault_dir.glob("places/*.md")).read_text()
    assert "lat: 52.516300\nlon: 13.377700\ngeo_confidence: exact" in note
    assert f"- **Location:** 52.516300, 13.377700 ([OpenStreetMap]({url}))" in note
    src_note = next(geo_settings.vault_dir.glob("sources/*.md")).read_text()
    assert f"[map]({url})" in src_note

    entries = store.entries_for_source(conn, src["id"])
    msg = fmt.format_done(src, entries)
    assert "Brandenburger Tor" in msg and url in msg

    # unresolved places get no link and no empty location line
    conn.execute("UPDATE entries SET lat = NULL, lon = NULL, geo_confidence = NULL")
    conn.commit()
    run_stage(conn, geo_settings, src, "render")
    assert "Location" not in next(geo_settings.vault_dir.glob("places/*.md")).read_text()
    assert "openstreetmap" not in fmt.format_done(src, store.entries_for_source(conn, src["id"]))


def test_city_level_render_says_city_centre(conn, geo_settings, photon):
    from reeldex.stages.render import LABELS, entry_fields_md

    photon.mock(return_value=fc(feat("Berlin", 52.517, 13.3889, city="Berlin")))
    place(conn, geo_settings, **{**BERLIN, "name": "Café Xy", "title": "Café Xy"})
    e = conn.execute("SELECT * FROM entries").fetchone()
    assert e["geo_confidence"] == "city"
    assert "(city centre)" in entry_fields_md(e, LABELS["en"])[-1]


def test_cli_geocode_backfill(conn, geo_settings, photon, monkeypatch, capsys):
    from reeldex import cli

    geo_settings.geocoder = "none"  # as when the stage ran: nothing geocoded yet
    e, src = place(conn, geo_settings, **BERLIN)
    assert e["lat"] is None
    geo_settings.geocoder = "photon"
    monkeypatch.setattr(cli, "get_settings", lambda: geo_settings)
    photon.mock(return_value=fc(feat("Brandenburger Tor", *BRANDENBURGER, city="Berlin")))

    def args(**kw):
        return type("A", (), {"all": False, "refs": [], "force": False, **kw})

    assert cli.cmd_geocode(args(refs=[src["ref"]])) == 0
    assert "exact 1" in capsys.readouterr().out
    assert conn.execute("SELECT lat FROM entries").fetchone()["lat"] == pytest.approx(52.5163)
    assert cli.cmd_geocode(args(all=True)) == 0
    assert "skipped 1" in capsys.readouterr().out  # already done, unchanged
    assert cli.cmd_geocode(args()) == 2


def test_city_level_prefers_exact_city_name_over_suburb_towns(conn, geo_settings, photon):
    def answer(request):
        if request.url.params.get("layer") == "city":
            return fc(feat("München", 48.137, 11.575, city=None),
                      feat("Garching bei München", 48.25, 11.65))  # fmt: skip
        return fc()

    photon.mock(side_effect=answer)
    e, _ = place(conn, geo_settings, title="Café Xy", name="Café Xy", city="München",
                 country="Deutschland")  # fmt: skip
    assert e["geo_confidence"] == "city" and e["lat"] == pytest.approx(48.137)


def test_english_city_name_matches_via_lang_retry(conn, geo_settings, photon):
    """The LLM writes "Munich"; Photon says "München" unless asked with lang=en."""
    def answer(request):
        lang = request.url.params.get("lang")
        city = "Munich" if lang == "en" else "München"
        if request.url.params.get("layer") == "city":
            return fc(feat(city, 48.137, 11.575))
        return fc(feat("Fox Bar", 48.15, 11.57, city=city, street="Barer Straße"))

    photon.mock(side_effect=answer)
    row, _ = place(conn, geo_settings, title="Fox Bar", name="Fox Bar", city="Munich",
                   country="Germany")  # fmt: skip
    assert row["geo_confidence"] == "exact"
    assert row["lat"] == pytest.approx(48.15)


def test_country_code_aliases_and_umlaut_names():
    assert geocode.country_code("UK") == "gb"
    assert geocode.country_code("EL") == "gr"
    assert geocode.country_code("DE") == "de"
    assert geocode.country_code("Türkei") == "tr"
    assert geocode.country_code("Vereinigtes Königreich") == "gb"
    assert geocode.country_code("Österreich") == "at"


def test_street_only_match_needs_the_house_number():
    from reeldex.geocode import _exact_rank

    payload = {"name": "Eisdiele Roma", "city": "Berlin", "address": "Pariser Platz 5"}
    base = {"name": "Bäckerei Nebenan", "city": "Berlin", "street": "Pariser Platz"}
    assert _exact_rank(payload, {**base, "housenumber": "5"}) == 1
    assert _exact_rank(payload, {**base, "housenumber": "7"}) == 0  # neighbour
    assert _exact_rank(payload, base) == 0  # unnumbered business on the street
    # a source address without a number keeps the street match
    assert _exact_rank({**payload, "address": "Pariser Platz"}, base) == 1


def test_house_number_comes_from_the_street_segment():
    from reeldex.geocode import _house_number

    assert _house_number("Via Roma 12, 20121 Milano") == "12"
    assert _house_number("Hauptstr. 5a, 10115 Berlin") == "5a"
    assert _house_number("12 Rue de Rivoli, 75001 Paris") == "12"
    assert _house_number("221B Baker Street, London") == "221b"
    assert _house_number("Klenzestr. 12a") == "12a"
    assert _house_number("Pariser Platz") is None
    assert _house_number("Via Roma, 20121 Milano") is None


def test_result_housenumber_range_covers_the_wanted_number():
    from reeldex.geocode import _exact_rank, _number_conflicts

    def conflicts(address, number):
        return _number_conflicts(address, {"housenumber": number})

    assert not conflicts("Hauptstr. 7, 10115 Berlin", "5-7")
    assert not conflicts("Hauptstr. 6", "5-7")  # inside the range
    assert not conflicts("Hauptstr. 5", "5-7")
    assert not conflicts("Hauptstr. 7", "5/7")
    assert not conflicts("Hauptstr. 5a, 10115 Berlin", "5a")
    assert conflicts("Hauptstr. 9", "5-7")
    assert conflicts("Hauptstr. 8", "5/7")
    payload = {"name": "Eisdiele Roma", "city": "Berlin", "address": "Hauptstr. 7, 10115 Berlin"}
    base = {"name": "Bäckerei Nebenan", "city": "Berlin", "street": "Hauptstr."}
    assert _exact_rank(payload, {**base, "housenumber": "5-7"}) == 1
    assert _exact_rank(payload, {**base, "housenumber": "9"}) == 0
    assert _exact_rank(payload, base) == 0  # no housenumber on the result stays rejected


def test_web_address_at_a_neighbouring_number_is_not_exact(geo_settings, photon):
    from types import SimpleNamespace

    from reeldex.geocode import verify_web_address

    wa = SimpleNamespace(address="Pariser Platz 5", city="Berlin", postcode=None)
    payload = {"city": "Berlin", "country": "Germany"}
    photon.mock(return_value=fc(feat("X", 52.5, 13.3, city="Berlin", street="Pariser Platz",
                                     housenumber="7")))
    assert verify_web_address(geo_settings, PHOTON, "de", payload, wa) is None
    wa = SimpleNamespace(address="Pariser Platz 9", city="Berlin", postcode=None)  # new query
    photon.mock(return_value=fc(feat("X", 52.5, 13.3, city="Berlin", street="Pariser Platz",
                                     housenumber="9")))
    assert verify_web_address(geo_settings, PHOTON, "de", payload, wa)["confidence"] == "exact"
