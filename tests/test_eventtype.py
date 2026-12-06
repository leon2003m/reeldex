"""Event types: which entries the idle tick picks, how answers are normalised and matched to the
user's existing labels, fail-soft behaviour, and per-user isolation. Names are invented."""

import json
from datetime import date
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from reeldex import dates, eventtype, worker
from reeldex.db import get_or_create_user, new_id
from reeldex.llm import LLMUnavailable

pytestmark = pytest.mark.portable


def add(conn, user, title, *, span=("2026-11-20", "2026-12-23"), event_type=None, dismissed=False):
    uid = get_or_create_user(conn, user)
    eid = new_id()
    conn.execute(
        "INSERT INTO entries (id, user_id, type, natural_key, payload, event_type) "
        "VALUES (%s,%s,'place',%s,%s,%s)",
        (eid, uid, f"place:{eid}", Jsonb({"title": title, "kind": "activity",
                                          "summary": "Something to do.",
                                          "highlights": ["one", "two"]}), event_type))
    if span:
        assert dates.add(conn, uid, eid, dates.Span(date.fromisoformat(span[0]),
                                                    date.fromisoformat(span[1])))
        if dismissed:
            conn.execute("UPDATE entry_dates SET dismissed_at = now() WHERE entry_id = %s", (eid,))
    conn.commit()
    return eid


def et(conn, eid):
    return conn.execute("SELECT event_type, event_type_checks FROM entries WHERE id = %s",
                        (eid,)).fetchone()


def answer(fake, label):
    fake.chat_json = {"event_type": label}


def test_only_eligible_entries_are_picked(conn, settings, fake_services):
    ok = add(conn, "u1", "Zorbel Fest")
    add(conn, "u1", "No dates", span=None)
    add(conn, "u1", "Dismissed", dismissed=True)
    add(conn, "u1", "Typed already", event_type="Fair")
    answer(fake_services, "Fair")
    res = eventtype.run(conn, settings, 10)
    assert res == {"set": 1, "rejected": 0, "deferred": 0}
    assert et(conn, ok)["event_type"] == "Fair" and len(fake_services.chat_calls) == 1
    assert eventtype.run(conn, settings, 10)["set"] == 0  # nothing left


def test_existing_label_is_reused_whatever_the_case(conn, settings, fake_services):
    add(conn, "u1", "First", event_type="Night Fair")
    eid = add(conn, "u1", "Second")
    answer(fake_services, "  night   FAIR. ")
    eventtype.run(conn, settings, 5)
    assert et(conn, eid)["event_type"] == "Night Fair"
    assert len(fake_services.chat_calls) == 1  # same word: no question about synonyms


def test_a_synonym_is_filed_under_the_label_in_use(conn, settings, monkeypatch):
    add(conn, "u1", "First", event_type="Night Fair")
    eid = add(conn, "u1", "Second")
    answers = {"event_type": {"event_type": "Evening Market"},
               "same_type": {"same_as": "night fair"}}
    seen = []

    def fake(_s, msgs, **kw):
        seen.append((kw["schema_name"], msgs))
        return SimpleNamespace(text=json.dumps(answers[kw["schema_name"]]))

    monkeypatch.setattr(eventtype, "chat", fake)
    eventtype.run(conn, settings, 3)
    assert et(conn, eid)["event_type"] == "Night Fair"
    assert "Night Fair" not in json.dumps(seen[0][1])  # naming never sees the list
    answers["same_type"] = {"same_as": ""}
    assert eventtype.same_type(settings, "Evening Market", ["Night Fair"]) == "Evening Market"


def test_a_word_for_any_event_is_no_label():
    for generic in ("Event", "veranstaltung", "Aktivität", "Other"):
        assert eventtype.normalise(generic, []) is None


def test_normalise():
    known = ["Alpha Show"]
    assert eventtype.normalise("alpha show", known) == "Alpha Show"
    assert eventtype.normalise(" New  kind ", known) == "New kind"
    for bad in ("", "   ", "x" * 50, "a b c d e f", "<b>hi</b>", "two\nlines", None, 7, ["x"]):
        assert eventtype.normalise(bad, known) is None


