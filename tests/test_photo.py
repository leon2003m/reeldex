"""Photo choice (payload.photo_frame_id): venue frames only, from the entry's own segment."""

import pytest
from conftest import jdrop, jset
from test_knowledge_stages import add_frame, entry, extraction, make_source, run_stage

from reeldex.db import new_id
from reeldex.photo import MAX_DESCRIBE, score_recipe, score_text

pytestmark = pytest.mark.portable

BAR = "Interior of a bar with a wooden counter and bottles on shelves."
SIGN = "Exterior of a building with a neon sign above the entrance."
TALK = "A man talking to the camera in a selfie, close-up of his face."


def frame(conn, settings, src, index, t, desc=None, ocr=None):
    fid = add_frame(conn, settings, src, index, t)
    if desc:
        conn.execute(
            "INSERT INTO frame_descriptions (id, user_id, source_id, frame_id, description) "
            "VALUES (%s,%s,%s,%s,%s)",
            (new_id(), src["user_id"], src["id"], fid, desc),
        )
    if ocr:
        conn.execute(
            "INSERT INTO ocr_texts (id, user_id, source_id, frame_id, text) "
            "VALUES (%s,%s,%s,%s,%s)", (new_id(), src["user_id"], src["id"], fid, ocr))  # fmt: skip
    conn.commit()
    return fid


def place(title, t0, t1, **kw):
    ev = [{"t_start": t0, "t_end": t1, "frame_id": kw.pop("frame_id", None), "quote": "x"}]
    return entry("place", title, city="Wien", country="Austria", evidence=ev, **kw)


def photos(conn):
    rows = conn.execute("SELECT payload FROM entries WHERE type IN ('place', 'recipe')")
    return {r["payload"]["title"]: r["payload"].get("photo_frame_id") for r in rows}


def run(conn, settings, src, entries):
    extraction(conn, src, entries)
    run_stage(conn, settings, src, "upsert")
    return photos(conn)


def test_score_text_penalises_people():
    assert score_text(BAR, None, "place") > 0
    assert score_text(TALK, None, "place") <= 0
    assert score_text("A woman smiling in a bar", None, "place") <= 0.5
    assert score_text("Hands holding a phone", "Bar X", "place") <= 0
    assert score_text("Sign saying Bar X", "Bar X", "place") > 0


def test_venue_frame_chosen_over_talking_heads(conn, settings):
    src = make_source(conn, settings)
    frame(conn, settings, src, 1, 5.0, TALK)
    good = frame(conn, settings, src, 2, 11.0, BAR)
    frame(conn, settings, src, 3, 12.0, TALK)
    frame(conn, settings, src, 4, 60.0, SIGN)  # far away from the evidence
    assert run(conn, settings, src, [place("Bar A", 10, 14)]) == {"Bar A": str(good)}


def test_only_talking_head_gives_no_photo(conn, settings):
    src = make_source(conn, settings)
    frame(conn, settings, src, 1, 11.0, TALK)
    frame(conn, settings, src, 2, 12.0, None)  # undescribed frames cannot be judged
    assert run(conn, settings, src, [place("Bar A", 10, 14)]) == {"Bar A": None}


def test_explicit_evidence_frame_is_used_but_still_checked(conn, settings):
    src = make_source(conn, settings)
    talk = frame(conn, settings, src, 1, 40.0, TALK)
    sign = frame(conn, settings, src, 2, 41.0, SIGN)
    out = run(conn, settings, src, [place("Bar A", 10, 14, frame_id=str(sign)),
                                    place("Bar B", 11, 15, frame_id=str(talk))])  # fmt: skip
    assert out["Bar A"] == str(sign) and out["Bar B"] is None


def test_frame_of_another_places_segment_is_not_used(conn, settings, fake_services):
    src = make_source(conn, settings)
    a_talk = frame(conn, settings, src, 1, 6.0, TALK)  # the only frame in Bar A's segment
    b_bar = frame(conn, settings, src, 2, 22.0, BAR, ocr="Bar A Wien")  # inside Bar B's window
    del a_talk
    out = run(conn, settings, src, [place("Bar A", 5, 8), place("Bar B", 20, 24)])
    assert out == {"Bar A": None, "Bar B": str(b_bar)}  # not even OCR naming "Bar A" helps
    # the LLM only ever sees candidates of the entry being decided
    for call in fake_services.chat_calls:
        if "photo" in call["messages"][0]["content"]:
            assert "Interior of a bar" in call["messages"][1]["content"]


