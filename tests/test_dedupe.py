"""Automatic duplicate merge: clear duplicates merge, different events at one venue stay apart,
the owner's work is safe, decisions are recorded, and a model outage defers."""

import json
import uuid
from datetime import date

import pytest
from conftest import jmerge
from psycopg.types.json import Jsonb
from test_entry_merge import add_date, add_image, add_note

from reeldex import dedupe
from reeldex.db import get_or_create_user, new_id
from reeldex.llm import ChatResult, LLMError, LLMUnavailable

pytestmark = pytest.mark.portable

ORIGIN = (48.13743, 11.57549)


def add_place(conn, uid, name, pos=ORIGIN, kind="other", geo_source="photon", conf="exact",
              label=None, evidence_sources=0, summary="about"):
    eid = new_id()
    payload = {"title": name, "name": name, "summary": summary, "kind": kind, "city": "München"}
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload, confidence, lat, lon, "
        "geo_source, geo_confidence, geo_label) VALUES (%s,%s,'place',%s,%s,0.7,%s,%s,%s,%s,%s)",
        (eid, uid, name.casefold(), Jsonb(payload), pos[0], pos[1], geo_source, conf, label))
    conn.commit()
    return eid


def shifted(m: float):
    return (ORIGIN[0] + m / 111_000.0, ORIGIN[1])


@pytest.fixture
def uid(conn):
    u = get_or_create_user(conn, "u")
    conn.commit()
    return u


def keys(conn):
    conn.rollback()
    return {r["natural_key"] for r in conn.execute("SELECT natural_key FROM entries")}


class FakeJudge:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, settings, messages, **kw):
        self.calls.append(messages)
        if isinstance(self.answer, Exception):
            raise self.answer
        return ChatResult(json.dumps(self.answer), 0.1, 1, 1)


def judge(monkeypatch, answer):
    f = FakeJudge(answer)
    monkeypatch.setattr("reeldex.dedupe.chat", f)
    return f


SAME = {"decision": "same", "confidence": 0.95, "reason": "one market"}


def test_german_and_english_name_of_one_market_merge_and_keep_the_german_name(
        conn, settings, uid, monkeypatch):
    j = judge(monkeypatch, SAME)
    a = add_place(conn, uid, "Kelmoor Christmas Market", shifted(20))
    b = add_place(conn, uid, "Kelmoor Christkindlmarkt")
    res = dedupe.run_user(conn, settings, uid)
    assert res["merged"] == 1 and j.calls == []  # a clear case: no model question
    assert keys(conn) == {"kelmoor christkindlmarkt"}
    kept = conn.execute("SELECT id FROM entries").fetchone()["id"]
    assert kept == b and a != b
    assert conn.execute("SELECT natural_key FROM entry_aliases").fetchone()["natural_key"] == (
        "kelmoor christmas market")  # a re-run of the other video lands on the kept entry
    log = conn.execute("SELECT * FROM auto_merges").fetchall()
    assert len(log) == 1 and log[0]["decided_by"] == "rule" and log[0]["kept_id"] == b


def test_borderline_pair_goes_to_the_model_and_merges_on_a_confident_same(
        conn, settings, uid, monkeypatch):
    j = judge(monkeypatch, SAME)
    add_place(conn, uid, "Tavik Hof Weihnachtsmarkt", shifted(30))
    add_place(conn, uid, "Hof Christmas Market")
    res = dedupe.run_user(conn, settings, uid)
    assert res["asked"] == 1 and res["merged"] == 1 and len(j.calls) == 1
    assert keys(conn) == {"tavik hof weihnachtsmarkt"}  # the original-language name stays
    assert conn.execute("SELECT decided_by FROM auto_merges").fetchone()["decided_by"] == "llm"


