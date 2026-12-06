# nova: interview design tree (prep, 2026-11-07)

Interview based on BRIEF.md, run with the grilling skill (upstream mattpocock/skills, verified).
Answers are recorded here per round. Nothing gets built before the user confirms a shared understanding.

## Survey facts (read-only, 2026-11-07)

- **Speakr, Karakeep, Supabase**: not found anywhere. Not on this PC (containers/images/volumes), not in
  the home directory, the memories or the handoffs, and no matching internal DNS name.
  Other hosts were not inspected: no SSH trust from this user (host key unknown), and it was not bypassed.
- **Only local memory found**: `supermemory` 0.0.9 (ai compose, 127.0.0.1:6767, used by other local assistants),
  extraction gemma4-memory via Ollama, embeddings bge-m3 on CPU, 1024d. Not Supabase/Postgres.
- **GPU**: RX 6800 16 GB, 15.7 GB used by `llamacpp` (Gemma 4 26B-A4B IQ3_S + mmproj = vision, 32k ctx,
  **-np 1 = single slot**, other local assistants depend on it). Qwen mode swaps in Qwen3.6-27B (also vision) on the same port.
  whisper.cpp Vulkan :8090, large-v3-turbo q5 + Silero VAD, no diarization. Gaming mode = no GPU.
- **Disk**: `/` is 100% full (1.7 GB free; Docker lives on /). The data HDD has 420 GB free.
- **Karakeep v0.34.1**: REST API (bookmarks/assets/tags/lists, PATCH note/summary), webhooks
  (created/crawled/edited/ai tagged/deleted, ID-only payload, bearer token), Android share (URL/text/image/pdf,
  **no note field**), optional yt-dlp video download (50 MB default), OIDC or local accounts, no trusted-header auth,
  mobile app supports custom headers, Meilisearch, experimental semantic search, set DISABLE_NEW_RELEASE_CHECK.
- **Speakr v0.10.19-alpha**: REST /api/v1 with scoped tokens, upload → poll → transcript. Diarization only via WhisperX
  (NVIDIA-documented, gated pyannote models via HF token).
- **yt-dlp 2026.10.26**: TikTok works (description incl. hashtags). Instagram Reels practically need login cookies
  (ban risk, so a throwaway account). No location field from either extractor.

## Design tree

| ID | Decision | Depends on | Round |
|---|---|---|---|
| A1 | Single- vs multi-user | – | 1 |
| A2 | Which "memory": supermemory or a Supabase somewhere else | – | 1 |
| A3 | Speakr: location and role; ASR = existing whisper.cpp | – | 1 |
| A4 | Where it runs (this PC, data HDD) and reachability (LAN + WireGuard) | – | 1 |
| A5 | GPU sharing with other local LLM users (time window) | – | 1 |
| B1 | Karakeep as capture/library vs own interface | – | 1 |
| B3 | Instagram: throwaway cookies / caption only / skip | – | 1 |
| C3 | Output language of the entries | – | 1 |
| C4 | Outbound link checks (repos, pages) | – | 1 |
| D2 | Markdown: generated vs primary | – | 1 |
| D4 | Media retention | – | 1 |
| E1 | Maps/geocoding (v2) | – | 1 |
| F1 | Project name | – | 1 |
| F2 | GitHub mirror visibility | – | 1 |
| B2 | Karakeep auth/exposure (local accounts vs Keycloak OIDC vs proxy) | B1, A1, A4 | 2 |
| B4 | Upload path for existing recordings | B1 | 2 |
| B5 | Note at share time | B1 | 2 |
| D1 | Structured store: own Postgres+pgvector vs Supabase | A2, A4 | 2 |
| D3 | What flows into personal memory, and how | A2 | 2 |
| D5 | Backups for data-HDD data | A4, D4 | 2 |
| G1 | Confirm v1 record types and scope cut | B1, D1 | 3 |

Decided by me unless the user objects: Python worker (yt-dlp, ffmpeg); a job queue in Postgres; frames via
scene detection plus a fixed interval; OCR via CPU (RapidOCR/ONNX) plus Gemma vision; embeddings bge-m3 on CPU;
stable IDs as UUIDv7 plus `source_key` = normalized platform+post ID (dedup); entries are upserted per
(source, type, natural key); all content is untrusted and goes into prompts as data only, never as tool calls;
no external AI.

## Answers

### Round 1 (2026-11-07, user answers dictated)

- **A1**: single user now, no privilege levels. Build it secure and *able* to go multi-user
  (maybe ~3 users, possibly a self-hosted product with local AI some day), but don't over-engineer for scale/SaaS.
