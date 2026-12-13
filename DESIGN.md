# reeldex: design (v1 draft, 2026-11-07)

Source of decisions: INTERVIEW.md (rounds 1–5). Brief: BRIEF.md (the note field in it is void; there is no note).

## Goal

Share a TikTok, Instagram Reel, YouTube video or video file from Android. A server on the LAN processes it
fully locally into structured, evidence-backed entries (tools/skills, places, ideas). The entries are rendered into
an Obsidian-style Markdown vault and indexed into personal memory. No external AI and no cloud fallback.

## Constraints

- Single user now. Multi-user ready: `user_id` on every table, no privilege levels, no SaaS scaling.
- Runs on a single home PC (desktop CPU, 30 GB RAM, 16 GB GPU).
  - Postgres and app state on `/` (btrfs NVMe).
  - Bulk media and maps on a separate data HDD (NTFS, plain files only).
- Reachable only over LAN or VPN, behind a TLS reverse proxy with a certificate from an internal CA.
- Auth uses established components only:
  - UI: oauth2-proxy → an external Keycloak (OIDC).
  - Capture: Matrix identity comes from the homeserver (Keycloak login there). The bot only accepts allowlisted MXIDs. No hand-written token
    checks.
- Downloaded content is untrusted. It enters LLM prompts as data only, and the LLM has no tools.
- Repo: a self-hosted Forgejo is primary. GitHub receives a push mirror only.

## Components

| Component | Tech | Notes |
|---|---|---|
| Capture (v1) | Matrix: Tuwunel homeserver (federation off, LAN/WG only, Keycloak login) + Element X + reeldex bot | Share → Element X → bot DM. The bot reacts ⏳/✅/❌ and replies with a summary and entries (replaces the HA push). A later Q&A chat runs over the same bot. Spike in dev/matrix. |
| Capture fallback | Kotlin Android share target | Shares URLs and video files. Trusts the step-ca root. Offline queue. Shows per-item status. HTTP Shortcuts is the emergency fallback. |
| reeldex-api | Python, FastAPI | Status, search, retry, keep. Small web UI, **always behind oauth2-proxy** (Keycloak). A search app may come later. |
| reeldex-worker | Python | Pipeline below. Postgres job queue (`FOR UPDATE SKIP LOCKED`). |
| reeldex-asr | FastAPI wrapper: whisper.cpp + sherpa-onnx diarization (CPU) | Speakr-compatible `POST /asr` and `GET /health`. Two images from one codebase: Vulkan (AMD) and CUDA (NVIDIA). Diarization is off by default for reels. |
| LLM / vision | existing llama.cpp (Gemma 4 26B-A4B + mmproj) | Switched to `-np 2` (2×16k) so video jobs and other local LLM users run side by side. JSON-schema-constrained output. Jobs pause in gaming mode. |
| Store | Postgres + pgvector | Embeddings bge-m3 (CPU, 1024d). |
| Vault | generated Markdown | One note per source and per entry, with wikilinks and frontmatter. A protected `## Meine Notizen` section is never overwritten. |
| MemorySink | pluggable: `supermemory` \| `none` | One pointer summary per source (`customId` = source_key, `containerTag` = reeldex). Full text stays local. |
| Notify | reeldex bot (Matrix) | Reactions ⏳/✅/❌ on the shared message; a reply on "done" (title and entries) and "failed". |
| Maps (v2) | PMTiles + Photon | Dynamic, see below. |

Speakr is a separate app. It only shares reeldex-asr, and its OIDC is never trusted.

## Pipeline

1. **resolve**: normalize the URL, derive `source_key` = platform + post ID, and dedup per user.
2. **fetch**: yt-dlp, with cookies.txt per throwaway account (Instagram needs them; TikTok and YouTube only if
   required). Cookies sit in a secrets dir, mode 600, mounted read-only. An expired cookie fails visibly and sends
   a notification. No automatic logins and no account creation.
3. **media**: ffmpeg extracts the audio, plus frames from scene detection and a fixed interval.
4. **asr**: reeldex-asr returns segments with timestamps and the detected language.
5. **ocr**: RapidOCR (ONNX, CPU) on the frames.
6. **vision**: Gemma mmproj on keyframes.
7. **extract**: LLM with a JSON schema. It produces typed entries, each with evidence (timestamp range, frame,
   quote) and a confidence. Entries are written in the configured `output_language` (product default `en`, dev
   setting `de`). Quotes and titles stay in the original language.
