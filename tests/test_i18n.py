"""UI language: catalogue completeness, rendering in both languages, date formats, JS strings."""

import ast
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reeldex.web import i18n
from reeldex.web.messages_de import DE, DE_PLURAL

pytestmark = pytest.mark.portable

WEB = Path(__file__).resolve().parent.parent / "src" / "reeldex" / "web"

_STR = r"""(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')"""
_CALL = re.compile(r"""(?<![\w.])_\(\s*""" + _STR)
_NCALL = re.compile(r"""(?<![\w.])ngettext\(\s*""" + _STR + r"""\s*,\s*""" + _STR)


def _unescape(a: str | None, b: str | None) -> str:
    raw = a if a is not None else b
    return raw.replace("\\'", "'").replace('\\"', '"')


def template_strings() -> tuple[set[str], set[str]]:
    """(singular strings, plural-pair singulars) used as _("...") / ngettext(one, other, n)."""
    singles: set[str] = set()
    plurals: set[str] = set()
    for f in (WEB / "templates").glob("*.html"):
        text = f.read_text(encoding="utf-8")
        for m in _CALL.finditer(text):
            singles.add(_unescape(m.group(1), m.group(2)))
        for m in _NCALL.finditer(text):
            plurals.add(_unescape(m.group(1), m.group(2)))
    return singles, plurals


def python_strings() -> set[str]:
    """Strings wrapped in N_("...") / _("...") / gettext("...") in web/*.py."""
    out: set[str] = set()
    for f in WEB.glob("*.py"):
        if f.name in ("i18n.py", "messages_de.py"):
            continue
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
            arg = node.args[0]
            if name in ("N_", "_", "gettext") and isinstance(arg, ast.Constant):
                if isinstance(arg.value, str):
                    out.add(arg.value)
    return out


def test_every_template_string_has_a_german_translation():
    singles, plurals = template_strings()
    assert len(singles) > 80  # the scan itself works
    missing = sorted(s for s in singles if s not in DE)
    assert not missing, f"no German translation (add to messages_de.DE): {missing}"
    missing_pl = sorted(s for s in plurals if s not in DE_PLURAL)
    assert not missing_pl, f"no German plural (add to messages_de.DE_PLURAL): {missing_pl}"


def test_every_python_string_has_a_german_translation():
    strings = python_strings()
    assert "This isn't yours to see" in strings  # the scan itself works
    missing = sorted(s for s in strings if s not in DE)
    assert not missing, f"no German translation: {missing}"


def test_catalogue_has_no_stale_or_broken_entries():
    singles, plurals = template_strings()
    used = singles | python_strings() | plurals
    # entries nothing refers to any more are dead weight (type labels etc. are in python_strings)
    stale = sorted(k for k in DE if k not in used)
    assert not stale, f"unused catalogue entries: {stale}"
    for k, v in DE.items():
        assert v.strip(), k
        # same %(name)s placeholders and %% escapes in both languages
        assert sorted(re.findall(r"%\(\w+\)\w", k)) == sorted(re.findall(r"%\(\w+\)\w", v)), k
    for k, (one, other) in DE_PLURAL.items():
        assert "%(n)s" in one and "%(n)s" in other, k


def test_fallback_to_english_for_unknown_strings():
    with i18n.use_lang("de"):
        assert i18n.gettext("Not in the catalogue") == "Not in the catalogue"
        assert i18n.gettext("Log out") == "Abmelden"
    with i18n.use_lang("en"):
        assert i18n.gettext("Log out") == "Log out"


def test_formatting_and_plurals():
    with i18n.use_lang("de"):
        assert i18n.ngettext("From %(n)s video", "From %(n)s videos", 1) == "Aus 1 Video"
        assert i18n.ngettext("From %(n)s video", "From %(n)s videos", 3) == "Aus 3 Videos"
        assert i18n.ngettext("Serves %(n)s", "Serves %(n)s", 4) == "Für 4 Personen"
        assert i18n.ngettext("Serves %(n)s", "Serves %(n)s", 1) == "Für 1 Person"
        assert i18n.ngettext("%(n)s already running", "%(n)s already running", 1) == "1 läuft schon"
    with i18n.use_lang("en"):
        assert i18n.ngettext("From %(n)s video", "From %(n)s videos", 3) == "From 3 videos"
        assert i18n.gettext("%(pct)s%% confidence", pct="90") == "90% confidence"


def test_norm_lang():
    assert i18n.norm_lang("DE") == "de" and i18n.norm_lang("de-AT") == "de"
    assert i18n.norm_lang("fr") is None and i18n.norm_lang("") is None
    assert i18n.norm_lang(None) is None


@pytest.mark.parametrize(
    ("dt", "now", "en", "de"),
    [
        (datetime(2026, 11, 8, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC), "8 Nov", "8. Nov."),
        (datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC), "1 Mar", "1. März"),
        (datetime(2026, 5, 31, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC), "31 May", "31. Mai"),
        (datetime(2025, 12, 24, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC), "24 Dec 2025",
         "24. Dez. 2025"),
    ],
)
def test_short_date_follows_language(dt, now, en, de):
    from reeldex.web.present import short_date

    assert short_date(dt, now) == en  # default language
    with i18n.use_lang("de"):
        assert short_date(dt, now) == de
    with i18n.use_lang("en"):
        assert short_date(dt, now) == en
    assert short_date(None) == ""


def test_catalogue_text_is_safe_to_emit_unescaped():
    # the template `_()` returns the catalogue text as written (placeholder values are escaped),
    # so it must not contain markup characters or ASCII double quotes (attributes use them)
    texts = [*DE, *DE.values(), *(t for pair in DE_PLURAL.values() for t in pair)]
    for t in texts:
        assert not set(t) & set('<>&"'), t


def test_placeholder_values_are_escaped_but_catalogue_text_is_not():
    with i18n.use_lang("en"):
        assert str(i18n.gettext_html("You're offline")) == "You're offline"
        out = i18n.gettext_html("Nothing in your library matches “%(q)s”.", q="<b>x</b> & \"y\"")
        assert "<b>" not in out and "&lt;b&gt;" in out and "&amp;" in out and "&#34;y&#34;" in out
    with i18n.use_lang("de"):
        out = i18n.gettext_html("Nothing in your library matches “%(q)s”.", q="<i>")
        assert out == "In deiner Bibliothek passt nichts zu „&lt;i&gt;“."


def test_navigation_is_really_german():
    assert DE["Sources"] == "Quellen" and DE["Entries"] == "Einträge" and DE["Map"] == "Karte"
    assert DE["Log out"] == "Abmelden" and DE["Appearance"] == "Darstellung"


def test_place_kinds_follow_the_language():
    from reeldex.web import present

    with i18n.use_lang("de"):
        assert present.category_label("sight", "place") == "Sehenswürdigkeiten"
        assert present.category_label("activity", "place") == "Aktivitäten"
        assert present.place_kind_label("cafe") == "Café"
        assert present.place_kind_label("Rooftop") == "Rooftop"  # outside the fixed set: as written
    with i18n.use_lang("en"):
        assert present.category_label("activity", "place") == "Activities"
        assert present.entry_kind({"type": "place", "payload": {"kind": "shop"}}) == "Shop"
    assert present.entry_kind({"type": "tool", "payload": {"category": "other"}}) == "Other"
