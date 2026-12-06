"""Recipe quantities: US/imperial -> metric and servings scaling. Pure text in, text out.

No model, no guessing about food: a cup of flour is NOT turned into grams (there is no density
table); the parenthetical grams the recipe already carries are used when present, else millilitres.
Spoons stay spoons ("tbsp"/"tsp", in German "EL"/"TL"). Anything this module does not recognise is
left exactly as it was, and no input makes it raise.

Entry points: `transform(text, ...)` for one string, `scale_servings(text, factor)`,
`servings_count(text)`.
"""

import re
from dataclasses import dataclass

# ---- numbers ------------------------------------------------------------------------------

_FRAC = {"½": 0.5, "⅓": 1 / 3, "⅔": 2 / 3, "¼": 0.25, "¾": 0.75, "⅕": 0.2, "⅖": 0.4, "⅗": 0.6,
         "⅘": 0.8, "⅙": 1 / 6, "⅚": 5 / 6, "⅛": 0.125, "⅜": 0.375, "⅝": 0.625, "⅞": 0.875}
_FC = "".join(_FRAC)
_NUM = (rf"(?:\d+\s*[{_FC}]|[{_FC}]|\d+\s+\d+/\d+|\d+/\d+|\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?"
        rf"|\d+(?:\.\d+|,\d{{1,2}}(?!\d))?)")
_RANGE_SEP = r"(?:\s*[-–—]\s*|\s+to\s+)"

# unit -> (class, canonical). Longest alternatives first (see _UNIT_RE).
_UNITS: dict[str, tuple[str, str]] = {}


def _reg(cls: str, canon: str, *names: str) -> None:
    for n in names:
        _UNITS[n] = (cls, canon)


_reg("weight", "lb", "lb", "lbs", "pound", "pounds")
_reg("weight", "oz", "oz", "ounce", "ounces")
_reg("vol", "floz", "fl oz", "fl. oz", "fl.oz", "fluid ounce", "fluid ounces")
_reg("vol", "cup", "cup", "cups")
_reg("vol", "pint", "pint", "pints", "pt")
_reg("vol", "quart", "quart", "quarts", "qt")
_reg("vol", "gallon", "gallon", "gallons", "gal")
_reg("len", "in", "inch", "inches")
_reg("spoon", "tbsp", "tbsp", "tbs", "tablespoon", "tablespoons")
_reg("spoon", "tsp", "tsp", "teaspoon", "teaspoons")
_reg("mass", "g", "g", "gram", "grams")
_reg("mass", "kg", "kg", "kilogram", "kilograms")
_reg("volm", "ml", "ml", "milliliter", "milliliters", "millilitre", "millilitres")
_reg("volm", "l", "l", "liter", "liters", "litre", "litres")
_reg("lenm", "cm", "cm")
_reg("lenm", "mm", "mm")

_TEMP_F = r"(?:°\s*F|º\s*F|℉|degrees?\s+F(?:ahrenheit)?)"
_TEMP_C = r"(?:°\s*C|º\s*C|℃|degrees?\s+C(?:elsius)?)"

_UNIT_ALT = "|".join(re.escape(u).replace(r"\ ", r"\s+")
                     for u in sorted(_UNITS, key=len, reverse=True))
_QTY_RE = re.compile(
    rf"(?<![\w.,/])(?P<n1>{_NUM})(?:(?P<sep>{_RANGE_SEP})(?P<n2>{_NUM}))?"
    rf"(?:\s*(?P<tf>{_TEMP_F})|\s*(?P<tc>{_TEMP_C})|\s*(?P<unit>{_UNIT_ALT})(?![A-Za-z])|(?P<none>))",
    re.IGNORECASE)

# What may sit between an imperial quantity and its metric twin: "1 lb (450 g)", "350°F / 175°C".
_AFTER_PAREN = re.compile(r"\s*\(\s*")
_AFTER_SLASH = re.compile(r"\s*(?:/|=|or)\s*")


