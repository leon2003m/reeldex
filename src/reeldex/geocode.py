"""Local geocoding of place entries with Photon (komoot). No public geocoding API is ever used.

Rules (BRIEF: never invent a location; ambiguous = no coordinates):
- The query is built from the place's own fields only (name, address, city, country), never from
  summaries or scenery.
- The country must be known and map to an ISO code that a configured Photon instance serves.
  Results are filtered on that country code client-side.
- 'exact': a result whose name or street matches the place, in the same city (or, when the entry
  has no city, in a city named in its address). All accepted results must lie within 1 km of
  each other, otherwise the place is ambiguous.
- 'city': the place itself did not resolve, but its city did (unique city result in the country,
  same name as the entry's city): the coordinates are the city centre.
- Anything else leaves lat/lon NULL.
- Web fallback (optional, `search_url`): for a place that stayed unresolved or city-level, a
  SearXNG search + the local LLM propose the official name and street address; the address is
  accepted only when Photon then resolves it to a street/house-level hit in the right city.
- Event sites (reeldex.site): an entry named after an event or market ("Marienplatz
  Christkindlmarkt", "Tollwood World") that is still city level or unresolved gets the position
  of its site: the local LLM names the site from the entry, the source's OCR/transcript and web
  results; Photon must know that site in the entry's city and supplies the position (geo_source
  "site"). The model never supplies coordinates.
- The venue a name carries ("Sendlinger Bergweihnacht (Harras)") is tried first, the name
  without market words ("Schloss Kaltenberg Weihnachtsmarkt") after the model; both are checked
  by Photon like a proposed site, also within 60 km around the stated city, which then corrects
  the entry's city. A list neighbour's venue is never an answer, districts and shops are not
  sites, and a name pointing at a district ("Moosacher ...") must land near it.
- Hits with exactly the entry's name decide; loose look-alikes are ignored once one exists.
- Places without city/country inherit them from sibling places of the same source, then from the
  creator-set location tag (POI) of the post. An entry's own value always wins.
- POI venue (name + address): when exactly one place of the source matches its name and the
  place did not resolve exactly, the POI address is Photon-checked like a web address and
  accepted as geo_source "poi".
- A location the owner set by hand (geo_source "manual", see `set_manual`) is never touched by
  geocoding, not even with `force`; removing it (`clear_location`) lets geocoding run again.
"""

import difflib
import logging
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from math import asin, cos, radians, sin, sqrt
from urllib.parse import quote_plus

import httpx

from .config import Settings
from .db import Jsonb
from .logging_setup import log
from .poi import clean_poi, is_venue
from .websearch import SearchGate, lookup_address, search_queries

logger = logging.getLogger(__name__)

AMBIGUOUS_KM = 1.0
MANUAL = "manual"  # geo_source of a location the owner set by hand: automatic runs skip it
SUGGEST_LIMIT = 8
LABEL_MAX = 200
CITY_LAYERS = "city"
# Photon names cities in the requested language ("München" by default, "Munich" with lang=en).
# The LLM may write either form, so a lookup that finds nothing retries in the other languages.
LANGS = ("default", "en", "de", "fr")

# Country name (casefolded, accents stripped) -> ISO alpha-2. Names in the languages reeldex
# outputs (en/de plus the common local forms). A 2-letter value is taken as the code itself.
COUNTRY_CODES = {
    "germany": "de", "deutschland": "de", "alemania": "de", "allemagne": "de", "alemanha": "de",
    "austria": "at", "osterreich": "at", "oesterreich": "at", "autriche": "at",
    "switzerland": "ch", "schweiz": "ch", "suisse": "ch", "svizzera": "ch", "suiza": "ch",
    "france": "fr", "frankreich": "fr", "francia": "fr", "franca": "fr",
    "italy": "it", "italien": "it", "italia": "it", "italie": "it",
    "spain": "es", "spanien": "es", "espana": "es", "espagne": "es", "espanha": "es",
    "portugal": "pt", "brazil": "br", "brasil": "br", "brasilien": "br", "bresil": "br",
    "netherlands": "nl", "the netherlands": "nl", "niederlande": "nl", "holland": "nl",
    "nederland": "nl", "belgium": "be", "belgien": "be", "belgique": "be", "belgica": "be",
    "luxembourg": "lu", "luxemburg": "lu", "poland": "pl", "polen": "pl", "polska": "pl",
    "czechia": "cz", "czech republic": "cz", "tschechien": "cz", "denmark": "dk",
    "danemark": "dk", "danmark": "dk", "sweden": "se", "schweden": "se",
    "sverige": "se", "norway": "no", "norwegen": "no", "norge": "no", "finland": "fi",
    "finnland": "fi", "ireland": "ie", "irland": "ie", "united kingdom": "gb", "uk": "gb",
    "great britain": "gb", "england": "gb", "scotland": "gb", "wales": "gb",
    "grossbritannien": "gb", "vereinigtes koenigreich": "gb", "greece": "gr", "griechenland": "gr",
    "croatia": "hr", "kroatien": "hr", "hungary": "hu", "ungarn": "hu", "turkey": "tr",
    "turkiye": "tr", "tuerkiye": "tr", "tuerkei": "tr", "united states": "us", "usa": "us",
    "united states of america": "us",
    "vereinigte staaten": "us", "canada": "ca", "kanada": "ca", "mexico": "mx", "mexiko": "mx",
    "argentina": "ar", "argentinien": "ar", "japan": "jp", "thailand": "th", "australia": "au",
    "australien": "au", "indonesia": "id", "indonesien": "id", "morocco": "ma", "marokko": "ma",
}  # fmt: skip


