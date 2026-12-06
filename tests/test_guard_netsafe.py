"""SSRF protection must still allow public HTTPS and every documented safe port."""

import httpx
import pytest

from reeldex.netsafe import BlockedError, check_url, fetch


@pytest.mark.parametrize("scheme,port", [("http", 80), ("https", 443),
                                         ("http", 8080), ("https", 8443)])
def test_public_ports_allow_real_content_and_reject_private_targets(scheme, port):
    url = f"{scheme}://public.example:{port}/page"
    resolve = lambda host, port: ["93.184.216.34", "2606:4700:4700::1111"]  # noqa: E731
    assert check_url(url, resolve) == url
    seen = []

    def respond(request):
        seen.append(request.url.host)
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=b"hello")

    result = fetch(url, max_bytes=100, timeout=1, resolver=resolve,
                   transport=httpx.MockTransport(respond))
    assert result.body == b"hello" and not result.truncated
    assert seen == ["public.example"]
    with pytest.raises(BlockedError):
        check_url(url, lambda host, port: ["93.184.216.34", "10.0.0.1"])