def test_rejected_answers_stay_null_and_stop_after_max_tries(conn, settings, fake_services):
    eid = add(conn, "u1", "Bad one")
    answer(fake_services, "")
    settings.event_types_recheck_s = 0
    for _ in range(settings.event_types_max_checks + 2):
        eventtype.run(conn, settings, 5)
    row = et(conn, eid)
    assert row["event_type"] is None and row["event_type_checks"] == settings.event_types_max_checks
    assert len(fake_services.chat_calls) == settings.event_types_max_checks


def test_rejected_answer_is_not_retried_at_once(conn, settings, fake_services):
    add(conn, "u1", "Bad one")
    answer(fake_services, "")
    eventtype.run(conn, settings, 5)
    eventtype.run(conn, settings, 5)
    assert len(fake_services.chat_calls) == 1


def test_garbage_json_is_a_rejection_not_a_crash(conn, settings, fake_services):
    eid = add(conn, "u1", "Odd")
    fake_services.chat_json = "not json at all"
    assert eventtype.run(conn, settings, 5)["rejected"] == 1
    assert et(conn, eid)["event_type"] is None


def test_llm_outage_does_not_raise_nor_count(conn, settings, monkeypatch):
    eid = add(conn, "u1", "Odd")
    add(conn, "u1", "Odd two")

    def down(*a, **k):
        raise LLMUnavailable("down")

    monkeypatch.setattr(eventtype, "chat", down)
    res = worker.event_types_tick(conn, settings)
    assert res == {"set": 0, "rejected": 0, "deferred": 1}  # the pass stops at the first
    assert et(conn, eid) == {"event_type": None, "event_type_checks": 0}


def test_tick_never_raises(conn, settings, monkeypatch):
    add(conn, "u1", "Odd")

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(eventtype, "chat", boom)
    assert worker.event_types_tick(conn, settings) is None


def test_labels_of_one_user_never_reach_another_users_prompt(conn, settings, fake_services):
    add(conn, "u1", "Mine", event_type="Secretlabel Alpha")
    add(conn, "u2", "Theirs")
    answer(fake_services, "Fair")
    eventtype.run(conn, settings, 5)
    assert len(fake_services.chat_calls) == 1
    assert "Secretlabel" not in json.dumps(fake_services.chat_calls[0]["messages"])
    assert eventtype.known_types(conn, get_or_create_user(conn, "u2")) == ["Fair"]


def test_language_of_the_account_is_asked_for(conn, settings, fake_services):
    add(conn, "u1", "Mine")
    conn.execute("UPDATE users SET language = 'de' WHERE id = %s",
                 (get_or_create_user(conn, "u1"),))
    conn.commit()
    answer(fake_services, "Fest")
    eventtype.run(conn, settings, 5)
    assert "German" in fake_services.chat_calls[0]["messages"][0]["content"]


def add_source(conn, user, eid, title, summary):
    uid = get_or_create_user(conn, user)
    sid = new_id()
    conn.execute("INSERT INTO sources (id, user_id, source_key, url, platform, title, summary) "
                 "VALUES (%s,%s,%s,'https://example.test/v','web',%s,%s)",
                 (sid, uid, f"web:{sid}", title, summary))
    conn.execute("INSERT INTO evidence (id, user_id, entry_id, source_id) VALUES (%s,%s,%s,%s)",
                 (new_id(), uid, eid, sid))
    conn.commit()


def test_the_video_of_the_entry_is_context_for_the_label(conn, settings, fake_services):
    eid = add(conn, "u1", "Zorbel")
    add_source(conn, "u1", eid, "Ten zorbel gatherings", "A tour of gatherings.")
    answer(fake_services, "Fair")
    eventtype.run(conn, settings, 5)
    system, user = (m["content"] for m in fake_services.chat_calls[0]["messages"])
    assert "source video title: Ten zorbel gatherings" in user
    assert "source video summary: A tour of gatherings." in user
    assert user.index("source video title") < user.index("<<<END")  # inside the data markers
    assert "comes first" in system


def test_no_video_means_no_context_sentence(conn, settings, fake_services):
    add(conn, "u1", "Zorbel")
    answer(fake_services, "Fair")
    eventtype.run(conn, settings, 5)
    system, user = (m["content"] for m in fake_services.chat_calls[0]["messages"])
    assert "source video" not in user and "comes first" not in system


def test_setting_defaults_on(settings):
    assert settings.event_types is True
