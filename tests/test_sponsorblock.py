"""SponsorBlock client, fetch-stage storage, and range helpers."""

import hashlib
import json

import httpx
import pytest
from test_knowledge_stages import ctx_for, make_source

from reeldex import sponsorblock as sb
from reeldex.stages.fetch import _store_sponsor_segments

pytestmark = pytest.mark.portable

VID = "01a1b77eXYZ"


def response(*videos):
    return [{"videoID": v, "hash": "x", "segments": segs} for v, segs in videos]


def seg(a, b, cat="sponsor"):
    return {"segment": [a, b], "category": cat, "actionType": "skip", "UUID": "u"}


def test_sends_only_hash_prefix_and_picks_our_video(settings, fake_services):
    fake_services.sb_status = 200
    fake_services.sb_json = response(
        ("otherVideo01", [seg(1, 2)]), (VID, [seg(10, 70.5), seg(5, 4), seg(90, 95, "intro")])
    )
    out = sb.fetch_segments(settings, VID)
    assert out == [{"start": 10.0, "end": 70.5, "category": "sponsor"}]
    (req,) = fake_services.sb_calls
    prefix = hashlib.sha256(VID.encode()).hexdigest()[:4]
    assert req.url.path == f"/api/skipSegments/{prefix}"
    assert json.loads(req.url.params["categories"]) == ["sponsor", "selfpromo", "interaction"]
    assert VID not in str(req.url)


@pytest.mark.parametrize("status", [404, 500, httpx.ConnectError("boom"), httpx.ReadTimeout("t")])
def test_failures_mean_no_segments(settings, fake_services, status):
    fake_services.sb_status = status
    assert sb.fetch_segments(settings, VID) == []


def test_bad_json_and_disabled(settings, fake_services):
    fake_services.sb_status = 200
    fake_services.sb_json = "not-a-list"
    assert sb.fetch_segments(settings, VID) == []
    settings.sponsorblock = False
    fake_services.sb_calls.clear()
    assert sb.fetch_segments(settings, VID) == []
    assert not fake_services.sb_calls


def test_chapters_and_merge_and_ranges():
    chapters = [
        {"title": "Intro", "start_time": 0, "end_time": 30},
        {"title": "Sponsor", "start_time": 60, "end_time": 90},
        {"title": "Werbung!", "start_time": 300, "end_time": 320},
        {"title": "Sponsors of the future", "start_time": 400, "end_time": 420},
    ]
    ch = sb.chapter_segments(chapters)
    assert [(c["start"], c["end"]) for c in ch] == [(60, 90), (300, 320)]
    merged = sb.merge_segments([{"start": 70, "end": 100, "category": "sponsor"}], ch)
    assert [(m["start"], m["end"]) for m in merged] == [(60, 100), (300, 320)]
    r = sb.ranges_of({"sponsor_segments": merged})
    assert sb.in_ranges(r, 65) and sb.in_ranges(r, 50, 61) and not sb.in_ranges(r, 100)
    assert not sb.in_ranges(r, 20, 60)


def test_fetch_stores_segments_and_survives_errors(conn, settings, fake_services):
    src = make_source(conn, settings, key=VID)
    fake_services.sb_status = 200
    fake_services.sb_json = response((VID, [seg(10, 20)]))
    meta = {"chapters": [{"title": "Ad", "start_time": 100, "end_time": 110}]}
    _store_sponsor_segments(ctx_for(conn, settings, src), meta)
    conn.commit()
    row = conn.execute("SELECT meta FROM sources WHERE id = %s", (src["id"],)).fetchone()
    spans = [(s["start"], s["end"]) for s in row["meta"]["sponsor_segments"]]
    assert spans == [(10, 20), (100, 110)]
    fake_services.sb_status = 404  # SponsorBlock says "none": the stale value is cleared
    _store_sponsor_segments(ctx_for(conn, settings, src), {})
    conn.commit()
    row = conn.execute("SELECT meta FROM sources WHERE id = %s", (src["id"],)).fetchone()
    assert "sponsor_segments" not in row["meta"]


@pytest.mark.parametrize("status", [500, httpx.ConnectError("down")])
def test_outage_keeps_stored_segments_and_merges_chapters(conn, settings, fake_services, status):
    src = make_source(conn, settings, key=VID)
    fake_services.sb_status = 200
    fake_services.sb_json = response((VID, [seg(10, 20)]))
    _store_sponsor_segments(ctx_for(conn, settings, src), {})
    conn.commit()
    fake_services.sb_status = status
    meta = {"chapters": [{"title": "Ad", "start_time": 100, "end_time": 110}]}
    _store_sponsor_segments(ctx_for(conn, settings, src), meta)
    conn.commit()
    row = conn.execute("SELECT meta FROM sources WHERE id = %s", (src["id"],)).fetchone()
    spans = [(s["start"], s["end"]) for s in row["meta"]["sponsor_segments"]]
    assert spans == [(10, 20), (100, 110)]


@pytest.mark.parametrize("status", [500, httpx.ConnectError("boom")])
def test_lookup_distinguishes_outage_from_none(settings, fake_services, status):
    fake_services.sb_status = status
    assert sb.lookup_segments(settings, VID) is None
    fake_services.sb_status = 404
    assert sb.lookup_segments(settings, VID) == []


def test_json_object_answer_is_an_outage_and_keeps_stored_segments(conn, settings, fake_services):
    src = make_source(conn, settings, key=VID)
    fake_services.sb_status = 200
    fake_services.sb_json = response((VID, [seg(10, 20)]))
    _store_sponsor_segments(ctx_for(conn, settings, src), {})
    conn.commit()
    fake_services.sb_json = {"message": "x"}
    assert sb.lookup_segments(settings, VID) is None
    _store_sponsor_segments(ctx_for(conn, settings, src), {})
    conn.commit()
    row = conn.execute("SELECT meta FROM sources WHERE id = %s", (src["id"],)).fetchone()
    assert [(s["start"], s["end"]) for s in row["meta"]["sponsor_segments"]] == [(10, 20)]