@pytest.mark.parametrize("answer", [
    {"decision": "unsure", "confidence": 0.9, "reason": "?"},
    {"decision": "same", "confidence": 0.5, "reason": "maybe"},
])
def test_unsure_model_leaves_both_and_records_undecided(conn, settings, uid, monkeypatch, answer):
    judge(monkeypatch, answer)
    add_place(conn, uid, "Tavik Hof Weihnachtsmarkt", shifted(30))
    add_place(conn, uid, "Hof Christmas Market")
    res = dedupe.run_user(conn, settings, uid)
    assert res["merged"] == 0 and res["undecided"] == 1 and len(keys(conn)) == 2
    assert conn.execute("SELECT decision FROM entry_pair_checks").fetchone()["decision"] == (
        "undecided")


def test_model_outage_defers_without_recording_then_merges_later(
        conn, settings, uid, monkeypatch):
    add_place(conn, uid, "Tavik Hof Weihnachtsmarkt", shifted(30))
    add_place(conn, uid, "Hof Christmas Market")
    judge(monkeypatch, LLMUnavailable("down"))
    res = dedupe.run_user(conn, settings, uid)
    assert res["deferred"] == 1 and res["merged"] == 0 and len(keys(conn)) == 2
    assert conn.execute("SELECT count(*) AS n FROM entry_pair_checks").fetchone()["n"] == 0
    judge(monkeypatch, LLMError("garbage"))  # a bad answer: recorded, retried much later
    assert dedupe.run_user(conn, settings, uid)["undecided"] == 1
    conn.execute("DELETE FROM entry_pair_checks")
    conn.commit()
    judge(monkeypatch, SAME)  # the server is back
    assert dedupe.run_user(conn, settings, uid)["merged"] == 1


def test_model_disabled_merges_only_clear_cases(conn, settings, uid, monkeypatch):
    j = judge(monkeypatch, SAME)
    settings.dedupe_llm = False
    add_place(conn, uid, "Tavik Hof Weihnachtsmarkt", shifted(30))
    add_place(conn, uid, "Hof Christmas Market")
    res = dedupe.run_user(conn, settings, uid)
    assert res["merged"] == 0 and j.calls == [] and len(keys(conn)) == 2


def test_different_events_at_the_same_venue_stay_apart(conn, settings, uid, monkeypatch):
    j = judge(monkeypatch, SAME)  # would say yes to anything: the rules must not ask
    w = add_place(conn, uid, "Tavik Hof Weihnachtsmarkt", shifted(10))
    al = add_place(conn, uid, "Brello Hof Weihnachtsmarkt", shifted(20))
    add_date(conn, uid, w, "2026-11-20", key="a")
    add_date(conn, uid, al, "2026-11-12", key="b")
    add_place(conn, uid, "Fendor Park Bazar", (48.1752, 11.5516))
    add_place(conn, uid, "Park Lichterzauber", (48.1753, 11.5517))
    add_place(conn, uid, "Kelmoor Platz", shifted(5), kind="sight")  # the square, not the market
    add_place(conn, uid, "Hof Gasthaus", shifted(15), kind="restaurant")
    res = dedupe.run_user(conn, settings, uid)
    assert res["merged"] == 0 and j.calls == [], res
    assert len(keys(conn)) == 6
    assert res["different"] >= 3
    again = dedupe.run_user(conn, settings, uid)  # recorded: not looked at again
    assert again["pairs"] == 0


def test_market_and_the_restaurant_inside_it(conn, settings, uid):
    add_place(conn, uid, "Hof Christmas Market", shifted(10))
    add_place(conn, uid, "Hof Restaurant Zum Hirsch", shifted(12), kind="restaurant")
    assert dedupe.run_user(conn, settings, uid)["merged"] == 0


def test_far_apart_and_city_level_entries_never_merge(conn, settings, uid):
    add_place(conn, uid, "Kelmoor Christkindlmarkt", shifted(400))
    add_place(conn, uid, "Kelmoor Christmas Market")
    add_place(conn, uid, "Garnok Tor Christkindlmarkt", ORIGIN, conf="city")
    add_place(conn, uid, "Garnok Tor Christmas Market", ORIGIN, conf="city")
    assert dedupe.run_user(conn, settings, uid)["merged"] == 0 and len(keys(conn)) == 4


