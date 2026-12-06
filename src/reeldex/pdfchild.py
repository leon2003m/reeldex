"""Untrusted PDFs are parsed in a separate, memory- and time-limited process.

Parent side: `parse_pdf(...)` starts a fresh interpreter (`python -I <this file>`: no fork of the
worker, no inherited DB handles, empty environment), sends the PDF bytes on stdin and reads plain
JSON back. The child sets RLIMIT_AS / RLIMIT_CPU on itself before it touches the bytes; the parent
adds a wall-clock limit and kills the child on expiry. Any failure is "no result" (None).

Child side (`__main__`): imports only the standard library and pypdf, never reeldex.
"""

from __future__ import annotations

import base64
import json
import logging
import subprocess
import sys

log = logging.getLogger("reeldex.pdfchild")

MAX_IMAGE_BYTES = 8_000_000  # per picture; base64 of 4 pictures stays under MAX_REPLY_BYTES
MAX_REPLY_BYTES = 64_000_000


def parse_pdf(data: bytes, *, mode: str, max_pages: int, text_cap: int = 0, ocr_pages: int = 0,
              mem_mb: int = 512, timeout: float = 30.0) -> dict | None:
    """mode "text": {"text": str} (raw page text, at most ~text_cap chars);
    mode "images": {"images": [bytes]} (the biggest picture of each of the first ocr_pages pages).
    None when the child died, ran out of memory or time, or the file is unreadable."""
    req = json.dumps({"mode": mode, "max_pages": max_pages, "text_cap": text_cap,
                      "ocr_pages": ocr_pages, "mem_mb": mem_mb, "timeout": timeout})
    try:
        p = subprocess.run(
            [sys.executable, "-I", __file__, req], input=data, capture_output=True,
            timeout=timeout, env={}, cwd="/", check=False)
    except subprocess.TimeoutExpired:  # run() kills the child before it raises
        log.warning("pdf child killed: over %ss", timeout)
        return None
    except OSError as e:
        log.warning("pdf child not started: %s", e)
        return None
    if p.returncode != 0 or not p.stdout or len(p.stdout) > MAX_REPLY_BYTES:
        log.warning("pdf child failed (exit %s, memory limit %s MB)", p.returncode, mem_mb)
        return None
    try:
        out = json.loads(p.stdout)
        if "images" in out:
            out["images"] = [base64.b64decode(i) for i in out["images"]]
        return out
    except (ValueError, TypeError):
        log.warning("pdf child gave an unreadable reply")
        return None


def _child(req: dict) -> dict:
    import io
    import resource

    limit = int(req["mem_mb"]) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    cpu = int(req["timeout"]) + 1
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    data = sys.stdin.buffer.read()
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data), strict=False)
    pages = reader.pages
    if req["mode"] == "text":
        parts: list[str] = []
        n = 0
        for i in range(min(len(pages), req["max_pages"])):
            t = pages[i].extract_text() or ""
            parts.append(t)
            n += len(t)
            if n > req["text_cap"] * 2:
                break
        return {"text": "\n".join(parts)}
    images: list[str] = []
    for i in range(min(len(pages), req["ocr_pages"])):
        try:
            imgs = sorted(pages[i].images, key=lambda m: len(m.data), reverse=True)[:1]
        except Exception:  # noqa: BLE001 - odd image encodings
            continue
        for im in imgs:
            if len(im.data) <= MAX_IMAGE_BYTES:
                images.append(base64.b64encode(im.data).decode())
    return {"images": images}


if __name__ == "__main__":
    try:
        out = json.dumps(_child(json.loads(sys.argv[1])))
    except BaseException:  # noqa: BLE001 - MemoryError, recursion, anything: no result
        sys.exit(1)
    sys.stdout.write(out)
