"""Library lookup: word forms, compounds, near names and the false friends, per user, cached.
All names are invented."""

import pytest
from conftest import link_web
from psycopg.types.json import Jsonb

from reeldex import db
from reeldex.web import ask, lookup, queries

pytestmark = pytest.mark.portable


@pytest.fixture(autouse=True)
def fresh_cache():
    lookup.clear_cache()
    yield
    lookup.clear_cache()


@pytest.fixture
def lib(conn, settings):
    out = {n: db.get_or_create_user(conn, n) for n in ("leon", "eve")}
    link_web(conn, "leon", "eve")

    def entry(user, title, typ="place", **payload):
        eid = db.new_id()
        conn.execute(
            "INSERT INTO entries (id, user_id, type, natural_key, payload) "
            "VALUES (%s, %s, %s, %s, %s)",
            (eid, out[user], typ, f"k:{eid}", Jsonb({"title": title, **payload})))
        return eid

    out["entry"] = entry
    out["s"] = settings.model_copy(update={"web_semantic_search": False})
    return out


def titles(res):
    return sorted(r["payload"]["title"] for r in res["entries"])


def hits(conn, uid, q):
    return titles(queries.search(conn, uid, q))


# ---- the vocabulary rules (no database) --------------------------------------------------------


def vocab(*texts, names=()):
    lk = lookup.Lookup()
    for t in texts:
        lk.add(t)
    for i, n in enumerate(names):
        lk.add(n, i, name=True)
    return lk.finish()


@pytest.mark.parametrize("word, library, expected", [
    ("Märkte", ["Markt in Zorbingen"], "markt"),  # German plural with umlaut, singular saved
    ("Markt", ["Zorbinger Märkte"], "märkte"),  # and the other way round
    ("Maerkte", ["Markt"], "markt"),  # ae spelling
    ("restaurants", ["Zorbix Restaurant"], "restaurant"),  # English plural
    ("bars", ["Bar Zorbix"], "bar"),
    ("Märkte", ["Zorbinger Weihnachtsmarkt"], "weihnachtsmarkt"),  # compound contains the keyword
    ("Weihnachtsmärkte", ["Markt"], "markt"),  # a library word is the head of the keyword
    ("Markt", ["Weihnachtsmärkte Zorbingen"], "weihnachtsmärkte"),  # compound saved inflected
])
def test_word_forms_and_compounds_match(word, library, expected):
    assert expected in vocab(*library).forms(word)


@pytest.mark.parametrize("word, library", [
    ("bar", ["Barcelona Zorbix"]),  # a short word never matches inside a longer one
    ("Markt", ["Marke Zorbix"]),  # Markt is not Marke
    ("Marke", ["Markt Zorbix"]),
    ("tool", ["Toolbox Zorbix"]),  # four letters: no compound
    ("v1", ["v12 Zorbix"]),  # digits: exact only
    ("2024", ["20245 Zorbix"]),
])
def test_false_friends_do_not_match(word, library):
    assert vocab(*library).forms(word) == [word.lower()]


def test_forms_only_ever_come_from_the_library():
    assert vocab("Zorbix Hammer").forms("Märkte") == ["märkte"]


def test_near_names():
    lk = vocab("Soulbeet", "Rubbles Corner", names=["Soulbeet", "Rubbles Corner"])
    assert [n.word for n in lk.near_names("Soulbeat")] == ["soulbeet"]  # one letter
    assert lk.near_names("Soulbeet") == []  # in the library: not unknown
    assert lk.near_names("Soul") == []  # too short
    assert lk.near_names("Bubble") == []  # unrelated
    assert vocab("Bark", names=["Bark"]).near_names("Bart") == []  # under five letters
    assert lk.near_names("Roulbeat") == []  # two letters off needs eight letters
    lk = vocab("Zorbixtron", names=["Zorbixtron"])
    assert lk.near_names("Zorbextran")  # two off, eight or more letters, same first letter
    assert lk.near_names("Aorbixtrop") == []  # two off and a different first letter


# ---- both backends: search ---------------------------------------------------------------------


def test_search_finds_word_forms(conn, lib):
    lib["entry"]("leon", "Weihnachtsmarkt Zorbingen")
    lib["entry"]("leon", "Zorbix Restaurant")
    lib["entry"]("leon", "Marke Quatsch")
    conn.commit()
    leon = lib["leon"]
    assert hits(conn, leon, "Märkte") == ["Weihnachtsmarkt Zorbingen"]
    assert hits(conn, leon, "Restaurants") == ["Zorbix Restaurant"]
    assert hits(conn, leon, "Weihnachtsmärkte Zorbingen") == ["Weihnachtsmarkt Zorbingen"]
    assert hits(conn, leon, "Markt") == ["Weihnachtsmarkt Zorbingen"]  # not "Marke Quatsch"
    # operators keep their meaning and bypass the lookup
    assert hits(conn, leon, '"Märkte"') == []
    assert hits(conn, leon, "restaurants or Märkte") == []


def test_search_unknown_words_stay_unknown(conn, lib):
    lib["entry"]("leon", "Zorbix Restaurant")
    conn.commit()
    assert hits(conn, lib["leon"], "Restaurants Paris") == []


def test_count_entries_counts_through_word_forms(conn, lib):
    for n in ("Markt Alpha", "Märkte Beta", "Weihnachtsmarkt Gamma", "Marke Delta"):
        lib["entry"]("leon", n)
    conn.commit()
    leon = lib["leon"]
    g = lookup.groups(conn, leon, ["märkte"])
    assert queries.count_entries(conn, leon, "märkte") == 1  # whole words only, as before
    assert queries.count_entries(conn, leon, "märkte", groups=g, op="or") == 3