def test_manual_location_that_disagrees_blocks_the_merge(conn, settings, uid):
    add_place(conn, uid, "Kelmoor Christkindlmarkt", shifted(90), geo_source="manual")
    add_place(conn, uid, "Kelmoor Christmas Market")
    res = dedupe.run_user(conn, settings, uid)
    assert res["merged"] == 0 and len(keys(conn)) == 2


def test_manual_location_that_agrees_is_kept_with_the_better_name(conn, settings, uid):
    m = add_place(conn, uid, "Kelmoor Christmas Market", shifted(10), geo_source="manual")
    add_place(conn, uid, "Kelmoor Christkindlmarkt")
    assert dedupe.run_user(conn, settings, uid)["merged"] == 1
    row = conn.execute("SELECT id, payload, geo_source, lat FROM entries").fetchone()
    assert row["id"] == m and row["geo_source"] == "manual"  # the owner's position stays
    assert row["payload"]["name"] == "Kelmoor Christkindlmarkt"  # with the better name
    assert abs(row["lat"] - shifted(10)[0]) < 1e-9


def test_owner_notes_photos_and_dates_move_and_nothing_is_lost(conn, settings, uid):
    a = add_place(conn, uid, "Kelmoor Christmas Market", shifted(20))
    b = add_place(conn, uid, "Kelmoor Christkindlmarkt")
    add_note(conn, uid, a, "my note")
    img = add_image(conn, uid, a)
    add_date(conn, uid, a, "2026-12-01", origin="manual", key="m1")
    assert dedupe.run_user(conn, settings, uid)["merged"] == 1
    conn.rollback()
    assert conn.execute("SELECT entry_id, body FROM entry_notes").fetchone() == {
        "entry_id": b, "body": "my note"}
    assert conn.execute("SELECT entry_id FROM entry_images WHERE id = %s", (img,)
                        ).fetchone()["entry_id"] == b
    assert conn.execute("SELECT entry_id FROM entry_dates").fetchone()["entry_id"] == b


def test_refused_merge_is_recorded_not_forced(conn, settings, uid):
    a = add_place(conn, uid, "Kelmoor Christmas Market", shifted(20))
    b = add_place(conn, uid, "Kelmoor Christkindlmarkt")
    add_note(conn, uid, a, "x" * 1500)
    add_note(conn, uid, b, "y" * 1500)  # together too long for one note
    res = dedupe.run_user(conn, settings, uid)
    assert res["refused"] == 1 and res["merged"] == 0 and len(keys(conn)) == 2
    assert conn.execute("SELECT decision FROM entry_pair_checks").fetchone()["decision"] == (
        "undecided")


def test_merge_is_idempotent_and_a_rerun_creates_no_new_duplicate(conn, settings, uid):
    add_place(conn, uid, "Kelmoor Christmas Market", shifted(20))
    add_place(conn, uid, "Kelmoor Christkindlmarkt")
    assert dedupe.run_user(conn, settings, uid)["merged"] == 1
    again = dedupe.run_user(conn, settings, uid)
    assert again["merged"] == 0 and again["pairs"] == 0
    assert len(keys(conn)) == 1
    assert conn.execute("SELECT count(*) AS n FROM auto_merges").fetchone()["n"] == 1


def test_owner_rejected_pair_is_never_merged_and_a_changed_pair_is_reconsidered(
        conn, settings, uid):
    a = add_place(conn, uid, "Kelmoor Christmas Market", shifted(20))
    b = add_place(conn, uid, "Kelmoor Christkindlmarkt")
    assert dedupe.reject_pair(conn, uid, a, b)
    assert dedupe.run_user(conn, settings, uid)["merged"] == 0
    add_place(conn, uid, "Garnok Tor Christkindlmarkt", (48.1340, 11.5670), kind="bar")
    c = add_place(conn, uid, "Garnok Tor Weihnacht", (48.1340, 11.5670), kind="shop")
    assert dedupe.run_user(conn, settings, uid)["different"] == 1  # kinds clash: recorded
    conn.execute(
        "UPDATE entries SET natural_key = 'garnok tor christmas market', payload = "
        f"{jmerge(conn)} WHERE id = %s",
        (Jsonb({"kind": "bar", "name": "Garnok Tor Christmas Market"}), c))
    conn.commit()
    res = dedupe.run_user(conn, settings, uid)  # the signature changed: looked at again
    assert res["pairs"] == 1 and res["merged"] == 1
    assert len(keys(conn)) == 3  # the rejected pair stays apart; the changed pair merged