ISO_ALIASES = {"uk": "gb", "el": "gr"}  # common non-ISO two-letter codes


class NotServed(Exception):
    """The place's country has no Photon instance: nothing is stored, so it retries later."""


class GeocodeUnavailable(Exception):
    """Photon did not answer (down, 5xx): the stage skips instead of failing the source."""


def norm(text: str | None) -> str:
    t = (text or "").replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    t = unicodedata.normalize("NFKD", t.casefold())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return re.sub(r"[\W_]+", " ", t).strip()  # keeps letters of any script (Cyrillic, CJK, ...)


def country_code(country: str | None) -> str | None:
    n = norm(country)
    if len(n) == 2 and n.isalpha():
        return ISO_ALIASES.get(n, n)
    return COUNTRY_CODES.get(n)


def similar(a: str | None, b: str | None) -> bool:
    """Plausibly the same name: equal, one contains the other (word-wise), or very close."""
    x, y = norm(a), norm(b)
    if not x or not y:
        return False
    if x == y:
        return True
    if len(min(x, y, key=len)) >= 4 and (f" {x} " in f" {y} " or f" {y} " in f" {x} "):
        return True
    return difflib.SequenceMatcher(None, x, y).ratio() >= 0.85


def build_query(payload: dict) -> str:
    parts = [payload.get(k) for k in ("name", "address", "city", "country")]
    return ", ".join(" ".join(str(p).split()) for p in parts if p)


def query_signature(payload: dict) -> str:
    return norm(build_query(payload))


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    (la1, lo1), (la2, lo2) = a, b
    h = sin(radians(la2 - la1) / 2) ** 2
    h += cos(radians(la1)) * cos(radians(la2)) * sin(radians(lo2 - lo1) / 2) ** 2
    return 12742 * asin(sqrt(h))


def label_of(props: dict) -> str:
    street = " ".join(x for x in (props.get("street"), props.get("housenumber")) if x)
    town = " ".join(x for x in (props.get("postcode"), props.get("city")) if x)
    parts = [props.get("name"), street, town, props.get("country")]
    out: list[str] = []
    for p in parts:
        if p and p not in out:
            out.append(p)
    return ", ".join(out)


def _result_cities(props: dict) -> list[str]:
    return [props[k] for k in ("city", "locality", "district", "county") if props.get(k)]


def search(
    settings: Settings, base_url: str, query: str, layer: str | None = None, lang: str | None = None
) -> list[dict]:
    """GET /api on a Photon instance; returns features. Retries, then GeocodeUnavailable."""
    params = {"q": query, "limit": "6"}
    if layer:
        params["layer"] = layer
    if lang:
        params["lang"] = lang
    last: Exception | None = None
    for attempt in range(settings.geocode_retries + 1):
        try:
            with httpx.Client(timeout=settings.geocode_timeout_s, trust_env=False) as c:
                r = c.get(f"{base_url.rstrip('/')}/api", params=params)
            if r.status_code >= 500:
                raise httpx.HTTPError(f"HTTP {r.status_code}")
            if r.status_code != 200:  # 4xx: our query is the problem, not an outage
                return []
            feats = r.json().get("features")
            return [f for f in feats if isinstance(f, dict)] if isinstance(feats, list) else []
        except (httpx.HTTPError, ValueError) as e:
            last = e
            if attempt < settings.geocode_retries:
                time.sleep(settings.geocode_retry_delay_s)
    raise GeocodeUnavailable(f"{last.__class__.__name__}: {last}")


def _point(feat: dict) -> tuple[float, float] | None:
    try:
        lon, lat = feat["geometry"]["coordinates"][:2]
        lat, lon = float(lat), float(lon)
    except (KeyError, TypeError, ValueError):
        return None
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def _in_country(feat: dict, cc: str) -> bool:
    return str((feat.get("properties") or {}).get("countrycode") or "").lower() == cc


GENERIC_WORDS = {"the", "der", "die", "das", "restaurant", "cafe", "bar", "biergarten"}


