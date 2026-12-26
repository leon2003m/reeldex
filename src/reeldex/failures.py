"""Temporary or permanent: is a failed job worth starting again later (queue.revive_failed)?

Decided from the exception and its cause chain, never from the message text. Unknown is
permanent."""

import ssl

import httpx

from .llm import LLMUnavailable
from .netsafe import (
    BlockedError,
    DeadlineError,
    HTTPStatusError,
    TemporaryDNSError,
    WrongTypeError,
    status_is_temporary,
)
from .stages.base import PermanentError

_PERMANENT = (
    PermanentError,
    BlockedError,  # refused target or unknown host name
    WrongTypeError,
    httpx.UnsupportedProtocol,  # a TransportError, but a bad URL or setting
    httpx.LocalProtocolError,  # a TransportError, but our own bad request
)
_TEMPORARY = (
    LLMUnavailable,
    httpx.TransportError,
    ssl.SSLError,
    ConnectionError,
    TimeoutError,
    TemporaryDNSError,
    DeadlineError,
)


def is_temporary(exc: BaseException) -> bool:
    """True when `exc` or one of its causes is a failure that goes away by itself. A permanent
    error or an HTTP status anywhere on the way down is a verdict and ends the search."""
    found, seen = False, set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, _PERMANENT):
            return False
        status = _status(exc)
        if status is not None:
            return status_is_temporary(status)
        found = found or isinstance(exc, _TEMPORARY) or _ytdlp_network(exc)
        exc = exc.__cause__ or _ytdlp_inner(exc)
    return found


def _status(exc: BaseException) -> int | None:
    """The HTTP status an exception carries, if it is an HTTP error answer."""
    if isinstance(exc, HTTPStatusError):
        return exc.status
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    if _is_ytdlp(exc) and type(exc).__name__ == "HTTPError":
        return getattr(exc, "status", None)
    return None


def _is_ytdlp(exc: BaseException) -> bool:
    return type(exc).__module__.startswith("yt_dlp.")


def _ytdlp_network(exc: BaseException) -> bool:
    if not _is_ytdlp(exc):
        return False
    from yt_dlp.networking.exceptions import TransportError

    return isinstance(exc, TransportError)


def _ytdlp_inner(exc: BaseException) -> BaseException | None:
    """yt-dlp keeps the original error on the exception instead of `__cause__`."""
    if not _is_ytdlp(exc):
        return None
    info = getattr(exc, "exc_info", None)
    cause = getattr(exc, "cause", None)
    for inner in (cause, info[1] if info else None):
        if isinstance(inner, BaseException) and inner is not exc:
            return inner
    return None
