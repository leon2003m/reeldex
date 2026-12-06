"""Shared handling of on-screen text lines read from video frames or carousel images."""

MIN_LETTERS = 3


def dedupe_lines(items):
    """Drop repeated on-screen text, keep the structure of a list.

    `items` are (tag, line) pairs in reading order; the same title or watermark shows in many
    frames, so a line with words is kept only the first time. Short lines made of digits and
    punctuation ("20.11.-23.12.") are NOT global duplicates: in a list of events the same dates
    belong to several entries, and dropping the later ones leaves the next entry's name right
    after the wrong one. They are only collapsed when the previous kept line is identical."""
    seen: set[str] = set()
    out: list[tuple] = []
    for tag, raw in items:
        line = raw.strip()
        if not line:
            continue
        if sum(ch.isalpha() for ch in line) >= MIN_LETTERS:
            key = line.casefold()
            if key in seen:
                continue
            seen.add(key)
        elif out and out[-1][1] == line:
            continue
        out.append((tag, line))
    return out
