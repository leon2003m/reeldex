"""Event type coined by the extraction (it sees the whole video): carried by the entry model,
stored by upsert under the same rules as the background step, which skips such entries.
Names are invented."""

import json
from types import SimpleNamespace

import pytest
from test_eventtype import add
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import eventtype
from reeldex.knowledge import EntryModel, extraction_json_schema
from reeldex.llm import LLMUnavailable

pytestmark = pytest.mark.portable

RANGE = {"start_day": 20, "start_month": 11, "end_day": 23, "end_month": 12, "start_year": 2031,
         "end_year": 2031, "start_time": "", "end_time": "", "label": ""}


def dated(title, event_type, with_dates=True):
    return entry("place", title, kind="activity", event_type=event_type,
                 dates=[RANGE] if with_dates else [])


def typed(conn, title):
    return conn.execute("SELECT event_type FROM entries WHERE natural_key = %s",
                        (title.casefold(),)).fetchone()["event_type"]


def test_schema_and_model_carry_the_event_type():
    props = extraction_json_schema()["properties"]["entries"]["items"]
    assert "event_type" in props["properties"] and "event_type" in props["required"]
    assert EntryModel.model_validate(entry("tool") | {"event_type": " Night  fair "}).event_type \
        == "Night fair"
    assert EntryModel.model_validate(entry("tool") | {"event_type": 7}).event_type == ""
    assert "event_type" not in EntryModel.model_validate(entry("tool")).payload()


def test_prompt_asks_for_the_label_in_the_accounts_language_and_lists_the_generic_words(settings):
    from reeldex.stages.extract import system_prompt

    def rule(text):
        return text[text.index('Event type ("event_type")'):].split("Only include things")[0]

    assert "two words in German" in rule(system_prompt(settings, "n0nce", label_language="de"))
    assert "two words in English" in rule(system_prompt(settings, "n0nce", label_language="en"))
    assert "two words in English" in rule(system_prompt(settings, "n0nce"))  # output language
    assert all(w in rule(system_prompt(settings, "n0nce")) for w in sorted(eventtype.GENERIC))


def test_extraction_label_is_stored_and_the_background_step_skips_it(
        conn, settings, fake_services):
    src = make_source(conn, settings)
    extraction(conn, src, [dated("Zorbel Fest", "Night Fair"),
                           dated("Quiet Cafe", "Night Fair", with_dates=False),
                           entry("recipe", "Soup", event_type="Soup Event")])
    run_stage(conn, settings, src, "upsert")
    assert typed(conn, "Zorbel Fest") == "Night Fair"
    assert typed(conn, "Quiet Cafe") is None  # not an event: no type
    assert typed(conn, "Soup") is None
    fake_services.chat_calls.clear()
    assert eventtype.run(conn, settings, 10) == {"set": 0, "rejected": 0, "deferred": 0}
    assert fake_services.chat_calls == []  # nothing left for the fallback


def test_extraction_label_is_checked_and_matched_like_the_fallbacks(conn, settings, monkeypatch):
    src = make_source(conn, settings)
    add(conn, "u", "Old one", event_type="Night Fair")  # same user as the source
    extraction(conn, src, [dated("Alpha", "evening MARKET"), dated("Beta", "Event"),
                           dated("Gamma", "Fresh Kind")])
    seen = []

    def fake(_s, msgs, **kw):
        seen.append(kw["schema_name"])
        label = json.loads(msgs[1]["content"])["new_label"]
        return SimpleNamespace(text=json.dumps(
            {"same_as": "Night Fair" if label == "evening MARKET" else ""}))

    monkeypatch.setattr(eventtype, "chat", fake)
    run_stage(conn, settings, src, "upsert")
    assert typed(conn, "Alpha") == "Night Fair"  # a synonym joins the label in use
    assert typed(conn, "Beta") is None  # a generic word: left to the fallback
    assert typed(conn, "Gamma") == "Fresh Kind"
    assert seen == ["same_type", "same_type"]


def test_a_re_extract_never_replaces_an_existing_type(conn, settings):
    src = make_source(conn, settings)
    extraction(conn, src, [dated("Zorbel Fest", "Night Fair")])
    run_stage(conn, settings, src, "upsert")
    conn.execute("UPDATE entries SET event_type = 'Kept' WHERE natural_key = 'zorbel fest'")
    conn.commit()
    extraction(conn, src, [dated("Zorbel Fest", "Other Words")])
    run_stage(conn, settings, src, "upsert")
    assert typed(conn, "Zorbel Fest") == "Kept"


def test_unavailable_model_for_the_match_leaves_the_entry_to_the_fallback(
        conn, settings, monkeypatch):
    src = make_source(conn, settings)
    add(conn, "u", "Old one", event_type="Night Fair")
    extraction(conn, src, [dated("Alpha", "Evening Market")])

    def down(*a, **kw):
        raise LLMUnavailable("down")

    monkeypatch.setattr(eventtype, "chat", down)
    run_stage(conn, settings, src, "upsert")
    assert typed(conn, "Alpha") is None