def test_tick_budget_and_disabled_after_geocode(conn, settings, uid):
    for i, n in enumerate(["Kelmoor Platz", "Pelvin", "Dorvik"]):
        pos = (48.1 + i * 0.05, 11.5)
        add_place(conn, uid, f"{n} Christmas Market", pos)
        add_place(conn, uid, f"{n} Christkindlmarkt", pos)
    settings.dedupe_max_merges = 2
    res = dedupe.tick(conn, settings)
    assert res["merged"] == 2 and len(keys(conn)) == 4
    assert dedupe.tick(conn, settings)["merged"] == 1  # the next pass does the rest
    assert len(keys(conn)) == 3
    settings.dedupe_after_geocode = False
    assert dedupe.run_for_source(conn, settings, uid, [uuid.uuid4()]) == {}


def test_after_geocode_only_looks_at_the_videos_places(conn, settings, uid):
    add_place(conn, uid, "Pelvin Christmas Market", (48.14, 11.58))
    add_place(conn, uid, "Pelvin Christkindlmarkt", (48.14, 11.58))
    new_a = add_place(conn, uid, "Kelmoor Christmas Market", shifted(20))
    add_place(conn, uid, "Kelmoor Christkindlmarkt")
    settings.dedupe_after_geocode = True
    res = dedupe.run_for_source(conn, settings, uid, [new_a])
    assert res["merged"] == 1  # only the Kelmoor Platz pair involves this video's place
    assert len(keys(conn)) == 3
    after = keys(conn)
    assert {"pelvin christmas market", "pelvin christkindlmarkt"} <= after  # untouched
    kelmoor = {k for k in after if k.startswith("kelmoor")}
    assert len(kelmoor) == 1  # the video's pair is the one that merged


def test_classify_examples():
    def e(name, kind="other"):
        return {"payload": {"name": name, "kind": kind, "city": "München"},
                "geo_source": "photon", "geo_label": None}

    c = dedupe.classify
    assert c(e("Kelmoor Christkindlmarkt"), e("Kelmoor Christmas Market"), 10, [], [])[0] \
        == "same"
    assert c(e("Tavik Hof Weihnachtsmarkt"), e("Hof Christmas Market"), 10, [],
             [])[0] == "borderline"
    assert c(e("Tavik Hof Weihnachtsmarkt"), e("Brello Hof Weihnachtsmarkt"), 10, [], [])[0] \
        == "different"
    assert c(e("Zumel Haus", "restaurant"), e("Zumel Haus München", "restaurant"), 5, [],
             [])[0] == "same"
    assert c(e("Café Luna", "cafe"), e("Bar Luna", "bar"), 5, [], [])[0] == "different"
    assert dedupe.name_score("Kelmoor Christkindlmarkt") > dedupe.name_score(
        "Kelmoor Christmas Market")


# ---- names that differ by a compound, a location word, or one extra word each -----------------

LABEL = "Brimlo Platz, Altstadt, München"
D1 = [(date(2026, 11, 20), date(2026, 12, 20))]
D2 = [(date(2026, 12, 1), date(2026, 12, 24))]


def ent(name, kind="other", label=LABEL, source="photon", address=""):
    return {"payload": {"name": name, "kind": kind, "city": "München", "address": address},
            "geo_source": source, "geo_label": label}


def test_compound_and_location_word_are_not_a_difference():
    # "Winterzauber Markt" vs "Winterzaubermarkt Brimlo": the theme is the same word and
    # "brimlo" is where both are geocoded. Borderline, not same: the model has the last word.
    c = dedupe.classify
    assert c(ent("Winterzauber Markt"), ent("Winterzaubermarkt Brimlo"), 10, [], [])[0] \
        == "borderline"
    assert dedupe.distinctive("Winterzaubermarkt") == dedupe.distinctive("Winterzauber Markt")
    assert dedupe.is_event_name("Winterzaubermarkt")


