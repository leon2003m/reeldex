# reeldex-asr

HTTP speech-to-text for the reeldex pipeline and a drop-in ASR backend for
[Speakr](https://github.com/murtaza-nasir/speakr). whisper.cpp (GPU) transcribes; sherpa-onnx (CPU) diarizes
when asked. No auth inside the service: bind it to loopback or an internal network only.

## Architecture

```
client --multipart--> FastAPI (:9000)  --ffmpeg--> 16 kHz mono wav --HTTP--> whisper-server (127.0.0.1:8178, GPU)
                         |  asyncio semaphore(1): one GPU job at a time, FIFO, max 16 queued -> 503
                         +--(diarize=true)--> sherpa-onnx pyannote-seg-3.0 + WeSpeaker ResNet34 (CPU)
                                              speaker per whisper segment = largest time overlap
```

- The FastAPI process supervises a `whisper-server` subprocess from the same image (restarted on demand if it dies).
- Two Dockerfiles: `Dockerfile` is plain Alpine 3.24 with Vulkan/Mesa for AMD (built and tested); `Dockerfile.cuda`
  is the NVIDIA variant on Ubuntu-based CUDA images (NVIDIA publishes no Alpine images; not built here).
- sherpa-onnx has no musl wheel on PyPI, so the Alpine image builds it from the PyPI sdist (sha256-checked) against
  Alpine's `onnxruntime` package; no prebuilt binary is downloaded and no glibc compatibility layer is used.
- Uploads are streamed to a private temp dir under a fixed name (client filename never touched), decoded by ffmpeg
  with an argv list and `-protocol_whitelist file`, and the temp dir is removed in `finally`.
- Limits (env): `ASR_MAX_UPLOAD_MB` 512, `ASR_MAX_DURATION_S` 14400, `ASR_MAX_QUEUE` 16, `ASR_JOB_TIMEOUT_S` 1800,
  `ASR_FFMPEG_TIMEOUT_S` 600. Other: `ASR_WHISPER_THREADS`, `ASR_USE_GPU=0` (CPU), `ASR_WHISPER_DEVICE`,
  `ASR_WHISPER_EXTRA_ARGS`, `ASR_DIAR_THRESHOLD` (0.8; a higher value gives fewer speakers).

## Pinned versions

| What | Version |
|---|---|
| Base image | `alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf` (CUDA variant: `nvidia/cuda:12.9.1-*-ubuntu24.04`) |
| whisper.cpp | tag `v1.9.6`, commit `96ec4d9823e9d0211944172da35f9f29134af990` (verified in build) |
| Whisper model | `ggml-large-v3-turbo-q5_0.bin` + Silero VAD `ggml-silero-v5.1.2.bin` (mounted read-only at `/models`) |
| Diarization models | pyannote segmentation 3.0 tarball sha256 `24615ee8...6488` (model.onnx `220ad67c...1079`), WeSpeaker `wespeaker_en_voxceleb_resnet34_LM.onnx` sha256 `ce2c5db3...e39b` (re-published upstream 2026-12-07); both checked at build |
| Python deps | `requirements.txt` (fastapi 0.168.4, uvicorn 0.58.0, python-multipart 0.0.37, httpx 0.29.0, numpy 2.5.5, sherpa-onnx 2.0.4, built from sdist `87e02983...1d00` on Alpine) |

## Run

```
docker compose -f services/asr/compose.yaml -p reeldex-asr up -d --build   # 127.0.0.1:${ASR_PORT:-18090}
curl http://127.0.0.1:18090/health
curl -F audio_file=@sample.mp3 'http://127.0.0.1:18090/asr?output=json'
curl -F audio_file=@sample.mp3 'http://127.0.0.1:18090/asr?output=json&diarize=true'
```

Behind a reverse proxy: set `ASR_PROXY_NETWORK` in `services/asr/.env` to the existing proxy network
and add `-f services/asr/compose.proxy.yaml`. The proxy then reaches the service as `reeldex-asr:9000`.
The service has no auth: restrict the proxy route (for example, an IP allowlist). When the container
uses the proxy, recreate it with both files. If you use only `compose.yaml`, the proxy route stops.

GPU access: compose maps the AMD render node (`ASR_RENDER_NODE`) and adds the `render`/`video` groups
(`RENDER_GID`, `VIDEO_GID`). On NVIDIA use the CUDA build (`Dockerfile.cuda`) and `gpus: all` instead of `devices`.

## API (whisper-asr-webservice contract, as Speakr uses it)

`POST /asr` multipart field `audio_file`; query: `output` (json default; txt, srt, vtt, tsv), `task`
(transcribe|translate), `language` (omit/`auto` = detect), `initial_prompt`, `diarize` (default false),
`min_speakers`, `max_speakers`. Accepted and ignored: `encode`, `enable_diarization` (alias of `diarize`),
`return_speaker_embeddings`, `hotwords`, `word_timestamps`, `vad_filter`, `model`, `method`.
`GET /health` -> 200 `{"status":"ok",...}` / 503. `GET /v1/models` returns the single loaded model.

JSON response:
```
{"text": "...", "language": "de", "duration": 7.083,
 "segments": [{"id": 0, "start": 0.0, "end": 2.7, "text": "...", "speaker": "SPEAKER_00"}]}
```
`speaker` is present only with `diarize=true`. `min_speakers == max_speakers` fixes the cluster count; otherwise
the count comes from a clustering threshold (min/max are not enforced as bounds).

## Speakr contract (source citations)

Speakr checkout `cbc9666f023dd7acd53478d761cfcb5ab8940a85` (2026-11-04), file
`src/services/transcription/connectors/asr_endpoint.py`:

- L134: `POST {ASR_BASE_URL}/asr` (base URL without `/asr`, see `docs/troubleshooting.md:63`).
- L136-178: query params `encode=True`, `task=transcribe`, `output=json`, optional `language`, `diarize` and
  `enable_diarization` (both sent), `return_speaker_embeddings`, `min_speakers`, `max_speakers`,
  `initial_prompt`, `hotwords`, `model`.
- L181-183: multipart field `audio_file` with filename and content type.
- L258-325 `_parse_response`: reads `segments[]` (`speaker`, `text`, `start`, `end`), `text` (string; else built
  from segments), `language`, optional `speaker_embeddings`. Missing `speaker` becomes the previous segment's
  speaker or `UNKNOWN_SPEAKER`.
- L352-366 health check: GET `/health` then `/`, any status < 500 counts as up. L327-350: optional GET `/v1/models`.
- `src/config/app_config.py:56-80`: configured by `ASR_BASE_URL`; `ASR_DIARIZE` defaults to `true`, so Speakr
  requests diarization on every call unless set to `false` (set it to `false` or accept CPU diarization cost).
  Request timeout default 1800 s (`ASR_TIMEOUT`).

Speakr config: `ASR_BASE_URL=http://<host>:18090`.

## Tests

`pip install -r requirements-dev.txt && pytest services/asr/tests` (from `services/asr`, `pythonpath=src`).
Live tests skip when `ASR_URL` (default `http://127.0.0.1:18090`) is down; set `ASR_TEST_AUDIO` to a speech file
for stricter assertions. `tests/test_contract.py` re-implements Speakr's parser and asserts the response against it.

## Not covered

CUDA image (`Dockerfile.cuda`) never built or run; Speakr itself never run against the service (contract verified from source and a
re-implemented parser only); `hotwords`, word timestamps, speaker embeddings unsupported; diarization quality only
checked on two synthetic TTS voices; no large-upload (512 MB) test.
