"""Library lookup: match the words of a question against the words the user's own library has.

Both backends match whole words only (Postgres `simple`, SQLite FTS5 `unicode61`, no stemming),
and the library is mixed German and English, so a language-specific stemmer in the database does
not fit. This module does it in code, against the vocabulary the user's library actually contains,
so it is language independent and can only ever expand a word to words that exist in this
library. Nothing is invented.

Vocabulary (per user, never shared): the words of entry title, name, alias, kind, category, city,
address and summary, and of source title, author and summary. Not in it: captions, notes and
transcripts (large; a word that only occurs there is searched exactly as typed, never expanded).
One query per table loads it; it is cached per user and checked on every use with one cheap
count + max(updated_at) query per table (a rename that does not touch updated_at is picked up
after CACHE_TTL_S at the latest). At most CACHE_USERS users are cached (LRU).

Rules, in order, for one keyword (`forms`; the keyword itself always stays in the result):

1. Folding: lower case, ß -> ss, diacritics dropped, ae/oe/ue -> a/o/u. "Märkte", "Maerkte" and
   "Markte" are the same folded word.
2. Word forms: a light suffix stripper (plural / case endings such as -e -n -en -er -ern -s -es,
   English -ies -ed; at least four letters of stem stay; -e needs five) gives a stem. Library words
   with the same stem are forms of the keyword: restaurants/restaurant, Märkte/Markt/Märkten.
3. Compounds: a library word whose stem starts or ends with the keyword's stem counts, and so
   does a library word that is the END (the head) of the keyword, when the shorter part has at
   least COMPOUND_MIN (5) letters and the rest at least 3: Märkte finds Weihnachtsmarkt and
   Marktplatz, Weihnachtsmärkte finds Markt. A library word at the START of the keyword is
   not used (the keyword "Weihnachtsmarkt" must not find a "Weihnachts-Eisbahn" through the
   modifier). Never the middle. At most MAX_FORMS words per keyword.
4. Numbers, versions and anything with a digit: exact word only, no rule above.
5. Similar names (`near_names`, never used for searching): a keyword that is NOT in the
   library by rules 2-3 and has at least FUZZY_MIN (5) letters is compared with the words of
   entry titles, names and aliases: one edit (substitution, insertion, deletion, swap) up to
   seven letters, two edits from eight letters on if the first letter is the same. Returns
   the entries that carry such a word, closest first. The Ask page puts these into the prompt as
   candidates so the small model never judges similarity itself.

Limits, known and accepted: "Markt" and "Marke" are different (no match, good) but "Marketing"
is a compound of "Marke" by rule 3, and "Reise" (trip) can meet "Reis" (rice) only through rule
3, not rule 2. Short words (under five letters) never fuzzy match or match inside compounds:
"bar" does not find "Barcelona". Only prefix/suffix compounds; no word splitting. Words are
`[^\\W_]+` runs, so "e-bike" is "e" and "bike". Folding ue -> u makes "Quelle" and "Qulle" equal,
which is harmless because both sides are folded the same way.
"""

import bisect
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field

WORD = re.compile(r"[^\W_]+")
COMPOUND_MIN = 5
COMPOUND_REST_MIN = 3
FUZZY_MIN = 5
MAX_FORMS = 12
MAX_NEAR = 3
CACHE_USERS = 32
CACHE_TTL_S = 60.0

ENTRY_SQL = (
    "SELECT e.id AS id, e.payload->>'title' AS title, e.payload->>'name' AS name, "
    "e.payload->>'alias' AS alias, e.payload->>'kind' AS kind, "
    "e.payload->>'category' AS category, e.payload->>'city' AS city, "
    "e.payload->>'address' AS address, e.payload->>'summary' AS summary "
    "FROM entries e WHERE e.user_id = %s"
)
SOURCE_SQL = "SELECT title, author, summary FROM sources WHERE user_id = %s"
_NAME_FIELDS = ("title", "name", "alias")
_ENTRY_FIELDS = ("kind", "category", "city", "address", "summary")


def fold(word: str) -> str:
    w = word.lower().replace("ß", "ss")
    w = "".join(c for c in unicodedata.normalize("NFKD", w) if not unicodedata.combining(c))
    return w.replace("ae", "a").replace("oe", "o").replace("ue", "u")