def core_name(name: str | None, city: str | None = None) -> str:
    """Normalized name without the city and filler words ("Café Luitpold München" -> "luitpold"),
    so equal venues compare equal. Never empties a name down to nothing."""
    words = norm(name).split()
    drop = set(norm(city).split()) | GENERIC_WORDS
    kept = [w for w in words if w not in drop]
    return " ".join(kept or words)


# Words that only say "a Christmas market": the name of such an event is its site ("Schloss
# Kaltenberg Weihnachtsmarkt" is the market at Schloss Kaltenberg). Whole words, normalized.
MARKET_WORDS = {
    "weihnachtsmarkt", "weihnachtsmarkte", "weihnachtsmaerkte", "weihnachtsmaerkt",
    "christkindlmarkt", "christkindlesmarkt", "christkindlmaerkte", "christkindlmarkte",
    "adventsmarkt", "adventsmaerkte", "wintermarkt", "wintermaerkte", "weihnachtsdorf",
    "mittelaltermarkt", "weihnachtsbasar", "adventsbasar",
}  # fmt: skip
CONNECTORS = {"weihnachts", "und", "and", "the", "der", "die", "das", "am", "im", "in", "at"}


def name_hints(name: str | None, city: str | None = None) -> list[tuple[str, bool]]:
    """Venue names an event entry's own name carries: [(candidate, strict)].

    A parenthesis names the venue ("Sendlinger Bergweihnacht (Harras)"; strict False: the map
    may know it by a longer name). The name without the generic words for a market is the site
    ("Schloss Kaltenberg Weihnachtsmarkt" -> "Schloss Kaltenberg"; strict True: only a map
    entry of exactly that name counts). Candidates are only proposals, the caller verifies."""
    raw = " ".join(str(name or "").split())
    out: list[tuple[str, bool]] = []
    for m in re.finditer(r"\(([^()]{3,60})\)", raw):
        hint = m.group(1).strip()
        wordy = re.search(r"[^\W\d_]{3}", hint) and not re.search(r"\d", hint)
        if wordy and len(hint.split()) <= 5:
            out.append((hint, False))
    words = re.sub(r"\([^()]*\)", " ", raw).split()
    kept = [w for w in words if norm(w) not in MARKET_WORDS]
    if len(kept) < len(words):
        kept = [w for w in kept if norm(w) not in CONNECTORS]
        cand = " ".join(kept)
        if len(norm(cand)) >= 4 and norm(cand) != norm(city):
            out.append((cand, True))
    seen: set[str] = set()
    return [(c, st) for c, st in out if not (norm(c) in seen or seen.add(norm(c)))]


def name_rank(payload: dict, props: dict) -> int:
    """2: the result has the entry's name (or alias). 1: a plausible variant: a spelling
    difference, or the result's name merely extends the entry's ("Hofbräuhaus" ->
    "Hofbräuhaus München"). 0: anything else, notably a result whose name is SHORTER than the
    entry's: "Marienplatz Christkindlmarkt" is not "Marienplatz", "Tollwood World" is not the
    "Tollwood" of another season. Those are sites of an event, resolved by reeldex.site."""
    y = core_name(props.get("name"), payload.get("city"))
    best = 0
    for n in (payload.get("name"), payload.get("alias")):
        x = core_name(n, payload.get("city"))
        if not x or not y:
            continue
        if x == y:
            return 2
        if difflib.SequenceMatcher(None, x, y).ratio() >= 0.85 or (
            len(x) >= 4 and f" {x} " in f" {y} "
        ):
            best = 1
    return best


def _street_segment(address: str | None) -> str:
    """The street part of an address: its first comma segment ("Via Roma 12, 20121 Milano" ->
    "Via Roma 12"), so a postcode or city after the comma never reads as a house number."""
    return (address or "").split(",")[0].strip()


def _house_number(address: str | None) -> str | None:
    """House number of an address's street segment: the trailing number ("Klenzestr. 12a" ->
    "12a") or, for number-first addresses, the leading one ("12 Rue de Rivoli", "221B Baker
    Street"). None when it has none."""
    seg = _street_segment(address)
    m = re.search(r"(\d+\s*[a-zA-Z]?)(?:\s*[-/]\s*\d+\s*[a-zA-Z]?)?\s*$", seg) or re.match(
        r"\s*(\d+[a-zA-Z]?)(?=\s+[^\W\d_])", seg
    )
    return re.sub(r"\s+", "", m.group(1)).lower() if m else None


def _number_conflicts(address: str | None, props: dict) -> bool:
    """True when both name a house number and the numbers differ (a neighbouring house). A
    result range ("5-7", "5/7") covers each of its parts and every number between them."""
    want, got = _house_number(address), props.get("housenumber")
    if not want or not got:
        return False
    parts = [p for p in re.split(r"[-/;,]", re.sub(r"\s+", "", str(got)).lower()) if p]
    if want in parts:
        return False
    nums = [int(m.group()) for p in parts if (m := re.match(r"\d+", p))]
    if want.isdigit() and len(parts) > 1 and len(nums) == len(parts):
        return not min(nums) <= int(want) <= max(nums)
    return True


