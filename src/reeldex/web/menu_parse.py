"""Dish and price rows out of a stored menu text, for the entry page's menu preview (pure).

The text is a third-party copy (a restaurant page, a portal, a PDF dump), so this is
deliberately conservative: a row is emitted only when a dish name and its price sit on one line.
Where names and prices come apart (PDF column soup) nothing is paired; the caller then falls
back to the raw text. No guessing, no HTML: the result is plain strings for autoescaped output.
"""

import re

MAX_TEXT = 60_000   # input looked at
MAX_ROWS = 300
MIN_ROWS = 3        # fewer confident rows than this: not a list we can trust
MAX_NAME = 90
MAX_DESC = 140

_NUM = r"\d{1,3}(?:[.,]\d{1,2}|[.,]-)?"  # 12 / 12,90 / 12,-
_CUR = r"(?:€|EUR|Euro)"
# a price with a currency mark, before or after the number
_PRICE_CUR = re.compile(rf"^(?:{_CUR}\s*({_NUM})|({_NUM})\s*{_CUR})$", re.I)
_MARKER = re.compile(r"^[-•*–·]\s+")  # list marker in front of a line
_CODES = re.compile(r"\s+(?:[A-Za-z]|\d{1,2})(?:\s*,\s*(?:[A-Za-z]|\d{1,2}))+\s*,?$")  # 1,2,a,g
_BARE = r"(?:\d{1,3}[.,]\d{2}|[1-9]\d?,\d)"  # 9,50 / 8,5 without a mark (0,5 is a size)
_PRICE_DEC = re.compile(rf"^({_BARE})$")
_PRICE_DASH = re.compile(r"^\d{1,3}[.,]-$")  # 12,-  (alone on a line)
_PRICE_INT = re.compile(r"^(\d{1,3})$")  # only trusted after a pipe
# NAME / price / description layout: the price is a bare number alone on its line
_BARE_LINE = re.compile(r"^(\d{1,3})(?:[.,](\d{1,2}))?$")
BARE_MIN = 6  # entries a page needs before bare numbers count as prices
# a line that ends in a price: name, optional leader dots, price
_TRAIL = re.compile(
    rf"^(?P<name>.*?\S)[\s.·…_\-–—:]*\s(?P<price>{_CUR}\s*{_NUM}|{_NUM}\s*{_CUR}|{_BARE})$",
    re.I,
)
_HAS_CUR_PRICE = re.compile(r"\d\s*€|€\s*\d")  # a second price inside the name: ambiguous
_CURRENCY_SEEN = re.compile(r"€|\bEUR\b|\bEuro\b", re.I)
_NOT_DISH = re.compile(r"\b(?:price|preis|per|ab|from|total|summe|gesamt)\b\s*:?$", re.I)


def _is_text(line: str) -> bool:
    return len(re.findall(r"[^\W\d_]", line)) >= 3 and not _BARE_LINE.match(line)


def bare_price_entries(text: str) -> list[tuple[int, int, int, str, str, str]]:
    """Entries of the layout NAME / 8 / description, as (name line, price line, description
    line, name, price, description), the line numbers counted in text.splitlines(). A bare price
    is a number (1 to 150, optional ,5 or ,50) alone on its line, with text above and below
    (blank lines are skipped) and no number two lines up (a counter or step list: 25 / Years /
    120 / Staff). [] when there are fewer than BARE_MIN, fewer than 4 different numbers, or they
    mostly count up 1, 2, 3 (steps, list numbering): then it is no menu."""
    raw = [(n, ln.strip()) for n, ln in enumerate(text.splitlines()) if ln.strip()]
    out = []
    for k in range(1, len(raw) - 1):
        (pn, prev), (n, cur), (nn, nxt) = raw[k - 1], raw[k], raw[k + 1]
        m = _BARE_LINE.match(cur)
        if not m or not _is_text(prev) or not _is_text(nxt) or len(prev) > MAX_NAME:
            continue
        if not 1 <= float(f"{m[1]}.{m[2] or 0}") <= 150:
            continue
        if k >= 2 and _BARE_LINE.match(raw[k - 2][1]):
            continue
        out.append((pn, n, nn, prev, cur.replace(".", ","), nxt))
    vals = [e[4] for e in out]
    steps = sum(1 for a, b in zip(vals, vals[1:], strict=False) if a.isdigit() and b.isdigit()
                and int(b) - int(a) == 1)
    if len(out) < BARE_MIN or len(set(vals)) < 4 or steps * 2 >= len(out) - 1:
        return []
    return out