def test_each_place_gets_its_own_frame(conn, settings):
    src = make_source(conn, settings)
    f1 = frame(conn, settings, src, 1, 6.0, BAR)
    f2 = frame(conn, settings, src, 2, 22.0, SIGN)
    out = run(conn, settings, src, [place("Bar A", 5, 8), place("Bar B", 20, 24)])
    assert out == {"Bar A": str(f1), "Bar B": str(f2)}


def test_frame_naming_the_place_by_ocr_counts(conn, settings):
    src = make_source(conn, settings)
    f = frame(conn, settings, src, 1, 90.0, "A wooden sign on a wall.", ocr="Lo Studente")
    out = run(conn, settings, src, [place("Lo Studente", 10, 14)])
    assert out == {"Lo Studente": str(f)}


def test_llm_ranking_picks_candidate_and_is_validated(conn, settings, fake_services):
    src = make_source(conn, settings)
    a = frame(conn, settings, src, 1, 10.0, BAR)
    b = frame(conn, settings, src, 2, 11.0, SIGN + " Many bottles and a table.")
    extraction(conn, src, [place("Bar A", 9, 13)])
    # candidates are ordered by heuristic score: b (more venue words) first, a second
    fake_services.chat_json = {"frame": 1}
    run_stage(conn, settings, src, "upsert")
    assert photos(conn) == {"Bar A": str(a)}
    conn.execute(f"UPDATE entries SET payload = {jdrop(conn, 'photo_frame_id')}")
    conn.commit()
    fake_services.chat_json = {"frame": 99}  # not a candidate: ignored, heuristic wins
    run_stage(conn, settings, src, "upsert")
    assert photos(conn) == {"Bar A": str(b)}
    conn.execute(f"UPDATE entries SET payload = {jdrop(conn, 'photo_frame_id')}")
    conn.commit()
    fake_services.chat_json = {"frame": None}  # the LLM sees no venue: no photo
    run_stage(conn, settings, src, "upsert")
    assert photos(conn) == {"Bar A": None}


def test_existing_photo_is_kept(conn, settings):
    src = make_source(conn, settings)
    f = frame(conn, settings, src, 1, 10.0, BAR)
    run(conn, settings, src, [place("Bar A", 9, 13)])
    other = frame(conn, settings, src, 2, 11.0, SIGN + " bottles table bar counter")
    del other
    assert run(conn, settings, src, [place("Bar A", 9, 13)]) == {"Bar A": str(f)}


def test_recipe_photo_prefers_food_not_people(conn, settings):
    src = make_source(conn, settings)
    frame(conn, settings, src, 1, 3.0, TALK)
    food = frame(conn, settings, src, 2, 30.0, "A pan with pasta and cheese sauce on the stove.")
    out = run(conn, settings, src, [entry("recipe", "Pasta", name="", evidence=[
        {"t_start": 3.0, "t_end": 30.0, "frame_id": None, "quote": "q"}])])  # fmt: skip
    assert out == {"Pasta": str(food)}



def test_dangling_photo_id_is_replaced(conn, settings):
    src = make_source(conn, settings)
    f = frame(conn, settings, src, 1, 10.0, BAR)
    run(conn, settings, src, [place("Bar A", 9, 13)])
    conn.execute(f"UPDATE entries SET payload = {jset(conn, 'photo_frame_id')}",
                 (str(new_id()),))
    conn.commit()
    assert run(conn, settings, src, [place("Bar A", 9, 13)]) == {"Bar A": str(f)}


def vision_calls(fake_services):
    return [c for c in fake_services.chat_calls if "response_format" not in c]


def test_market_words_score():
    assert score_text("A Ferris wheel and a tall illuminated structure at a night Christmas "
                      "market", None, "place") > 0
    assert score_text("Wooden stalls and a booth on a market square", None, "place") > 0
    assert score_text("A man at a market stall, smiling", None, "place") <= 0


def test_undescribed_segment_frames_described_on_demand(conn, settings, fake_services):
    src = make_source(conn, settings)
    f = frame(conn, settings, src, 1, 11.0)  # undescribed
    fake_services.vision_text = "Interior of a bar with a wooden counter."
    out = run(conn, settings, src, [place("Bar A", 10, 14)])
    assert out == {"Bar A": str(f)}
    assert len(vision_calls(fake_services)) == 1
    row = conn.execute("SELECT description FROM frame_descriptions WHERE frame_id = %s",
                       (f,)).fetchone()
    assert row["description"] == fake_services.vision_text
    # idempotent: reprocessing neither re-describes nor duplicates
    conn.execute(f"UPDATE entries SET payload = {jdrop(conn, 'photo_frame_id')}")
    conn.commit()
    run_stage(conn, settings, src, "upsert")
    assert len(vision_calls(fake_services)) == 1
    assert conn.execute("SELECT count(*) AS n FROM frame_descriptions").fetchone()["n"] == 1
    assert photos(conn) == {"Bar A": str(f)}


