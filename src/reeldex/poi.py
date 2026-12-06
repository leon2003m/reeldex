"""Creator-set location tag ("POI") of a post: normalisation shared by fetch, extract, geocode.

The tag is stored in `sources.meta["poi"]` as a small flat dict of strings (see FIELDS). It is
optional and untrusted-ish (the creator sets it, the platform page carries it): every reader goes
through `clean_poi`, which returns None for anything that is not a usable dict.
"""

import re

FIELDS = ("name", "address", "city", "province", "country", "category")
MAX_LEN = 200

# TikTok itemStruct.poi key variants (first non-empty string wins) per normalised field.
_ALIASES = {
    "name": ("name", "poiName", "title"),
    "address": ("address", "poiAddress"),
    "city": ("city", "cityName"),
    "province": ("province", "state"),
    "country": ("country", "countryName", "countryCode"),
    "category": ("ttTypeNameTiny", "ttTypeNameMedium", "category"),
}  # fmt: skip

# ttTypeNameTiny values of an area tag (city/region), not a venue. Real TikTok city tag:
# {"name": "Munich", "address": "Bavaria, Germany", "city": "", "cityCode": "3220838",
#  "countryCode": "2921044", "ttTypeNameTiny": "City", "ttTypeNameSuper": "Place and Address"}
# (cityCode/countryCode are GeoNames ids, hence numeric values are dropped).
AREA_TYPES = frozenset({"city", "town", "village", "district", "county", "province", "state",
                        "region", "country", "neighborhood", "neighbourhood"})  # fmt: skip


def _text(v) -> str:
    return re.sub(r"\s+", " ", v).strip()[:MAX_LEN] if isinstance(v, str) else ""


def clean_poi(raw) -> dict | None:
    """Flat {name, address, city, province, country, category} of non-empty strings, or None.

    Never raises. Non-dict input, wrong types and all-empty values give None."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for field, keys in _ALIASES.items():
        for k in keys:
            if (t := _text(raw.get(k))) and not t.isdigit():  # numeric = GeoNames id
                out[field] = t
                break
    if is_area(out):
        # "Munich" / "Bavaria, Germany": the name is the place, the address its parents.
        if out.get("category", "").casefold() == "city" and out.get("name"):
            out.setdefault("city", out["name"])
        parts = [x.strip() for x in out.get("address", "").split(",") if x.strip()]
        if parts and len(parts) >= 2:
            out.setdefault("country", parts[-1])
    if not (out.get("name") or out.get("address") or out.get("city") or out.get("country")):
        return None
    return out


def is_area(poi: dict | None) -> bool:
    """City/region tag (by TikTok's type name), never a venue."""
    return bool(poi) and (poi.get("category") or "").casefold() in AREA_TYPES


def is_venue(poi: dict | None) -> bool:
    """A venue has a name and a street address and is not an area tag; a city-only tag has
    neither a distinct name nor an address."""
    if not poi or is_area(poi) or not poi.get("address") or not poi.get("name"):
        return False
    return poi["name"].casefold() != (poi.get("city") or "").casefold()