def parse_number(s: str) -> float | None:
    """'1 1/2', '1½', '½', '2.5', '2,5', '3/4' -> float; None when it is none of these."""
    s = s.strip()
    try:
        if not s:
            return None
        if s[-1] in _FRAC:
            head = s[:-1].strip()
            return (float(head) if head else 0.0) + _FRAC[s[-1]]
        m = re.fullmatch(r"(\d+)\s+(\d+)/(\d+)", s)
        if m:
            return int(m[1]) + int(m[2]) / int(m[3])
        m = re.fullmatch(r"(\d+)/(\d+)", s)
        if m:
            return int(m[1]) / int(m[2])
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", s):
            return float(s.replace(",", ""))
        return float(s.replace(",", "."))
    except (ValueError, ZeroDivisionError):
        return None


@dataclass
class _Q:
    start: int
    end: int
    a: float
    b: float | None
    sep: str
    cls: str  # weight vol len spoon mass volm lenm temp_f temp_c count
    canon: str


def _match(m: re.Match) -> _Q | None:
    a = parse_number(m["n1"])
    b = parse_number(m["n2"]) if m["n2"] else None
    if a is None or (m["n2"] and b is None):
        return None
    sep = m["sep"] or ""
    if m["tf"]:
        cls, canon = "temp_f", "F"
    elif m["tc"]:
        cls, canon = "temp_c", "C"
    elif m["unit"]:
        key = re.sub(r"\s+", " ", m["unit"].lower())
        cls, canon = _UNITS.get(key, _UNITS.get(key.replace(" ", ""), ("", "")))
        if not cls:
            return None
    else:
        cls, canon = "count", ""
    return _Q(m.start(), m.end(), a, b, sep, cls, canon)


def _find(text: str, pos: int = 0) -> _Q | None:
    for m in _QTY_RE.finditer(text, pos):
        q = _match(m)
        if q:
            return q
    return None


def _qty_at(text: str, pos: int) -> _Q | None:
    m = _QTY_RE.match(text, pos)
    return _match(m) if m else None


# ---- formatting ---------------------------------------------------------------------------


def _round_to(v: float, step: float) -> float:
    return round(v / step) * step


def _num_str(v: float, lang: str, max_dec: int = 2) -> str:
    s = f"{v:.{max_dec}f}".rstrip("0").rstrip(".") if max_dec else f"{round(v)}"
    if s in ("", "-0"):
        s = "0"
    return s.replace(".", ",") if lang == "de" else s


def _frac_str(v: float, lang: str) -> str:
    """Counts and spoons: 1 ½, ¼, 2 ⅓ (nearest of the kitchen fractions), else a plain number."""
    if v <= 0:
        return _num_str(v, lang)
    whole = int(v)
    rest = v - whole
    best = min(((abs(rest - f), g) for g, f in (("", 0.0), ("", 1.0), ("⅛", 0.125), ("¼", 0.25),
                                               ("⅓", 1 / 3), ("½", 0.5), ("⅔", 2 / 3),
                                               ("¾", 0.75), ("⅞", 0.875))),
               key=lambda t: t[0])
    if best[0] <= 0.04:
        if rest > 0.95:
            whole, glyph = whole + 1, ""
        else:
            glyph = best[1]
        if not glyph:
            return str(whole)
        return f"{whole} {glyph}" if whole else glyph
    return _num_str(v, lang, 1 if v < 10 else 0)


def _fmt_range(a: float, b: float | None, sep: str, f) -> str:
    if b is None:
        return f(a)
    return f(a) + (" to " if "to" in sep.lower() else "–") + f(b)


def _mass(g: float, lang: str, coarse: bool) -> str:
    """Text for g grams: g under 1000, else kg."""
    if g >= 1000:
        return f"{_num_str(_round_to(g / 1000, 0.05 if coarse else 0.01), lang)} kg"
    if coarse:
        step = 1 if g < 10 else 5 if g < 100 else 10
    else:
        step = 0.1 if g < 10 else 1 if g < 100 else 5
    return f"{_num_str(_round_to(g, step), lang, 1)} g"