def test_describe_cap_and_other_segments_untouched(conn, settings, fake_services):
    src = make_source(conn, settings)
    for i in range(10):
        frame(conn, settings, src, i, 10.0 + i * 0.3)  # 10 undescribed frames in Bar A
    frame(conn, settings, src, 20, 22.0)  # Bar B's segment
    fake_services.vision_text = "Interior of a bar with a wooden counter."
    run(conn, settings, src, [place("Bar A", 10, 14), place("Bar B", 20, 24)])
    n = conn.execute("SELECT count(*) AS n FROM frame_descriptions").fetchone()["n"]
    assert n == MAX_DESCRIBE + 1  # at most MAX_DESCRIBE for A, B's single frame
    assert len(vision_calls(fake_services)) == n


def test_explicit_frame_is_described_first(conn, settings, fake_services):
    src = make_source(conn, settings)
    for i in range(6):
        frame(conn, settings, src, i, 10.0 + i * 0.5)
    ex = frame(conn, settings, src, 9, 13.9)
    fake_services.vision_text = "Interior of a bar with a wooden counter."
    run(conn, settings, src, [place("Bar A", 10, 14, frame_id=str(ex))])
    assert conn.execute("SELECT 1 FROM frame_descriptions WHERE frame_id = %s", (ex,)).fetchone()


def test_vision_failure_is_soft(conn, settings, fake_services):
    src = make_source(conn, settings)
    frame(conn, settings, src, 1, 11.0)
    frame(conn, settings, src, 2, 22.0)
    fake_services.chat_status = 500
    out = run(conn, settings, src, [place("Bar A", 10, 14), place("Bar B", 20, 24)])
    assert out == {"Bar A": None, "Bar B": None}
    assert len(vision_calls(fake_services)) <= 1  # gives up after the first failure
    assert conn.execute("SELECT count(*) AS n FROM frame_descriptions").fetchone()["n"] == 0


def test_no_vision_support_skips_describing(conn, settings, fake_services):
    src = make_source(conn, settings)
    frame(conn, settings, src, 1, 11.0)
    fake_services.has_vision = False
    assert run(conn, settings, src, [place("Bar A", 10, 14)]) == {"Bar A": None}
    assert not vision_calls(fake_services)


def test_described_person_frame_still_rejected(conn, settings, fake_services):
    src = make_source(conn, settings)
    frame(conn, settings, src, 1, 11.0)
    fake_services.vision_text = TALK
    assert run(conn, settings, src, [place("Bar A", 10, 14)]) == {"Bar A": None}
    assert len(vision_calls(fake_services)) == 1


GNOCCHI = "Creamy Chicken & Gnocchi"
GNOCCHI_FRAMES = [  # the real failing case: TikTok recipe, no transcript, 15 frames
    (0.0, "A white marble cutting board sits on a wooden kitchen countertop next to a stainless "
          "steel sink. In the background, a large bowl of food is visible on the counter."),
    (5.7, "A man in a grey t-shirt is eating food from a spoon in a kitchen. A pan filled with "
          "cooked food sits on a black stovetop in the foreground."),
    (9.8, "A person is pouring chopped onions from a white bowl into a stainless steel frying "
          "pan on a black stovetop. Large orange text"),
    (13.8, "A person pours a light-colored liquid from a glass measuring cup into a silver pan "
           "containing sauteed onions."),
    (19.9, "A person uses a wooden spoon to stir a mixture of chickpeas, tomatoes, and greens "
           "in a metal pan on a stovetop."),
    (24.2, "A smiling man in a grey shirt holds a large pan of pasta filled with cheese and "
           "herbs over a black stovetop. On-screen text reads, 'Give it a try recipe below.'"),
]


def gnocchi_recipe(frame_id=None):
    ev = [{"t_start": None, "t_end": None, "frame_id": frame_id, "quote": "q"}]
    return entry("recipe", GNOCCHI, name="", evidence=ev)