def _price(cell: str, *, bare_ok: bool) -> str | None:
    """Normalised number of a price cell ('5,50' form), None when the cell is no price."""
    cell = cell.strip()
    m = _PRICE_CUR.match(cell)
    marked = bool(m)
    m = m or _PRICE_DEC.match(cell) or (bare_ok and _PRICE_INT.match(cell))
    if not m:
        return None
    num = next(g for g in m.groups() if g).replace(".", ",")
    if not marked and float(num.removesuffix(",-").replace(",", ".")) < 1:
        return None  # 0,33 / 0,5 without a currency mark is a size in litres
    return num


def _split_long(name: str) -> tuple[str, str]:
    """A long dish line: the head is the name, the rest (from ' mit ' or the first comma) its
    description; unchanged when there is no sensible split."""
    if len(name) <= 48:
        return name, ""
    for sep in (" mit ", ", "):
        i = name.find(sep, 6)
        if 0 < i <= 60:
            return name[:i].rstrip(","), name[i:].lstrip(", ")
    return name, ""


def _name_ok(name: str) -> bool:
    letters = sum(ch.isalpha() for ch in name)
    return (2 <= len(name) <= 160 and letters >= 2 and letters * 2 >= len(name.replace(" ", ""))
            and not _NOT_DISH.search(name))


def _row_of(line: str) -> tuple[str, str] | None:
    """(name, number) when the line is one dish with its price."""
    if "|" in line:
        cells = [c.strip() for c in line.strip("| ").split("|")]
        cells = [c for c in cells if c]
        if len(cells) >= 2:
            num = _price(cells[-1], bare_ok=True)
            name = _CODES.sub("", cells[0])
            if num and _name_ok(name) and not _price(name, bare_ok=True):
                return name, num
        return None
    m = _TRAIL.match(line)
    if m:
        num = _price(m["price"], bare_ok=False)
        name = _CODES.sub("", m["name"].strip())
        if (num and not _HAS_CUR_PRICE.search(name) and _name_ok(name)
                and not re.fullmatch(r"[\d\s.,€/-]+", name)):
            return name, num
    return None


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_menu(text: str | None) -> list[dict]:
    """Rows {name, desc, price} in text order; [] unless there are at least MIN_ROWS confident
    ones. desc is the line under a dish when it reads as an ingredient list (has | or ,)."""
    if not text:
        return []
    text = text[:MAX_TEXT]
    bare = {e[1]: e for e in bare_price_entries(text)}
    names = {e[0] for e in bare.values()}
    taken: set[int] = set()  # description lines already used
    euro = bool(_CURRENCY_SEEN.search(text)) or bool(bare)
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    last_priced = False
    pending = ""  # the line above: a possible dish name whose price may be on the next line

    def add(name: str, num: str) -> bool:
        dash = num.endswith(",-")
        num = num.removesuffix(",-")
        name, desc = _split_long(name)
        key = (name.casefold(), num)
        fresh = key not in seen and len(rows) < MAX_ROWS
        if fresh:
            seen.add(key)
            rows.append({"name": _clip(name, MAX_NAME), "desc": _clip(desc, MAX_DESC),
                         "price": num + (" €" if euro or dash or "," in num else "")})
        return fresh

    for idx, raw in enumerate(text.splitlines()):
        line = _MARKER.sub("", raw.strip())
        if idx in bare:  # NAME / 8 / description
            _, _, di, name, num, desc = bare[idx]
            name = _CODES.sub("", name)
            if _name_ok(name):
                last_priced = add(name, num)
                pending = ""
                if last_priced and di not in names and len(desc) <= MAX_DESC:
                    rows[-1]["desc"] = _clip(desc, MAX_DESC)
                    taken.add(di)
                continue
        if idx in taken:
            last_priced = False
            continue
        if not line or len(line) > 300:
            last_priced = False
            pending = ""
            continue
        got = _row_of(line)
        if got:
            last_priced = add(*got)
            pending = ""
            continue
        num = _price(line, bare_ok=False) or (_PRICE_DASH.match(line) and line.replace(".", ","))
        if pending and num and len(line) <= 14:  # photographed menus: the price on its own line
            last_priced = add(pending, num)
            pending = ""
            continue
        pending = ""
        if (last_priced and not rows[-1]["desc"] and len(line) <= MAX_DESC
                and ("|" in line or "," in line) and not _price(line, bare_ok=True)
                and re.search(r"[^\W\d_]{3}", line)):
            cells = [c.strip() for c in line.split("|") if c.strip()]
            rows[-1]["desc"] = _clip(" · ".join(cells), MAX_DESC)
        elif (len(line) <= MAX_NAME and "|" not in line and not _price(line, bare_ok=True)
                and _name_ok(_CODES.sub("", line))):
            pending = _CODES.sub("", line)
        last_priced = False
    return rows if len(rows) >= MIN_ROWS else []
