# Release notes: reeldex 0.2.2

This release updates dependencies. It adds no features. You do not have to reinstall the app on
your phone.

## Updates

- yt-dlp 2026.12.12. New yt-dlp versions keep downloads from video sites working.
- Python packages: fastapi 0.168.4, uvicorn 0.58.0, httpx 0.29.0, trafilatura 2.4.0,
  rapidocr 3.10.1, onnxruntime 1.32.0.
- Worker image: FFmpeg 9.0.3 and dav1d 1.5.5.
- Postgres image: pgvector 1.0.0, base Alpine 3.24.
- ASR service: whisper.cpp v1.9.6 and sherpa-onnx 2.0.4. Upstream published a new file of the
  speaker embedding model. The ASR image uses the new file.
- Updatecli runs all checks again every Monday. It now also tracks FFmpeg, dav1d and the
  pgvector source.

## Changes in behaviour

- ASR: the default diarization threshold is now 0.8 (was 0.5). With the new speaker model,
  0.5 found too many speakers. `ASR_DIAR_THRESHOLD` overrides the default.

## Operator notes

- Deploy the new postgres image together with the web and worker images. Migration `0042`
  runs `ALTER EXTENSION vector UPDATE`. If it runs on the old postgres image, it does nothing,
  but it is still marked as done. Then run `ALTER EXTENSION vector UPDATE;` by hand after the
  new postgres image is up.
- Check the version: `SELECT extversion FROM pg_extension WHERE extname = 'vector';` must
  show `1.0.0`.
- Rebuild the ASR image to get the new whisper.cpp, sherpa-onnx and speaker model.
