"""UI language (English default, Deutsch) as a plain catalogue: no gettext/Babel, no extra deps.

Templates call `{{ _("English text") }}` (or `_("... %(n)s ...", n=3)`, `ngettext(one, other, n)`).
The English text IS the key. A missing German entry falls back to the English text, and
tests/test_i18n.py fails when a string used in a template or in web/*.py has no entry in
`messages_de.DE` (so adding a string without translating it is caught in CI).

Where to add a string: write it in the template as `_("...")` (in Python: wrap with `N_("...")`
at definition and `gettext(x)` at use), then add `"English text": "Deutscher Text"` to
`messages_de.DE` (plurals: `DE_PLURAL`, keyed by the singular).

The active language lives in a ContextVar that the request handlers set while rendering, so
macros imported without context and filters see it too. Content (titles, transcripts, summaries)
is never translated.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from markupsafe import Markup

from .messages_de import DE, DE_PLURAL

LANGS = ("en", "de")
DEFAULT_LANG = "en"
LANG_NAMES = {"en": "English", "de": "Deutsch"}
LANG_COOKIE = "reeldex_lang"

current_lang: ContextVar[str] = ContextVar("reeldex_lang", default=DEFAULT_LANG)

MONTHS = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "de": ("Jan.", "Feb.", "März", "Apr.", "Mai", "Juni", "Juli", "Aug.", "Sept.", "Okt.",
           "Nov.", "Dez."),
}  # fmt: skip
WEEKDAYS = {  # Monday first
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "de": ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"),
}
WEEKDAYS_LONG = {
    "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "de": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
}
MONTHS_LONG = {
    "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"),
    "de": ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September",
           "Oktober", "November", "Dezember"),
}  # fmt: skip


@contextmanager
def use_lang(lang: str) -> Iterator[None]:
    """Translate in `lang` for the duration of the block (request handlers wrap rendering)."""
    token = current_lang.set(lang if lang in LANGS else DEFAULT_LANG)
    try:
        yield
    finally:
        current_lang.reset(token)


def norm_lang(value) -> str | None:
    """'de' / 'en' (any case, region suffix ignored) or None."""
    v = str(value or "").strip().lower().split("-")[0]
    return v if v in LANGS else None


def N_(msg: str) -> str:
    """Marks a string for the catalogue without translating it (module-level constants)."""
    return msg


def _msg(msg: str) -> str:
    return DE.get(msg, msg) if current_lang.get() == "de" else msg


def _plural(singular: str, plural: str, count: int) -> str:
    if current_lang.get() == "de":
        one, other = DE_PLURAL.get(singular, (singular, plural))
    else:
        one, other = singular, plural
    return one if count == 1 else other


def gettext(msg: str, **kw) -> str:
    """Plain text (JSON, logs, Python code)."""
    out = _msg(msg)
    return out % kw if kw else out


def ngettext(singular: str, plural: str, count: int, **kw) -> str:
    kw.setdefault("n", count)
    return _plural(singular, plural, count) % kw


# The template versions return Markup: the catalogue text is ours and stays as written (an
# apostrophe is not turned into &#39;), while every placeholder value (a search term, a title)
# is escaped by Markup's % operator.
def gettext_html(msg: str, **kw) -> Markup:
    out = Markup(_msg(msg))
    return out % kw if kw else out


def ngettext_html(singular: str, plural: str, count: int, **kw) -> Markup:
    kw.setdefault("n", count)
    return Markup(_plural(singular, plural, count)) % kw


def short_date(dt, now: datetime | None = None, lang: str | None = None) -> str:
    """"8 Nov" / "8. Nov." (with the year when it is not this year)."""
    if not dt:
        return ""
    lang = lang or current_lang.get()
    now = now or datetime.now(dt.tzinfo)
    month = MONTHS[lang][dt.month - 1]
    s = f"{dt.day}. {month}" if lang == "de" else f"{dt.day} {month}"
    return s if dt.year == now.year else f"{s} {dt.year}"