def test_retrieve_matches_word_forms_and_counts_total(conn, lib):
    for i in range(10):
        lib["entry"]("leon", f"Weihnachtsmarkt Quarkdorf {i}")
    conn.commit()
    r = ask.retrieve(conn, lib["s"], lib["leon"], "Welche Weihnachtsmärkte in Zorbingen gibt es?")
    assert r.n_entries == ask.MAX_ENTRIES and r.total_entries == 10  # "8 of about 10"


def test_grounding_uses_forms_but_drops_unknown_words(conn, lib):
    lib["entry"]("leon", "Zorbingen Weihnachtsmarkt")
    lib["entry"]("leon", "Zorbix Restaurant")
    conn.commit()
    leon = lib["leon"]
    assert ask.grounded(conn, leon, "Mehr über Märkte in Zorbingen")  # only through word forms
    assert ask.grounded(conn, leon, "More about restaurants")
    assert not ask.grounded(conn, leon, "More about restaurants in Paris")  # Paris is not saved
    assert not ask.grounded(conn, leon, "Zeig Burgerläden in Zorbingen")


# ---- near-name candidates in the Ask context ---------------------------------------------------


def test_near_name_candidate_line_and_entry_in_context(conn, lib):
    soul = lib["entry"]("leon", "Soulbeet", "tool", summary="A garden planner")
    for i in range(12):
        lib["entry"]("leon", f"Zorbix tool {i}", "tool")
    conn.commit()
    r = ask.retrieve(conn, lib["s"], lib["leon"], "What is the tool Soulbeat?")
    alias = next(a for a, row in r.entries.items() if row["id"] == soul)
    assert r.candidates == [("soulbeat", alias)]
    user = ask.build_messages("What is the tool Soulbeat?", r, [])[-1]["content"]
    assert "Names in the library close to a word of the question" in user
    assert f'{alias} (question word "soulbeat")' in user
    assert "Soulbeet" in r.context  # the entry itself is in the context, under that tag


def test_no_candidate_line_for_known_or_far_words(conn, lib):
    lib["entry"]("leon", "Soulbeet", "tool")
    conn.commit()
    for q in ("What is the tool Soulbeet?", "What is the tool Bubbles?", "Soulb"):
        r = ask.retrieve(conn, lib["s"], lib["leon"], q)
        assert r.candidates == []
        assert "Names in the library close" not in ask.build_messages(q, r, [])[-1]["content"]


# ---- scoping and cache -------------------------------------------------------------------------


def test_other_users_vocabulary_never_counts(conn, lib):
    lib["entry"]("eve", "Weihnachtsmarkt Quarkdorf")
    lib["entry"]("eve", "Soulbeet", "tool")
    lib["entry"]("leon", "Zorbix")
    conn.commit()
    leon = lib["leon"]
    assert lookup.groups(conn, leon, ["märkte"]) == [["märkte"]]
    assert hits(conn, leon, "Märkte") == []
    assert lookup.name_candidates(conn, leon, ["soulbeat"]) == []
    assert [w for w, _ in lookup.name_candidates(conn, lib["eve"], ["soulbeat"])] == ["soulbeat"]
    assert not ask.grounded(conn, leon, "Märkte")
    r = ask.retrieve(conn, lib["s"], leon, "Märkte Soulbeat")
    assert r.empty and r.candidates == []


def test_cache_follows_added_and_renamed_entries(conn, lib):
    leon = lib["leon"]
    eid = lib["entry"]("leon", "Zorbix")
    conn.commit()
    assert lookup.groups(conn, leon, ["märkte"]) == [["märkte"]]
    first = lookup.for_user(conn, leon)
    assert lookup.for_user(conn, leon) is first  # cached while nothing changed
    lib["entry"]("leon", "Weihnachtsmarkt Quarkdorf")  # an entry is added
    conn.commit()
    assert "weihnachtsmarkt" in lookup.groups(conn, leon, ["märkte"])[0]
    assert lookup.for_user(conn, leon) is not first
    conn.execute("UPDATE entries SET payload = %s, updated_at = now() WHERE id = %s",
                 (Jsonb({"title": "Soulbeet"}), eid))  # renamed, as upsert/dedupe do
    conn.commit()
    assert [w for w, _ in lookup.name_candidates(conn, leon, ["soulbeat"])] == ["soulbeat"]


def test_cache_expires_after_the_ttl(conn, lib, monkeypatch):
    leon = lib["leon"]
    lib["entry"]("leon", "Zorbix")
    conn.commit()
    first = lookup.for_user(conn, leon)
    t = lookup.time.monotonic()
    monkeypatch.setattr(lookup.time, "monotonic", lambda: t + lookup.CACHE_TTL_S + 1)
    assert lookup.for_user(conn, leon) is not first


def test_cache_is_bounded(conn, lib, monkeypatch):
    monkeypatch.setattr(lookup, "CACHE_USERS", 1)
    lookup.for_user(conn, lib["leon"])
    lookup.for_user(conn, lib["eve"])
    assert list(lookup._cache) == [str(lib["eve"])]


def test_a_modifier_at_the_start_of_the_keyword_is_not_a_match():
    assert vocab("Weihnachts Eisbahn").forms("Weihnachtsmarkt") == ["weihnachtsmarkt"]


def test_a_keyword_the_library_has_is_not_widened_to_its_head():
    assert vocab("Weihnachtsmarkt Markt").forms("Weihnachtsmarkt") == ["weihnachtsmarkt"]
