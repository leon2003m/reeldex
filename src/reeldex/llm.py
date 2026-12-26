"""Clients for the local llama.cpp servers (OpenAI-compatible).

The server is a standard OpenAI-compatible API; how it shares capacity between clients is its
own concern. Calls here are one at a time and time-limited.
Nothing is ever sent to an external service. The API key (if configured) is only used as a
Bearer header and never logged.
"""

import json
import logging
import ssl
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

from .config import Settings
from .logging_setup import log

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """LLM/embedding server unreachable, timed out or answered with an error (retryable)."""


class LLMUnavailable(LLMError):
    """The model server cannot serve requests right now (down, unreachable, timing out, 5xx, or
    the Open WebUI proxy's 'Model not found' for a dead upstream). Not the job's fault: the
    worker waits it out without consuming an attempt."""


class LLMBusy(LLMUnavailable):
    """The chat server is occupied (HTTP 429/503): try later."""


def unavailable_status(status: int, body: str) -> bool:
    """True if an HTTP error answer means 'server down/busy' rather than 'bad request'. Open WebUI
    answers 400 {"detail":"Model not found"} (sometimes 404) while its upstream model server is
    down."""
    if status in (408, 429) or status >= 500:
        return True
    return status in (400, 404) and "model not found" in body.lower()


def _http_error(what: str, r: httpx.Response) -> LLMError:
    msg = f"{what} answered HTTP {r.status_code}: {r.text[:200]}"
    return (LLMUnavailable if unavailable_status(r.status_code, r.text) else LLMError)(msg)


@dataclass
class ChatResult:
    text: str
    seconds: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def _headers(settings: Settings) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    key = settings.llm_key()
    if key:
        h["Authorization"] = f"Bearer {key}"
    return h


def tls_verify(settings: Settings) -> ssl.SSLContext | bool:
    # TLS stays verified; an internal CA (llm_ca_file) replaces the default trust store.
    # Also used for reeldex-asr, which sits behind the same internal CA.
    if settings.llm_ca_file:
        return ssl.create_default_context(cafile=str(settings.llm_ca_file))
    return True


def _client(timeout: float, settings: Settings) -> httpx.Client:
    # trust_env=False: never route local traffic through env proxies.
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=5.0), trust_env=False,
                        verify=tls_verify(settings))  # fmt: skip


def chat(
    settings: Settings,
    messages: list[dict],
    *,
    max_tokens: int,
    timeout: float,
    json_schema: dict | None = None,
    schema_name: str = "result",
    temperature: float = 0.2,
) -> ChatResult:
    body: dict = {"messages": messages, "max_tokens": max_tokens, "temperature": temperature,
                  "stream": False}  # fmt: skip
    if settings.llm_model:
        body["model"] = settings.llm_model
    if json_schema is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": json_schema},
        }
    t0 = time.monotonic()
    try:
        with _client(timeout, settings) as c:
            r = c.post(
                f"{settings.llm_base_url}{settings.llm_chat_path}",
                json=body,
                headers=_headers(settings),
            )
    except httpx.ReadTimeout as e:  # may be this job's own overlong generation, so it must not
        # wait forever: normal attempts apply
        raise LLMError(f"LLM request failed: {e.__class__.__name__}: {e}") from e
    except httpx.HTTPError as e:
        raise LLMUnavailable(f"LLM request failed: {e.__class__.__name__}: {e}") from e
    dt = time.monotonic() - t0
    if r.status_code != 200:
        raise _http_error("LLM server", r)
    try:
        data = r.json()
        text = data["choices"][0]["message"]["content"] or ""
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise LLMError("LLM server returned an unexpected response shape") from e
    usage = data.get("usage") or {}
    res = ChatResult(text, dt, usage.get("prompt_tokens"), usage.get("completion_tokens"))
    log(logger, logging.INFO, "llm call", seconds=round(dt, 2), prompt_tokens=res.prompt_tokens,
        completion_tokens=res.completion_tokens)  # fmt: skip
    return res


def chat_tools(
    settings: Settings,
    messages: list[dict],
    tools: list[dict],
    *,
    max_tokens: int,
    timeout: float,
    temperature: float = 0.0,
) -> dict:
    """One chat turn with native tool calling (OpenAI `tools`). Returns the assistant message
    as the server gave it: {"content": str, "tool_calls": [{"id", "function": {"name",
    "arguments"}}]} (tool_calls may be absent or empty). Same error contract as `chat`."""
    body: dict = {"messages": messages, "tools": tools, "max_tokens": max_tokens,
                  "temperature": temperature, "stream": False}  # fmt: skip
    if settings.llm_model:
        body["model"] = settings.llm_model
    t0 = time.monotonic()
    try:
        with _client(timeout, settings) as c:
            r = c.post(f"{settings.llm_base_url}{settings.llm_chat_path}", json=body,
                       headers=_headers(settings))
    except httpx.ReadTimeout as e:
        raise LLMError(f"LLM request failed: {e.__class__.__name__}: {e}") from e
    except httpx.HTTPError as e:
        raise LLMUnavailable(f"LLM request failed: {e.__class__.__name__}: {e}") from e
    dt = time.monotonic() - t0
    if r.status_code != 200:
        raise _http_error("LLM server", r)
    try:
        data = r.json()
        msg = data["choices"][0]["message"]
        if not isinstance(msg, dict):
            raise TypeError("message")
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise LLMError("LLM server returned an unexpected response shape") from e
    usage = data.get("usage") or {}
    log(logger, logging.INFO, "llm call", seconds=round(dt, 2),
        prompt_tokens=usage.get("prompt_tokens"), completion_tokens=usage.get("completion_tokens"),
        tools=len(msg.get("tool_calls") or []))  # fmt: skip
    return msg


