"""Entry URLs that visibly stop short (OCR/caption ellipsis) are not stored or followed."""

import pytest
from test_knowledge_stages import entry

from reeldex.knowledge import EntryModel, find_urls

pytestmark = pytest.mark.portable


def test_truncated_url_is_dropped_and_a_normal_one_kept():
    def payload(url):
        return EntryModel.model_validate(entry("tool", "Zed", url=url)).payload()

    assert "url" not in payload("https://example.org/guides/run-your-resume-past-7-claudes..")
    assert "url" not in payload("https://example.org/guides/run-your-resu…")
    assert payload("https://example.org/guides/run.")["url"].startswith("https://")
    assert payload("https://example.org/guides/run")["url"] == "https://example.org/guides/run"
    assert find_urls("see https://example.org/a/very-long-pa... and https://example.org/ok.") == [
        "https://example.org/ok"]
