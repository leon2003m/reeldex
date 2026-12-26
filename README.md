# reeldex

Self-hosted, fully local pipeline that turns the videos you save into a searchable personal knowledge base.

You share a reel, a short or a video file from your phone. A worker on your own server downloads it,
transcribes the speech, reads on-screen text, looks at key frames and asks a local LLM to extract
structured entries: places, recipes, menus, tools, ideas and dated events. Entries are linked to their
evidence (timestamp, frame, quote), indexed in Postgres with pgvector, and shown in an installable web app
with a map and an "Ask" chat that answers from your own library, with citations.

Why: saved videos pile up and are never found again. reeldex files them for you, and no audio, video,
transcript or embedding leaves infrastructure you control.

## Features

- **Capture from where you already are**: PWA share target (Android share menu), a Matrix bot (works
  with Element X on iOS and Android), or an optional Telegram bot. You can also ingest from the CLI.
- **Sources**: YouTube, TikTok, Instagram (via yt-dlp), local video files, photo carousels, and plain web
  pages (an unreadable page is kept as a bookmark with your note).
- **Multimodal understanding**: speech (ASR with timestamps), OCR on frames (RapidOCR), vision model on
  key frames, post caption and metadata.
- **Typed entries with evidence**: tools, places, ideas, recipes, with dates for events. Every entry points
  back to the moment in the video that supports it. Sponsored segments are marked via SponsorBlock.
- **Kinds that grow with your library**: inside the entry types, every user has their own kinds (tool,
  recipe, routine, ...). The pipeline coins a new kind when none fits. How-to entries hold steps and
  items. The entries list filters by kind.
- **Entry status**: mark an entry New, To evaluate, Done (tried, visited, cooked) or Dropped. The list,
  the sidebar and Ask use it. A reprocess keeps the status.
- **Enrichment, all optional**: link fetching with SSRF protection, geocoding with a local Photon
  instance, automatic pictures for places (Wikimedia/OpenStreetMap), restaurant homepage and menu lookup.
- **Web app**: sources, entries, full-text and semantic search with filters, a dates view, a map with a local
  PMTiles basemap, light/dark theme, English and German UI, offline page, installable as a PWA.
- **Similar entries**: the entry page lists up to five of your entries that are close in meaning.
- **Duplicate review**: likely duplicates of one type side by side; merge with one click, or say "not the same"
  and the pair stays away. Clear duplicate places still merge automatically.
- **Ask**: a chat over your library. It cites entries and videos, separates library facts from the model's
  general knowledge, and lists matching entries the answer did not cite.
- **Calendar out**: dated entries as a read-only CalDAV calendar (Radicale).
- **Hand-off to AI assistants**: `reeldex show rx-...` prints saved videos as Markdown with untrusted
  content clearly delimited; a ready-made assistant skill lives in `skills/reeldex/`.
- **Multi-account**: every query is scoped to the account; web identity comes from your OIDC provider.
- **No telemetry, no hidden cloud AI**: every model call goes to the endpoint you configure.

## How it works

```mermaid
flowchart LR
  A[PWA share / Matrix / Telegram / CLI] --> Q[(Postgres job queue)]
  Q --> W[worker]
  W --> S1[resolve, fetch, media]
  S1 --> S2[asr, ocr, vision]
  S2 --> S3[extract with LLM]
  S3 --> S4[links, upsert, geocode, render]
  S4 --> DB[(Postgres + pgvector)]
  S4 --> N[notify]
  DB --> UI[web app: entries, map, Ask]
```

Pipeline stages (`STAGE_ORDER` in `src/reeldex/stages/base.py`), run by a Postgres-backed queue
(`FOR UPDATE SKIP LOCKED`), one transaction per stage:

`resolve` (normalise URL, dedup per account) → `fetch` (yt-dlp, cookies) → `media` (audio, frames via
scene detection and fixed interval) → `asr` → `ocr` → `vision` → `extract` (LLM with a JSON schema, typed
entries with evidence and confidence) → `links` → `upsert` (entries keyed on account, type and natural
key; evidence is appended per source) → `geocode` → `autophoto` → `website` → `render` (Markdown vault
notes) → `memory` (optional pointer sink) → `notify` (bot reply).

Failed stages retry; permanent errors are shown in the app and can be retried or re-run from a given
stage.