- **A2**: memory = supermemory (user is unsure it's a good idea). Idea: supermemory as an *index*, full Markdown
  underneath; most people don't run supermemory, so the memory integration should be pluggable.
- **A3**: Speakr isn't running yet. Speakr supports an external ASR webservice endpoint (the user runs it like that
  in prod elsewhere), so use an ASR webservice implementation that supports AMD, and also provide an NVIDIA build.
- **A4**: yes, on this PC (user said "PVA0, on this machine"; confirm in round 2).
- **A5**: video processing takes precedence over other local LLM users, configurable.
- **B1**: open. Karakeep, own share target/app, or a "bot in each app" (DM a throwaway account). Weigh the effort.
  **No note field at all**: the system must work it out itself (the brief's "optional note" was added by Codex
  without the user's agreement).
- **B3**: throwaway accounts per service (YouTube, TikTok, Instagram).
- **C3**: not original language for the output; maybe configurable (clarify in round 2).
- **C4**: yes, fetch explicitly mentioned links.
- **D2**: generated archive, Obsidian-style vault ("second brain", a term the user dislikes).
- **D4**: yes (90 days of video; frames, transcripts and entries kept forever; per-item "keep").
- **E1**: yes, self-hosted. Wants the whole world; Europe + **Brazil** in high resolution. Needs size numbers.
- **F1**: name = reeldex. **F2**: yes.

## Research after round 1 (2026-11-07, sub-agents, read-only)

- **Capture**: HTTP Shortcuts (F-Droid) as an Android share target takes about 15 min to set up and supports auth
  headers. Share-target support and trust of a user CA are likely but UNCONFIRMED. Fallback is a native Kotlin share
  app (0.5–1 day, can pin the CA). A PWA share target is at risk with a private CA. DM bots are not viable:
  Instagram needs a business account, App Review and a public webhook, and instagrapi breaks the ToS and risks bans;
  TikTok and YouTube have no DM API.
- **ASR**: Speakr's "ASR endpoint" connector (`ASR_BASE_URL`) speaks `POST /asr` (whisper-asr-webservice style) plus
  `GET /health`. The exact response schema still has to be read from the Speakr connector source.
  - WhisperX / CTranslate2 has no ROCm support.
  - whisperx-asr-service is NVIDIA-only and needs HF-gated pyannote models.
  - The AMD path is whisper.cpp on Vulkan (already running) plus sherpa-onnx diarization on CPU (no HF token,
    no VRAM).
  - VRAM for large-v3-turbo: about 2–3 GB.
- **Maps**: Protomaps planet z15 is about 120 GB. Estimates (UNCONFIRMED; check with `pmtiles extract --dry-run`):
  - planet z10 ≈ 3–5 GB;
  - Europe z15 ≈ 25–35 GB;
  - Brazil z15 ≈ 3–6 GB.
- **Geocoding**: Photon planet is about 95 GB (about 2x during an update) and needs about 6–8 GB RAM with
  `-Xmx4-6G` plus page cache. Nominatim is out (1 TB / 128 GB RAM).
- **supermemory 0.0.9**:
  - `POST /v3/documents` takes `content`, `containerTag` (singular), `customId` and `metadata`.
  - It is UNCONFIRMED whether posting an existing customId updates the document (test before relying on it).
  - The free self-hosted license is capped at 10,000 documents.
  - URL and PDF ingestion use hosted or Gemini services, so they are not used.
  - Disable telemetry with `SUPERMEMORY_DISABLE_TELEMETRY=1`.
  - Pointer summaries per source fit well; full transcripts do not.

## Plan draft v1 (pending round 2)

```
Android share ──HTTPS (LAN/WireGuard)──> Caddy (step-ca cert)
  HTTP Shortcuts                            ├─ /api/capture  (proxy basic auth per device)
                                            └─ UI            (oauth2-proxy → Keycloak)
                                                   │
                                          reeldex-api (FastAPI) ── Postgres+pgvector (data HDD)
                                                   │  jobs (SKIP LOCKED queue)
                                          reeldex-worker (Python)
   resolve → fetch (yt-dlp, per-platform throwaway cookies) → ffmpeg (audio, scene+interval frames)
   → ASR (reeldex-asr /asr) → OCR (RapidOCR CPU) → vision (Gemma mmproj, keyframes)
   → extract (llama.cpp, JSON-schema constrained) → link fetch (explicit links only)
   → upsert entries → render vault (Markdown) → MemorySink (supermemory pointer | none)
reeldex-asr: whisper.cpp (Vulkan | CUDA image) + sherpa-onnx diarization (CPU); Speakr-compatible /asr.
Speakr is separate and only uses reeldex-asr.
Maps (v2): PMTiles static files + Photon.
```

- **Data model**:
  - Tables:
    - `users`
    - `sources`: id UUIDv7, user_id, source_key unique per user, url, platform, status
    - `media_assets`: video/audio/frame, path, expires_at, keep
    - `transcripts`: segments, language
    - `ocr_texts`
    - `entries`: type tool|place|idea, natural_key, payload jsonb, confidence
    - `evidence`: entry ↔ source, timestamp range or frame, quote
    - `links`
    - `jobs`
    - `memory_sync`: entry/source → external id
  - `user_id` is on every table from day one.
- **Security**:
  - Downloaded content is untrusted. It enters prompts as data, and the LLM has no tools.
  - Link fetch only covers http(s) URLs found in the content. Private IP ranges are blocked (SSRF), and there are
    size and time limits.
  - There is no external AI.
- **Outbound traffic**: only the platform downloads (yt-dlp), explicit link fetches, and the weekly or monthly
  map/geocoder data refresh (manual).

### Round 2 questions (asked 2026-11-07)
Q1 host · Q2 Docker data-root · Q3 capture · Q4 Karakeep · Q5 auth/exposure · Q6 file upload · Q7 store ·
Q8 memory · Q9 language · Q10 GPU · Q11 ASR service · Q12 Speakr role · Q13 cookies · Q14 notifications ·
Q15 maps sizing · Q16 vault edits · Q17 backups · Q18 v1 types

### Round 2 answers (2026-11-07, dictated)

- **Q1**: runs on this PC, at least for now.
- **Q2**: "just fixed that". `df` still shows `/` at 100% and Docker root `/var/lib/docker`, so this is read as
  "just fix that" (= yes, move it). Confirm in round 3.
- **Q3**: the Kotlin app sounds attractive. The user challenges dropping DM bots: what does a business account cost,
  why not just re-create banned accounts, TikTok does have DMs. Alternative: a self-hosted chat tool (Rocket.Chat or
  "the self-hosted one", probably Matrix). Research is running.
- **Q4**: "Keep." Unclear whether this means keep Karakeep or answers "yes". Confirm in round 3.
- **Q5**: yes, Keycloak. A third-party Keycloak may be used for testing; long term the user's own Keycloak that is
  already in use.
- **Q6**: yes. Sharing is enough for now.
- **Q7, Q8**: yes.
- **Q9**: the product default is English; during development the output language is set to German.
- **Q10–Q14**: yes.
- **Q15**: 150–250 GB is too much. Size it down.
- **Q16–Q18**: yes.

### Round 3 answers (2026-11-07, dictated)

- **Q19 / Q2**: "just fix it, right now". Finding: the data HDD is **NTFS (ntfs-3g FUSE) on a spinning HDD**. Docker's
  containerd overlay snapshotter cannot run on it, and it is unsuitable for Postgres. Moving Docker there is not
  possible.
  - Space on `/` (918 GB btrfs): Steam steamapps 523 GB, containerd 132 GB, rest of /home ~237 GB, @ 41 GB,
    native /var/lib/ollama 26 GB (untouched since 2026-02; the docker ollama uses its own dir).
  - Docker reclaimable: ~8 GB of unused images.
  - Waiting for the user to decide what to delete.
- **Q20**: drop Karakeep (already said in round 2).
- **Q3 follow-up**: Instagram via the official API is welcome. Asked whether a VPN would make TikTok Business
  Messaging work. YouTube needs sharing. No automatic account re-creation. Matrix is probably right (Rocket.Chat is
  familiar but "probably not"). Element supports internal CAs once enabled.
- **Q21, Q22**: yes.
- **Q23**: ~50 GB OK. Better: **dynamic**, downloading detailed tiles only around actual markers.
- **Q24**: long-term Keycloak = an external Keycloak (a different one for testing).
- **Q25**: yes. Create the Forgejo repo with a GitHub push mirror, and DESIGN.md.

Consequences for the design:
- Postgres and job state live on `/` (btrfs NVMe; small).
- Bulk media (videos, frames) and map data live on the data HDD as plain files.
- Ownership on ntfs-3g is uid 0 with allow_other, so containers write there as root or with mapped permissions.
  This needs checking.

### Round 4 answers (2026-11-07)

- **Q26**: not reeldex's job. Handed to the machine admin session; reeldex touches no system space.
- **Q27**: GitHub mirror private. Not needed yet, only prepared for later.

### Round 5 (2026-11-07)

- **Q28/Q29**: v1 capture runs **over Matrix** (homeserver, Element X, reeldex bot). This replaces the Kotlin app and
  the HA push. An example Matrix server is deployed on this PC for local testing only. The spike is running (Tuwunel,
  E2EE bot, sliding sync, OIDC docs).
- Web page for search/keep in v1, **always behind oauth2-proxy**. A search app may come later.
