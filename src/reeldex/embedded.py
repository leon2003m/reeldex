"""Menu data a page ships inside its HTML, for sites whose visible menu needs JavaScript (pure).

No script is executed and nothing is fetched. Only data blocks are read: `<script
type="application/ld+json">`, `<script type="application/json">` and `<script id="__NEXT_DATA__">`
/ `__NUXT_DATA__`. Their content is untrusted: each block is size-capped before json.loads, the
walk has a depth and a node cap, and at most MAX_ITEMS dishes are taken.

Two readers share one walk: schema.org (`MenuSection` / `MenuItem` with `offers.price`, in order,
section names become heading lines) and a conservative generic one (any object with a name-like
key and a price-like key). JavaScript assignments such as `window.__NUXT__ = ...` are not JSON and
are not read. The result is menu text, one "Name … 9,50 €" line per dish, which the normal
`looks_like_menu` / `parse_menu` rules then judge like any other page text.
"""

import json
import re
from urllib.parse import urljoin, urlsplit

MAX_SCRIPTS = 12
MAX_BLOCK_CHARS = 400_000  # a bigger data block is skipped, never parsed
MAX_NODES = 20_000
MAX_DEPTH = 14
MAX_ITEMS = 300
MAX_URLS = 3

_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S | re.I)
_DATA_ATTR = re.compile(
    r"type\s*=\s*[\"']?application/(?:ld\+)?json\b|id\s*=\s*[\"']?__(?:NEXT|NUXT)_DATA__", re.I)
_NAME_KEYS = ("name", "title", "dishName", "itemName", "dish_name")
_PRICE_KEYS = ("price", "priceValue", "price_value", "preis", "lowPrice")
# "amount" / "cost" also mean ingredient quantities and shop totals: only inside menu context
_WEAK_PRICE_KEYS = ("amount", "cost")
_MENU_KEYS = {"menu", "menus", "hasmenu", "hasmenusection", "hasmenuitem", "menusections",
              "menuitems", "speisekarte", "karte", "dishes", "gerichte", "speisen",
              "menucategories"}
_MENU_TYPES = {"menu", "menusection", "menuitem"}
# subtrees that hold quantities, never dishes (recipes, nutrition, shop orders)
_SKIP_KEYS = {"recipeingredient", "ingredients", "ingredient", "nutrition", "recipeinstructions",
              "cart", "basket", "order", "orders", "lineitems"}
_DESC_KEYS = ("description", "beschreibung", "desc")
_SECTION_TYPES = {"menusection", "menu"}
_CHILD_KEYS = ("hasMenuSection", "hasMenuItem", "hasMenu", "items", "children", "dishes",
               "products", "categories", "sections")
_SYMBOL = {"EUR": "€", "CHF": "CHF", "GBP": "£", "USD": "$"}
_CUR = r"(?:€|EUR|CHF|£|\$)?"
_NUMBER = re.compile(rf"^\s*{_CUR}\s*(\d{{1,4}}(?:[.,]\d{{1,2}})?)\s*{_CUR}\s*$", re.I)


def blocks(html: str) -> list[str]:
    """The raw contents of the page's JSON data blocks (capped in number and in size)."""
    out: list[str] = []
    for m in _SCRIPT.finditer(html):
        if _DATA_ATTR.search(m.group(1)) and len(m.group(2)) <= MAX_BLOCK_CHARS:
            body = m.group(2).strip()
            if body[:1] in "{[":
                out.append(body)
                if len(out) >= MAX_SCRIPTS:
                    break
    return out


def _load(block: str):
    if len(block) > MAX_BLOCK_CHARS:
        return None
    try:
        return json.loads(block)
    except (ValueError, RecursionError):
        return None


def _types(node: dict) -> set[str]:
    t = node.get("@type")
    t = t if isinstance(t, list) else [t]
    return {x.lower() for x in t if isinstance(x, str)}


def _first_str(node: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        v = node.get(k)
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())
    return ""