def test_recipe_heuristic_order_gnocchi_case():
    ranked = sorted(GNOCCHI_FRAMES, key=lambda tx: -score_recipe(tx[1], GNOCCHI))
    assert ranked[0][0] == 24.2  # the finished dish, never the empty board
    assert score_recipe(GNOCCHI_FRAMES[0][1], GNOCCHI) <= 0  # background food does not count
    assert score_recipe(GNOCCHI_FRAMES[2][1], GNOCCHI) > 0  # pouring onions is fine
    assert score_recipe("A person stirs chicken and gnocchi in a pan", GNOCCHI) > score_recipe(
        "A person stirs a pan", GNOCCHI)  # title words help


def test_recipe_heuristic_rejects_without_food():
    assert score_recipe(TALK, GNOCCHI) <= 0
    assert score_recipe("A man talking to the camera in a kitchen, a pan on the stove", None) <= 0
    assert score_recipe("An empty wooden cutting board next to a sink", None) <= 0


def test_gnocchi_case_picks_finished_dish(conn, settings, fake_services):
    src = make_source(conn, settings)
    ids = {t: frame(conn, settings, src, i, t, d) for i, (t, d) in enumerate(GNOCCHI_FRAMES)}
    last = frame(conn, settings, src, 20, 24.4)  # undescribed frame at the very end
    fake_services.vision_text = "A plated bowl of creamy chicken and gnocchi with herbs."
    out = run(conn, settings, src, [gnocchi_recipe(frame_id=str(last))])
    assert out == {GNOCCHI: str(last)}  # evidence frame described on demand and finished-dish
    del ids


def test_gnocchi_without_vision_still_gets_food_frame(conn, settings, fake_services):
    src = make_source(conn, settings)
    ids = {t: frame(conn, settings, src, i, t, d) for i, (t, d) in enumerate(GNOCCHI_FRAMES)}
    fake_services.has_vision = False
    out = run(conn, settings, src, [gnocchi_recipe()])
    assert out == {GNOCCHI: str(ids[24.2])}


def test_recipe_uses_recipe_prompt_places_keep_theirs(conn, settings, fake_services):
    src = make_source(conn, settings)
    for i, (t, d) in enumerate(GNOCCHI_FRAMES):
        frame(conn, settings, src, i, t, d)
    frame(conn, settings, src, 30, 90.0, BAR)
    fake_services.has_vision = False
    fake_services.chat_json = {"frame": None}
    out = run(conn, settings, src, [gnocchi_recipe(), place("Bar A", 89, 91)])
    assert out[GNOCCHI] is None  # the LLM said null: no photo
    systems = [c["messages"][0]["content"] for c in fake_services.chat_calls
               if "response_format" in c and "best photo" in c["messages"][0]["content"]]
    recipe = [x for x in systems if "recipe called" in x]
    venue = [x for x in systems if "Bar A" in x]
    assert len(recipe) == 1 and len(venue) == 1
    assert "finished" in recipe[0] and "hands" in recipe[0] and "NOT acceptable" in recipe[0]
    assert "<<<DATA " in recipe[0]
    assert "A person, face, selfie" in venue[0]


def test_recipe_without_evidence_times_describes_late_frames(conn, settings, fake_services):
    src = make_source(conn, settings)
    ids = [frame(conn, settings, src, i, float(i)) for i in range(10)]  # all undescribed
    fake_services.vision_text = "A pan of pasta with cheese and herbs."
    run(conn, settings, src, [gnocchi_recipe()])
    done = {r["frame_id"] for r in conn.execute("SELECT frame_id FROM frame_descriptions")}
    assert done == set(ids[-MAX_DESCRIBE:])  # the end of the video, not the start
    assert len(vision_calls(fake_services)) == MAX_DESCRIBE


def test_recipe_evidence_frame_is_described_first(conn, settings, fake_services):
    src = make_source(conn, settings)
    ids = [frame(conn, settings, src, i, float(i)) for i in range(10)]
    fake_services.vision_text = "A pan of pasta with cheese and herbs."
    run(conn, settings, src, [gnocchi_recipe(frame_id=str(ids[2]))])
    done = {r["frame_id"] for r in conn.execute("SELECT frame_id FROM frame_descriptions")}
    assert ids[2] in done and ids[-1] in done and ids[0] not in done


def test_talking_head_only_recipe_gets_no_photo(conn, settings, fake_services):
    src = make_source(conn, settings)
    for i in range(6):
        frame(conn, settings, src, i, float(i * 4))
    fake_services.vision_text = TALK
    assert run(conn, settings, src, [gnocchi_recipe()]) == {GNOCCHI: None}
