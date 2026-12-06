"""Web image search with the vision cross-check, pictures for tools, the backlog sweep.

Fakes only: the search, the vision model and every download (see test_autophoto.Net).
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import SAME, jset
from psycopg.types.json import Jsonb
from test_autophoto import (  # noqa: F401 - fixtures
    EVE,
    LEON,
    auto_row,
    go,
    hero,
    net,
    owned,
    photo_png,
    place,
    store_auto,
)
from test_knowledge_stages import make_source

from reeldex import autophoto, db, photo
from reeldex.stages import REGISTRY
from reeldex.websearch import SearchOutcome

pytestmark = pytest.mark.portable

PAGE = "https://blog.example.org/post/superschmarrn-munich"
NOTHING = {"set": 0, "none": 0, "unavailable": 0, "skipped": 0}


def hit(img="https://cdn.example.org/superschmarrn-1.png", title="Superschmarrn Munich",
        page=PAGE, res="1600 x 1000", engine="bing images"):
    return {"title": title, "url": page, "img_src": img, "resolution": res, "engine": engine,
            "content": ""}


class Vision:
    """The vision model: answers from a list (the last one repeats), records the calls."""

    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, settings, messages, **kw):
        self.calls.append((messages, kw))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return SimpleNamespace(text=json.dumps({"shows_it": a}))


@pytest.fixture
def sn(net):  # noqa: F811
    """Only the image search can help: no Wikidata item, no OSM, a noisy picture."""
    net.entities, net.search_ids = {}, []
    net.image = photo_png()
    return net


@pytest.fixture
def vision(monkeypatch):
    def make(*answers):
        v = Vision(answers or [True])
        monkeypatch.setattr(autophoto, "chat", v)
        return v

    return make


def tool(conn, name="Rinnegan Drive", **payload):
    uid = db.get_or_create_user(conn, "u")
    eid = db.new_id()
    payload = {"name": name, "title": name, **payload}
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'tool', %s, %s)", (eid, uid, f"tool:{eid}", Jsonb(payload)))
    conn.commit()
    return eid


# ---- the search step ---------------------------------------------------------------------------


def test_a_search_hit_is_stored_after_the_model_says_yes(conn, settings, sn, vision):
    eid = place(conn)
    sn.image_hits = [hit()]
    v = vision(True)
    assert go(conn, settings, sn)["set"] == 1
    row = auto_row(conn, eid)
    assert row["state"] == "set" and row["source"] == "website" and row["page_url"] == PAGE
    assert row["author"] == "blog.example.org" and row["licence"] is None
    assert len(v.calls) == 1
    msgs, kw = v.calls[0]
    assert kw["json_schema"]["required"] == ["shows_it"]
    text = msgs[1]["content"][0]["text"]
    assert "<<<DATA" in text and "name: Superschmarrn" in text
    assert msgs[1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_the_real_vision_request_goes_through_the_llm_client(conn, settings, sn, fake_services):
    eid = place(conn)
    sn.image_hits = [hit()]
    fake_services.chat_json = {"shows_it": True}
    assert go(conn, settings, sn)["set"] == 1 and auto_row(conn, eid)["state"] == "set"
    body = fake_services.chat_calls[-1]
    assert body["response_format"]["json_schema"]["schema"]["required"] == ["shows_it"]


def test_a_no_rejects_the_hit_and_the_next_is_tried(conn, settings, sn, vision):
    eid = place(conn)
    sn.image_hits = [hit("https://cdn.example.org/superschmarrn-1.png", res="3000 x 2000"),
                     hit("https://other.example.net/superschmarrn-2.png", res="1600 x 1000")]
    v = vision(False, True)
    assert go(conn, settings, sn)["set"] == 1
    assert len(v.calls) == 2 and auto_row(conn, eid)["state"] == "set"


def test_all_noes_are_a_clean_none(conn, settings, sn, vision):
    eid = place(conn)
    sn.image_hits = [hit()]
    vision(False)
    assert go(conn, settings, sn)["none"] == 1 and auto_row(conn, eid)["state"] == "none"


@pytest.mark.parametrize("how", ["no_vision", "llm_down", "llm_error", "search_down"])
def test_no_vision_or_an_outage_stores_nothing_and_writes_no_none(
        conn, settings, sn, vision, fake_services, monkeypatch, how):
    from reeldex.llm import LLMError, LLMUnavailable

    eid = place(conn)
    sn.image_hits = [hit()]
    v = vision(True)
    if how == "no_vision":
        fake_services.has_vision = False
    elif how == "llm_down":
        v.answers = [LLMUnavailable("down")]
    elif how == "llm_error":
        v.answers = [LLMError("timeout")]
    else:
        monkeypatch.setattr(autophoto, "searx_query",
                            lambda s, q, **k: SearchOutcome(temporary=True))
    res = go(conn, settings, sn)
    assert res["set"] == 0 and res["none"] == 0 and res["unavailable"] == 1
    assert auto_row(conn, eid) is None
    if how == "no_vision":
        assert v.calls == [] and not any("cdn.example.org" in u for u in sn.calls)


def test_a_dead_vision_model_is_not_asked_again_in_the_run(conn, settings, sn, vision):
    from reeldex.llm import LLMUnavailable

    a, b = place(conn), place(conn, name="Superschmarrn Zwei")
    sn.image_hits = [hit(), hit(img="https://cdn.example.org/superschmarrn-zwei-1.png",
                                title="Superschmarrn Zwei")]
    v = vision(LLMUnavailable("down"))
    res = go(conn, settings, sn)
    assert res["unavailable"] == 2 and len(v.calls) == 1
    assert auto_row(conn, a) is None and auto_row(conn, b) is None


def test_prefilter_spends_no_vision_call(conn, settings, sn, vision):
    eid = place(conn)
    sn.image_hits = [
        hit("https://cdn.example.org/other.png", title="Some other market",
            page="https://blog.example.org/other-market"),
        hit("https://media.alamy.com/superschmarrn.png"),
        hit("https://img.shutterstock.com/superschmarrn.png"),
        hit("https://i.ytimg.com/vi/superschmarrn.png"),
        hit(page="https://www.tripadvisor.com/superschmarrn", img="https://x.example.org/a.png"),
        hit("https://tiny.example.org/superschmarrn.png", res="120 x 90"),
        hit("ftp://x.example.org/superschmarrn.png"),
    ]
    v = vision(True)
    assert go(conn, settings, sn)["none"] == 1
    assert v.calls == [] and auto_row(conn, eid)["state"] == "none"
    assert not any(u.endswith(".png") and "example.org" in u for u in sn.calls)


def test_the_name_must_be_in_the_title_or_the_url():
    p = {"name": "Rinnegan Drive", "city": "Munich"}
    assert autophoto.names_hit(p, "Rinnegan Drive 3D print", "https://x.org/a")
    assert autophoto.names_hit(p, "x", "https://x.org/models/rinnegan-drive-v2/img.png")
    assert not autophoto.names_hit(p, "3D printed harmonic drive", "https://x.org/a")
    assert not autophoto.names_hit({"name": "Fox"}, "Fox in the snow", "https://x.org/a")
    assert autophoto.names_hit({"name": "Blender"}, "Blender 4.2 release", "https://blender.org")


def test_commons_comes_first_then_the_larger_picture():
    p = {"name": "Superschmarrn", "city": "Munich"}
    a = hit("https://a.example.org/superschmarrn.png", res="800 x 600")
    b = hit("https://b.example.org/superschmarrn.png", res="3000 x 2000")
    c = hit("https://upload.wikimedia.org/wikipedia/commons/a/ab/Superschmarrn.png",
            res="640 x 480", engine="wikicommons.images", page="https://commons.wikimedia.org/x")
    assert autophoto.rank_hits(p, [a, b, c]) == [c, b, a]


def test_the_vision_calls_per_entry_are_limited(conn, settings, sn, vision):
    eid = place(conn)
    sn.image_hits = [hit(f"https://cdn{i}.example.org/superschmarrn-{i}.png") for i in range(6)]
    v = vision(False)
    assert go(conn, settings, sn)["none"] == 1
    assert len(v.calls) == autophoto.VISION_PER_ENTRY == 3
    assert auto_row(conn, eid)["state"] == "none"


def test_a_refusing_site_is_skipped(conn, settings, sn, vision):
    eid = place(conn)
    sn.image_hits = [hit("https://cdn.example.org/forbidden/superschmarrn.png", res="3000 x 2000"),
                     hit("https://ok.example.org/superschmarrn.png")]
    v = vision(True)
    assert go(conn, settings, sn)["set"] == 1 and len(v.calls) == 1
    assert auto_row(conn, eid)["state"] == "set"


def test_a_commons_hit_keeps_author_and_licence(conn, settings, sn, vision):
    eid = place(conn)
    sn.image_hits = [hit("https://upload.wikimedia.org/wikipedia/commons/a/ab/Superschmarrn.png",
                         page="https://commons.wikimedia.org/wiki/File:Superschmarrn.png",
                         engine="wikicommons.images")]
    vision(True)
    assert go(conn, settings, sn)["set"] == 1
    row = auto_row(conn, eid)
    assert row["source"] == "commons" and row["licence"] == "CC BY-SA 4.0" and row["author"]


def test_a_commons_file_with_a_bad_licence_is_not_used(conn, settings, sn, vision):
    eid = place(conn)
    sn.licence = "All rights reserved"
    sn.image_hits = [hit("https://upload.wikimedia.org/wikipedia/commons/a/ab/Superschmarrn.png",
                         page="https://commons.wikimedia.org/wiki/File:Superschmarrn.png")]
    v = vision(True)
    assert go(conn, settings, sn)["none"] == 1 and v.calls == []
    assert auto_row(conn, eid)["state"] == "none"


def test_the_strict_sources_still_come_first(conn, settings, net, vision):  # noqa: F811
    eid = place(conn)  # the Wikidata item of the default Net matches
    net.image_hits = [hit()]
    v = vision(True)
    assert go(conn, settings, net)["set"] == 1
    assert auto_row(conn, eid)["source"] == "wikidata" and v.calls == []


# ---- tools -------------------------------------------------------------------------------------


def test_a_tool_takes_the_picture_of_its_official_page(conn, settings, sn, vision):
    eid = tool(conn, category="software", url="https://rinnegan.example.com/")
    sn.pages["https://rinnegan.example.com/"] = hero("/img/hero.png")
    sn.image_hits = [hit("https://d.example.org/rinnegan-drive.png", title="Rinnegan Drive")]
    v = vision(True)
    assert go(conn, settings, sn)["set"] == 1
    row = auto_row(conn, eid)
    assert row["source"] == "website" and row["page_url"] == "https://rinnegan.example.com/"
    assert len(v.calls) == 1  # the page's picture is cross-checked like a search hit


def test_a_rejected_page_picture_is_not_stored(conn, settings, sn, vision):
    eid = tool(conn, category="software", url="https://rinnegan.example.com/")
    sn.pages["https://rinnegan.example.com/"] = hero("/img/hero.png")
    vision(False)
    assert go(conn, settings, sn)["none"] == 1
    assert auto_row(conn, eid)["state"] == "none"


def test_a_frame_that_is_gone_is_cleared_from_the_entry(conn, settings, monkeypatch):
    eid = place(conn)
    conn.execute(f"UPDATE entries SET payload = {jset(conn, 'photo_frame_id')} WHERE id = %s",
                 (str(uuid.uuid4()), eid))
    monkeypatch.setattr(photo, "choose_photo_frame", lambda *a, **k: None)
    photo.assign_photos(conn, settings, uuid.uuid4(), {eid: "place"})
    row = conn.execute("SELECT payload FROM entries WHERE id = %s", (eid,)).fetchone()
    assert "photo_frame_id" not in row["payload"]


def test_a_tool_without_a_page_gets_a_checked_search_picture(conn, settings, sn, vision):
    eid = tool(conn, name="Rinnegan Drive", category="hardware")
    sn.image_hits = [
        hit("https://c.example.org/harmonic-drive.png", title="3D printed harmonic drive",
            page="https://c.example.org/harmonic"),
        hit("https://d.example.org/rinnegan-drive.png", title="Rinnegan Drive build",
            page="https://d.example.org/rinnegan-drive"),
    ]
    v = vision(True)
    assert go(conn, settings, sn)["set"] == 1
    assert len(v.calls) == 1  # the other drive never reached the model
    assert auto_row(conn, eid)["page_url"] == "https://d.example.org/rinnegan-drive"
    assert "kind: tool" in v.calls[0][0][1]["content"][0]["text"]


@pytest.mark.parametrize("category", ["technique", "AI technique", "skill", "AI Prompt / SEO Tool"])
def test_technique_like_tools_are_skipped(conn, settings, sn, vision, category):
    eid = tool(conn, name="Rinnegan Drive", category=category)
    sn.image_hits = [hit("https://d.example.org/rinnegan-drive.png", title="Rinnegan Drive")]
    v = vision(True)
    assert go(conn, settings, sn) == NOTHING and v.calls == []
    assert auto_row(conn, eid) is None and sn.calls == []


def test_ideas_are_never_looked_up(conn, settings, sn, vision):
    uid = db.get_or_create_user(conn, "u")
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'idea', 'idea:1', %s)",
                 (db.new_id(), uid, Jsonb({"name": "Rinnegan Drive"})))
    conn.commit()
    sn.image_hits = [hit("https://d.example.org/rinnegan-drive.png", title="Rinnegan Drive")]
    assert go(conn, settings, sn) == NOTHING


def test_the_stage_handles_tools_too(conn, settings, sn, vision, monkeypatch):
    from test_knowledge_stages import ctx_for, entry, extraction

    src = make_source(conn, settings)
    extraction(conn, src, [entry("tool", "Rinnegan Drive", category="hardware")])
    REGISTRY["upsert"](ctx_for(conn, settings, src))
    conn.commit()
    eid = conn.execute("SELECT id FROM entries WHERE type = 'tool'").fetchone()["id"]
    sn.image_hits = [hit("https://d.example.org/rinnegan-drive.png", title="Rinnegan Drive")]
    vision(True)
    monkeypatch.setattr(autophoto, "Web", lambda s: sn.web(s))
    REGISTRY["autophoto"](ctx_for(conn, settings, src))
    conn.commit()
    assert auto_row(conn, eid)["state"] == "set"


def test_a_tools_picture_shows_in_the_web_ui_like_a_places(owned, acct_settings, conn):  # noqa: F811
    client, ids, users = owned
    eid, uid = ids["eve_tool"], users["eve"]["id"]
    token = store_auto(conn, acct_settings, eid, uid, source="website",
                       page_url="https://d.example.org/rinnegan", author="d.example.org",
                       licence=None, licence_url=None)
    page = client.get(f"/entries/{eid}", headers=EVE).text
    assert f"/media/entry-auto/{token}/1600" in page and "Picture found online." in page
    assert "https://d.example.org/rinnegan" in page and "/auto-photo/remove" in page
    assert f"/media/entry-auto/{token}/400" in client.get("/entries?type=tool", headers=EVE).text
    assert client.get(f"/media/entry-auto/{token}/400", headers=EVE).status_code == 200
    assert client.get(f"/media/entry-auto/{token}/400", headers=LEON).status_code == 404
    r = client.post(f"/entries/{eid}/auto-photo/remove", headers={**EVE, **SAME},
                    follow_redirects=False)
    assert r.status_code == 303
    assert auto_row(conn, eid)["state"] == "dismissed"
    assert "Picture found online." not in client.get(f"/entries/{eid}", headers=EVE).text


# ---- the backlog sweep -------------------------------------------------------------------------


def test_the_sweep_works_through_the_backlog_a_batch_at_a_time(conn, settings, net, monkeypatch):  # noqa: F811
    from reeldex import worker

    s = settings.model_copy(update={"auto_photo_sweep_batch": 2})
    monkeypatch.setattr(autophoto, "Web", lambda st: net.web(st))
    net.entities, net.search_ids = {}, []
    ids = [place(conn, name=f"Backlog Bar {i}Z") for i in range(5)]
    old = place(conn, name="Seen Before")
    conn.execute("INSERT INTO entry_auto_photos (entry_id, user_id, state, tried_at) "
                 "SELECT id, user_id, 'none', now() - interval '90 days' FROM entries "
                 "WHERE id = %s", (old,))
    conn.commit()
    done = []
    for _ in range(4):
        res = worker.idle_sweep(conn, s)
        done.append(res["set"] + res["none"] + res["unavailable"])
    assert done == [2, 2, 1, 0]  # five new entries; the one with a row (even an old none) is left
    assert all(auto_row(conn, e)["state"] == "none" for e in ids)
    assert auto_row(conn, old)["tried_at"] < datetime.now(UTC) - timedelta(days=30)


def test_the_sweep_spans_users_and_respects_the_off_switch(conn, settings, net, monkeypatch):  # noqa: F811
    from reeldex import worker

    monkeypatch.setattr(autophoto, "Web", lambda st: net.web(st))
    net.entities, net.search_ids = {}, []
    a = place(conn, name="Alpha Bar One")
    uid2 = db.get_or_create_user(conn, "other")
    b = db.new_id()
    conn.execute("INSERT INTO entries (id, user_id, type, natural_key, payload) "
                 "VALUES (%s, %s, 'tool', 'tool:b', %s)",
                 (b, uid2, Jsonb({"name": "Beta Tool", "category": "software"})))
    conn.commit()
    off = settings.model_copy(update={"auto_photo": False})
    assert worker.idle_sweep(conn, off)["none"] == 0 and net.calls == []
    assert auto_row(conn, a) is None and auto_row(conn, b) is None
    res = worker.idle_sweep(conn, settings.model_copy(update={"auto_photo_sweep_batch": 2}))
    assert res["none"] == 2 and auto_row(conn, a) and auto_row(conn, b)


def test_the_sweep_leaves_the_floor_to_waiting_jobs(conn, settings, net, monkeypatch):  # noqa: F811
    from reeldex import queue, worker

    monkeypatch.setattr(autophoto, "Web", lambda st: net.web(st))
    eid = place(conn)
    src = make_source(conn, settings)
    queue.enqueue(conn, src["user_id"], src["id"], "fetch", settings)
    conn.commit()
    res = worker.idle_sweep(conn, settings)
    assert res["set"] + res["none"] + res["unavailable"] == 0
    assert auto_row(conn, eid) is None and net.calls == []


def test_the_sweep_never_raises(conn, settings, monkeypatch):
    from reeldex import worker

    monkeypatch.setattr(autophoto, "run", lambda *a, **k: 1 / 0)
    assert worker.idle_sweep(conn, settings) is None
