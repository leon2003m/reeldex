"""Creator-set location tag (POI): yt-dlp hook failure modes, storage, extract prompt, geocode."""

import pytest
from test_geocode import PHOTON, fc, feat
from test_geocode_web import LO_STUDENTE, MUNICH
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import poi as poi_mod
from reeldex import ytdlp_hook
from reeldex.stages import fetch
from reeldex.stages.extract import build_user_prompt, system_prompt

pytestmark = pytest.mark.portable

VENUE = {"name": "Lo Studente", "address": "Schellingstraße 30", "city": "München",
         "country": "Germany"}  # fmt: skip
ITEM = {"desc": "x", "poi": {"poiName": "Lo Studente", "address": "Schellingstraße 30",
                              "city": "München", "countryCode": "DE", "id": 5}}  # fmt: skip


# --------------------------------------------------------------------------- clean_poi


def test_clean_poi_variants():
    assert poi_mod.clean_poi(ITEM["poi"]) == {"name": "Lo Studente", "country": "DE",
                                              "address": "Schellingstraße 30", "city": "München"}
    assert poi_mod.clean_poi({"city": " Wien "}) == {"city": "Wien"}
    for bad in (None, "x", [], 5, {}, {"name": 5, "address": ["a"]}, {"name": "  "}):
        assert poi_mod.clean_poi(bad) is None
    assert poi_mod.is_venue(poi_mod.clean_poi(VENUE))
    assert not poi_mod.is_venue({"name": "Wien", "city": "Wien", "address": "x"})
    assert not poi_mod.is_venue({"city": "Wien"})


# --------------------------------------------------------------------------- hook


@pytest.fixture
def tiktok(monkeypatch):
    """Stock TikTokIE with the parse method replaced by a fake; yields the TikTokIE class."""
    pytest.importorskip("yt_dlp")
    from yt_dlp.extractor.tiktok import TikTokIE

    monkeypatch.setattr(ytdlp_hook, "_warned", False)
    monkeypatch.setattr(
        TikTokIE, "_parse_aweme_video_web",
        lambda self, aweme_detail, webpage_url, video_id, extract_flat=False: {"id": video_id},
    )
    return TikTokIE


def parse(cls, item=ITEM, *a, **kw):
    ie = ytdlp_hook._make_class()()
    return ie._parse_aweme_video_web(item, "https://t/x", "1", *a, **kw)


def test_hook_adds_poi(tiktok):
    info = parse(tiktok)
    assert info["id"] == "1" and info[ytdlp_hook.INFO_KEY]["name"] == "Lo Studente"


def test_hook_missing_and_malformed_field(tiktok):
    for item in ({"desc": "x"}, {"poi": "garbage"}, {"poi": [1, 2]}, {"poi": {"name": 3}},
                 {"poi": None}, None, "notadict"):
        assert parse(tiktok, item) == {"id": "1"}


def test_hook_exception_in_our_code_is_swallowed_with_one_warning(tiktok, monkeypatch, caplog):
    def boom(item):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(ytdlp_hook, "poi_from_item", boom)
    with caplog.at_level("WARNING"):
        assert parse(tiktok) == {"id": "1"}
        assert parse(tiktok) == {"id": "1"}
    assert len([r for r in caplog.records if "POI hook" in r.getMessage()]) == 1


def test_hook_parent_signature_change(tiktok, monkeypatch):
    monkeypatch.setattr(tiktok, "_parse_aweme_video_web",
                        lambda self, data, url, extract_flat=False, extra=None: {"id": "n"})
    ie = ytdlp_hook._make_class()()
    info = ie._parse_aweme_video_web(ITEM, "u", extra=1)  # args pass through untouched
    assert info["id"] == "n" and info[ytdlp_hook.INFO_KEY]["city"] == "München"
    monkeypatch.setattr(tiktok, "_parse_aweme_video_web", lambda self: {"id": "bare"})
    assert ie._parse_aweme_video_web() == {"id": "bare"}  # no dict arg at all: no POI, no error


def test_hook_parent_returns_non_dict(tiktok, monkeypatch):
    monkeypatch.setattr(tiktok, "_parse_aweme_video_web", lambda self, *a, **k: None)
    assert parse(tiktok) is None


def test_parent_errors_still_propagate(tiktok, monkeypatch):
    def fail(self, *a, **k):
        raise ValueError("parent failed")

    monkeypatch.setattr(tiktok, "_parse_aweme_video_web", fail)
    with pytest.raises(ValueError, match="parent failed"):
        parse(tiktok)


