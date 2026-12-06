"""Minimal Telegram Bot API client on httpx.

The bot token is part of every Bot API URL. It must never reach a log line or an exception text:
httpx logs the request URL at INFO and puts it in some exception messages. So the client is
built on a plain base URL and a transport wrapper that inserts `/bot<token>` only on the way
out, into a copy of the request. httpx (and anything that logs `request.url`) therefore never
sees the token. Errors are re-raised as `TelegramError` with a scrubbed message and no chained
cause.
"""

import logging
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("reeldex.telegram")

CONNECT_TIMEOUT_S = 10.0


class TelegramError(Exception):
    """A failed Bot API call. `status` is Telegram's error_code or the HTTP status; `network`
    marks failures where no answer came back (DNS, refused, timeout, reset)."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        network: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.network = network


class FileTooLarge(TelegramError):
    pass


class _TokenTransport(httpx.AsyncBaseTransport):
    def __init__(self, token: str, inner: httpx.AsyncBaseTransport):
        self._token = token.encode()
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raw = request.url.raw_path
        prefix = b"/file" if raw.startswith(b"/file/") else b""
        url = request.url.copy_with(raw_path=prefix + b"/bot" + self._token + raw[len(prefix) :])
        outgoing = httpx.Request(
            request.method,
            url,
            headers=request.headers,
            stream=request.stream,
            extensions=request.extensions,
        )
        return await self._inner.handle_async_request(outgoing)

    async def aclose(self) -> None:
        await self._inner.aclose()


class TelegramApi:
    def __init__(self, token: str, base_url: str = "https://api.telegram.org"):
        self._token = token
        self.base_url = base_url.rstrip("/")

    def __repr__(self) -> str:
        return f"TelegramApi({self.base_url})"

    def scrub(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=_TokenTransport(self._token, httpx.AsyncHTTPTransport()),
            timeout=httpx.Timeout(timeout, connect=CONNECT_TIMEOUT_S),
        )

    def _network_error(self, what: str, e: Exception) -> TelegramError:
        return TelegramError(
            self.scrub(f"{what}: {type(e).__name__}: {e}"), network=True
        )

    async def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> Any:
        """POST a Bot API method with a JSON body; returns `result` or raises TelegramError."""
        try:
            async with self._client(timeout) as client:
                resp = await client.post(f"/{method}", json=params or {})
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
            raise self._network_error(method, e) from None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            data = {}
        if resp.status_code == 200 and data.get("ok"):
            return data.get("result")
        desc = self.scrub(str(data.get("description") or f"HTTP {resp.status_code}"))
        retry = (data.get("parameters") or {}).get("retry_after")
        raise TelegramError(
            f"{method}: {desc}",
            status=data.get("error_code") or resp.status_code,
            retry_after=float(retry) if isinstance(retry, int | float) else None,
        )

    async def download(self, file_path: str, dest: Path, max_bytes: int) -> int:
        """Stream a file (a `file_path` from getFile) to `dest`, giving up beyond `max_bytes`."""
        if ".." in file_path.split("/") or file_path.startswith("/"):
            raise TelegramError("download: suspicious file path")
        size = 0
        try:
            async with self._client(60.0) as client:
                async with client.stream("GET", f"/file/{file_path}") as resp:
                    if resp.status_code != 200:
                        raise TelegramError(
                            f"download: HTTP {resp.status_code}", status=resp.status_code
                        )
                    with dest.open("wb") as fh:
                        async for chunk in resp.aiter_bytes():
                            size += len(chunk)
                            if size > max_bytes:
                                raise FileTooLarge("download: file too large")
                            fh.write(chunk)
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
            raise self._network_error("download", e) from None
        return size
