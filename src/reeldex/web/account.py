"""Account settings written by the web UI (UI language) and the cross-site check for POSTs.

This is the only place the web app writes besides the profile photo (avatars.py). Everything else
stays on its read-only session; the account routes open a separate write connection (see
`app.write_conn`) and touch only the caller's own `users` row.
"""

import uuid
from urllib.parse import urlsplit


def set_language(conn, uid: uuid.UUID, lang: str) -> None:
    conn.execute("UPDATE users SET language = %s WHERE id = %s", (lang, uid))
    conn.commit()


# ---- cross-site protection --------------------------------------------------------------------


def same_origin(headers, own_hosts: set[str]) -> bool:
    """True if a state-changing request demonstrably comes from our own pages.

    The session is a cookie set by the auth proxy, so a foreign site could make the browser
    send it. `Sec-Fetch-Site`, when present, must be `same-origin`, and `Origin`, when present,
    must be our host; a request needs at least one of the two, and both must agree.
    """
    site = (headers.get("sec-fetch-site") or "").strip().lower()
    if site and site != "same-origin":
        return False
    origin = (headers.get("origin") or "").strip()
    if not origin:
        return bool(site)
    if origin == "null":
        return False
    try:
        host = (urlsplit(origin).netloc or "").lower()
    except ValueError:
        return False
    return bool(host) and host in own_hosts


def own_hosts(headers) -> set[str]:
    """Host values this request was addressed to (Host, and the proxy's X-Forwarded-Host)."""
    out = {(headers.get("host") or "").strip().lower()}
    fwd = (headers.get("x-forwarded-host") or "").split(",")[0].strip().lower()
    if fwd:
        out.add(fwd)
    out.discard("")
    return out
