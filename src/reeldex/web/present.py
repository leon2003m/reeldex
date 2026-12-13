"""Pure presentation helpers for the web UI (no I/O): title cleaning, highlight dedupe, labels."""

import re
from collections.abc import Mapping
from datetime import datetime
from urllib.parse import urlencode

from .i18n import MONTHS, MONTHS_LONG, N_, WEEKDAYS, WEEKDAYS_LONG, current_lang, gettext
from .i18n import short_date as _short_date

TYPE_ORDER = ("place", "tool", "idea", "recipe")
TYPE_LABEL = {
    "place": (N_("Place"), N_("Places")), "tool": (N_("Tool"), N_("Tools")),
    "idea": (N_("Idea"), N_("Ideas")), "recipe": (N_("Recipe"), N_("Recipes")),
}  # fmt: skip
# The fixed "kind" values of a place (extraction prompt): stored in English, shown translated
PLACE_KIND_LABEL = {
    "bar": (N_("Bar"), N_("Bars")), "restaurant": (N_("Restaurant"), N_("Restaurants")),
    "cafe": (N_("Cafe"), N_("Cafes")), "club": (N_("Club"), N_("Clubs")),
    "sight": (N_("Sight"), N_("Sights")), "activity": (N_("Activity"), N_("Activities")),
    "shop": (N_("Shop"), N_("Shops")), "hotel": (N_("Hotel"), N_("Hotels")),
    "other": (N_("Other"), N_("Other")),
}  # fmt: skip
PLATFORM_LABEL = {"tiktok": "TikTok", "instagram": "Instagram", "youtube": "YouTube",
                  "reddit": "Reddit", "web": "Web"}  # fmt: skip


class _Labels(Mapping):
    """A read-only dict whose values are translated into the request language on access."""

    def __init__(self, data: dict[str, str]):
        self._data = data

    def __getitem__(self, key):
        return gettext(self._data[key])

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)


STATUS_LABEL = _Labels({"queued": N_("Queued"), "processing": N_("Processing…"),
                        "running": N_("Processing…"), "failed": N_("Failed")})  # fmt: skip

# What a saved link is when it is not a video (sources.meta.kind, see reeldex.kinds)
KIND_LABEL = _Labels({"article": N_("Article"), "photos": N_("Photos"), "thread": N_("Thread"),
                      "bookmark": N_("Bookmark")})  # fmt: skip

# "Anzeige | ...", "Werbung: ...", "#ad ...", "Sponsored | ..." at the very start of a caption.
_AD_RE = re.compile(
    r"^\s*(?:#\s*(?:ad|anzeige|werbung|sponsored)\b"
    r"|(?:anzeige|werbung)\s*(?=[|:–—-])"
    r"|(?:ad|sponsored)\s*(?=[|:]))[\s|:–—-]*",
    re.IGNORECASE,
)
_VIDEO_BY_RE = re.compile(r"^video by\s+(\S+)\s*$", re.IGNORECASE)


def clean_title(title: str | None, author: str | None = None) -> dict:
    """A source caption made presentable.

    Returns {"text", "ad", "raw", "generic"}: `text` is the cleaned title (ad label stripped,
    whitespace collapsed, emoji kept); `ad` says a label was stripped; if the caption is only
    "Video by {handle}" (or empty) `text` is the author, `generic` is True and `raw` is the
    caption (to show as meta instead).
    """
    raw = " ".join((title or "").split())
    ad = False
    m = _AD_RE.match(raw)
    if m:
        ad = True
        raw = raw[m.end():].strip()
    v = _VIDEO_BY_RE.match(raw)
    if v or not raw:
        who = (author or "").strip() or (v.group(1) if v else "")
        return {"text": who or gettext("(untitled)"), "ad": ad, "raw": raw if v else "",
                "generic": True}
    return {"text": raw, "ad": ad, "raw": raw, "generic": False}


