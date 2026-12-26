"""SSRF-safe fetching of explicitly named links.

Rules: http(s) only, no credentials, ports 80/443/8080/8443 only, the host is resolved here
with the system resolver and EVERY address must be globally routable (no private, loopback,
link-local, CGNAT, multicast, ULA, reserved, IPv4-mapped/NAT64/6to4/Teredo tricks). The TCP
connection is then pinned to a validated address (no second, attacker-controlled lookup),
redirects are followed manually (max N) with the full check on every hop, the body is size
capped, no JavaScript is executed, only text/html and text/plain are accepted.
"""

import contextvars
import ipaddress
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

ALLOWED_PORTS = {80, 443, 8080, 8443}
TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
USER_AGENT = "Mozilla/5.0 (compatible; reeldex-linkfetch/0.1)"

_EXTRA_BLOCKED = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8", "100.64.0.0/10", "192.0.0.0/24", "192.88.99.0/24", "198.18.0.0/15",
        "240.0.0.0/4", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32",
        "fec0::/10", "fc00::/7", "fe80::/10", "ff00::/8", "100::/64",
    )
]  # fmt: skip

Resolver = Callable[[str, int], list[str]]


class FetchError(Exception):
    """Fetch failed for an ordinary reason (HTTP error, wrong content type, too many hops)."""


class DeadlineError(FetchError):
    """The total fetch deadline passed: an outage (slow host), not a verdict on the link."""


class HTTPStatusError(FetchError):
    """The server answered with an error status; `retry_after` is its Retry-After in seconds."""

    def __init__(self, status: int, retry_after: float | None = None):
        super().__init__(f"HTTP {status}")
        self.status, self.retry_after = status, retry_after


TEMPORARY_STATUS = frozenset({408, 425, 429})  # and every 5xx


def status_is_temporary(status: int) -> bool:
    """An HTTP error status that a later try may not get again."""
    return status >= 500 or status in TEMPORARY_STATUS


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After as seconds: a number or an HTTP date. None when absent or unreadable."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


class BlockedError(FetchError):
    """Target is not allowed (SSRF protection) or the URL is unacceptable."""


class WrongTypeError(FetchError):
    """The server answered, but not with a kind of content we accept (a PDF, a download)."""


class TemporaryDNSError(FetchError):
    """The resolver could not answer right now (not 'this name does not exist')."""


def system_resolver(host: str, port: int) -> list[str]:
    """Resolve with the system resolver (never a hard-coded public DNS)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        if e.errno in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)):
            raise BlockedError(f"cannot resolve {host}: {e}") from e
        raise TemporaryDNSError(f"cannot resolve {host} right now: {e}") from e
    except (UnicodeError, ValueError) as e:  # IDNA: an empty or over-long label ("a..b")
        raise BlockedError(f"invalid host name {host[:80]!r}: {e}") from e
    return list(dict.fromkeys(i[4][0] for i in infos))


def ip_is_public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast:
        return False
    return not any(ip in net for net in _EXTRA_BLOCKED)


def check_host(host: str, port: int, resolver: Resolver = system_resolver) -> list[str]:
    """Resolve and validate; return the validated addresses or raise BlockedError."""
    host = host.strip("[]")
    try:
        literal = [str(ipaddress.ip_address(host.split("%", 1)[0]))]
    except ValueError:
        literal = None
    addrs = literal or resolver(host, port)
    if not addrs:
        raise BlockedError(f"{host} did not resolve")
    for a in addrs:
        if not ip_is_public(a):
            raise BlockedError(f"{host} resolves to a non-public address ({a})")
    return addrs


def check_url(url: str, resolver: Resolver = system_resolver) -> str:
    try:
        parts = urlsplit(url)
    except ValueError as e:  # e.g. an unclosed IPv6 bracket
        raise BlockedError(f"invalid URL: {e}") from e
    if parts.scheme.lower() not in ("http", "https"):
        raise BlockedError(f"scheme not allowed: {parts.scheme!r}")
    if parts.username or parts.password:
        raise BlockedError("URLs with credentials are not allowed")
    host = parts.hostname
    if not host:
        raise BlockedError("URL has no host")
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as e:
        raise BlockedError("invalid port") from e
    if port not in ALLOWED_PORTS:
        raise BlockedError(f"port not allowed: {port}")
    check_host(host, port, resolver)
    return url


_STOP: contextvars.ContextVar[float | None] = contextvars.ContextVar("fetch_stop", default=None)


def _budget(timeout: float | None) -> float | None:
    """The per-call timeout, cut down to what is left of the running fetch's total deadline."""
    stop = _STOP.get()
    if stop is None:
        return timeout
    left = stop - time.monotonic()
    if left <= 0:
        raise DeadlineError("download took too long")
    return left if timeout is None else min(timeout, left)


def _timed(call, timeout, *args):
    """Run a socket call under the deadline; a timeout past the deadline is the deadline error."""
    try:
        return call(*args, timeout=_budget(timeout))
    except (httpcore.ReadTimeout, httpcore.WriteTimeout, httpcore.ConnectTimeout) as e:
        stop = _STOP.get()
        if stop is not None and time.monotonic() >= stop:
            raise DeadlineError("download took too long") from e
        raise