def test_word_naming_the_shared_location_is_not_distinctive():
    c = dedupe.classify
    both = "Brimlo Platzhof, München"
    a, b = ent("Tolvar Brimlo Markt", label=both), ent("Tolvar Platzhof Markt", label=both)
    assert c(a, b, 10, [], [])[0] == "borderline"
    # labels that do not contain both words: the words do count, the pair stays different
    other = ent("Tolvar Platzhof Markt", label="Elsewhere Strasse, München")
    assert c(ent("Tolvar Brimlo Markt", label="Brimlo, München"), other, 10, [], [])[0] \
        == "different"
    # the address counts as location as well
    a2 = ent("Tolvar Brimlo Markt", label=None, address="Brimlo Platzhof 1")
    b2 = ent("Tolvar Platzhof Markt", label=None, address="Platzhof Brimlo 2")
    assert c(a2, b2, 10, [], [])[0] == "borderline"


def test_shared_word_same_label_and_overlapping_dates_is_borderline():
    c = dedupe.classify
    a, b = ent("Zorbit World"), ent("Zorbit Winterfestival")
    assert c(a, b, 10, D1, D2)[0] == "borderline"
    # one condition missing and it stays different
    assert c(a, b, 10, D1, [])[0] == "different"  # no dates on one side
    assert c(a, b, 10, D1, [(date(2027, 1, 20), date(2027, 1, 25))])[0] == "different"  # gap
    assert c(a, b, 10, D1, [(date(2026, 12, 25), date(2026, 12, 31))])[0] == "different"
    assert c(ent("Zorbit World"), ent("Zorbit Winterfestival", label="Elsewhere"), 10, D1,
             D2)[0] == "different"
    assert c(ent("Zorbit World", label=None), ent("Zorbit Winterfestival", label=None), 10,
             D1, D2)[0] == "different"
    # no shared word: two differently named events
    assert c(ent("Zorbit World"), ent("Quilvan Winterfestival"), 10, D1, D2)[0] == "different"


def test_differently_named_events_on_one_square_stay_different():
    c = dedupe.classify
    sq = "Brimlo Platz, München"
    assert c(ent("Tavik Brimlo", label=sq), ent("Fendor Brimlo", label=sq), 10, [], [])[0] \
        == "different"
    assert c(ent("Tavik Brimlo Markt", label=sq), ent("Fendor Brimlo Markt", label=sq), 10,
             D1, D2)[0] == "different"
    assert c(ent("Tavik Brimlomarkt", label=sq), ent("Fendor Brimlomarkt", label=sq), 10, [],
             [])[0] == "different"
    # an event vs a venue next to it, clashing kinds, owner location, far-apart dates
    assert c(ent("Brimlomarkt"), ent("Brimlo Gasthaus"), 10, [], [])[0] == "different"
    assert c(ent("Brimlo Markt", kind="market"), ent("Brimlo Markt", kind="bar"), 10, [],
             [])[0] == "different"
    assert c(ent("Brimlo Markt"), ent("Brimlomarkt", source="manual"), 120, [], [])[0] \
        == "different"
    assert c(ent("Zorbit World"), ent("Zorbit Winterfestival"), 10, D1,
             [(date(2027, 5, 1), date(2027, 5, 5))])[0] == "different"


def test_new_borderline_pairs_go_to_the_model(conn, settings, uid, monkeypatch):
    j = judge(monkeypatch, SAME)
    a = add_place(conn, uid, "Winterzauber Markt", shifted(20), label=LABEL)
    add_place(conn, uid, "Winterzaubermarkt Brimlo", label=LABEL)
    add_date(conn, uid, a, "2026-12-01", key="a")
    res = dedupe.run_user(conn, settings, uid)
    assert res["asked"] == 1 and res["merged"] == 1 and len(j.calls) == 1


