"""Runtime configuration, read once from the environment."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    whisper_bin: str = field(default_factory=lambda: os.environ.get("ASR_WHISPER_BIN", "whisper-server"))
    whisper_model: str = field(default_factory=lambda: os.environ.get("ASR_WHISPER_MODEL", "/models/ggml-large-v3-turbo-q5_0.bin"))
    vad_model: str = field(default_factory=lambda: os.environ.get("ASR_VAD_MODEL", "/models/ggml-silero-v5.1.2.bin"))
    whisper_port: int = field(default_factory=lambda: _int("ASR_WHISPER_PORT", 8178))
    whisper_threads: int = field(default_factory=lambda: _int("ASR_WHISPER_THREADS", 4))
    # extra raw args for whisper-server, whitespace separated (operator-controlled, never from requests)
    whisper_extra_args: str = field(default_factory=lambda: os.environ.get("ASR_WHISPER_EXTRA_ARGS", ""))
    # GPU device index for whisper.cpp (Vulkan/CUDA); -1 = default
    whisper_device: int = field(default_factory=lambda: _int("ASR_WHISPER_DEVICE", -1))
    use_gpu: bool = field(default_factory=lambda: os.environ.get("ASR_USE_GPU", "1") != "0")
    model_name: str = field(default_factory=lambda: os.environ.get("ASR_MODEL_NAME", "large-v3-turbo-q5_0"))

    max_upload_bytes: int = field(default_factory=lambda: _int("ASR_MAX_UPLOAD_MB", 512) * 1024 * 1024)
    max_duration_s: int = field(default_factory=lambda: _int("ASR_MAX_DURATION_S", 4 * 3600))
    max_queue: int = field(default_factory=lambda: _int("ASR_MAX_QUEUE", 16))  # waiting + running
    job_timeout_s: int = field(default_factory=lambda: _int("ASR_JOB_TIMEOUT_S", 1800))
    ffmpeg_timeout_s: int = field(default_factory=lambda: _int("ASR_FFMPEG_TIMEOUT_S", 600))
    tmp_dir: str = field(default_factory=lambda: os.environ.get("ASR_TMP_DIR", "/tmp/reeldex-asr"))

    diar_dir: str = field(default_factory=lambda: os.environ.get("ASR_DIAR_DIR", "/opt/diarization"))
    diar_threads: int = field(default_factory=lambda: _int("ASR_DIAR_THREADS", 4))
    diar_threshold: float = field(default_factory=lambda: float(os.environ.get("ASR_DIAR_THRESHOLD", "0.5")))


def get_settings() -> Settings:
    return Settings()
