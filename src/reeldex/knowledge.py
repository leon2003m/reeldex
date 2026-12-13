"""Entry model shared by extract / upsert / render: JSON schema, validation, natural keys."""

import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, ValidationError, field_validator

# What the model may answer. "howto" is the generalised recipe: ordered steps and an optional list
# of items (ingredients, materials, equipment) for a routine, method, technique or build guide.
# It is stored as the type "recipe" (`EntryModel.stored_type`): that type name is the storage
# name of the how-to shape, so old entries, URLs and keys stay valid and no table is rebuilt.
# What tells a food recipe from another how-to is the entry's kind (entrykinds.py).
ENTRY_TYPES = ("tool", "place", "idea", "recipe", "howto")
STORED_TYPE = {"howto": "recipe"}
PLACE_KINDS = ("bar", "restaurant", "cafe", "club", "sight", "activity", "shop", "hotel", "other")
URL_RE = re.compile(r"https?://[^\s<>\"'\\^`{|}]+", re.I)

# Fields that make up each type's payload (besides title and summary).
TYPE_FIELDS: dict[str, tuple[str, ...]] = {
    "tool": ("name", "category", "url"),
    "place": ("name", "kind", "address", "city", "country", "category", "highlights"),
    "idea": ("description",),
    "recipe": ("servings", "ingredients", "steps"),
    "howto": ("servings", "ingredients", "steps"),
}

Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
Long = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1200)]
MAX_HIGHLIGHTS = 15
MAX_INGREDIENTS = 40
MAX_STEPS = 30
MAX_TEMPLATES = 4
MAX_TEMPLATE_CHARS = 4000
TEMPLATE_LINE_SHARE = 0.7  # long templates pass when this share of their lines is in the source


