"""A small de/en guess from stopwords: no model, no dependency. Used to tell the suggestion call
which language to write in (the small model ignores "use the language of the question") and by
`ask-eval` to check answers and chips."""

import re

# Words that tell the two languages apart (words both languages use are left out).
DE_WORDS = frozenset(
    "der das und ist nicht ein eine einen mit für auf von zu dem den sich auch ich du es wie "
    "aber oder wenn noch nur sind hat haben wurde wird sehr über gespeichert habe hast keine "
    "kein nichts gefunden bei nach aus dass dir mir mich dich welche welcher welches wo wann "
    "wer wieso warum gibt zeig zeige zeigen mal bitte mehr alle meine meinen dann dazu "
    "wofür dafür".split())
EN_WORDS = frozenset(
    "the and is are not with for on of to this that it you your have has been will very about "
    "saved found nothing no but or if only from at by which what there their was were "
    "can't don't did does do how my me show all more i where when who why any".split())


def detect_lang(text: str) -> tuple[str | None, int, int]:
    """('de' | 'en' | None when there is no signal or a tie, de hits, en hits)."""
    words = re.findall(r"[a-zäöüß']+", (text or "").lower())
    de, en = sum(w in DE_WORDS for w in words), sum(w in EN_WORDS for w in words)
    return ("de" if de > en else "en" if en > de else None), de, en