8. **links**: fetch only the http(s) links named in the content, with SSRF protection (private ranges blocked),
   size and time limits, and no JS.
9. **upsert**: entries keyed on (user, type, natural_key), with evidence appended per source.
10. **render**: write vault notes.
11. **memory**: write through the MemorySink.
12. **notify**: bot reaction and reply in the Matrix DM.

## Data model (sketch)

- `users(id)`
- `sources(id uuidv7, user_id, source_key, url, platform, title, author, caption, status, created_at)`
  with unique (user_id, source_key)
- `media_assets(id, source_id, kind video|audio|frame, path, expires_at, keep bool)`
- `transcripts(source_id, language, segments jsonb)`
- `ocr_texts(source_id, frame_id, text)`
- `entries(id, user_id, type tool|place|idea, natural_key, payload jsonb, confidence, embedding vector(1024))`
  with unique (user_id, type, natural_key)
- `evidence(entry_id, source_id, t_start, t_end, frame_id, quote)`
- `links(source_id, url, status, fetched_text)`
- `jobs(id, source_id, stage, state, attempts, last_error, run_after)`
- `memory_sync(object_kind, object_id, sink, external_id, synced_hash)`
- `entries.status` (one field, no checklist): `new` (default), `to_evaluate`, `done` (tried,
  visited or cooked, by entry type), `dropped`. The owner sets it with one tap on the entry page.
  The pipeline never writes it, so a reprocess keeps it, and an entry with a status other than
  `new` is not deleted when a re-run no longer extracts it. On a merge the kept entry's status
  wins; only a kept `new` takes the first merged status that is not `new`. The entries list
  filters by it, Ask uses it ("tools I did not evaluate yet"), and the vault note and the export
  show it.
- Places (v1): name, address text, country. Coordinates arrive in v2.

## Retention

- Video: 90 days unless `keep` is set. The worker's idle sweep (`retention.py`) deletes the file and stamps `media_assets.deleted_at`; it skips a source with a queued or running job.
- Existing videos got a 14-day grace period when the sweep was added (migration 0039).
- Frames, transcripts, OCR text and entries: kept forever.

## Backups

- Nightly to the backup SSD: Postgres dump, vault, transcripts and frames.
- Not backed up: videos and map data (both can be re-downloaded).

## Maps (v2): dynamic

- Base: a world PMTiles extract at about z8 (under 1 GB).
- When a place gets coordinates, `pmtiles extract --bbox` pulls detailed tiles (z15) around the marker over HTTP
  range requests and keeps them in a local tile cache.
- Outbound: the bbox is visible to the tile source. Optionally route it through a self-hosted mirror later.
- Geocoding: Photon with the countries that actually occur (Europe and Brazil first), downloaded on demand when a
  new country appears.
- Target: tens of GB, not 150+ GB.

## Channels beyond v1

- Instagram official Messaging API (professional bot account, Standard Access, own account as tester). It needs a
  public webhook, so it needs a relay. That is a separate decision.
- TikTok Business Messaging: not available to EEA business accounts. A VPN does not change the account's region.

## Outbound traffic (complete list)

- Platform downloads (yt-dlp).
- Explicitly named links.
- Map tile extracts around markers (v2).
- Photon country dumps (v2, manual or on demand).
- No AI/cloud APIs, and no telemetry: `SUPERMEMORY_DISABLE_TELEMETRY=1`, and update checks off where they exist.

## Open before implementation

- Disk: the system admin freed `/` (~39 GB, shared with /home). Keep model/media downloads modest; bulk media goes to the data HDD.
- The exact Speakr `/asr` response schema (read the connector source).
- A test that posting the same `customId` to supermemory updates instead of duplicating.
- Whether Element X on Android trusts the step-ca root (test on the phone first).
- Tuwunel OIDC with Keycloak for Element X login (docs read, untested); `max_request_size` for large video uploads.
- Bot: MXID allowlist (spike bot has none yet).
- GitHub mirror: private, prepared but not activated yet (round 4).
