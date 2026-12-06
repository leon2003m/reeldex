"""Natural keys of tools, ideas and recipes ignore separator spelling (knowledge.entry_key), and
entries split by such spellings converge (rekey.py) without losing anything."""

import pytest
from test_entry_merge import add_entry, add_evidence, add_note, rows
from test_knowledge_stages import entry, extraction, make_source, run_stage

from reeldex import removal
from reeldex.knowledge import entry_key
from reeldex.rekey import rekey_entries

pytestmark = pytest.mark.portable


@pytest.mark.parametrize("t", ["tool", "idea", "recipe"])
@pytest.mark.parametrize("a, b", [
    ("Zed-Pilot", "zed pilot"), ("zed_pilot", "Zed Pilot"), ("Zed.Pilot", "zed pilot"),
    ("Zed – Pilot", "Zed-Pilot"), ("“Zed Pilot”", "Zed Pilot"),
    ("Zed Pilot.", "Zed Pilot"), ("Zed: Pilot", "Zed Pilot"), ("Zed   Pilot", "zed-pilot"),
    ("Node.js", "Node js"),
])
def test_variants_share_a_key(t, a, b):
    assert entry_key(t, a) == entry_key(t, b)


@pytest.mark.parametrize("a, b", [
    ("C++", "C"), ("Qwen2.5", "Qwen 25"), ("Qwen2.5", "Qwen 2 5"), (".NET", "NET"),
    ("Zed 1.2", "Zed 12"), ("C#", "C"), ("Zed&Pilot", "Zed Pilot"),
])
def test_must_stay_distinct(a, b):
    assert entry_key("tool", a) != entry_key("tool", b)


@pytest.mark.parametrize("name", ["---", "...", "_", "—", '"', "+"])
def test_never_empty_and_idempotent(name):
    k = entry_key("tool", name)
    assert k and entry_key("tool", k) == k


def test_places_keep_the_plain_key():
    assert entry_key("place", "Cafe-Luna") == "cafe-luna" != entry_key("tool", "Cafe-Luna")


def test_upsert_merges_variants_into_one_entry(conn, settings):
    a = make_source(conn, settings, key="aaaaaaaaaaa")
    extraction(conn, a, [entry("tool", "Zed-Pilot"), entry("tool", "Zed Pilot", confidence=0.9),
                         entry("idea", "Slow_Mornings"), entry("idea", "slow mornings")])
    run_stage(conn, settings, a, "upsert")
    es = rows(conn, "SELECT type, natural_key FROM entries ORDER BY type")
    assert [(e["type"], e["natural_key"]) for e in es] == [("idea", "slow mornings"),
                                                          ("tool", "zed pilot")]


# ------------------------------------------------------------------ existing data converges


@pytest.fixture
def split(conn, settings):
    a = make_source(conn, settings, key="aaaaaaaaaaa")
    b = make_source(conn, settings, key="bbbbbbbbbbb")
    uid = a["user_id"]
    old = add_entry(conn, uid, "zed-pilot", type_="tool")
    new = add_entry(conn, uid, "zed pilot", type_="tool")
    add_evidence(conn, uid, old, a["id"])
    add_evidence(conn, uid, new, b["id"])
    add_note(conn, uid, old, "owner words")
    return {"uid": uid, "a": a, "b": b, "old": old, "new": new}


def snap(conn):
    return {t: rows(conn, f"SELECT * FROM {t} ORDER BY 1, 2")  # noqa: S608
            for t in ("entries", "evidence", "entry_notes", "entry_aliases", "removed_entries")}


def test_rekey_merges_split_entries_and_is_idempotent(conn, settings, split):
    assert rekey_entries(conn, settings)["merged"] == 1
    es = rows(conn, "SELECT id, natural_key FROM entries")
    assert [e["natural_key"] for e in es] == ["zed pilot"] and es[0]["id"] == split["new"]
    assert len(rows(conn, "SELECT 1 FROM evidence WHERE entry_id = %s", split["new"])) == 2
    assert rows(conn, "SELECT body FROM entry_notes")[0]["body"] == "owner words"
    before = snap(conn)
    assert not any(rekey_entries(conn, settings).values())
    assert snap(conn) == before


def test_rekey_renames_a_lone_entry_and_its_alias_and_removed_rows(conn, settings, split):
    uid = split["uid"]
    solo = add_entry(conn, uid, "quick_tool", type_="tool")
    add_evidence(conn, uid, solo, split["a"]["id"])
    conn.execute("INSERT INTO entry_aliases (user_id, type, natural_key, entry_id) "
                 "VALUES (%s,'tool','old-name',%s)", (uid, solo))  # fmt: skip
    conn.execute("INSERT INTO removed_entries (source_id, user_id, type, natural_key) "
                 "VALUES (%s,%s,'tool','gone-thing')", (split["a"]["id"], uid))  # fmt: skip
    conn.commit()
    rekey_entries(conn, settings)
    keys = {e["natural_key"] for e in rows(conn, "SELECT natural_key FROM entries")}
    assert keys == {"zed pilot", "quick tool"}
    assert {r["natural_key"] for r in rows(
        conn, "SELECT natural_key FROM entry_aliases WHERE entry_id = %s", solo)} == {"old name"}
    assert [r["natural_key"] for r in rows(conn, "SELECT natural_key FROM removed_entries")] == [
        "gone thing"]


def test_deleted_entry_is_not_resurrected_under_a_variant(conn, settings, split):
    uid = split["uid"]
    gone = add_entry(conn, uid, "gone-thing", type_="tool")  # stored under the old spelling
    add_evidence(conn, uid, gone, split["a"]["id"])
    removal.remove_entries(conn, settings, uid, [gone])  # remembered as 'gone-thing'
    rekey_entries(conn, settings)
    extraction(conn, split["a"], [entry("tool", "Gone Thing")])
    run_stage(conn, settings, split["a"], "upsert")
    assert "gone thing" not in {e["natural_key"]
                                for e in rows(conn, "SELECT natural_key FROM entries")}


def test_old_spelling_still_lands_on_the_kept_entry(conn, settings, split):
    rekey_entries(conn, settings)
    extraction(conn, split["a"], [entry("tool", "Zed-Pilot", confidence=0.95)])
    run_stage(conn, settings, split["a"], "upsert")
    assert [e["id"] for e in rows(conn, "SELECT id FROM entries")] == [split["new"]]


def test_group_with_unmergeable_notes_is_left_untouched(conn, settings, split):
    conn.execute("UPDATE entry_notes SET body = %s WHERE entry_id = %s", ("y" * 1500, split["old"]))
    add_note(conn, split["uid"], split["new"], "x" * 1500)
    s = rekey_entries(conn, settings)
    assert s["skipped"] == 2 and s["merged"] == 0
    assert {e["natural_key"] for e in rows(conn, "SELECT natural_key FROM entries")} == {
        "zed-pilot", "zed pilot"}