def _exact_rank(payload: dict, props: dict) -> int:
    """0 = not accepted, else name_rank (1 also for a street match)."""
    cities = _result_cities(props)
    city = payload.get("city")
    if city:
        city_ok = any(similar(city, c) for c in cities)
    else:  # no city on the entry: the address must name the result's city
        addr = norm(payload.get("address"))
        city_ok = bool(addr) and any(norm(c) and f" {norm(c)} " in f" {addr} " for c in cities)
    if not city_ok:
        return 0
    rank = name_rank(payload, props)
    street_ok = bool(props.get("street")) and similar(
        re.sub(r"^\d+\w*\s+|\s+\d+\w*$", "", norm(_street_segment(payload.get("address")))).strip(),
        props["street"],
    )
    # a street-only match must not land on another house of the street
    if street_ok and _house_number(payload.get("address")) and (
        _number_conflicts(payload.get("address"), props) or not props.get("housenumber")
    ):
        street_ok = False
    return max(rank, 1 if street_ok else 0)


def _exact_ok(payload: dict, props: dict) -> bool:
    return _exact_rank(payload, props) > 0


def is_area(props: dict) -> bool:
    """A district, neighbourhood, city or other administrative area, not a place on a map. A
    named square (OSM place=square, which Photon files as a locality: "Harras") is a place."""
    if props.get("osm_value") == "square":
        return False
    return (
        props.get("type") in ("locality", "district", "city", "county", "state", "country")
        or props.get("osm_key") in ("place", "boundary")
    )


def is_site_like(props: dict) -> bool:
    """Can be the site of an event: not a district or other area, not a shop or an office."""
    return not is_area(props) and props.get("osm_key") not in ("shop", "office")


def _only_sites(accepted: list) -> list:
    """Hits that can be the site of an event: no districts and areas, no shops or offices. When
    the name is exactly a district's ("Bogenhausen") the site IS that district, and a place
    that merely contains the word ("München Klinik Bogenhausen") is not it."""
    sites = [a for a in accepted if is_site_like(a[2])]
    area_exact = any(r == 2 and is_area(p) for r, _, p in accepted)
    if area_exact and not any(r == 2 for r, _, _ in sites):
        return []
    return sites


def resolve(settings: Settings, payload: dict, places_only: bool = False) -> dict | None:
    """Coordinates for a place payload, or None. Raises GeocodeUnavailable when Photon is down.

    Returns {lat, lon, label, confidence}; None = unresolved. Raises NotServed when no Photon
    instance holds the entry's country.

    Hits with the entry's own name decide: looser look-alikes ("Pasinger Viktualienmarkt" for
    "Viktualienmarkt") are ignored once one exists. Without such a hit, the look-alikes must lie
    together, and the same name in several places far apart is ambiguous (city level, with
    `ambiguous` set in the result: later steps must not guess a branch). `places_only` ignores
    districts and other areas."""
    cc = country_code(payload.get("country"))
    if cc is None or not (payload.get("name") or payload.get("city")):
        return None
    base = settings.photon_url_for(cc)
    if base is None:
        raise NotServed(cc)

    accepted: list = []
    for lang in LANGS:
        feats = [
            f for f in search(settings, base, build_query(payload), lang=lang) if _in_country(f, cc)
        ]
        accepted = [
            (rank, pt, f["properties"])
            for f in feats
            if (pt := _point(f)) and (rank := _exact_rank(payload, f.get("properties") or {}))
        ]  # fmt: skip
        if places_only:
            accepted = _only_sites(accepted)
        if accepted or not feats:
            break
    if accepted:
        top = max(r for r, _, _ in accepted)
        accepted = [a for a in accepted if a[0] == top]
        first = accepted[0][1]
        if all(distance_km(first, pt) <= AMBIGUOUS_KM for _, pt, _ in accepted):
            _, pt, props = accepted[0]
            return {"lat": pt[0], "lon": pt[1], "label": label_of(props), "confidence": "exact"}
        res = _city_level(settings, base, cc, payload)  # same name in places far apart
        return res and {**res, "ambiguous": True}
    return _city_level(settings, base, cc, payload)


def _city_level(settings: Settings, base: str, cc: str, payload: dict) -> dict | None:
    city = payload.get("city")
    if not city:
        return None
    hits: list = []
    for lang in LANGS:
        feats = search(
            settings, base, f"{city}, {payload.get('country')}", layer=CITY_LAYERS, lang=lang
        )
        hits = [
            (pt, f["properties"])
            for f in feats
            if _in_country(f, cc) and (pt := _point(f))
            and similar(city, (f.get("properties") or {}).get("name"))
        ]  # fmt: skip
        if hits or not feats:
            break
    same = [h for h in hits if norm(h[1].get("name")) == norm(city)]
    hits = same or hits  # "Garching bei München" must not compete with "München"
    if not hits:
        return None
    first = hits[0][0]
    if any(distance_km(first, pt) > 15 for pt, _ in hits):  # two different towns of that name
        return None
    pt, props = hits[0]
    return {"lat": pt[0], "lon": pt[1], "label": label_of(props), "confidence": "city"}