def _vol(ml: float, lang: str, coarse: bool) -> str:
    if ml >= 1000:
        return f"{_num_str(_round_to(ml / 1000, 0.05 if coarse else 0.01), lang)} l"
    if coarse:
        step = 1 if ml < 10 else 5 if ml < 100 else 10
    else:
        step = 0.1 if ml < 10 else 1 if ml < 100 else 5
    return f"{_num_str(_round_to(ml, step), lang, 1)} ml"


# base-unit factors: weight -> g, vol -> ml, len -> cm
_TO_BASE = {"lb": 453.59237, "oz": 28.349523, "floz": 29.57353, "cup": 236.588, "pint": 473.176,
            "quart": 946.353, "gallon": 3785.41, "in": 2.54}


def _fmt_metric(q: _Q, factor: float, lang: str) -> str:
    """The quantity in metric units with `factor` applied. Imperial ones are rounded coarsely."""
    c = q.cls
    if c in ("weight", "vol", "len"):
        base = _TO_BASE[q.canon]

        def one(v: float) -> str:
            v = v * factor * base
            if c == "weight":
                return _mass(v, lang, True)
            if c == "vol":
                return _vol(v, lang, True)
            return f"{_num_str(_round_to(v, 0.5 if v < 10 else 1), lang, 1)} cm"

        return _join_units(q, one)
    if c == "temp_f":
        def one(v: float) -> str:
            return f"{_num_str(_round_to((v - 32) * 5 / 9, 5), lang, 0)}°C"

        return _fmt_range(q.a, q.b, q.sep, one)
    return ""


def _join_units(q: _Q, one) -> str:
    """'450 g', or a range '450–500 g': the unit text is shared when both ends use the same one."""
    ta = one(q.a)
    if q.b is None:
        return ta
    tb = one(q.b)
    ua, ub = ta.split(" ")[-1], tb.split(" ")[-1]
    s = " to " if "to" in q.sep.lower() else "–"
    return f"{ta.rsplit(' ', 1)[0]}{s}{tb}" if ua == ub else f"{ta}{s}{tb}"


def _fmt_same(q: _Q, factor: float, lang: str, spoons: str) -> str:
    """The quantity as written, scaled by `factor` (units kept; metric ones re-normalised)."""
    c = q.cls
    if c == "count":
        return _fmt_range(q.a * factor, q.b * factor if q.b is not None else None, q.sep,
                          lambda v: _frac_str(v, lang))
    if c == "spoon":
        label = _spoon_label(q.canon, spoons)
        a, b = q.a * factor, (q.b * factor if q.b is not None else None)
        return _fmt_range(a, b, q.sep, lambda v: _frac_str(v, lang)) + " " + label
    if c in ("mass", "volm"):
        k = 1000.0 if q.canon in ("kg", "l") else 1.0

        def one(v: float) -> str:
            v = v * k * factor
            return _mass(v, lang, False) if c == "mass" else _vol(v, lang, False)

        return _join_units(q, one)
    if c in ("weight", "vol", "len"):
        unit = {"lb": "lb", "oz": "oz", "floz": "fl oz", "cup": "cup", "pint": "pint",
                "quart": "quart", "gallon": "gallon", "in": "in"}[q.canon]
        a, b = q.a * factor, (q.b * factor if q.b is not None else None)
        top = max(a, b or 0)
        if unit in ("cup", "pint", "quart", "gallon") and top > 1:
            unit += "s"
        return _fmt_range(a, b, q.sep, lambda v: _frac_str(v, lang)) + " " + unit
    return ""


def _spoon_label(canon: str, spoons: str) -> str:
    if spoons == "de":
        return "EL" if canon == "tbsp" else "TL"
    return canon


# ---- the one entry point -------------------------------------------------------------------

_METRIC_CLASSES = ("mass", "volm", "lenm", "temp_c")
_IMPERIAL_CLASSES = ("weight", "vol", "len", "temp_f")


def _depth(text: str, pos: int) -> int:
    seg = text[:pos]
    return seg.count("(") - seg.count(")")


