"""LLM client config: key file, Open WebUI endpoint paths, vision probe (no network)."""

import httpx
import pytest
import respx

from reeldex import llm
from reeldex.config import Settings
from reeldex.llm import chat, server_has_vision

pytestmark = pytest.mark.portable

URL = "http://owui.test:8444"


def owui(tmp_path, **kw) -> Settings:
    return Settings(llm_base_url=URL, llm_api_key="", secrets_dir=tmp_path,
                    llm_chat_path="/api/chat/completions", llm_models_path="/api/models",
                    **kw)  # fmt: skip


def test_key_from_file_and_owui_chat_path(tmp_path):
    (tmp_path / "llm_api_key").write_text("sk-file\n")
    s = owui(tmp_path, llm_model="gemma")
    assert s.llm_key() == "sk-file"
    assert Settings(llm_api_key="sk-env", secrets_dir=tmp_path).llm_key() == "sk-env"
    with respx.mock(assert_all_mocked=True) as r:
        route = r.post(f"{URL}/api/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        )
        assert chat(s, [{"role": "user", "content": "x"}], max_tokens=5, timeout=5).text == "{}"
    req = route.calls.last.request
    assert req.headers["Authorization"] == "Bearer sk-file"


def test_no_key_file_sends_no_auth(tmp_path):
    s = owui(tmp_path)
    assert s.llm_key() == ""
    with respx.mock(assert_all_mocked=True) as r:
        route = r.post(f"{URL}/api/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        )
        assert chat(s, [{"role": "user", "content": "x"}], max_tokens=5, timeout=5).text == "{}"
    assert "Authorization" not in route.calls.last.request.headers


def test_vision_probe_survives_html_props_and_reads_owui_meta(tmp_path):
    s = owui(tmp_path, llm_model="gemma")
    models = {
        "data": [
            {"id": "other", "info": {"meta": {"capabilities": {"vision": True}}}},
            {"id": "gemma", "info": {"meta": {"capabilities": {"vision": True}}}},
        ]
    }
    with respx.mock(assert_all_mocked=True) as r:
        r.get(f"{URL}/props").mock(return_value=httpx.Response(200, text="<!doctype html>"))
        r.get(f"{URL}/api/models").mock(side_effect=lambda _: httpx.Response(200, json=models))
        assert server_has_vision(s) is True
        models["data"].pop()  # only a different model has vision
        assert server_has_vision(s) is True  # the first answer is kept
        llm._VISION_SEEN.clear()
        assert server_has_vision(s) is False


def test_vision_probe_5xx_means_server_down_not_no_vision(tmp_path):
    from reeldex.llm import LLMUnavailable

    s = owui(tmp_path, llm_model="gemma")
    with respx.mock(assert_all_mocked=True) as r:
        r.get(f"{URL}/props").mock(return_value=httpx.Response(502))
        r.get(f"{URL}/api/models").mock(return_value=httpx.Response(503))
        with pytest.raises(LLMUnavailable):
            server_has_vision(s)  # the worker retries later; vision is not skipped for good


def test_vision_override_skips_probe(tmp_path):
    with respx.mock(assert_all_mocked=True):  # any request would raise
        assert server_has_vision(owui(tmp_path, llm_vision=True)) is True
        assert server_has_vision(owui(tmp_path, llm_vision=False)) is False


def _stream(s, body: str):
    import asyncio

    from reeldex.llm import chat_stream

    async def go():
        with respx.mock(assert_all_mocked=True) as r:
            r.post(f"{URL}/api/chat/completions").mock(
                return_value=httpx.Response(200, text=body))
            return [p async for p in chat_stream(s, [], max_tokens=5, read_timeout=5)]

    return asyncio.run(go())


def test_stream_complete_with_done_returns_pieces(tmp_path):
    body = 'data: {"choices":[{"delta":{"content":"a"}}]}\n\ndata: [DONE]\n\n'
    assert _stream(owui(tmp_path), body) == ["a"]


def test_stream_without_done_is_truncated(tmp_path):
    from reeldex.llm import LLMError

    body = 'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
    with pytest.raises(LLMError):
        _stream(owui(tmp_path), body)


def test_stream_finish_reason_without_done_is_complete(tmp_path):
    body = ('data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')
    assert _stream(owui(tmp_path), body) == ["a"]


def test_stream_error_chunk_raises(tmp_path):
    from reeldex.llm import LLMError

    body = 'data: {"choices":[{"delta":{"content":"a"}}]}\n\ndata: {"error":{"message":"x"}}\n\n'
    with pytest.raises(LLMError):
        _stream(owui(tmp_path), body)


def test_vision_answer_kept_but_failure_not(tmp_path):
    from reeldex.llm import LLMUnavailable

    s = owui(tmp_path, llm_model="gemma")
    models = {"data": [{"id": "gemma", "info": {"meta": {"capabilities": {"vision": True}}}}]}
    with respx.mock(assert_all_mocked=True) as r:
        r.get(f"{URL}/props").mock(return_value=httpx.Response(404))
        route = r.get(f"{URL}/api/models").mock(
            side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json=models)])
        with pytest.raises(LLMUnavailable):
            server_has_vision(s)  # a timeout is not kept as "no vision"
        assert server_has_vision(s) is True
        assert server_has_vision(s) is True
        assert route.call_count == 2  # the third call used the kept answer
        key = (URL, "gemma")
        at, has = llm._VISION_SEEN[key]
        llm._VISION_SEEN[key] = (at - llm.VISION_CACHE_S - 1, has)  # 10 minutes later
        route.side_effect = [httpx.Response(200, json={"data": []})]
        assert server_has_vision(s) is False  # after 10 minutes the server is asked again
