import logging
import time

from tests.test_homepage import _pdf

from reeldex import homepage, pdfchild


def test_normal_pdf_text():
    text = "Spaghetti Carbonara 12,50 Euro"
    assert "Carbonara" in homepage.pdf_text(_pdf(text, image=False), 5000)


def test_scanned_pdf_images_come_back_as_bytes():
    got = pdfchild.parse_pdf(_pdf(None, image=True), mode="images", max_pages=12, ocr_pages=4)
    assert got and got["images"] and all(isinstance(i, bytes) for i in got["images"])


def test_garbage_is_no_text():
    assert homepage.pdf_text(b"%PDF-1.4 garbage \x00\xff" * 50, 5000) == ""
    assert homepage.pdf_text(b"", 5000) == ""


def test_memory_limit_kills_child(caplog):
    caplog.set_level(logging.WARNING)
    got = pdfchild.parse_pdf(_pdf("x", image=False), mode="text", max_pages=12, text_cap=100,
                             mem_mb=30)
    assert got is None
    assert any("pdf child" in r.message for r in caplog.records)


def test_memory_limit_via_settings(monkeypatch):
    monkeypatch.setenv("REELDEX_PDF_CHILD_MEM_MB", "30")
    from reeldex.config import get_settings
    get_settings.cache_clear()
    try:
        assert homepage.pdf_text(_pdf("Hello menu", image=False), 5000) == ""
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_time_limit_kills_child():
    t = time.monotonic()
    assert pdfchild.parse_pdf(_pdf("x", image=False), mode="text", max_pages=12, text_cap=100,
                              timeout=0.05) is None
    assert time.monotonic() - t < 5


def test_parent_survives_and_works_after_failure():
    assert pdfchild.parse_pdf(b"junk", mode="text", max_pages=12, text_cap=100) is None
    assert "Soup" in homepage.pdf_text(_pdf("Soup 5,00", image=False), 5000)