def _fmt(value, currency: str = "") -> str | None:
    """'9,50 €' from a number or a short price string, None when it is no sane dish price."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        m = _NUMBER.match(value)
        if not m:
            return None
        num = float(m.group(1).replace(",", "."))
        if not currency:
            currency = "EUR" if "€" in value or "EUR" in value.upper() else ""
    else:
        return None
    if not 0.5 <= num <= 500:  # free, cents, or absurd
        return None
    out = f"{num:.2f}".replace(".", ",")
    sym = _SYMBOL.get(currency.upper()[:3], "") if isinstance(currency, str) else ""
    return f"{out} {sym}".strip()


def _price_of(node: dict, ctx: bool = False) -> str | None:
    cur = node.get("priceCurrency") if isinstance(node.get("priceCurrency"), str) else ""
    for k in _PRICE_KEYS + (_WEAK_PRICE_KEYS if ctx else ()):
        if k in node and (p := _fmt(node[k], cur)):
            return p
    offers = node.get("offers")
    offers = offers if isinstance(offers, list) else [offers]
    for o in offers[:3]:
        if isinstance(o, dict):
            ocur = o.get("priceCurrency") if isinstance(o.get("priceCurrency"), str) else cur
            for k in _PRICE_KEYS:
                if k in o and (p := _fmt(o[k], ocur)):
                    return p
    return None


def _line(name: str, price: str, desc: str) -> str:
    name = name[:90]
    if desc and desc.lower() != name.lower():
        name = f"{name}, {desc[:100]}"
    return f"{name} … {price}"


def _walk(data, lines: list[str]) -> None:
    nodes = 0
    dishes = 0
    # iterative, depth-first, children in document order; an explicit stack (no recursion)
    # ctx: below a menu-shaped key or type (schema.org Menu / MenuSection / MenuItem, "menu")
    stack: list[tuple[object, int, bool]] = [(data, 0, False)]
    while stack and nodes < MAX_NODES and dishes < MAX_ITEMS:
        node, depth, ctx = stack.pop()
        nodes += 1
        if depth > MAX_DEPTH:
            continue
        if isinstance(node, list):
            kids = [c for c in node[:1000] if isinstance(c, (dict, list))]
            stack.extend((c, depth + 1, ctx) for c in reversed(kids))
            continue
        if not isinstance(node, dict):
            continue
        types = _types(node)
        ctx = ctx or bool(types & _MENU_TYPES)
        name = _first_str(node, _NAME_KEYS)
        price = _price_of(node, ctx)
        if name and price and 2 <= len(name) <= 120 and sum(c.isalpha() for c in name) >= 2:
            lines.append(_line(name, price, _first_str(node, _DESC_KEYS)))
            dishes += 1
        elif name and types & _SECTION_TYPES and len(name) <= 80:
            lines.append(name)
        children = [(node[k], ctx or k.lower() in _MENU_KEYS) for k in _CHILD_KEYS
                    if isinstance(node.get(k), (dict, list)) and k.lower() not in _SKIP_KEYS]
        for key, v in node.items():  # other nested objects (state trees), after the known keys
            # ("offers" holds the price of an item, it is no list of dishes)
            if (key not in _CHILD_KEYS and key != "offers" and isinstance(v, (dict, list))
                    and key.lower() not in _SKIP_KEYS):
                children.append((v, ctx or key.lower() in _MENU_KEYS))
        stack.extend((c, depth + 1, cx) for c, cx in reversed(children))


def menu_text(raw_blocks: list[str]) -> str:
    """Menu lines ("Name … 9,50 €", headings alone) from the data blocks; '' when there is no
    dish with a price. Duplicate lines are dropped."""
    lines: list[str] = []
    for b in raw_blocks[:MAX_SCRIPTS]:
        data = _load(b)
        if data is not None:
            _walk(data, lines)
        if len(lines) >= MAX_ITEMS * 2:
            break
    out, seen = [], set()
    for ln in lines:
        if ln not in seen:
            seen.add(ln)
            out.append(ln)
    if not any("…" in ln for ln in out):
        return ""  # headings only
    return "\n".join(out[: MAX_ITEMS * 2])


def menu_urls(raw_blocks: list[str], base: str) -> list[str]:
    """http(s) URLs a schema.org `hasMenu` / `menu` property points to (strings or objects with a
    url), a few at most. The caller applies the usual same-site rule."""
    out: list[str] = []

    def take(v) -> None:
        if isinstance(v, dict):
            v = v.get("url") or v.get("@id")
        if isinstance(v, str) and v.strip() and len(out) < MAX_URLS:
            try:
                u = urljoin(base, v.strip())
                ok = urlsplit(u).scheme in ("http", "https")
            except ValueError:
                return
            if ok and u not in out:
                out.append(u)

    for b in raw_blocks[:MAX_SCRIPTS]:
        data = _load(b)
        stack = [(data, 0)]
        nodes = 0
        while stack and nodes < MAX_NODES:
            node, depth = stack.pop()
            nodes += 1
            if depth > MAX_DEPTH:
                continue
            if isinstance(node, list):
                stack.extend((c, depth + 1) for c in node[:200] if isinstance(c, (dict, list)))
            elif isinstance(node, dict):
                for k in ("hasMenu", "menu"):
                    v = node.get(k)
                    for x in (v if isinstance(v, list) else [v])[:3]:
                        take(x)
                stack.extend((c, depth + 1) for c in node.values() if isinstance(c, (dict, list)))
    return out
