"""The stored homepage and menu of a place entry, as the entry page shows them (read only).

The worker writes entry_websites (see reeldex.homepage); the web app only reads it, always
scoped to the signed-in user. The menu copy (text, and the PDF) is ours: it is shown even when
the original site is gone. A menu that came from a third-party portal (menu_origin 'portal') is
shown with that portal's name, as it may be out of date; a place may have such a menu and no
homepage.
"""

import uuid
from urllib.parse import urlsplit

from .menu_parse import parse_menu

MAX_RAW = 20_000  # the menu text parsed at most


def _host(url: str) -> str:
    return (urlsplit(url).hostname or url).removeprefix("www.")


def for_entry(conn, uid: uuid.UUID, entry_id: uuid.UUID) -> dict | None:
    """Homepage and menu of one entry, None when nothing was found for it."""
    row = conn.execute(
        "SELECT url, source, food, menu_state, menu_url, menu_kind, menu_text, menu_origin, "
        "menu_pdf IS NOT NULL AS has_pdf, menu_fetched_at, menu_checked_at, menu_fails "
        "FROM entry_websites WHERE entry_id = %s AND user_id = %s "
        "AND (state = 'set' OR menu_state = 'set')",
        (entry_id, uid),
    ).fetchone()
    if row is None:
        return None
    row["host"] = _host(row["url"]) if row["url"] else None
    row["menu"] = row["menu_state"] == "set"
    row["portal"] = (_host(row["menu_url"]) if row["menu"] and row["menu_origin"] == "portal"
                     else None)  # a third-party copy: the entry page says whose
    row["menu_host"] = _host(row["menu_url"]) if row["menu"] and row["menu_url"] else None
    # never shown raw (portal and PDF text is mostly prose): only parsed dishes reach the page
    text = (row.pop("menu_text") or "")[:MAX_RAW]
    row["dishes"] = parse_menu(text) if row["menu"] else []
    return row


def menu_pdf(conn, uid: uuid.UUID, entry_id: uuid.UUID) -> bytes | None:
    row = conn.execute(
        "SELECT menu_pdf FROM entry_websites WHERE entry_id = %s AND user_id = %s "
        "AND menu_state = 'set'", (entry_id, uid)).fetchone()
    return bytes(row["menu_pdf"]) if row and row["menu_pdf"] else None