def is_city_entry(payload: dict | None) -> bool:
    """The entry IS a city (named like its city, or of kind city): the city centre is its
    exact position."""
    p = payload or {}
    return norm(p.get("kind")) == "city" or (
        bool(norm(p.get("name"))) and norm(p.get("name")) == norm(p.get("city")))


def is_pin(geo_confidence: str | None, payload: dict | None) -> bool:
    """Whether a located entry may be drawn as a position: a city-level result is only the
    city centre (Marienplatz, for Munich), which is not where such a place is."""
    return geo_confidence != "city" or is_city_entry(payload)


def maps_url(payload: dict) -> str | None:
    """Google Maps search link from name, address and city (a plain link: no API is called)."""
    parts = [payload.get(k) for k in ("name", "address", "city")]
    q = ", ".join(" ".join(str(p).split()) for p in parts if p)
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(q)}" if q else None


def plausible_correction(
    original: str | None, corrected: str | None, city: str | None = None
) -> bool:
    """A spelling correction (ASR mishearing), not a different venue: close in spelling, and no
    distinctive word of the original may be missing from the corrected name ("Zum Goldenen
    Einhorn Hirsch" is not "Zum Goldenen Hirsch")."""
    x, y = norm(original), norm(corrected)
    if not x or not y:
        return False
    x = " ".join(w for w in x.split() if w not in set(norm(city).split())) or x
    if not (similar(x, y) or difflib.SequenceMatcher(None, x, y).ratio() >= 0.6):
        return False
    skip = GENERIC_WORDS
    theirs = y.split()
    return all(
        any(difflib.SequenceMatcher(None, w, v).ratio() >= 0.75 for v in theirs)
        for w in x.split()
        if len(w) >= 4 and w not in skip
    )


def _street_of(address: str) -> str:
    return re.sub(r"[\s,]*\d+\s*[a-zA-Z]?(?:\s*[-/]\s*\d+\s*[a-zA-Z]?)?\s*$", "", address).strip()


def _street_key(street: str) -> str:
    """Normalized street name, German abbreviation expanded ("Klenzestr." = "Klenzestraße")."""
    n = norm(street)
    n = re.sub(r"\bstr\b", "strasse", n)
    return re.sub(r"(?<=[a-z])str\b", "strasse", n)


def infer_country(settings: Settings, city: str) -> str | None:
    """Country name of `city` from the default Photon instance (entries that name a city but no
    country), or None when Photon does not know the city."""
    try:
        feats = search(settings, settings.photon_url, city, layer="city", lang="en")
    except GeocodeUnavailable:
        return None
    for f in feats:
        props = f.get("properties") or {}
        names = [props.get("name"), *_result_cities(props)]
        if props.get("country") and any(similar(city, c) for c in names):
            return props["country"]
    return None


def _same_city(settings: Settings, base: str, a: str, b: str) -> bool:
    """`a` and `b` name the same city, also across languages ("München" / "Munich"): Photon's
    city hits for `a` in each language must include a name similar to `b`."""
    if similar(a, b) or norm(b) in norm(a):
        return True
    for lang in LANGS:
        for f in search(settings, base, a, layer="city", lang=lang):
            props = f.get("properties") or {}
            if any(similar(b, c) for c in [props.get("name"), *_result_cities(props)]):
                return True
    return False


def verify_web_address(settings: Settings, base: str, cc: str, payload: dict, wa) -> dict | None:
    """Photon-check an address proposed from the web: needs a street-level hit in the right city
    (the entry's city if it has one, else the proposed one). None = not verified."""
    # The proposed city is not compared directly ("München" vs "Munich"); Photon's result must
    # lie in the entry's city instead (its results carry the name in every queried language).
    city = payload.get("city") or wa.city
    if not city or (wa.city and not _same_city(settings, base, wa.city, city)):
        return None
    street = _street_key(_street_of(wa.address))
    if not norm(street):
        return None
    query = ", ".join(
        p for p in (wa.address, " ".join(x for x in (wa.postcode, city) if x),
                    payload.get("country")) if p
    )  # fmt: skip
    accepted: list = []
    for lang in LANGS:
        feats = [f for f in search(settings, base, query, lang=lang) if _in_country(f, cc)]
        for f in feats:
            props = f.get("properties") or {}
            pt = _point(f)
            if not pt or not props.get("street"):
                continue
            if not similar(street, _street_key(props["street"])):
                continue
            if _number_conflicts(wa.address, props):
                continue  # a neighbouring house is not the address
            if not any(similar(city, c) for c in _result_cities(props)):
                continue
            accepted.append((pt, props))
        if accepted or not feats:
            break
    if not accepted:
        return None
    accepted.sort(key=lambda a: 0 if a[1].get("housenumber") else 1)  # house-level first
    first = accepted[0][0]
    if any(distance_km(first, pt) > AMBIGUOUS_KM for pt, _ in accepted):
        return None
    pt, props = accepted[0]
    return {"lat": pt[0], "lon": pt[1], "label": label_of(props), "confidence": "exact"}