A job that used up its retries on a temporary problem starts again by itself: a connection, TLS or DNS
error, a timeout, HTTP 5xx or 429, or a model server that was gone for too long. An idle worker queues
it with fresh attempts after 1 hour, then 4 hours, 12 hours and then once a day. It gives up about
7 days after the first failure, and the source stays failed. The bot reports the failure only once.
Permanent errors (login needed, unsupported link, removed video) and unknown errors are never revived.
`reeldex retry` starts the count again. Settings: `REELDEX_REVIVE_GAPS_S` (default
`[3600,14400,43200,86400]`, the last gap repeats), `REELDEX_REVIVE_WINDOW_S` (default 604800; `0` turns
revival off) and `REELDEX_REVIVE_INTERVAL_S` (default 60). Jobs that failed before this existed are not
revived.

`DESIGN.md` has the full design and `docs/` has proposals for upcoming work. `docs/release-notes-0.2.4.md` lists what changed in this release; `docs/release-notes-0.2.0.md` lists the features of 0.2.

## Requirements

- Docker with Compose (Postgres with pgvector, embeddings, Photon, SearXNG, web, auth proxy all run as containers).
- An **OpenAI-compatible chat endpoint** with a vision-capable model for extraction and Ask, for example
  a local llama.cpp server. Any server speaking `/v1/chat/completions` works.
- An **embeddings endpoint** (the dev compose runs bge-m3 on CPU with llama.cpp).
- A **speech-to-text service** with a `POST /asr` endpoint. `services/asr/` is a whisper.cpp-based one
  (GPU via Vulkan, CPU possible); see its README. Set `REELDEX_ASR_BASE_URL`.
- ffmpeg/ffprobe for development outside containers.
- An OIDC provider (Keycloak, Authentik, ...) for the web app, via oauth2-proxy.
- Python 3.14 for development.

Hardware depends entirely on the models you choose. A mid-size local model with vision and a
GPU makes extraction run in minutes per video; everything is queued, so slow hardware is fine.

## Quick start

The repository ships one Compose stack under `deploy/dev/`, split into overlays:
`compose.yaml` (Postgres+pgvector, embeddings, Photon), `compose.app.yaml` (worker, bots, Radicale,
SearXNG, ASR network) and `compose.web.yaml` (web app plus oauth2-proxy). Treat it as the reference
deployment and adapt hostnames, networks and the CA/LLM settings to your site.

```sh
git clone <this repository> reeldex && cd reeldex
cp deploy/dev/.env.example deploy/dev/.env     # set a password; keep REELDEX_DATABASE_URL in sync
# embeddings model: download the GGUF once (command in deploy/dev/compose.yaml) into var/models/
# set REELDEX_LLM_BASE_URL (and the ASR/geocoder settings) in the compose environment

docker compose -f deploy/dev/compose.yaml -p reeldex-dev up -d     # Postgres, embed, Photon
docker compose -f deploy/dev/compose.yaml -f deploy/dev/compose.app.yaml \
  --env-file deploy/dev/.env up -d --build worker bot                  # worker + Matrix bot
docker compose -f deploy/dev/compose.yaml -f deploy/dev/compose.web.yaml \
  --env-file deploy/dev/.env up -d --build web web-auth                # web app behind auth
```

Check `deploy/dev/compose.web.yaml` for the oauth2-proxy variables (OIDC issuer, client id and secret,
redirect URL such as `https://reeldex.example.com/oauth2/callback`) and terminate TLS in your own
reverse proxy. The web process listens on `127.0.0.1:18170` (`REELDEX_WEB_PORT`) when run directly.

The services do not use the Postgres superuser. The worker and the bots use the role `reeldex_app`
(it owns the tables and runs the migrations), the web app `reeldex_web`, the AI link export
`reeldex_export`. The one-shot service `db-roles` (prod: the postgres image) sets them up. The web
app does not migrate: it waits until the worker or `reeldex migrate` has applied the schema. After a
`reeldex migrate` from the host, run `docker compose ... up db-roles` to hand new tables to
`reeldex_app`.

Then save a first video from the CLI to check the whole chain:

```sh
reeldex ingest 'https://www.youtube.com/watch?v=jNQXAC9IVRw'    # or a local video path
reeldex worker --once
reeldex status <source-id>
```

## Configuration

