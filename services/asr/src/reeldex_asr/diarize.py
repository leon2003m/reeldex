"""CPU speaker diarization with sherpa-onnx (pyannote segmentation 3.0 + WeSpeaker embedding)."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass

import numpy as np

from .config import Settings


@dataclass
class SpeakerTurn:
    start: float
    end: float
    speaker: int


class Diarizer:
    def __init__(self, settings: Settings):
        self.s = settings
        self._lock = threading.Lock()
        self._sd = None  # lazy: models are only loaded when diarize=true is first used
        self._thr = None

    def _build(self, num_clusters: int, threshold: float):
        import sherpa_onnx

        d = self.s.diar_dir
        cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=os.path.join(d, "segmentation.onnx")
                ),
                num_threads=self.s.diar_threads,
            ),
            embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=os.path.join(d, "embedding.onnx"), num_threads=self.s.diar_threads
            ),
            clustering=sherpa_onnx.FastClusteringConfig(num_clusters=num_clusters, threshold=threshold),
            min_duration_on=0.3,
            min_duration_off=0.5,
        )
        if not cfg.validate():
            raise RuntimeError("invalid sherpa-onnx diarization config / missing models")
        return sherpa_onnx.OfflineSpeakerDiarization(cfg)

    def run(self, samples: np.ndarray, min_speakers: int | None, max_speakers: int | None) -> list[SpeakerTurn]:
        num = -1
        if min_speakers and max_speakers and min_speakers == max_speakers:
            num = min_speakers
        with self._lock:  # one diarization at a time; also guards re-configuration
            sd = self._build(num, self.s.diar_threshold)
            res = sd.process(samples).sort_by_start_time()
        turns = [SpeakerTurn(r.start, r.end, r.speaker) for r in res]
        # honour max_speakers by merging the least-talkative extra clusters is out of scope;
        # min/max only steer clustering when equal (fixed count). Documented in README.
        return turns


def assign_speakers(segments, turns: list[SpeakerTurn]) -> list[str | None]:
    """Label each whisper segment with the speaker of largest time overlap.

    Labels are SPEAKER_00, SPEAKER_01, ... numbered by first appearance. A segment
    with no overlapping turn takes the speaker of the nearest turn.
    """
    if not turns:
        return [None] * len(segments)
    raw: list[int] = []
    for seg in segments:
        overlap: dict[int, float] = {}
        for t in turns:
            o = min(seg.end, t.end) - max(seg.start, t.start)
            if o > 0:
                overlap[t.speaker] = overlap.get(t.speaker, 0.0) + o
        if overlap:
            raw.append(max(overlap, key=overlap.get))
        else:
            mid = (seg.start + seg.end) / 2
            nearest = min(turns, key=lambda t: 0 if t.start <= mid <= t.end else min(abs(mid - t.start), abs(mid - t.end)))
            raw.append(nearest.speaker)
    order: dict[int, int] = {}
    for r in raw:
        order.setdefault(r, len(order))
    return [f"SPEAKER_{order[r]:02d}" for r in raw]
