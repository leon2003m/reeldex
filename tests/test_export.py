"""Export conversions: answer Markdown / WhatsApp text, SRT and plain transcripts, file names."""

import pytest

from reeldex.web import export

pytestmark = pytest.mark.portable

LABELS = {"general": "Not from your library", "sources": "Sources"}

PARTS = [
    {"kind": "library", "text": "Try **Kebab Palace** first. It is _open_ late.",
     "entries": [{"n": 1, "title": "Kebab Palace", "where": "Berlin",
                  "url": "https://rx.example/entries/1"}],
     "sources": [{"title": "Berlin food [best]", "url": "https://youtu.be/x?t=12", "t": 12.0}]},
    {"kind": "general", "text": "Kebab is usually eaten warm.", "entries": [], "sources": []},
]  # fmt: skip


def test_answer_markdown():
    assert export.answer_markdown(PARTS, LABELS, "Where to eat?") == (
        "# Where to eat?\n\n"
        "Try **Kebab Palace** first. It is _open_ late.\n\n"
        "1. [Kebab Palace](https://rx.example/entries/1) - Berlin\n\n"
        "_Not from your library_\n\n"
        "Kebab is usually eaten warm.\n\n"
        "**Sources**\n\n"
        "- [Berlin food \\[best\\] (0:12)](https://youtu.be/x?t=12)\n"
    )


def test_answer_whatsapp_has_no_markdown_links_or_double_stars():
    out = export.answer_whatsapp(PARTS, LABELS)
    assert out == (
        "Try *Kebab Palace* first. It is _open_ late.\n\n"
        "1. *Kebab Palace* - Berlin: https://rx.example/entries/1\n\n"
        "_Not from your library_\n"
        "Kebab is usually eaten warm.\n\n"
        "*Sources*\n"
        "Berlin food [best] (0:12): https://youtu.be/x?t=12\n"
    )
    assert "**" not in out and "](" not in out and "<" not in out


def test_answer_without_links_and_sources_dedupe():
    parts = [{"kind": "library", "text": "x", "entries": [],
              "sources": [{"title": "A\nB", "url": "", "t": None}] * 2}]  # fmt: skip
    assert export.answer_markdown(parts, LABELS).count("- A B") == 1
    assert export.answer_whatsapp(parts, LABELS).endswith("*Sources*\nA B\n")


def test_untrusted_titles_cannot_break_out():
    parts = [{"kind": "library", "text": "t",
              "entries": [{"n": 1, "title": "x](http://evil) *y*\nz", "where": "", "url": "u (1)"}],
              "sources": []}]  # fmt: skip
    md = export.answer_markdown(parts, LABELS)
    assert "\\](http://evil)" in md and "\n\nz" not in md and "(u%20%281%29)" in md
    assert "*y*" not in export.answer_whatsapp(parts, LABELS).replace("*x](http://evil) y z*", "")


def test_empty_answer():
    assert export.answer_markdown([], LABELS) == "\n"
    assert export.answer_whatsapp([], LABELS) == "\n"


@pytest.mark.parametrize("title,expected", [
    ("Berlin food: the best!", "Berlin-food-the-best.md"),
    ("Käse & Brot ☃", "Kase-Brot.md"),
    ("../../etc/passwd\r\nX: y", "etc-passwd-X-y.md"),
    ("日本語", "export.md"),
    (None, "export.md"),
    ("a" * 200, "a" * 60 + ".md"),
])
def test_ascii_filename(title, expected):
    assert export.ascii_filename(title, "md") == expected


@pytest.mark.parametrize("question,stem", [
    ("Ramen Köln?", "reeldex-ask-ramen-koeln-"),
    ("Straße & Café", "reeldex-ask-strasse-cafe-"),
    ('../x"\r\n', "reeldex-ask-x-"),
    ("日本語", "reeldex-ask-"),
    (None, "reeldex-ask-"),
    ("a" * 200, "reeldex-ask-" + "a" * 60 + "-"),
])
def test_answer_filename(question, stem):
    assert export.answer_filename(question, "2026-12-25") == stem + "2026-12-25.md"


def test_srt_time_format():
    assert export.srt_time(0) == "00:00:00,000"
    assert export.srt_time(12.3456) == "00:00:12,346"
    assert export.srt_time(59.9996) == "00:01:00,000"
    assert export.srt_time(3723.5) == "01:02:03,500"
    assert export.srt_time(36000 + 1) == "10:00:01,000"
    assert export.srt_time(-4) == "00:00:00,000"


def test_srt_numbering_blank_lines_and_hours():
    segs = [{"start": 0.0, "end": 1.5, "text": "Hello"},
            {"start": 3700.25, "end": 3702.0, "text": "Late  \n line"}]  # fmt: skip
    assert export.transcript_srt(segs) == (
        "1\n00:00:00,000 --> 00:00:01,500\nHello\n\n"
        "2\n01:01:40,250 --> 01:01:42,000\nLate line\n"
    )


def test_srt_missing_end_empty_text_and_ordering():
    segs = [
        {"start": 5.0, "end": None, "text": "third"},
        {"start": 1.0, "text": "first"},
        {"start": 2.0, "end": 2.5, "text": "   "},  # empty: dropped, numbering stays dense
        {"start": 3.0, "end": 2.0, "text": "second"},  # end before start: next start
        {"end": 9.0, "text": "no start"},  # untimed: dropped
        "junk",
    ]
    out = export.transcript_srt(segs)
    assert out == (
        "1\n00:00:01,000 --> 00:00:03,000\nfirst\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\nsecond\n\n"
        "3\n00:00:05,000 --> 00:00:07,000\nthird\n"
    )


def test_srt_empty_inputs():
    assert export.transcript_srt(None) == ""
    assert export.transcript_srt([]) == ""
    assert export.transcript_srt([{"start": 1, "text": ""}]) == ""


def test_transcript_text():
    segs = [{"start": 4.0, "end": 5.0, "text": "b"}, {"start": 1.0, "end": 2.0, "text": " a  x "},
            {"start": 2.0, "text": ""}]  # fmt: skip
    assert export.transcript_text(segs) == "a x\nb\n"
    assert export.transcript_text([{"text": "para 1"}, {"text": ""}, {"text": "para 2"}]) == (
        "para 1\npara 2\n")
    assert export.transcript_text([]) == ""
