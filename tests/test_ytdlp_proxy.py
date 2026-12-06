import sys
import types

import pytest

from reeldex.stages import fetch

pytestmark = pytest.mark.portable


def _run(monkeypatch, settings):
    seen = {}

    class FakeYDL:
        def __init__(self, opts):
            seen.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            return {}

        def sanitize_info(self, info):
            return info

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    monkeypatch.setattr(fetch.ytdlp_hook, "install", lambda ydl: None)
    fetch._ydl_download("https://example.org/v", settings.media_dir, settings, None)
    return seen


def test_proxy_is_passed_to_ytdlp_when_configured(monkeypatch, settings):
    settings.ytdlp_proxy = "http://ytdlp-egress:3128"
    assert _run(monkeypatch, settings)["proxy"] == "http://ytdlp-egress:3128"


def test_no_proxy_option_when_unset(monkeypatch, settings):
    settings.ytdlp_proxy = ""
    assert "proxy" not in _run(monkeypatch, settings)
