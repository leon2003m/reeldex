"""Status questions for Ask ("tools I did not evaluate yet", "places I did not visit", "was ich
schon ausprobiert habe"): which entry statuses (web/entry_status.py) and which entry type the
question is about, worked out in code. Neither full-text nor embedding search can find "not yet
tried", so ask.retrieve selects the entries by status and the model only reads the `status:` line
of each one.

Pure functions, German and English, no I/O.
"""

import re
from dataclasses import dataclass

# a verb of triage (evaluate, try, visit, cook, check, test) ...
_VERB = (r"(?:evaluat\w*|tried|try(?:ing)?|visit\w*|cook\w*|test\w*|check\w*|review\w*|"
         r"(?:ge)?prüf\w*|(?:ge)?pruef\w*|(?:ge)?bewert\w*|evaluier\w*|ausprobier\w*|"
         r"(?:ge)?probiert\w*|besucht\w*|besuch\w*|gekocht\w*|getestet\w*|angeschaut\w*|"
         r"angesehen\w*|gemacht)")
# a past participle: "have I tried", not "I have to test" (a plain "have to" is no status)
_PAST = (r"(?:evaluated|tried|visited|cooked|tested|checked|reviewed|geprüft|geprueft|bewertet|"
         r"evaluiert|ausprobiert|probiert|besucht|gekocht|getestet|angeschaut|angesehen)")
# ... with a negation close before it ("did not visit", "never tried", "noch nicht geprüft")
OPEN = re.compile(
    rf"\b(?:not|\w+n't|never|yet\s+to|noch\s+nicht|nicht|nie|noch\s+kein\w*)\b"
    rf"(?:\W+\w+){{0,3}}?\W+{_VERB}\b"
    rf"|\bun(?:evaluated|tried|visited|tested|checked|reviewed)\b"
    rf"|\b(?:{_PAST})\W+(?:\w+\W+){{0,2}}?(?:yet\s+)?(?:noch\s+nicht|nicht|not\s+yet|never)\b"
    r"|\b(?:still|noch)\s+(?:open|offen|unreviewed|unbewertet)\b",
    re.I)
_NOUN = (r"(?:tools?|skills?|places?|recipes?|ideas?|entries|apps?|rezepte?|orte?|ideen|"
         r"eintr(?:ä|ae)ge)")
TO_EVALUATE = re.compile(
    rf"\b(?:marked\s+(?:as\s+)?to\s+evaluate|{_NOUN}\s+(?:\w+\s+)?to\s+evaluate"
    r"|still\s+(?:have\s+)?to\s+evaluate|still\s+to\s+check|zu\s+bewerten\w*"
    r"|noch\s+zu\s+(?:prüfen|pruefen|bewerten))\b", re.I)
DONE = re.compile(
    rf"\b(?:already|schon|bereits|have|habe|hab)\W+(?:\w+\W+){{0,3}}?{_PAST}\b"
    r"|\b(?:already|schon|bereits)\s+(?:done|erledigt)\b", re.I)
DROPPED = re.compile(r"\b(?:dropped|discarded|rejected|verworfen\w*|aussortiert\w*)\b", re.I)

TYPE_WORDS = {
    "tool": ("tool", "tools", "skill", "skills", "werkzeug", "werkzeuge", "app", "apps"),
    "place": ("place", "places", "ort", "orte", "restaurant", "restaurants", "bar", "bars",
              "cafe", "cafes", "café", "cafés", "spot", "spots"),
    "recipe": ("recipe", "recipes", "rezept", "rezepte"),
    "idea": ("idea", "ideas", "idee", "ideen"),
}


# status wording that says nothing about the topic
FILLER = frozenset("yet already never not noch nicht schon bereits nie kein keine done erledigt "
                   "dropped discarded rejected verworfen verworfene verworfenen evaluate "
                   "evaluated".split())


@dataclass(frozen=True)
class StatusQuestion:
    statuses: tuple[str, ...]
    entry_type: str | None  # set when the question names exactly one type
    words: frozenset[str]  # words that only carry the status or type: out of the keyword search

    def describe(self) -> str:
        names = {"new": "new (not triaged yet)", "to_evaluate": "to evaluate",
                 "done": "done (tried, visited or cooked)", "dropped": "dropped"}
        what = " or ".join(names[s] for s in self.statuses)
        return f"owner status {what}" + (f", type {self.entry_type}" if self.entry_type else "")


def parse(text: str) -> StatusQuestion | None:
    """The status question in `text`, or None when it is not about the owner's status."""
    if OPEN.search(text):
        statuses: tuple[str, ...] = ("new", "to_evaluate")
    elif TO_EVALUATE.search(text):
        statuses = ("to_evaluate",)
    elif DROPPED.search(text):
        statuses = ("dropped",)
    elif DONE.search(text):
        statuses = ("done",)
    else:
        return None
    low = {w.lower() for w in re.findall(r"\w+", text)}
    types = [t for t, ws in TYPE_WORDS.items() if low & set(ws)]
    words = {w for ws in TYPE_WORDS.values() for w in ws} | FILLER
    words |= {w for w in low if re.fullmatch(_VERB, w, re.I)}
    return StatusQuestion(statuses, types[0] if len(types) == 1 else None, frozenset(words))