def transform(text: str, *, metric: bool = False, factor: float = 1.0, lang: str = "en",
              scale_bare: bool = True) -> str:
    """Convert and/or scale the quantities in one string.

    metric: US/imperial -> metric (`lang` picks decimal comma and EL/TL). factor: multiply
    amounts (not temperatures or lengths). scale_bare: scale numbers without a unit ("3 cloves"),
    which is right for an ingredient's amount and wrong for a step. Numbers inside parentheses are
    converted but never scaled, except a metric twin of a quantity that is scaled.
    """
    try:
        return _transform(str(text or ""), metric, factor, lang, scale_bare)
    except (ValueError, ZeroDivisionError, OverflowError, KeyError, IndexError):
        return str(text or "")


def _transform(text: str, metric: bool, factor: float, lang: str, scale_bare: bool) -> str:
    if not text or (not metric and factor == 1.0):
        return text
    spoons = lang if metric else "en"
    out: list[str] = []
    pos = 0
    while True:
        q = _find(text, pos)
        if q is None:
            break
        out.append(text[pos:q.start])
        end = q.end
        k = factor if _depth(text, q.start) == 0 else 1.0
        if q.cls in ("temp_f", "temp_c", "len", "lenm"):
            k = 1.0  # never scaled
        if q.cls == "count" and not scale_bare:
            k = 1.0
        piece = None
        if metric and q.cls in _IMPERIAL_CLASSES:
            twin, tend = _twin(text, q, _METRIC_CLASSES)
            if twin is not None:  # the recipe already says it in metric: use that, no conversion
                end = tend
                piece = text[twin.start:twin.end] if k == 1.0 else _fmt_same(twin, k, lang, spoons)
            else:
                piece = _fmt_metric(q, k, lang)
        elif metric and q.cls in _METRIC_CLASSES:
            twin, tend = _twin(text, q, _IMPERIAL_CLASSES)
            if twin is not None:
                end = tend  # "450 g (1 lb)": the imperial twin is dropped
            if k != 1.0:
                piece = _fmt_same(q, k, lang, spoons)
        elif k != 1.0 or (q.cls == "spoon" and metric):
            piece = _fmt_same(q, k, lang, spoons)
            twin, tend = _twin(text, q, ("mass", "volm"), paren_only=True)
            if twin is not None:  # "1 tbsp (15 ml)": the metric figure in brackets scales too
                piece += " (" + (_fmt_same(twin, k, lang, spoons) if k != 1.0
                                 else text[twin.start:twin.end]) + ")"
                end = tend
        if not piece:
            piece = text[q.start:q.end]
        out.append(piece)
        pos = max(end, q.start + 1)
    out.append(text[pos:])
    return "".join(out)


def _twin(text: str, q: _Q, classes: tuple[str, ...],
          paren_only: bool = False) -> tuple[_Q | None, int]:
    """The same quantity in the other system right behind q, "(450 g)" or "/ 190°C"."""
    for rx, close in ((_AFTER_PAREN, True), (_AFTER_SLASH, False)):
        if paren_only and not close:
            continue
        m = rx.match(text, q.end)
        if not m:
            continue
        t = _qty_at(text, m.end())
        if t is None or t.cls not in classes:
            continue
        end = t.end
        if close:
            c = re.compile(r"\s*\)").match(text, end)
            if not c:
                continue
            end = c.end()
        return t, end
    return None, q.end


def servings_count(text: str) -> int | None:
    """The first whole number in a servings string ("2 servings", "Serves 4", "4-6 portions"):
    for a range, the first end. None when there is none (or it is 0 or absurd)."""
    m = re.search(r"\d+", str(text or ""))
    if not m:
        return None
    n = int(m.group())
    return n if 1 <= n <= 999 else None


def scale_servings(text: str, factor: float) -> str:
    """"2 servings" at 2.0 -> "4 servings"; text without a number is returned unchanged."""
    if factor == 1.0 or not re.search(r"\d", str(text or "")):
        return str(text or "")
    return transform(text, factor=factor)