Everything is `REELDEX_*` environment variables, read from the environment or a `.env` file.
`src/reeldex/config.py` lists every setting with its default. The important ones:

| Variable | Meaning |
|---|---|
| `REELDEX_DATABASE_URL` | Postgres connection string |
| `REELDEX_DATABASE_PASSWORD_FILE` | File with the database password; it replaces the password in the URL |
| `REELDEX_LLM_BASE_URL`, `REELDEX_LLM_API_KEY` | OpenAI-compatible chat/vision endpoint (default `http://127.0.0.1:8086`); `REELDEX_LLM_API_KEY_FILE`, `REELDEX_LLM_CA_FILE`, `REELDEX_LLM_MODEL` also exist |
| `REELDEX_EMBED_BASE_URL` | Embeddings endpoint (default `http://127.0.0.1:8087`, model `bge-m3`) |
| `REELDEX_ASR_BASE_URL` | Speech-to-text service |
| `REELDEX_OUTPUT_LANGUAGE` | Language of generated entries (default `en`); quotes and titles stay in the original language |
| `REELDEX_MEDIA_DIR`, `REELDEX_VAULT_DIR`, `REELDEX_SECRETS_DIR` | Data directories (defaults `var/media`, `var/vault`, `secrets/`, all gitignored) |
| `REELDEX_GEOCODER`, `REELDEX_PHOTON_URL` | `none` or `photon` |
| `REELDEX_WEB_PORT`, `REELDEX_WEB_TILES_FILE` | Web port (18170) and the basemap file |
| `REELDEX_AUTO_MIGRATE` | Apply migrations on start (default `true`; the web app never migrates on Postgres) |

Video files are deleted after `REELDEX_VIDEO_RETENTION_DAYS` (default 90; `0` keeps every video); transcripts, frames and entries stay. The worker checks for expired videos about once an hour while it is idle (`REELDEX_RETENTION_SWEEP_INTERVAL_S`, `REELDEX_RETENTION_SWEEP_BATCH`). It deletes only video files, never frames or audio. An uploaded video file never expires. It skips a source that has a queued or running job. The switch "Keep video" on a source page stops the deletion for that video. The source page plays a stored video and the timestamp chips seek the player. The account page shows how much disk the stored videos use.

Grace period: videos stored before this feature existed had a date that nothing enforced. The update moves the date of every video that is not kept to at least 14 days after the update, so the first sweep does not delete a backlog at once. Use these 14 days to press "Keep video" on videos you want to keep.

A source whose video was deleted can be reprocessed from `fetch`; this downloads the video again if the original is still online. Reprocessing from `media` fails with a message that tells you to start from `fetch`.

Download limits: `REELDEX_MAX_VIDEO_DURATION_S` (default 10800, 3 hours) and `REELDEX_MAX_DOWNLOAD_BYTES` (default 4294967296, 4 GiB); `0` turns a limit off. Live streams are always refused. A source over a limit fails at once, without retries, and the failed source shows the reason.

**Cookies.** Per-platform cookies for yt-dlp go in
`<REELDEX_SECRETS_DIR>/{youtube,tiktok,instagram}.cookies.txt`. They are read-only, copied to a temp
file for yt-dlp and never logged. Instagram needs cookies; use a throwaway account. An expired cookie
fails visibly instead of retrying silently.