def _contains_word(hay: str, needle: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", hay) is not None


def dedupe_highlights(items: list[str]) -> list[str]:
    """Drop near-duplicate AI highlights, keeping order.

    1. case-insensitive repeats go;
    2. "Name (Thing)" goes when "Thing" is itself an item ("Coffias (Coffee)" + "Coffee");
    3. an item that is contained in another, longer item goes ("Kicker" + "Kicker (foosball)",
       "Beer" + "Augustiner Helles Beer").
    """
    seen: set[str] = set()
    uniq: list[str] = []
    for it in items:
        t = " ".join(str(it).split())
        if t and t.casefold() not in seen:
            seen.add(t.casefold())
            uniq.append(t)
    lows = {t.casefold() for t in uniq}

    def paren_repeats(t: str) -> bool:
        m = re.search(r"\(([^()]+)\)\s*$", t)
        return bool(m) and m.group(1).strip().casefold() in lows and m.group(1).strip() != t

    step2 = [t for t in uniq if not paren_repeats(t)]
    out = []
    for t in step2:
        tl = t.casefold()
        if any(o is not t and len(o) > len(t) and _contains_word(o.casefold(), tl) for o in step2):
            continue
        out.append(t)
    return out


def cap(s) -> str:
    """Capitalise the first letter only ("AI technique" stays, "software" -> "Software")."""
    s = str(s or "").strip()
    return s[:1].upper() + s[1:]


def type_label(t: str, plural: bool = False) -> str:
    return gettext(TYPE_LABEL.get(t, (cap(t), cap(t) + "s"))[1 if plural else 0])


def category_label(cat: str, typ: str | None = None) -> str:
    """Sidebar label for a category; places read as plurals ("Bars"), the rest as written."""
    if typ == "place" and str(cat or "").strip().casefold() in PLACE_KIND_LABEL:
        return place_kind_label(cat, plural=True)
    c = cap(cat)
    if typ == "place" and c and not c.endswith("s"):
        return c + "s"
    return c


def place_kind_label(kind, plural: bool = False) -> str:
    """A place's kind in the UI language; anything outside the fixed set stays as written."""
    labels = PLACE_KIND_LABEL.get(str(kind or "").strip().casefold())
    return gettext(labels[1 if plural else 0]) if labels else cap(kind)


# The seed kinds (entrykinds.SEEDS) are stored in English and shown translated; a kind the
# pipeline coined is shown as stored.
KIND_SEED_LABEL = {
    "tool": N_("Tool"), "product": N_("Product"), "hardware": N_("Hardware"),
    "model": N_("Model"), "recipe": N_("Recipe"), "routine": N_("Routine"),
    "technique": N_("Technique"), "how to": N_("How-to"), "idea": N_("Idea"),
}  # fmt: skip


def kind_name(label, key: str | None = None) -> str:
    """A kind's label for the UI: seeds translated, others capitalised as stored."""
    msg = KIND_SEED_LABEL.get(key if key is not None else str(label or "").casefold())
    return gettext(msg) if msg else cap(label)


def entry_kind(e: dict) -> str:
    p = e.get("payload") or {}
    if e.get("type") != "place" and e.get("kind_label"):
        return kind_name(e["kind_label"])
    kind = p.get("kind") or p.get("category") or ""
    return place_kind_label(kind) if e.get("type") == "place" else cap(kind)


def entry_meta(e: dict) -> str:
    """Second line of a list row: "Kind · address" / "Kind · city", a tool's category, else the
    start of the summary."""
    p = e.get("payload") or {}
    if e.get("type") == "place":
        where = str(p.get("address") or p.get("city") or "").strip()
        return " · ".join(x for x in (entry_kind(e), where) if x)
    if e.get("kind_label"):
        return kind_name(e["kind_label"])
    return cap(p.get("category") or "") or " ".join(str(p.get("summary") or "").split())


def entry_type_line(e: dict) -> str:
    kind = entry_kind(e)
    t = type_label(e.get("type", ""))
    if e.get("type") == "recipe" and e.get("kind_label") and \
            str(e["kind_label"]).casefold() != "recipe":
        t = gettext("How-to")  # a how-to of another kind than the food recipe
    return f"{t} · {kind}" if kind and kind.lower() != t.lower() else t


def initial(name: str) -> str:
    return (name or "").strip()[:1].upper() or "?"


def filesize(n) -> str:
    """Bytes as a short size: 0 B, 12.3 MB, 1.4 GB (powers of 1024)."""
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def short_date(dt, now: datetime | None = None) -> str:
    """"8 Nov" / "8. Nov." in the request language (with the year when it is not this year)."""
    return _short_date(dt, now)


def platform_label(p: str | None) -> str:
    return PLATFORM_LABEL.get((p or "").lower(), cap(p))


def qurl(path: str, **params) -> str:
    """path + ?query of the non-empty params (stable order, urlencoded)."""
    q = urlencode([(k, v) for k, v in params.items() if v not in (None, "", False)])
    return f"{path}?{q}" if q else path


# ---- dates of an entry --------------------------------------------------------------------------


def _day(d, lang: str) -> str:
    return f"{d.day}. {MONTHS[lang][d.month - 1]}" if lang == "de" else (
        f"{d.day} {MONTHS[lang][d.month - 1]}")


def day_text(d, today=None) -> str:
    """"24 Nov" / "24. Nov." (the year too unless it is `today`'s year; no `today`: always)."""
    if not d:
        return ""
    s = _day(d, current_lang.get())
    return s if today is not None and d.year == today.year else f"{s} {d.year}"


def span_text(r, today=None) -> str:
    """A date range as text: "28 Nov", "28-29 Nov", "24 Nov - 23 Dec 2026" (the year is left out
    for the current year when `today` is given; shown on both ends when they differ)."""
    s, e = r["starts_on"], r["ends_on"]
    lang = current_lang.get()
    year = "" if today is not None and e.year == today.year and s.year == e.year else (
        f" {e.year}")
    if s == e:
        return day_text(s, today)
    if s.year == e.year and s.month == e.month:
        head = f"{s.day}.\u2013{_day(e, lang)}" if lang == "de" else f"{s.day}\u2013{_day(e, lang)}"
        return head + year
    first = _day(s, lang) + (f" {s.year}" if s.year != e.year else "")
    return f"{first} \u2013 {_day(e, lang)}{year}"


def time_text(r) -> str:
    """"11:00-21:30" / "11:00" / "" (all day)."""
    st, et = r.get("start_time"), r.get("end_time")
    if not st:
        return ""
    return f"{st:%H:%M}" + (f"\u2013{et:%H:%M}" if et else "")


def month_text(d, today=None) -> str:
    name = MONTHS_LONG[current_lang.get()][d.month - 1]
    return name if today is not None and d.year == today.year else f"{name} {d.year}"


def weekday_text(d, long: bool = False) -> str:
    """"Sat" / "Saturday" (German: "Sa" / "Samstag")."""
    return (WEEKDAYS_LONG if long else WEEKDAYS)[current_lang.get()][d.weekday()]


def date_long(d) -> str:
    """"Saturday, 5 December" / "Samstag, 5. Dezember" (the year when it is not given by the
    caller's context: always shown, the calendar can be anywhere)."""
    lang = current_lang.get()
    dot = "." if lang == "de" else ""
    return f"{weekday_text(d, True)}, {d.day}{dot} {MONTHS_LONG[lang][d.month - 1]} {d.year}"