class _DeadlineStream(httpcore.NetworkStream):
    """A socket whose every read/write/handshake also obeys the fetch's total deadline. httpx's
    timeout restarts on every byte, so a server dripping its headers would never trip it."""

    def __init__(self, inner: httpcore.NetworkStream):
        self._inner = inner

    def read(self, max_bytes, timeout=None):
        return _timed(self._inner.read, timeout, max_bytes)

    def write(self, buffer, timeout=None):
        return _timed(self._inner.write, timeout, buffer)

    def close(self):
        self._inner.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        inner = _timed(self._inner.start_tls, timeout, ssl_context, server_hostname)
        return _DeadlineStream(inner)

    def get_extra_info(self, info):
        return self._inner.get_extra_info(info)


class _PinnedBackend(httpcore.SyncBackend):
    """Connect only to addresses that pass check_host, resolved by us at connect time."""

    def __init__(self, resolver: Resolver):
        self._resolver = resolver

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            addrs = check_host(host, port, self._resolver)
        except BlockedError as e:
            raise httpcore.ConnectError(str(e)) from e
        last: Exception | None = None
        for a in addrs:
            try:
                stream = super().connect_tcp(
                    a, port, _budget(timeout), local_address, socket_options)
                return _DeadlineStream(stream)
            except httpcore.ConnectError as e:
                last = e
        raise last or httpcore.ConnectError("no address to connect to")


def make_transport(resolver: Resolver = system_resolver) -> httpx.HTTPTransport:
    t = httpx.HTTPTransport(verify=True, trust_env=False)
    t._pool = httpcore.ConnectionPool(
        ssl_context=httpx.create_ssl_context(verify=True),
        max_connections=4,
        network_backend=_PinnedBackend(resolver),
    )
    return t


@dataclass
class Fetched:
    url: str
    final_url: str
    content_type: str
    body: bytes
    truncated: bool
    headers: dict = field(default_factory=dict)  # response headers, names lower-cased


def fetch(
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    max_redirects: int = 3,
    resolver: Resolver = system_resolver,
    transport: httpx.BaseTransport | None = None,
    accept_types: tuple[str, ...] = TEXT_TYPES,
    user_agent: str = USER_AGENT,
    deadline: float | None = None,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> Fetched:
    """GET (or POST) with full SSRF checks on every hop.

    `method`, `data` and `headers` are for API calls (GET or POST only). Extra headers may carry
    credentials, so such a request follows NO redirect: a redirect would hand them to another
    host, and it is refused with FetchError.

    `accept_types` lists the content types let through (default: text only; pass image types
    to download pictures). Raises BlockedError (SSRF refusal), HTTPStatusError, WrongTypeError,
    TemporaryDNSError, FetchError (other) or httpx.HTTPError.
    `timeout` bounds each read; the whole download also stops after `deadline` seconds (default
    4 x timeout), so a page that drips a byte at a time cannot hold a worker. Compressed bodies
    are not asked for (`identity`): a small gzip read could inflate far past `max_bytes`.
    """
    if method not in ("GET", "POST"):
        raise BlockedError(f"method not allowed: {method!r}")
    extra = {k: v for k, v in (headers or {}).items()
             if k.lower() not in ("host", "content-length", "accept-encoding")}
    if extra or method != "GET":
        max_redirects = 0
    stop = time.monotonic() + (deadline if deadline is not None else 4 * timeout)
    token = _STOP.set(stop)  # the pinned sockets read it: header wait and every hop count too
    try:
        return _fetch(url, stop, max_bytes, timeout, max_redirects, resolver,
                      transport or make_transport(resolver), accept_types, user_agent,
                      method, data, extra)  # fmt: skip
    finally:
        _STOP.reset(token)


def _fetch(url, stop, max_bytes, timeout, max_redirects, resolver, transport, accept_types,
           user_agent, method="GET", data=None, extra=None) -> Fetched:
    current = url
    with httpx.Client(
        transport=transport, timeout=timeout, follow_redirects=False, trust_env=False,
        headers={"User-Agent": user_agent, "Accept": ", ".join(accept_types),
                 "Accept-Language": "en,de;q=0.8", "Accept-Encoding": "identity"},
    ) as client:  # fmt: skip
        for _hop in range(max_redirects + 1):
            if time.monotonic() > stop:
                raise DeadlineError("download took too long")
            check_url(current, resolver)
            with client.stream(method, current, content=data, headers=extra or None) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    if extra or method != "GET":
                        raise FetchError("redirect not followed for this request")
                    loc = r.headers.get("location")
                    if not loc:
                        raise FetchError("redirect without Location")
                    try:
                        current = urljoin(current, loc)
                    except ValueError as e:  # a Location like "http://[x"
                        raise BlockedError(f"invalid redirect target: {e}") from e
                    continue
                if r.status_code >= 400:
                    raise HTTPStatusError(
                        r.status_code, parse_retry_after(r.headers.get("retry-after")))
                ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype not in accept_types:
                    raise WrongTypeError(f"content type not accepted: {ctype or 'unknown'}")
                buf = bytearray()
                truncated = False
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > max_bytes:
                        del buf[max_bytes:]
                        truncated = True
                        break
                    if time.monotonic() > stop:
                        raise DeadlineError("download took too long")
                return Fetched(url, current, ctype, bytes(buf), truncated,
                               {k.lower(): v for k, v in r.headers.items()})
    raise FetchError(f"too many redirects (> {max_redirects})")
