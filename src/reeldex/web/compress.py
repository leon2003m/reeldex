"""gzip for the text responses of the web UI (HTML, CSS, JS, JSON, SVG), as a plain ASGI middleware.

Deliberately narrower than Starlette's GZipMiddleware:
- only an allowlist of text content types, so images, PMTiles and other binaries are never touched;
- never for Range requests, 206/304 responses, anything already encoded, or the tile route
  (the map reads tiles with Range, and gzip would break byte offsets);
- never for streaming responses: a response without a Content-Length is passed through untouched
  and chunk by chunk, so a streaming endpoint is not buffered.
"""

import gzip

COMPRESSIBLE = ("text/html", "text/css", "text/javascript", "application/javascript",
                "application/json", "application/manifest+json", "image/svg+xml")  # fmt: skip
MIN_SIZE = 500
MAX_SIZE = 2_000_000  # larger bodies (never expected here) are passed through, not buffered


class CompressMiddleware:
    def __init__(self, app, skip_paths: tuple[str, ...] = ()):
        self.app = app
        self.skip_paths = skip_paths

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.skip_paths:
            return await self.app(scope, receive, send)
        req = {k: v for k, v in scope["headers"]}
        if b"gzip" not in req.get(b"accept-encoding", b"") or b"range" in req:
            return await self.app(scope, receive, send)

        start = None
        chunks: list[bytes] = []

        async def wrapped(message):
            nonlocal start
            if message["type"] == "http.response.start":
                h = {k.lower(): v for k, v in message["headers"]}
                ctype = h.get(b"content-type", b"").decode("latin-1").split(";")[0].strip()
                size = h.get(b"content-length", b"")
                ok = (message["status"] == 200 and ctype in COMPRESSIBLE and size.isdigit()
                      and MIN_SIZE <= int(size) <= MAX_SIZE and b"content-encoding" not in h
                      and b"content-range" not in h)  # fmt: skip
                if not ok:
                    return await send(message)
                start = message
                return None
            if start is None or message["type"] != "http.response.body":
                return await send(message)
            chunks.append(message.get("body", b""))
            if message.get("more_body", False):
                return None
            body = gzip.compress(b"".join(chunks), compresslevel=6, mtime=0)
            headers = []
            for k, v in start["headers"]:
                kl = k.lower()
                if kl == b"content-length":
                    continue
                if kl == b"etag" and not v.startswith(b"W/"):
                    v = b"W/" + v  # the gzipped body is not byte-identical to the stored one
                headers.append((k, v))
            headers += [(b"content-encoding", b"gzip"), (b"vary", b"Accept-Encoding"),
                        (b"content-length", str(len(body)).encode())]  # fmt: skip
            await send({**start, "headers": headers})
            return await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, wrapped)