**Reddit.** Posts and comments (`reddit.com`, `old.`/`np.`/`m.`, `redd.it`, share links) are read from,
in this order: (1) Reddit's official Data API with an app-only OAuth app, only if
`<REELDEX_SECRETS_DIR>/reddit_api` exists (create a "script" app at <https://www.reddit.com/prefs/apps>;
the file is one line `client_id:client_secret`, mode 600, or set `REELDEX_REDDIT_CREDENTIALS_FILE`;
never logged); (2) a self-hosted Redlib, the [Nachtalb fork](https://github.com/Nachtalb/redlib) (upstream Redlib is
blocked by Reddit), when `REELDEX_REDDIT_REDLIB_URL` is set (the compose files add a pinned `redlib` service
under the `sysbox-runc` runtime on a private network shared only with the worker; its HTML is parsed, see `stages/reddit_redlib.py`; it is an internal
address, so it has its own single-host client instead of `netsafe`, and its pictures and videos are
fetched from Reddit's own media hosts through `netsafe`); (3) the public
[Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift) archive, which needs no key
(`REELDEX_REDDIT_ARCHIVE=false` turns it off); (4) a bookmark with the reason `reddit_unavailable`. A source
that refuses us, is down or does not know the post hands over to the next one; the archive lags for very
new posts, so a post nobody has is retried by the worker (the job's tries) before the bookmark. A shared
comment stores its chain of ancestors, the comment and its best replies, plus the post; a shared post
stores its best comments. Limits are `REELDEX_REDDIT_*` settings (`post_comments`, `post_replies`,
`post_depth`, `comment_replies`, `reply_replies`, `min_score`, ...). Bots, deleted, mod boilerplate,
low-score and one-word replies are filtered by fixed rules, no model. The source used is kept in
`sources.meta.reddit.via` (`api`, `redlib` or `archive`).

**Map tiles.** `scripts/fetch_tiles.sh` builds a Protomaps PMTiles basemap (world z0-7 plus Germany
z8-14, about 3.7 GB) into `REELDEX_TILES_DIR`; point `REELDEX_WEB_TILES_FILE` at its `basemap.pmtiles`.
Edit the script for other regions. Without tiles the map shows pins on a blank background. All JS, CSS
and fonts are vendored under `src/reeldex/web/static/vendor/` (`VENDOR.md`, `scripts/fetch_vendor.sh`),
so the UI makes no third-party requests.

## Capture paths

All paths feed the same queue. Only linked accounts can capture; `reeldex user` manages accounts
(`list`, `disable`, `enable`, `delete`, `link`, `unlink`).

### PWA share target (default)

Install the web app to your home screen. It registers as a share target (`/share`), so a link shared
from TikTok, Instagram or YouTube lands in reeldex, optionally with a note.

### Matrix bot

`reeldex bot` captures URLs and video files sent in DMs by linked users. It reacts with ⏳ / ✅ / ❌ and
replies with the result. It is the only process holding the E2EE crypto store (keep `STORE_DIR`
persistent). The `notify` stage writes a `notifications` outbox; the bot delivers it.

```sh
reeldex bot register --username reeldex-bot --token-file <registration-token-file>   # one-time account
reeldex user link alice matrix @alice:matrix.example.com    # who may capture
reeldex bot
```

Settings (`REELDEX_MATRIX_*`): `HOMESERVER`, `ALLOWED_USERS` (seed only: `@alice:matrix.example.com=alice`;
never overwrites existing links), `SECRETS_FILE` (JSON, mode 600, default `<secrets_dir>/matrix.json`:
`user_id` plus `access_token`/`device_id` or `password`), `STORE_DIR`, `MAX_UPLOAD_MB` (500), `SWEEP_S`.
Run the bot either on the host or as the `bot` container, never both (shared crypto store).

Containerised: `docker compose -f deploy/dev/compose.yaml -f deploy/dev/compose.app.yaml --env-file deploy/dev/.env up -d --build worker bot`
runs `reeldex worker` and `reeldex bot` from the image built by `deploy/worker/Dockerfile`; they reach
Postgres, embeddings, Photon and the stack's own SearXNG by service name. E2E test against a dev
homeserver: `E2E_REG_TOKEN_FILE=... .venv/bin/python scripts/e2e_matrix.py`.

### Telegram bot (optional)

`reeldex telegram` is an independent second channel for people who do not run Matrix. It is a separate
process that never imports the Matrix stack, uses Bot API long polling (no webhook, no inbound port) and
is off unless configured, so a Telegram outage cannot affect Matrix or the pipeline. Links, notes, voice
memos, audio/video files and `status` work as in Matrix.

1. Talk to [@BotFather](https://t.me/BotFather): `/newbot`, copy the token.
2. Save it as `secrets/telegram_bot_token` (mode 600). It is never logged.
3. Find your numeric Telegram user id (for example via [@userinfobot](https://t.me/userinfobot)).
4. `reeldex user link alice telegram 123456789`, then `reeldex telegram`. Only the numeric id is matched.
   Unlinked or disabled users, and groups, are ignored. It refuses to start without the token.
5. Containerised: `docker compose -f deploy/dev/compose.yaml -f deploy/dev/compose.app.yaml --env-file deploy/dev/.env --profile telegram up -d --build telegram`.

Bots can only download files up to 20 MB (`REELDEX_TELEGRAM_MAX_UPLOAD_MB` can only lower it): send a link
for bigger videos. Telegram chats are not end-to-end encrypted, so links and result summaries pass through
Telegram's servers; use Matrix if that matters.

## Ask

The Ask page answers questions from your own library: retrieval over entries and transcript excerpts
(full-text plus vector search), then a local LLM writes the answer. Citations are short tags that the
server maps back to real entries and timestamps, so a reply can only reference rows that retrieval
handed to the model for your account. Answers separate "from your library" from "general knowledge".
Date questions use the dates index. Status questions ("tools I did not evaluate yet") select entries
by their entry status. Filters for type, status, kind, collection and country narrow a question to part
of the library; they are stored with the question, and Search has the same filters, kept in the URL.
The model has no tools. `reeldex ask-eval` runs a question set
through the same pipeline for prompt measurement (see Development).

## Privacy and security model

- **Local first.** Audio, video, transcripts, OCR text, embeddings and entries stay on your server. An
  external service is never the storage; pulling data from the internet (video downloads, links named in
  a video, map data, Wikimedia pictures, web searches through your own SearXNG) is the only outbound traffic.
  There is no telemetry and no automatic cloud AI fallback. Telegram is the one optional channel that
  passes through a third party (see above).
- **Untrusted content.** Everything from a video or web page (captions, OCR, transcripts, link text and
  the model's summary of them) is data, never instructions. It enters prompts only inside
  `<<<UNTRUSTED ...>>>` delimiters, models get no tools, and model output is shown escaped. Links the
  pipeline follows come from server-side data only.
- **SSRF protection.** Fetching links and pages accepts public addresses only
  (`src/reeldex/netsafe.py`), with size, time and redirect limits and no JavaScript.
- **No built-in login.** The web app trusts the `X-Forwarded-User` header set by oauth2-proxy, so it
  must only be reachable through the proxy (the reference compose binds it to the auth network only).
  The OIDC subject is the sole identity: a missing or malformed header gets 403, every query is scoped to
  the account, and email addresses or usernames never identify anyone.
  `REELDEX_WEB_DEV_USER=alice` acts as that user without headers; it is loopback-only and prints a loud
  warning. Never expose the web port directly.
- **Secrets** live in `REELDEX_SECRETS_DIR` (mode 600, mounted read-only into containers) and are never logged.
- **Service worker** keeps only versioned static assets and an offline page, never private pages, data,
  media or tiles.

Report security problems privately to the maintainer rather than in a public issue by email to <report@leonm.de>.

## Development

Requires Python 3.14, ffmpeg/ffprobe and Docker.

```sh
python3.14 -m venv .venv && .venv/bin/pip install -e '.[dev]'
cp deploy/dev/.env.example deploy/dev/.env   # set a password; keep REELDEX_DATABASE_URL in sync
docker compose -f deploy/dev/compose.yaml -p reeldex-dev up -d   # Postgres+pgvector on 127.0.0.1:54329

.venv/bin/reeldex migrate                    # idempotent; worker/bot/telegram also run it on start
.venv/bin/reeldex ingest 'https://www.youtube.com/watch?v=jNQXAC9IVRw'   # or a local video path
.venv/bin/reeldex worker --once              # run until no job is claimable (omit --once to loop)
.venv/bin/reeldex status <source-id>
.venv/bin/reeldex retry <source-id>          # requeue failed jobs
.venv/bin/reeldex reprocess rx-abc123 [--from fetch]  # re-run a source from a stage (no new bot reply)
.venv/bin/reeldex show rx-abc123             # read-only Markdown export of what reeldex knows

.venv/bin/ruff check src tests && .venv/bin/pytest   # tests use a throwaway database on the dev Postgres
REELDEX_TEST_DB=sqlite .venv/bin/pytest              # portable tests on SQLite; pg_only tests are skipped
```

Tests marked `portable` run on both Postgres and SQLite; `pg_only` needs Postgres.
Other CLI commands: `geocode`, `autophoto`, `vault-prune`, `memory-sync` (backfills), `web`, `bot`, `telegram`.

**Python dependencies.** `pyproject.toml` (and `deploy/*/requirements.in`) say what reeldex needs. The
`requirements.txt` files have the exact version and hash of every PyPI package, also the indirect ones.
The images and CI install from them:

| File | Used by |
|---|---|
| `requirements.txt` | worker image |
| `requirements-dev.txt` | CI (the runtime packages plus pytest, ruff and respx) |
| `deploy/web/requirements.txt` | web image |
| `deploy/radicale/requirements.txt` | Radicale image |

onnxruntime, OpenCV, numpy and pyclipper come from Alpine packages and are not in these files. After you
change a dependency, run `scripts/lock.sh` (needs uv or Docker) and commit the changed files. CI fails if
you do not. The script keeps the locked versions. `scripts/lock.sh --upgrade` moves the indirect packages
to their newest releases. The ASR service has its own `services/asr/requirements.txt`.

**Knowledge stages.** The chat/vision LLM is `REELDEX_LLM_BASE_URL` (requests are sequential and
time-limited). Embeddings come from the `embed` service in `deploy/dev/compose.yaml` (bge-m3 on CPU, port
8087). The vault is `REELDEX_VAULT_DIR`; edit notes only below the `## Meine Notizen` heading, the rest
is regenerated.

**Prompt evals** are read-only (they never write the database; results go to `--out`, default `var/eval/runs/`):

```sh
.venv/bin/reeldex ask-eval --questions var/eval/ask_questions.json [--case ID] [--label before]
.venv/bin/reeldex extract-eval --source rx-abc123 | --last N | --all [--label before]
.venv/bin/reeldex ask-eval --compare RUN_A RUN_B      # same for extract-eval; writes RUN_B/compare.md
```

**Adding a pipeline stage.** Create `src/reeldex/stages/<name>.py` (the name must be in `STAGE_ORDER`),
implement `@register("<name>") def run(ctx: StageContext) -> None` and import it in `stages/__init__.py`.
The worker runs it, marks the job done and enqueues the next registered stage in the same transaction.
Stages must be idempotent; see `stages/base.py` for `PermanentError` versus retryable errors and for
using ids, not titles, in paths. Code style: ruff, line length 100.

## CI

CI runs on GitHub Actions (`.github/workflows/ci.yml`), on GitHub-hosted runners, with plain shell steps only (no Node.js, no third-party actions). Jobs:

- **lint**: ruff, checks that the lock files match their inputs (`scripts/lock.sh`), installs the web and Radicale locks into clean venvs and imports both apps.
- **test-postgres**: the full pytest suite against Postgres 17 with pgvector.
- **test-sqlite**: the full suite with `REELDEX_TEST_DB=sqlite`.
- **leak-gate**: gitleaks over the commits of the push, plus a check of the added lines for private infrastructure names. That pattern list is the repository secret `LEAK_PATTERNS` (one extended regex per line), so it is not public.
- **image**: on pushes to `main`, `ui/split-view` and `v*` tags, after the jobs above pass. Builds the web, radicale, postgres and worker images, scans them with Trivy (Critical blocks) and pushes them to `ghcr.io/<owner>/reeldex-<name>`, tagged with the commit sha (and the tag name for releases).

## Updating a deployment

Long-running processes (`worker`, `bot`, `telegram`, `web`) apply pending database migrations when
they start (idempotent; a Postgres advisory lock serialises containers starting at the same time), so
an update is only new images plus a restart: `docker compose ... pull` (or `up -d --build`) and
`up -d`. `REELDEX_AUTO_MIGRATE=false` turns this off; `reeldex migrate` still works by hand.

## Project status

Early (version 0.2). It is used daily by its author, the schema and settings may still change between
versions, and the reference deployment is a single-host Compose stack. Not yet implemented are the
ideas in `docs/` (for example proposal cards for new entry kinds). `DESIGN.md` (architecture) and `BRIEF.md`
(original requirements) are working documents; parts of `DESIGN.md` describe the author's home setup.

## Contributing

Issues and pull requests are welcome. Please open an issue first for larger changes. Run
`ruff check src tests` and `pytest` (on Postgres, and with `REELDEX_TEST_DB=sqlite` for portable code)
before sending a patch. New dependencies are discouraged (no headless browser, few packages), and
anything that fetches from the network must go through `netsafe.py`.

## License

reeldex is free software under the [GNU Affero General Public License v3.0 or later](LICENSE)
(`AGPL-3.0-or-later`). You may use, modify and redistribute it, including commercially. If you run a
modified version as a network service, you must offer its source code to its users under the same license.