def template_key(text: str) -> str:
    """Matching form of a template text: NFKC, casefolded, all whitespace removed (OCR and
    captions break lines and spaces differently from the original)."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def template_found(text: str, hay: str) -> bool:
    """True if a template text is in `hay` (already `template_key`-normalised): either as a
    whole, or, for 4+ lines, when at least TEMPLATE_LINE_SHARE of its lines are."""
    whole = template_key(text)
    if len(whole) < 3:
        return False
    if whole in hay:
        return True
    lines = [template_key(ln) for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    if len(lines) < 4:
        return False
    return sum(ln in hay for ln in lines) / len(lines) >= TEMPLATE_LINE_SHARE


def merge_templates(a: list, b: list) -> list[dict]:
    """Union of two template lists, deduplicated by normalised text, capped."""
    out: list[dict] = []
    seen: set[str] = set()
    for t in [*a, *b]:
        if not isinstance(t, dict):
            continue
        k = template_key(str(t.get("text") or ""))
        if k and k not in seen:
            seen.add(k)
            out.append(t)
    return out[:MAX_TEMPLATES]


def normalize_key(text: str) -> str:
    """Natural-key normalisation: unicode NFKC, casefold, collapsed whitespace, trimmed."""
    t = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", t).strip()


_DASHES = "-_\u2010\u2011\u2012\u2013\u2014\u2015\u2212"  # hyphen, underscore, typographic dashes
_QUOTES = "\"'`\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u00ab\u00bb\u2039\u203a()[]"


def entry_key(entry_type: str, text: str) -> str:
    """Natural key of an entry. Places keep `normalize_key` (they are matched by geography, see
    dedupe.py). Tools, ideas and recipes use a looser key, so spellings of one name that differ
    only in separators meet in one entry ("Foo-Bar", "foo_bar", "Foo Bar", "Foo.Bar", "Foo Bar."
    and "\u201cFoo Bar\u201d" are all "foo bar"). Rule, after normalize_key: hyphens, underscores
    and typographic dashes become spaces; a . , ; : ! ? that follows a letter or digit and is
    followed by a space, the end or a letter becomes a space (so "Node.js" and "Node js" meet);
    surrounding quotes and brackets are cut. Kept, because they change the name: a dot or comma
    between two digits (versions: "Qwen2.5" is not "Qwen 25"), a dot that starts a word (".NET"
    is not "NET"), and symbols such as + # & (C++ is not C). Idempotent; never empty for a
    non-blank name (a name of nothing but separators keeps its normalize_key form)."""
    base = normalize_key(text)
    if entry_type not in ("tool", "idea", "recipe", "howto"):
        return base
    t = base.translate({ord(c): " " for c in _DASHES})
    while True:  # cutting quotes can expose punctuation (`"foo."`): repeat until stable
        u = re.sub(r"(?<=[^\W_])[.,;:!?]+(?=\s|$|[^\W\d_])", " ", t)
        u = re.sub(r"\s+", " ", u).strip().strip(_QUOTES).strip()
        if u == t:
            break
        t = u
    return t or base


def truncated_url(u: str) -> bool:
    """A URL that visibly stops short: OCR and captions cut long links with ".." / "..." or an
    ellipsis character. What is left is a prefix of some other address, never a valid one."""
    u = u.strip().rstrip(")]}>'\"")
    return u.endswith("..") or "\u2026" in u


def find_urls(text: str | None) -> list[str]:
    """http(s) URLs explicitly present in text (trailing punctuation stripped, deduplicated);
    visibly truncated ones are skipped (truncated_url)."""
    out: dict[str, None] = {}
    for m in URL_RE.finditer(text or ""):
        if truncated_url(m.group(0)):
            continue
        u = m.group(0).rstrip(".,;:!?)]}>'\"")
        if len(u) > 8:
            out[u] = None
    return list(out)


class EvidenceModel(BaseModel):
    t_start: float | None = None
    t_end: float | None = None
    frame_index: int | None = None
    quote: Short = ""

    @field_validator("t_start", "t_end")
    @classmethod
    def _nonneg(cls, v):
        if v is not None and (v < 0 or v > 86400):
            raise ValueError("timestamp out of range")
        return v


MAX_DATES = 12


def _int_or_none(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int | float):
        return int(v) if float(v).is_integer() else None
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return None


class DateModel(BaseModel):
    """One date range as the model saw it: day and month as spoken or shown, the year only when
    the data states it (never guessed; stages/upsert resolves a missing year from the publish
    date). No end means a single day. Times are "HH:MM" or "" (all day)."""

    start_year: int | None = None
    start_month: int | None = None
    start_day: int | None = None
    end_year: int | None = None
    end_month: int | None = None
    end_day: int | None = None
    start_time: str = ""
    end_time: str = ""
    label: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""

    @field_validator("start_year", "start_month", "start_day", "end_year", "end_month",
                     "end_day", mode="before")
    @classmethod
    def _ints(cls, v):
        return _int_or_none(v)

    @field_validator("start_time", "end_time", "label", mode="before")
    @classmethod
    def _text(cls, v):
        return " ".join(str(v).split()) if isinstance(v, str | int | float) else ""


class IngredientModel(BaseModel):
    item: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    amount: Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)] = ""


def _str_list(v, limit: int, max_len: int):
    """Lenient list of non-empty clipped strings (deduplicated, order kept)."""
    if not isinstance(v, list):
        return []
    out: dict[str, None] = {}
    for item in v:
        if isinstance(item, str | int | float) and not isinstance(item, bool):
            t = " ".join(str(item).split())[:max_len]
            if t:
                out.setdefault(t)
        if len(out) >= limit:
            break
    return list(out)


class TemplateModel(BaseModel):
    """A text the video shows or says that the viewer may want to copy verbatim."""

    label: str = ""
    text: str = Field(min_length=1)

    @field_validator("label", mode="before")
    @classmethod
    def _label_str(cls, v):
        return " ".join(v.split())[:40] if isinstance(v, str) else ""

    @field_validator("text", mode="before")
    @classmethod
    def _text_str(cls, v):
        """Untrusted text: kept verbatim (line breaks included), only trimmed and capped."""
        return v.replace("\r\n", "\n").strip()[:MAX_TEMPLATE_CHARS] if isinstance(v, str) else v


class EntryModel(BaseModel):
    type: Literal["tool", "place", "idea", "recipe", "howto"]
    title: Short = Field(min_length=1)
    summary: Long = Field(min_length=1)
    name: Short = ""
    category: Short = ""
    url: Short = ""
    address: Short = ""
    city: Short = ""
    country: Short = ""
    description: Long = ""
    kind: Short = ""  # place: one of PLACE_KINDS
    highlights: list[str] = Field(default_factory=list)  # place: dishes, drinks, activities
    servings: Short = ""  # recipe
    ingredients: list[IngredientModel] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    when: Short = ""  # vague or recurring timing in words ("every year in December"), no range
    dates: list[DateModel] = Field(default_factory=list)
    sponsored: bool = False  # supported only by a paid/affiliate promotion: dropped in upsert
    event_type: str = ""  # dated entries: what kind of event, 1-2 words (eventtype.adopt_label)
    # What sort of thing the entry is, coined freely in 1-2 words. Kept in the stored extraction;
    # entrykinds.assign matches it against the user's kinds and files the entry under one.
    kind_label: str = ""
    templates: list[TemplateModel] = Field(default_factory=list)  # checked against the source
    evidence: list[EvidenceModel] = Field(default_factory=list, max_length=6)

    @field_validator("evidence", mode="before")
    @classmethod
    def _lenient_evidence(cls, v):
        """Drop invalid evidence items instead of rejecting the whole entry."""
        if not isinstance(v, list):
            return []
        good = []
        for item in v:
            try:
                good.append(EvidenceModel.model_validate(item))
            except ValidationError:
                continue
        return good[:6]  # the cap below: keep the first items rather than drop the entry

    @field_validator("dates", mode="before")
    @classmethod
    def _lenient_dates(cls, v):
        """Drop invalid date items instead of rejecting the whole entry."""
        if not isinstance(v, list):
            return []
        good = []
        for item in v:
            try:
                good.append(DateModel.model_validate(item))
            except ValidationError:
                continue
            if len(good) >= MAX_DATES:
                break
        return good

    @field_validator("templates", mode="before")
    @classmethod
    def _lenient_templates(cls, v):
        """Drop invalid or duplicate template items instead of rejecting the whole entry."""
        if not isinstance(v, list):
            return []
        good = []
        for item in v:
            try:
                good.append(TemplateModel.model_validate(item).model_dump())
            except ValidationError:
                continue
        return merge_templates(good, [])

    @field_validator("kind_label", mode="before")
    @classmethod
    def _kind_label_str(cls, v):
        """Untrusted free text: a short plain label or nothing."""
        return " ".join(str(v).split())[:40] if isinstance(v, str) else ""

    @field_validator("event_type", mode="before")
    @classmethod
    def _event_type_str(cls, v):
        return " ".join(v.split())[:120] if isinstance(v, str) else ""

    @field_validator("when", mode="before")
    @classmethod
    def _when_str(cls, v):
        return " ".join(v.split()) if isinstance(v, str) else ""

    @field_validator("highlights", mode="before")
    @classmethod
    def _lenient_highlights(cls, v):
        return _str_list(v, MAX_HIGHLIGHTS, 120)

    @field_validator("steps", mode="before")
    @classmethod
    def _lenient_steps(cls, v):
        return _str_list(v, MAX_STEPS, 500)

    @field_validator("ingredients", mode="before")
    @classmethod
    def _lenient_ingredients(cls, v):
        if not isinstance(v, list):
            return []
        good = []
        for item in v:
            if isinstance(item, str) and item.strip():
                item = {"item": item}
            try:
                good.append(IngredientModel.model_validate(item))
            except ValidationError:
                continue
            if len(good) >= MAX_INGREDIENTS:
                break
        return good

    @field_validator("servings", mode="before")
    @classmethod
    def _servings_str(cls, v):
        return "" if v is None else str(v)

    @field_validator("kind", mode="after")
    @classmethod
    def _kind(cls, v):
        k = v.strip().lower()
        return k if k in PLACE_KINDS or not k else "other"

    @field_validator("confidence", mode="before")
    @classmethod
    def _clip_confidence(cls, v):
        if isinstance(v, int | float) and not isinstance(v, bool):
            return min(1.0, max(0.0, float(v)))
        return v

    @property
    def stored_type(self) -> str:
        """The `entries.type` this entry is filed under ("howto" is stored as "recipe")."""
        return STORED_TYPE.get(self.type, self.type)

    def natural_name(self) -> str:
        """The string the natural key is derived from."""
        if self.type in ("idea", "recipe", "howto"):
            return self.title
        return self.name or self.title

    def payload(self) -> dict:
        p: dict = {"title": self.title, "summary": self.summary}
        for f in TYPE_FIELDS[self.type]:
            v = getattr(self, f)
            if f == "ingredients":
                v = [i.model_dump() for i in v]
            if v:
                p[f] = v
        if self.when:
            p["when"] = self.when
        if self.templates:
            p["templates"] = [t.model_dump() for t in self.templates]
        if self.type == "place" and "kind" not in p:
            p["kind"] = "other"
        if self.type in ("tool", "place") and "name" not in p:
            p["name"] = self.title
        if self.type == "tool" and "url" in p and (
            not re.match(r"^https?://", p["url"], re.I) or truncated_url(p["url"])
        ):
            del p["url"]  # only keep explicit, complete http(s) URLs
        return p


class ExtractionModel(BaseModel):
    source_summary: Long = ""
    entries: list[dict] = Field(default_factory=list)


def _evidence_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "t_start": {"type": ["number", "null"]},
            "t_end": {"type": ["number", "null"]},
            "frame_index": {"type": ["integer", "null"]},
            "quote": {"type": "string"},
        },
        "required": ["t_start", "t_end", "frame_index", "quote"],
        "additionalProperties": False,
    }


def _date_schema() -> dict:
    num = {"type": ["integer", "null"]}
    str_ = {"type": "string"}
    props = {"start_year": num, "start_month": num, "start_day": num, "end_year": num,
             "end_month": num, "end_day": num, "start_time": str_, "end_time": str_,
             "label": str_}  # fmt: skip
    return {"type": "object", "properties": props, "required": list(props),
            "additionalProperties": False}


def extraction_json_schema() -> dict:
    str_ = {"type": "string"}
    entry = {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": list(ENTRY_TYPES)},
            "title": str_,
            "summary": str_,
            "name": str_,
            "category": str_,
            "url": str_,
            "address": str_,
            "city": str_,
            "country": str_,
            "description": str_,
            "kind": {"type": "string", "enum": ["", *PLACE_KINDS]},
            "highlights": {"type": "array", "items": str_},
            "servings": str_,
            "ingredients": {"type": "array", "items": {
                "type": "object",
                "properties": {"item": str_, "amount": str_},
                "required": ["item", "amount"],
                "additionalProperties": False,
            }},
            "steps": {"type": "array", "items": str_},
            "when": str_,
            "dates": {"type": "array", "items": _date_schema()},
            "confidence": {"type": "number"},
            "sponsored": {"type": "boolean"},
            "event_type": str_,
            "kind_label": str_,
            "templates": {"type": "array", "items": {
                "type": "object",
                "properties": {"label": str_, "text": str_},
                "required": ["label", "text"],
                "additionalProperties": False,
            }},
            "evidence": {"type": "array", "items": _evidence_schema()},
        },
        "required": [
            "type", "title", "summary", "name", "category", "url", "address", "city",
            "country", "description", "kind", "highlights", "servings", "ingredients", "steps",
            "when", "dates", "confidence", "sponsored", "event_type", "kind_label", "templates",
            "evidence",
        ],
        "additionalProperties": False,
    }  # fmt: skip
    return {
        "type": "object",
        "properties": {
            "source_summary": str_,
            "entries": {"type": "array", "items": entry},
        },
        "required": ["source_summary", "entries"],
        "additionalProperties": False,
    }


def validate_entries(raw: list, max_entries: int) -> tuple[list[EntryModel], int]:
    """Validate each raw entry; return (valid entries, number dropped)."""
    ok: list[EntryModel] = []
    dropped = 0
    for item in raw:
        try:
            e = EntryModel.model_validate(item)
            if not entry_key(e.type, e.natural_name()):
                raise ValueError("empty natural key")
        except (ValidationError, ValueError):
            dropped += 1
            continue
        if len(ok) >= max_entries:
            dropped += 1
            continue
        ok.append(e)
    return ok, dropped