def web_fallback(
    settings: Settings, base: str, cc: str, payload: dict, gate: SearchGate | None = None
) -> dict | None:
    """Result dict (like resolve) plus `payload_update`, or None when the web gave nothing
    that Photon confirms. The venue name may only change by a plausible spelling correction:
    a proposal for a clearly different name is a different venue and is rejected."""
    old = payload.get("name") or payload.get("title")
    for query in search_queries(payload):
        wa = lookup_address(settings, payload, query, gate)
        if wa is None:
            continue
        same = plausible_correction(old, wa.name, payload.get("city"))
        if norm(wa.name) != norm(old) and not same:
            log(logger, logging.INFO, "web fallback: proposed venue name differs, rejected",
                query=query[:80])  # fmt: skip
            continue
        res = verify_web_address(settings, base, cc, payload, wa)
        if res is None:
            log(logger, logging.INFO, "web fallback: address not confirmed by Photon",
                query=query[:80])  # fmt: skip
            continue
        update: dict = {"address": wa.address}
        if norm(wa.name) != norm(old):
            update["name"] = wa.name
            if not payload.get("alias"):
                update["alias"] = old
        return {**res, "source": "web", "payload_update": update}
    return None


@dataclass
class _PoiAddress:
    """The POI venue address in the shape verify_web_address expects."""

    address: str
    city: str | None
    postcode: str | None = None


def poi_resolve(settings: Settings, base: str, cc: str, payload: dict, poi: dict) -> dict | None:
    """Coordinates for a place from the creator's POI address, confirmed by Photon in the same
    city (like the web fallback), or None. Result carries `payload_update` and source "poi"."""
    wa = _PoiAddress(address=poi["address"], city=poi.get("city"))
    res = verify_web_address(settings, base, cc, payload, wa)
    if res is None:
        log(logger, logging.INFO, "poi address not confirmed by Photon")
        return None
    update = {} if payload.get("address") else {"address": poi["address"]}
    return {**res, "source": "poi", "payload_update": update}


def _poi_fits(payload: dict, poi: dict, key: str) -> bool:
    """A POI city is not applied to an entry whose country is another one than the POI's."""
    if key != "city" or not payload.get("country") or not poi.get("country"):
        return True
    a, b = country_code(payload["country"]), country_code(poi["country"])
    return a is None or b is None or a == b


def poi_match_id(rows, poi: dict | None):
    """Id of the one place whose name clearly matches the POI venue name, else None."""
    if not is_venue(poi):
        return None
    hits = [
        r["id"] for r in rows
        if similar((r["payload"] or {}).get("name") or (r["payload"] or {}).get("title"),
                   poi["name"])
    ]  # fmt: skip
    return hits[0] if len(hits) == 1 else None


def enrich_places(conn, entry_ids, poi: dict | None = None) -> None:
    """Inherit missing city/country from the most common value among the sibling places, then
    from the post's POI, and set payload.maps_url. Safe to repeat."""
    poi = clean_poi(poi)
    rows = [
        r for eid in entry_ids
        if (r := conn.execute(
            "SELECT id, payload FROM entries WHERE id = %s AND type = 'place' FOR UPDATE",
            (eid,),
        ).fetchone())
    ]  # fmt: skip
    common = {}
    for k in ("city", "country"):
        c = Counter(" ".join(r["payload"][k].split()) for r in rows if r["payload"].get(k))
        common[k] = c.most_common(1)[0][0] if c else None
    for r in rows:
        p = dict(r["payload"])
        for k, v in common.items():
            if v and not p.get(k):
                p[k] = v
        for k in ("country", "city"):  # POI: lower priority than own and sibling values
            if poi and poi.get(k) and not p.get(k) and _poi_fits(p, poi, k):
                p[k] = poi[k]
        url = maps_url(p)
        if url:
            p["maps_url"] = url
        if p != r["payload"]:
            conn.execute("UPDATE entries SET payload = %s WHERE id = %s", (Jsonb(p), r["id"]))


def osm_url(lat: float, lon: float) -> str:
    return f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}#map=16/{lat:.6f}/{lon:.6f}"