async def chat_stream(settings: Settings, messages: list[dict], *, max_tokens: int,
                      read_timeout: float, temperature: float = 0.3) -> AsyncIterator[str]:
    """Stream the text deltas of one chat completion (OpenAI SSE). The caller owns the overall
    deadline; cancelling the iteration closes the upstream request (the server stops generating).
    Raises LLMBusy for HTTP 429/503, LLMError for everything else."""
    body: dict = {"messages": messages, "max_tokens": max_tokens, "temperature": temperature,
                  "stream": True}  # fmt: skip
    if settings.llm_model:
        body["model"] = settings.llm_model
    try:
        headers = _headers(settings)
        client = httpx.AsyncClient(timeout=httpx.Timeout(read_timeout, connect=5.0),
                                   trust_env=False, verify=tls_verify(settings))
    except (OSError, ssl.SSLError) as e:  # unreadable key or CA file
        raise LLMError(f"LLM client setup failed: {e.__class__.__name__}") from e
    finished = False  # a chunk carried a finish_reason: complete even without [DONE]
    try:
        async with client:
            async with client.stream("POST", f"{settings.llm_base_url}{settings.llm_chat_path}",
                                     json=body, headers=headers) as r:
                if r.status_code in (429, 503):
                    raise LLMBusy(f"LLM server busy (HTTP {r.status_code})")
                if r.status_code != 200:
                    body = (await r.aread()).decode("utf-8", "replace")[:200]
                    raise _http_error("LLM server", httpx.Response(r.status_code, text=body))
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(chunk, dict) and chunk.get("error"):
                        raise LLMError("LLM stream reported an error")
                    try:
                        choice = chunk["choices"][0]
                        delta = choice.get("delta") or {}
                    except (KeyError, IndexError, TypeError, AttributeError):
                        continue
                    if choice.get("finish_reason"):
                        finished = True
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        yield piece
                if finished:  # some servers/proxies never send [DONE]
                    return
                # neither [DONE] nor finish_reason: the connection ended early, truncated
                raise LLMUnavailable("LLM stream ended before [DONE] (truncated answer)")
    except httpx.HTTPError as e:
        raise LLMUnavailable(f"LLM stream failed: {e.__class__.__name__}") from e


# The answer of the capability probe, per server and model: (time, has vision). Open WebUI asks
# every backend for /api/models, which can take more than 10 s when one is down.
_VISION_SEEN: dict[tuple[str, str], tuple[float, bool]] = {}
VISION_CACHE_S = 600.0


def server_has_vision(settings: Settings) -> bool:
    """True if the chat server reports image input (llm_vision, else /props, then models).
    An answer is kept for 10 minutes. A failed probe is not kept."""
    if settings.llm_vision is not None:
        return settings.llm_vision
    key = (settings.llm_base_url, settings.llm_model or "")
    seen = _VISION_SEEN.get(key)
    if seen and time.monotonic() - seen[0] < VISION_CACHE_S:
        return seen[1]
    has = _probe_vision(settings)
    _VISION_SEEN[key] = (time.monotonic(), has)
    return has


def _probe_vision(settings: Settings) -> bool:
    try:
        with _client(30, settings) as c:
            r = c.get(f"{settings.llm_base_url}/props", headers=_headers(settings))
            if r.status_code == 200:
                try:
                    mods = r.json().get("modalities")
                except ValueError, AttributeError:
                    mods = None  # e.g. Open WebUI serves its HTML app for unknown paths
                if isinstance(mods, dict):
                    return bool(mods.get("vision"))
            url = f"{settings.llm_base_url}{settings.llm_models_path}"
            r = c.get(url, headers=_headers(settings))
            if r.status_code >= 500 or r.status_code == 429:  # down or busy: not "no vision"
                raise LLMUnavailable(f"cannot query LLM server capabilities: HTTP {r.status_code}")
            if r.status_code == 200:
                for m in r.json().get("data", []):
                    if "image" in (m.get("architecture") or {}).get("input_modalities", []):
                        return True
                    caps = (((m.get("info") or {}).get("meta") or {}).get("capabilities")) or {}
                    wanted = not settings.llm_model or m.get("id") == settings.llm_model
                    if caps.get("vision") and wanted:
                        return True  # Open WebUI model metadata
    except httpx.HTTPError as e:
        raise LLMUnavailable(f"cannot query LLM server capabilities: {e.__class__.__name__}") from e
    except ValueError as e:
        raise LLMError(f"cannot query LLM server capabilities: {e.__class__.__name__}") from e
    return False


def embed(settings: Settings, texts: list[str]) -> list[list[float]]:
    """bge-m3 embeddings (1024d, L2-normalised) from the CPU llama.cpp embedding server."""
    if not texts:
        return []
    try:
        with _client(settings.embed_timeout_s, settings) as c:
            r = c.post(
                f"{settings.embed_base_url}/v1/embeddings",
                json={"input": texts, "model": settings.embed_model},
            )
    except httpx.HTTPError as e:
        raise LLMUnavailable(f"embedding request failed: {e.__class__.__name__}: {e}") from e
    if r.status_code != 200:
        raise _http_error("embedding server", r)
    try:
        rows = sorted(r.json()["data"], key=lambda d: d["index"])
        vecs = [d["embedding"] for d in rows]
    except (ValueError, KeyError, TypeError) as e:
        raise LLMError("embedding server returned an unexpected response shape") from e
    if len(vecs) != len(texts) or any(len(v) != 1024 for v in vecs):
        raise LLMError("embedding server returned wrong count or dimension (expected 1024)")
    return vecs