def _strip_once(w: str) -> str:
    # "boxes", "churches": es after x, s, z, ch, sh
    if w.endswith("es") and len(w) > 4 and (w[-3] in "xsz" or w[-4:-2] in ("ch", "sh")):
        return w[:-2]
    for suf, keep in (("ern", 4), ("ies", 3), ("en", 4), ("er", 4), ("ed", 4), ("es", 4),
                      ("e", 5), ("n", 4), ("s", 3)):
        if w.endswith(suf) and len(w) - len(suf) >= keep:
            if suf == "ies":
                return w[:-3] + "y"
            if suf == "s" and w.endswith("ss"):
                return w
            return w[: -len(suf)]
    return w


def stem(folded: str) -> str:
    """Light suffix stripping of a folded word (see the module docstring, rule 2)."""
    if not folded.isalpha() or len(folded) < 4:
        return folded
    for _ in range(3):
        nxt = _strip_once(folded)
        if nxt == folded:
            break
        folded = nxt
    return folded


def _deletes(w: str, n: int = 1) -> set[str]:
    """`w` with up to `n` letters removed (without `w` itself)."""
    out: set[str] = set()
    level = {w}
    for _ in range(n):
        level = {x[:i] + x[i + 1:] for x in level for i in range(len(x))}
        out |= level
    return out


def distance(a: str, b: str, limit: int) -> int:
    """Optimal string alignment distance (substitution, insertion, deletion, adjacent swap),
    `limit + 1` when it is larger."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if prev2 is not None and i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                v = min(v, prev2[j - 2] + 1)
            cur.append(v)
        prev2, prev = prev, cur
        if min(prev) > limit:
            return limit + 1
    return min(prev[-1], limit + 1)


@dataclass
class Near:
    word: str  # the library word (folded)
    dist: int
    entry_ids: list


@dataclass
class Lookup:
    """One user's vocabulary. Built by `load`; read-only afterwards."""

    words: set = field(default_factory=set)  # folded words
    raw: set = field(default_factory=set)  # lower-cased words as written (what the database holds)
    by_stem: dict = field(default_factory=dict)  # stem -> {folded word}
    stems: list = field(default_factory=list)  # sorted stems of alphabetic words
    rev_stems: list = field(default_factory=list)  # sorted reversed stems
    names: dict = field(default_factory=dict)  # folded name word (len >= FUZZY_MIN) -> [entry id]
    _names: dict = field(default_factory=dict)  # raw name word -> {entry id}
    _deletes: dict | None = None

    def add(self, text, entry_id=None, name: bool = False):
        toks = WORD.findall(str(text or "").lower())
        self.raw.update(toks)
        if name and entry_id is not None:
            for t in toks:
                if len(t) >= FUZZY_MIN:
                    self._names.setdefault(t, set()).add(entry_id)

    def finish(self) -> Lookup:
        for r in self.raw:
            w = fold(r)
            self.words.add(w)
            if w.isalpha() and len(w) >= 3:
                self.by_stem.setdefault(stem(w), set()).add(r)
        for r, ids in self._names.items():
            w = fold(r)
            if len(w) >= FUZZY_MIN and w.isalpha():
                self.names.setdefault(w, []).extend(i for i in sorted(ids, key=str)
                                                    if i not in self.names.get(w, ()))
        self._names = {}
        self.stems = sorted(self.by_stem)
        self.rev_stems = sorted(s[::-1] for s in self.by_stem)
        return self

    def known(self, word: str) -> bool:
        """The word, or a word form of it, is in the library (rules 2 and 3)."""
        f = fold(word)
        return f in self.words or len(self.forms(word)) > 1

    def _compounds(self, f: str, s: str) -> list[str]:
        out: list[str] = []
        if len(s) >= COMPOUND_MIN:  # library words that start or end with the keyword
            lo = bisect.bisect_left(self.stems, s)
            for st in self.stems[lo:lo + 40]:
                if not st.startswith(s):
                    break
                if len(st) - len(s) >= COMPOUND_REST_MIN:
                    out.append(st)
            r = s[::-1]
            lo = bisect.bisect_left(self.rev_stems, r)
            for rs in self.rev_stems[lo:lo + 40]:
                if not rs.startswith(r):
                    break
                if len(rs) - len(r) >= COMPOUND_REST_MIN:
                    out.append(rs[::-1])
        if s in self.by_stem:  # the library has the keyword itself: never widen it to its head
            return self._words(out)
        for n in range(COMPOUND_MIN, len(f) - COMPOUND_REST_MIN + 1):  # the keyword's head
            ps = stem(f[-n:])  # (a library word at its start is only a modifier: not used)
            if len(ps) >= COMPOUND_MIN and ps in self.by_stem and ps != s:
                out.append(ps)
        return self._words(out)

    def _words(self, out: list[str]) -> list[str]:
        words: list[str] = []
        for st in dict.fromkeys(out):
            words.extend(sorted(self.by_stem.get(st, ())))
        return words

    def forms(self, word: str) -> list[str]:
        """The keyword (lower case, as typed) plus library words that are forms or compounds of
        it (module docstring rules 1-4), at most MAX_FORMS in all."""
        low = word.lower()
        f = fold(word)
        out = [low]
        if not f.isalpha() or len(f) < 3:
            return out
        s = stem(f)
        out += sorted(self.by_stem.get(s, ()))
        out += self._compounds(f, s)
        return list(dict.fromkeys(out))[:MAX_FORMS]

    def _index(self) -> dict:
        if self._deletes is None:
            idx: dict[str, list[str]] = {}
            for w in self.names:
                for d in {w, *_deletes(w, 2 if len(w) >= 8 else 1)}:
                    idx.setdefault(d, []).append(w)
            self._deletes = idx
        return self._deletes

    def near_names(self, word: str) -> list[Near]:
        """Rule 5: entries whose title, name or alias has a word spelled almost like `word`,
        which itself is not in the library. Closest first."""
        f = fold(word)
        if not f.isalpha() or len(f) < FUZZY_MIN or self.known(word):
            return []
        limit = 2 if len(f) >= 8 else 1
        idx = self._index()
        cands = set()
        for d in {f, *_deletes(f, limit)}:
            cands.update(idx.get(d, ()))
        out = []
        for w in cands:
            d = distance(f, w, limit)
            if d > limit or (d == 2 and f[0] != w[0]):
                continue
            out.append(Near(w, d, self.names[w]))
        return sorted(out, key=lambda n: (n.dist, n.word))


