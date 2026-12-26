"""Cosine distance for the SQLite backend, which has no vector operators."""

import math

from .db import unpack_vector


def unit(blob: bytes) -> list[float]:
    """A stored embedding, scaled to length 1."""
    v = unpack_vector(blob)
    n = math.hypot(*v) or 1.0
    return [x / n for x in v]


def distance(a: list[float], b: list[float]) -> float:
    """1 - cosine similarity of two unit vectors (pgvector's `<=>`)."""
    return 1.0 - math.sumprod(a, b) if len(a) == len(b) else 2.0