def test_stored_different_from_old_rules_is_checked_again(conn, settings, uid, monkeypatch):
    j = judge(monkeypatch, SAME)
    a = add_place(conn, uid, "Zorbit World", shifted(20), label=LABEL)
    b = add_place(conn, uid, "Zorbit Winterfestival", label=LABEL)
    add_date(conn, uid, a, "2026-12-01", key="a")
    add_date(conn, uid, b, "2026-12-01", key="b")
    ea, eb = dedupe._pair(a, b)
    # what the old rules stored: a decision made under another rules version (other signature)
    conn.execute(
        "INSERT INTO entry_pair_checks (user_id, entry_a, entry_b, decision, reason, signature) "
        "VALUES (%s,%s,%s,'different','each name has a word the other lacks','oldrulesig')",
        (uid, ea, eb))
    conn.commit()
    res = dedupe.run_user(conn, settings, uid)
    assert res["pairs"] == 1 and res["asked"] == 1 and res["merged"] == 1 and len(j.calls) == 1


def test_signature_depends_on_the_rules_version(monkeypatch):
    rows = []
    for n, key in (("Zorbit World", "k1"), ("Zorbit Winterfestival", "k2")):
        e = ent(n)
        e.update(natural_key=key, lat=48.1, lon=11.5)
        rows.append(e)
    old = dedupe.signature(*rows)
    assert dedupe.signature(*rows) == old
    monkeypatch.setattr(dedupe, "RULES_VERSION", dedupe.RULES_VERSION + 1)
    assert dedupe.signature(*rows) != old


def _entry(name, kind="other"):
    return {"payload": {"name": name, "kind": kind, "city": "X"}, "geo_source": "photon",
            "geo_label": None}


@pytest.mark.parametrize("a,b", [("Рынок Север", "Парк Юг"), ("東京タワー", "大阪城"),
                                 ("Αγορά", "Πάρκο"), ("", "")])
def test_non_latin_or_empty_names_are_never_merged_automatically(a, b):
    assert dedupe.classify(_entry(a), _entry(b), 10, [], [])[0] != "same"


def test_same_non_latin_name_still_merges():
    assert dedupe.classify(_entry("Рынок Север"), _entry("рынок север"), 10, [], [])[0] == "same"


def test_numbered_names_are_different_and_accent_case_variants_same():
    assert dedupe.classify(_entry("Markthalle 1"), _entry("Markthalle 2"), 10, [], [])[0] == (
        "different")
    assert dedupe.classify(_entry("Café Müller"), _entry("CAFE MUELLER"), 10, [], [])[0] == "same"


def test_names_in_different_scripts_are_borderline_not_different():
    c = dedupe.classify
    for a, b in [("東京タワー", "Tokyo Tower"), ("Αγορά", "Agora")]:
        assert c(ent(a), ent(b), 10, [], [])[0] == "borderline"
        assert c(ent(b), ent(a), 10, [], [])[0] == "borderline"
    assert c(ent("東京タワー"), ent("東京タワー"), 10, [], [])[0] == "same"
    assert dedupe.RULES_VERSION >= 3


@pytest.mark.parametrize("a, b", [
    ("Агора", "Αγορά"),            # Cyrillic vs Greek
    ("東京", "トウキョウ"),          # kanji vs katakana
    ("東京タワー", "서울타워"),       # Japanese vs Korean
    ("Tokyo Tower", "東京タワー"),   # Latin vs non-Latin (unchanged)
])
def test_names_in_different_scripts_are_asked_not_stored_as_different(a, b):
    verdict, reason = dedupe.classify(ent(a), ent(b), 5, [], [])
    assert verdict == "borderline"
    assert "scripts" in reason


def test_names_in_one_script_are_still_compared_by_words():
    assert dedupe.classify(ent("Kelmoor Haus"), ent("Brello Haus"), 5, [], [])[0] == "different"
    assert dedupe.classify(ent("Αγορά Θεσσαλονίκη"), ent("Αγορά Θεσσαλονίκη"), 5, [], [])[0] \
        == "same"
    assert dedupe._script("Café Zürich") == dedupe._script("Tavik Hof")