def test_install_renamed_method_or_missing_class(tiktok, monkeypatch, caplog):
    import yt_dlp
    from yt_dlp.extractor.tiktok import TikTokBaseIE

    monkeypatch.delattr(tiktok, "_parse_aweme_video_web")
    monkeypatch.delattr(TikTokBaseIE, "_parse_aweme_video_web")  # simulate a rename upstream
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl, caplog.at_level("WARNING"):
        before = dict(ydl._ies)
        assert ytdlp_hook.install(ydl) is False
        assert ytdlp_hook.install(ydl) is False
        assert ydl._ies == before
    assert len([r for r in caplog.records if "POI hook" in r.getMessage()]) == 1


def test_install_replaces_tiktok_in_place_and_ytdlp_still_matches():
    import yt_dlp

    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        keys = list(ydl._ies)
        assert ytdlp_hook.install(ydl) is True
        assert list(ydl._ies) == keys  # same order: only the TikTok slot changed
        ie = ydl._ies["TikTok"]
        assert type(ie).__name__ == "PoiTikTokIE" and ie.suitable(
            "https://www.tiktok.com/@a/video/7000000000000000000")
        assert ie.ie_key() == "TikTok"


def test_install_never_raises(monkeypatch):
    class Broken:
        def add_info_extractor(self, ie):
            raise RuntimeError("nope")

    monkeypatch.setattr(ytdlp_hook, "_warned", True)
    assert ytdlp_hook.install(Broken()) is False


# --------------------------------------------------------------------------- fetch storage


def _fetch_with(conn, settings, tmp_path, monkeypatch, info_poi, existing_meta=None, key="tt1"):
    from reeldex.stages.base import StageContext
    from reeldex.storage import MediaStore

    src = make_source(conn, settings, key=key, platform="tiktok")
    if existing_meta is not None:
        from psycopg.types.json import Jsonb

        conn.execute("UPDATE sources SET meta = %s WHERE id = %s",
                     (Jsonb(existing_meta), src["id"]))
        conn.commit()
    row = conn.execute("SELECT * FROM sources WHERE id = %s", (src["id"],)).fetchone()
    ctx = StageContext(settings, conn, {}, row, MediaStore(settings.media_dir))

    def fake_dl(c, outdir):
        v = outdir / "video.mp4"
        v.write_bytes(b"x")
        return v, {"title": "t", "author": "a", "caption": "c", "duration": 3.0,
                   "poi": info_poi}  # fmt: skip

    monkeypatch.setattr(fetch, "_download", fake_dl)
    fetch.run(ctx)
    conn.commit()
    return conn.execute("SELECT meta FROM sources WHERE id = %s", (src["id"],)).fetchone()["meta"]


def test_fetch_stores_poi_in_meta(conn, settings, tmp_path, monkeypatch):
    meta = _fetch_with(conn, settings, tmp_path, monkeypatch, VENUE,
                       {"sponsor_segments": [[1, 2]]})
    assert meta["poi"] == VENUE and meta["sponsor_segments"] == [[1, 2]]


def test_fetch_without_or_with_junk_poi_stores_nothing_and_clears_old(conn, settings, tmp_path,
                                                                     monkeypatch):
    assert "poi" not in _fetch_with(conn, settings, tmp_path, monkeypatch, "junk", key="t2")
    assert "poi" not in _fetch_with(conn, settings, tmp_path, monkeypatch, None, {"poi": VENUE},
                                    key="t3")


# --------------------------------------------------------------------------- extract prompt


def test_extract_prompt_has_creator_location_section(settings):
    src = {"title": "t", "author": "a", "platform": "tiktok", "duration_s": 5, "caption": "c",
           "meta": {"poi": VENUE}}  # fmt: skip
    prompt, _ = build_user_prompt(settings, src, [], "en", [], {}, [], [], "abc")
    assert "<<<DATA abc creator_location>>>" in prompt
    assert "type: venue" in prompt and "address: Schellingstraße 30" in prompt
    src["meta"] = {"poi": {"city": "Wien"}}
    prompt, _ = build_user_prompt(settings, src, [], "en", [], {}, [], [], "abc")
    assert "city or region only" in prompt
    src["meta"] = {}
    prompt, _ = build_user_prompt(settings, src, [], "en", [], {}, [], [], "abc")
    assert "creator_location" not in prompt
    sp = system_prompt(settings, "abc")
    assert "creator_location" in sp and "creator set" in sp and "only a city" in sp.replace(
        "city/region only", "only a city") or "city/region" in sp


# --------------------------------------------------------------------------- geocode


@pytest.fixture
def geo(settings):
    import respx

    settings.geocoder = "photon"
    settings.photon_url = PHOTON
    settings.photon_countries = "de"
    settings.geocode_retries = 1
    settings.geocode_retry_delay_s = 0
    state = {"address_hits": [feat("Lo Studente", *LO_STUDENTE, city="München",
                                   street="Schellingstraße", housenumber="30")]}

    def photon(request):
        q = request.url.params["q"]
        if request.url.params.get("layer") == "city":
            return fc(feat("München", *MUNICH, city="München", osm_value="city")) if (
                "München" in q or "Munich" in q) else fc()
        if "Schellingstraße" in q and "Lo Studente" not in q:
            return fc(*state["address_hits"])
        return fc()

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        r.get(f"{PHOTON}/api").mock(side_effect=photon)
        yield settings, state