def locate_entry(
    conn, settings: Settings, eid, payload: dict, gate: SearchGate,
    poi: dict | None = None, poi_eid=None,
) -> dict | None:  # fmt: skip
    """Best position for one place payload, or None. Raises NotServed / GeocodeUnavailable.

    Order: Photon by name; the creator's POI address; the site of an event (site.py: LLM names
    the site, Photon places it); the web address search. Each later step only runs while the
    result is still city level or missing, and only a Photon-confirmed result is ever used."""
    from . import site  # imported late: site builds on this module

    res = resolve(settings, payload)

    def open_(r):
        return r is None or r["confidence"] == "city"

    cc = country_code(payload.get("country"))
    base = settings.photon_url_for(cc) if cc else None
    ambiguous = bool(res and res.get("ambiguous"))
    if poi_eid == eid and open_(res) and base:
        res = poi_resolve(settings, base, cc, payload, poi) or res
    if open_(res) and payload.get("city"):
        ctx = site.gather_context(conn, eid, payload)
        found = site.resolve_hints(settings, payload, ctx)  # "(Harras)": the name's venue
        found = found or site.resolve_site(settings, payload, ctx, gate)
        found = found or site.resolve_hints(settings, payload, ctx, strict=True)  # no model
        if found:
            log(logger, logging.INFO, "geocode: position from the event's site",
                site=found["site"][:60])  # fmt: skip
            res = {k: v for k, v in found.items() if k != "site"}
    # a name that exists in several places far apart is never settled by a web guess
    if settings.search_url and open_(res) and base and not ambiguous:
        res = web_fallback(settings, base, cc, payload, gate) or res
    return res


def _settled(row: dict, sig: str) -> bool:
    """True when the last attempt stands: same query and it ended exactly. City-level and
    unresolved entries are tried again whenever geocoding runs (Re-index), because the logic and
    the web keep improving. A location the owner removed by hand (no result, never geocoded) is
    left alone."""
    if row["geo_query"] != sig:
        return False
    if row["geo_confidence"] == "exact":
        return True
    return row["geo_confidence"] is None and row["geocoded_at"] is None


def geocode_entries(
    conn, settings: Settings, entry_ids, force: bool = False, poi: dict | None = None
) -> dict:
    """Geocode place entries by id. Skips entries whose query is unchanged since an exact result
    (unless `force`); city-level and unresolved ones are retried each time. A manual location is
    never touched. Photon down: stop, leave the remaining entries untouched.
    Returns counts: {exact, city, none, skipped, unserved, unavailable, deferred}; `deferred`
    entries stayed open only because web search was temporarily unavailable (they are retried
    on the next run, nothing about them is recorded as final)."""
    out = {"exact": 0, "city": 0, "none": 0, "skipped": 0, "unserved": 0,
           "unavailable": 0, "deferred": 0}
    if settings.geocoder != "photon":
        return out
    poi = clean_poi(poi)
    poi_eid = None
    if is_venue(poi):
        poi_eid = poi_match_id(
            [r for eid in entry_ids if (r := conn.execute(
                "SELECT id, payload FROM entries WHERE id = %s AND type = 'place'", (eid,)
            ).fetchone())], poi)  # fmt: skip
    gate = SearchGate(settings)
    for eid in entry_ids:
        row = conn.execute(
            "SELECT id, payload, geo_query, geo_source, geo_confidence, geocoded_at FROM entries "
            "WHERE id = %s AND type = 'place' FOR UPDATE", (eid,),
        ).fetchone()  # fmt: skip
        if row is None:
            continue
        if row["geo_source"] == MANUAL:  # the owner's word beats every automatic result
            out["skipped"] += 1
            continue
        payload = dict(row["payload"])
        sig = query_signature(payload)
        if not force and _settled(row, sig):
            out["skipped"] += 1
            continue
        if payload.get("city") and not payload.get("country"):
            inferred = infer_country(settings, payload["city"])
            if inferred:
                payload["country"] = inferred
        denied = gate.denied
        try:
            res = locate_entry(conn, settings, eid, payload, gate, poi, poi_eid)
        except NotServed as e:
            log(logger, logging.INFO, "geocode skipped: country not loaded in Photon",
                country=str(e))  # fmt: skip
            out["unserved"] += 1
            continue
        except GeocodeUnavailable as e:
            log(logger, logging.WARNING, "geocode skipped: Photon unavailable", error=str(e)[:200])
            out["unavailable"] += 1
            break
        if res and res.get("payload_update"):
            payload.update(res["payload_update"])
        url = maps_url(payload)
        if url:
            payload["maps_url"] = url
        source = (res.get("source") or "photon") if res else None
        deferred = gate.denied > denied and (res is None or res["confidence"] == "city")
        conn.execute(
            "UPDATE entries SET payload = %s, lat = %s, lon = %s, geo_label = %s, "
            "geo_source = %s, geo_confidence = %s, geocoded_at = now(), geo_query = %s, "
            "dup_scanned_at = NULL "  # the place may have moved: compare it again
            "WHERE id = %s AND geo_source IS DISTINCT FROM 'manual'",
            (Jsonb(payload), res and res["lat"], res and res["lon"], res and res["label"],
             source, res and res["confidence"], None if deferred else query_signature(payload),
             eid),
        )  # fmt: skip
        out["deferred"] += deferred
        out[res["confidence"] if res else "none"] += 1
    return out