# ---- per-user cache ----------------------------------------------------------------------------

_cache: OrderedDict[str, tuple[tuple, float, Lookup]] = OrderedDict()


def _fingerprint(conn, uid) -> tuple:
    out = []
    for table in ("entries", "sources"):
        r = conn.execute(
            f"SELECT count(*) AS n, max(updated_at) AS m FROM {table} WHERE user_id = %s",  # noqa: S608
            (uid,)).fetchone()
        out.append((r["n"], str(r["m"])))
    return tuple(out)


def load(conn, uid) -> Lookup:
    """Build the vocabulary of one user from scratch (two queries, no transcripts)."""
    lk = Lookup()
    for r in conn.execute(ENTRY_SQL, (uid,)):
        for key in _NAME_FIELDS:
            lk.add(r[key], r["id"], name=True)
        for key in _ENTRY_FIELDS:
            lk.add(r[key])
    for r in conn.execute(SOURCE_SQL, (uid,)):
        for key in ("title", "author", "summary"):
            lk.add(r[key])
    return lk.finish()


def for_user(conn, uid) -> Lookup:
    """The user's cached vocabulary; rebuilt when the entries or sources changed or the cache
    entry is older than CACHE_TTL_S. Keyed by user: nobody else's words are ever used."""
    key = str(uid)
    fp = _fingerprint(conn, uid)
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] == fp and now - hit[1] < CACHE_TTL_S:
        _cache.move_to_end(key)
        return hit[2]
    lk = load(conn, uid)
    _cache[key] = (fp, now, lk)
    _cache.move_to_end(key)
    while len(_cache) > CACHE_USERS:
        _cache.popitem(last=False)
    return lk


def clear_cache() -> None:
    _cache.clear()


def groups(conn, uid, words: list[str]) -> list[list[str]]:
    """One group per keyword: the keyword and the library's forms of it (`Lookup.forms`)."""
    lk = for_user(conn, uid)
    return [lk.forms(w) for w in words]


def name_candidates(conn, uid, words: list[str]) -> list[tuple[str, object]]:
    """[(question word, entry id)] for words that are not in the library but are spelled almost
    like an entry name (rule 5), at most MAX_NEAR, closest first, one entry per word at most
    twice."""
    lk = for_user(conn, uid)
    found: list[tuple[int, str, object]] = []
    for w in words:
        for n in lk.near_names(w)[:2]:
            for eid in n.entry_ids[:2]:
                found.append((n.dist, w, eid))
    found.sort(key=lambda x: x[0])
    out: list[tuple[str, object]] = []
    for _, w, eid in found:
        if all(eid != e for _, e in out):
            out.append((w, eid))
    return out[:MAX_NEAR]