def run_geo(conn, settings, entries, poi):
    from psycopg.types.json import Jsonb

    src = make_source(conn, settings)
    if poi is not None:
        conn.execute("UPDATE sources SET meta = %s WHERE id = %s",
                     (Jsonb({"poi": poi}), src["id"]))
        conn.commit()
    extraction(conn, src, entries)
    run_stage(conn, settings, src, "upsert")
    run_stage(conn, settings, src, "geocode")
    return {r["payload"]["name"]: r for r in
            conn.execute("SELECT * FROM entries WHERE type = 'place'").fetchall()}


def place(name, **kw):
    return entry("place", title=name, name=name, **{"city": "", "country": "", **kw})


def test_poi_city_country_default(conn, geo):
    settings, _ = geo
    poi = {"city": "München", "country": "Germany"}
    rows = run_geo(conn, settings, [place("Bar A")], poi)
    assert rows["Bar A"]["payload"]["city"] == "München"
    assert rows["Bar A"]["payload"]["country"] == "Germany"


def test_poi_own_value_wins(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings, [place("Bar B", city="Hamburg", country="Germany")],
                   {"city": "München", "country": "Austria"})
    assert rows["Bar B"]["payload"]["city"] == "Hamburg"
    assert rows["Bar B"]["payload"]["country"] == "Germany"


def test_poi_defaults_lose_against_sibling_values(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings,
                   [place("Bar A"), place("Bar B", city="Hamburg", country="Germany")],
                   {"city": "München", "country": "Germany"})
    assert rows["Bar A"]["payload"]["city"] == "Hamburg"  # sibling value beats the POI city
    assert rows["Bar A"]["payload"]["country"] == "Germany"


def test_poi_city_not_applied_across_countries(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings, [place("Bar A", country="Austria")],
                   {"city": "München", "country": "Germany"})
    assert not rows["Bar A"]["payload"].get("city")


def test_poi_venue_address_geocodes_matching_entry(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings, [place("Lo Studente"), place("Other Bar")], VENUE)
    e = rows["Lo Studente"]
    assert e["geo_source"] == "poi" and e["geo_confidence"] == "exact"
    assert (e["lat"], e["lon"]) == pytest.approx(LO_STUDENTE)
    assert e["payload"]["address"] == "Schellingstraße 30"
    assert rows["Other Bar"]["geo_source"] != "poi"


def test_poi_not_used_when_two_entries_match(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings, [place("Lo Studente"), place("Lo Studente Bar")], VENUE)
    assert all(r["geo_source"] != "poi" for r in rows.values())


def test_poi_not_used_when_name_differs(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings, [place("Cafe Luitpold")], VENUE)
    assert rows["Cafe Luitpold"]["geo_source"] != "poi"


def test_poi_city_only_is_not_a_venue(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings, [place("Lo Studente")], {"city": "München",
                                                           "country": "Germany"})
    assert rows["Lo Studente"]["geo_source"] != "poi"


def test_poi_address_must_be_confirmed_by_photon_in_same_city(conn, geo):
    settings, state = geo
    state["address_hits"] = [feat("X", 52.5, 13.4, city="Berlin", street="Schellingstraße",
                                  housenumber="30")]
    rows = run_geo(conn, settings, [place("Lo Studente")], VENUE)
    assert rows["Lo Studente"]["geo_source"] != "poi"
    assert rows["Lo Studente"]["geo_confidence"] != "exact"


def test_poi_venue_in_other_city_than_entry_is_rejected(conn, geo):
    settings, _ = geo
    rows = run_geo(conn, settings, [place("Lo Studente", city="Hamburg", country="Germany")],
                   VENUE)
    assert rows["Lo Studente"]["geo_source"] != "poi"


def test_clean_poi_real_tiktok_city_tag():
    # Real itemStruct.poi of a city-only tag (2026-11-08): numeric GeoNames ids, type "City".
    raw = {"name": "Munich", "address": "Bavaria, Germany", "city": "", "province": "",
           "country": "", "id": "22535796482327677", "type": 0, "category": "Place and Address",
           "cityCode": "3220838", "countryCode": "2921044", "ttTypeNameTiny": "City",
           "ttTypeNameMedium": "Places", "ttTypeNameSuper": "Place and Address"}  # fmt: skip
    poi = poi_mod.clean_poi(raw)
    assert poi == {"name": "Munich", "address": "Bavaria, Germany", "city": "Munich",
                   "country": "Germany", "category": "City"}  # fmt: skip
    assert poi_mod.is_area(poi) and not poi_mod.is_venue(poi)