def deferred_ids(conn, min_age_s: float, limit: int) -> list:
    """Ids of places whose last attempt ended open only because web search was denied
    (geo_query NULL, but geocoded_at set), oldest attempt first. Never a manual location, an
    exact one, or one the owner removed (that has geocoded_at NULL)."""
    rows = conn.execute(
        "SELECT id FROM entries WHERE type = 'place' AND geo_query IS NULL "
        "AND geocoded_at IS NOT NULL AND geo_source IS DISTINCT FROM %s "
        "AND geo_confidence IS DISTINCT FROM 'exact' "
        "AND geocoded_at < now() - make_interval(secs => %s) "
        "ORDER BY geocoded_at, id LIMIT %s",
        (MANUAL, min_age_s, limit),
    ).fetchall()
    return [r["id"] for r in rows]


def retry_deferred(conn, settings: Settings, limit: int, min_age_s: float) -> dict:
    """Run the lookup again for a few deferred places (any user). Bounded: `limit` places, each
    at most once per `min_age_s`, the search budget of one geocode run. Does not commit. The
    counts are those of geocode_entries; `deferred` > 0 means search was still unavailable."""
    ids = deferred_ids(conn, min_age_s, limit)
    if not ids:
        return {"exact": 0, "city": 0, "none": 0, "skipped": 0, "unserved": 0,
                "unavailable": 0, "deferred": 0}
    return geocode_entries(conn, settings, ids)


def valid_coords(lat, lon) -> tuple[float, float] | None:
    """(lat, lon) as floats when both are finite and on the globe, else None."""
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    on_globe = abs(la) <= 90 and abs(lo) <= 180  # False for NaN too
    return (la, lo) if on_globe else None


def set_manual(conn, uid, entry_id, lat: float, lon: float, label: str | None) -> bool:
    """Store a hand-set location on the user's place entry (does not commit). False when the
    entry does not exist, is not a place or belongs to someone else. geo_query is NULL: a
    manual location never takes part in the "query unchanged" skip."""
    label = "".join(c for c in (label or "") if c.isprintable()).strip()[:LABEL_MAX] or None
    cur = conn.execute(
        "UPDATE entries SET lat = %s, lon = %s, geo_label = %s, geo_source = %s, "
        "geo_confidence = 'exact', geocoded_at = now(), geo_query = NULL, dup_scanned_at = NULL "
        "WHERE id = %s AND user_id = %s AND type = 'place'",
        (lat, lon, label, MANUAL, entry_id, uid),
    )
    return cur.rowcount == 1


def clear_location(conn, uid, entry_id) -> bool:
    """Remove the location of the user's place entry (does not commit). A manual one is cleared
    completely, geo_query too, so the next geocode run tries the entry again. An automatic one
    keeps its geo_query: the owner removed a wrong result, so it is not silently redone (only
    `geocode --force` does). False when there is no such place."""
    cur = conn.execute(
        "UPDATE entries SET lat = NULL, lon = NULL, geo_label = NULL, geo_confidence = NULL, "
        "geocoded_at = NULL, dup_scanned_at = NULL, "
        "geo_query = CASE WHEN geo_source = %s THEN NULL ELSE geo_query END, "
        "geo_source = NULL "
        "WHERE id = %s AND user_id = %s AND type = 'place'",
        (MANUAL, entry_id, uid),
    )
    return cur.rowcount == 1


def suggest(settings: Settings, query: str, lang: str | None = None) -> list[dict]:
    """Photon hits for a free-text place search by the owner: [{label, lat, lon}].

    Uses the default instance and every extra one (`photon_urls`), no retries and a short timeout
    (a person is waiting). Raises GeocodeUnavailable when no instance answered (or none is
    configured), so the caller can fall back to entering coordinates."""
    if settings.geocoder != "photon" or not query.strip():
        raise GeocodeUnavailable("geocoder not configured")
    bases = [settings.photon_url]
    for part in settings.photon_urls.split(","):
        url = part.partition("=")[2].strip()
        if url and url not in bases:
            bases.append(url)
    quick = settings.model_copy(
        update={"geocode_retries": 0, "geocode_timeout_s": min(settings.geocode_timeout_s, 5.0)}
    )
    out: list[dict] = []
    answered = False
    last: Exception | None = None
    for base in bases:
        try:
            feats = search(quick, base, query.strip(), lang=lang)
        except GeocodeUnavailable as e:
            last = e
            continue
        answered = True
        for f in feats:
            pt = _point(f)
            label = label_of(f.get("properties") or {})
            if pt and label and not any(o["label"] == label and o["lat"] == pt[0] for o in out):
                out.append({"label": label, "lat": pt[0], "lon": pt[1]})
    if not answered:
        raise GeocodeUnavailable(str(last))
    return out[:SUGGEST_LIMIT]
