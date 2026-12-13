"""Edge cases of the pure SponsorBlock helpers: parsing, chapters, merging, range checks."""

import pytest

from reeldex import sponsorblock as sb

pytestmark = pytest.mark.portable

VID = "abcDEF12345"


def one(segs, vid=VID):
    return [{"videoID": vid, "segments": segs}]


def test_hash_prefix_is_four_hex_chars_and_stable():
    p = sb.hash_prefix(VID)
    assert len(p) == 4 and int(p, 16) >= 0
    assert p == sb.hash_prefix(VID)


@pytest.mark.parametrize("data", [None, {}, "x", 5, [], [None], ["x"], [{"videoID": "other"}]])
def test_parse_ignores_non_lists_and_other_videos(data):
    assert sb.parse_segments(data, VID) == []


def test_parse_drops_bad_segments_and_keeps_good_ones():
    segs = [
        {"segment": [1, 2], "category": "sponsor"},
        {"segment": [5, 5], "category": "sponsor"},  # empty
        {"segment": [9, 3], "category": "sponsor"},  # reversed
        {"segment": [-1, 3], "category": "sponsor"},  # negative start
        {"segment": [1], "category": "sponsor"},  # one value
        {"segment": ["a", "b"], "category": "sponsor"},
        {"segment": None, "category": "sponsor"},
        {"category": "sponsor"},  # no segment
        {"segment": [10, 20], "category": "not-a-category"},
        {"segment": [30.456, 40.999]},  # missing category defaults to sponsor
    ]
    out = sb.parse_segments(one(segs), VID)
    assert out == [
        {"start": 1.0, "end": 2.0, "category": "sponsor"},
        {"start": 30.46, "end": 41.0, "category": "sponsor"},
    ]


def test_parse_handles_missing_or_null_segments_key():
    assert sb.parse_segments([{"videoID": VID}], VID) == []
    assert sb.parse_segments([{"videoID": VID, "segments": None}], VID) == []


def test_parse_collects_from_repeated_video_entries():
    data = one([{"segment": [1, 2]}]) + one([{"segment": [3, 4]}])
    assert [s["start"] for s in sb.parse_segments(data, VID)] == [1.0, 3.0]


@pytest.mark.parametrize("title,hit", [
    ("Sponsor", True), ("SPONSORS", True), ("  Ad  ", True), ("Ads", True),
    ("Advertisement", True), ("Werbung", True), ("Anzeige", True),
    ("Paid promotion", True), ("Today's sponsor", True), ("Sponsored by", True),
    ("[Sponsor]", True),
    ("Sponsor interview", False), ("Introduction", False), ("", False),
    ("Why ads work", False), ("Gadget", False),
])
def test_chapter_titles(title, hit):
    out = sb.chapter_segments([{"title": title, "start_time": 0, "end_time": 5}])
    assert bool(out) is hit
    if hit:
        assert out == [{"start": 0.0, "end": 5.0, "category": "chapter"}]


def test_chapters_tolerate_garbage():
    assert sb.chapter_segments(None) == []
    chapters = [
        "not a dict",
        {"title": "Sponsor"},  # no times
        {"title": "Sponsor", "start_time": "x", "end_time": 5},
        {"title": "Sponsor", "start_time": 5, "end_time": 5},
        {"title": "Sponsor", "start_time": 8, "end_time": 2},
        {"title": None, "start_time": 0, "end_time": 3},
        {"title": "Ad", "start_time": "1.5", "end_time": "3"},
    ]
    assert sb.chapter_segments(chapters) == [{"start": 1.5, "end": 3.0, "category": "chapter"}]


def test_merge_overlapping_touching_and_nested():
    a = [{"start": 10, "end": 20, "category": "sponsor"}]
    b = [{"start": 20, "end": 25, "category": "chapter"},  # touches
         {"start": 12, "end": 15, "category": "chapter"},  # nested
         {"start": 40, "end": 50, "category": "chapter"}]
    out = sb.merge_segments(b, a)
    assert [(s["start"], s["end"]) for s in out] == [(10, 25), (40, 50)]


def test_merge_does_not_mutate_inputs_and_handles_empty():
    a = [{"start": 1, "end": 5, "category": "sponsor"}]
    b = [{"start": 3, "end": 9, "category": "sponsor"}]
    sb.merge_segments(a, b)
    assert a == [{"start": 1, "end": 5, "category": "sponsor"}]
    assert sb.merge_segments() == []
    assert sb.merge_segments([], []) == []


def test_ranges_of_skips_broken_entries():
    meta = {"sponsor_segments": [{"start": 1, "end": 2}, {"start": "x", "end": 3},
                                 {"start": 4}, None, {"start": "5", "end": "6.5"}]}
    assert sb.ranges_of(meta) == [(1.0, 2.0), (5.0, 6.5)]
    assert sb.ranges_of(None) == []
    assert sb.ranges_of({}) == []
    assert sb.ranges_of({"sponsor_segments": None}) == []


def test_in_ranges_point_is_half_open():
    r = [(10.0, 20.0)]
    assert sb.in_ranges(r, 10.0)
    assert sb.in_ranges(r, 19.99)
    assert not sb.in_ranges(r, 20.0)
    assert not sb.in_ranges(r, 9.99)
    assert not sb.in_ranges([], 5)


def test_in_ranges_span_overlap_and_degenerate_end():
    r = [(10.0, 20.0)]
    assert sb.in_ranges(r, 5, 11)
    assert sb.in_ranges(r, 15, 30)
    assert sb.in_ranges(r, 0, 100)
    assert not sb.in_ranges(r, 0, 10)  # ends exactly where the range starts
    assert not sb.in_ranges(r, 20, 30)
    # an end that is not after the start behaves like a point
    assert sb.in_ranges(r, 15, 15)
    assert not sb.in_ranges(r, 25, 3)
