# reeldex production stack

`compose.yaml` runs reeldex from pre-built images (no `build:`). Images are built by the Forgejo
workflow `.forgejo/workflows/image.yml` (push to `main` / `ui/split-view`, tags `v*`, manual run).
The job pushes `reeldex-web`, `reeldex-worker`, `reeldex-radicale` and `reeldex-postgres` to the Forgejo registry (org
`apps`) and prints each pushed `image:tag@sha256:...` in the job log and summary. Hosts pull them
through Harbor as `${REGISTRY}/forgejo/apps/reeldex-<name>@<digest>`.

```
cp .env.example .env && chmod 600 .env     # fill in, digests from the CI job summary
docker compose --env-file .env up -d       # core
docker compose --env-file .env --profile bot --profile radicale up -d
```

## Services

| Service | Required | Image | mem_limit |
|---|---|---|---|
| postgres (pgvector) | yes | own image `reeldex-postgres` (Forgejo registry) | 1g |
| embed (bge-m3, llama.cpp CPU) | yes | upstream via `ghcr` proxy | 2g |
| photon (geocoder) | yes | upstream via `dockerhub` proxy | 1536m (java -Xmx1g) |
| searxng | yes | upstream via `dockerhub` proxy | 256m |
| worker | yes | reeldex-worker | 1536m (+ /tmp tmpfs 512m counts against it) |
| web | yes | reeldex-web | 512m |
| web-auth (oauth2-proxy) | yes | upstream via `quay` proxy | 128m |
| redlib (Nachtalb fork, Reddit reader) | yes | upstream via `ghcr` proxy; non-root 65532, common hardening | 128m |
| ai-link (nginx secure_link) | yes | `nginxinc/nginx-unprivileged:1.29-alpine` (mirror it via the `dockerhub` proxy, pin the digest) | 128m |
| ai-export (read-only listener) | yes | reeldex-web | 256m |
| bot (Matrix, outgoing only) | profile `bot` | reeldex-worker | 384m |
| radicale (CalDAV) | profile `radicale` | reeldex-radicale | 128m |

Memory estimate, core stack: 1g + 2g + 1.5g + 0.25g + 1.5g + 0.5g + 0.125g = about 6.9 GiB limits (not
all at the limit at once); with all profiles about 7.7 GiB. Limits are the ceiling per container, not
reservations. Embedding and Photon are the big ones; the bge-m3 q8 model needs about 0.7 GiB plus
context buffers (`-c 8192`), so 2g is tight for long inputs.

## Trust boundary (unchanged from dev)

The app trusts the header `X-Forwarded-User`, set by oauth2-proxy after the OIDC login, and does no
source-IP check. Therefore:

- `web` is on two networks: `default` (to reach postgres, embed, photon, the LLM) and `auth`
  (`internal: true`, only `web` and `web-auth`). It binds ONLY on its alias `web-internal`
  (`--host web-internal`), so nothing on `default` can reach the port. It publishes no port.
- `web-auth` is on `auth` and on the external Traefik network `${TRAEFIK_NETWORK}`. It is the only
  service on that network. No service publishes a host port.
- Do not attach `web` to the Traefik network, do not add a second route to the web port.
- `--trusted-proxy-ip=${REELDEX_TRUSTED_PROXY_CIDR}` lets oauth2-proxy believe X-Forwarded-For/Host/Proto
  from Traefik only; set it to the Traefik source range on that network.
- Traefik routes the public host to `reeldex-web-auth:4180` (alias on the Traefik network).
- Optional radicale joins `${CALENDAR_EDGE_NETWORK}` (shared only with Traefik) and has no reeldex
  secrets, no database.

## AI link (expiring read-only links for a public AI)

The "Copy AI link" buttons give a public AI (ChatGPT, Claude.ai, ...) read-only access to the
selected videos. reeldex only signs (`web`, `reeldex ai-link`); `ai-link` (nginx `secure_link`,
`deploy/ai-link/nginx.conf`) verifies signature and expiry (403 / 410); `ai-export` serves the
export and trusts nginx. They share only the `internal: true` network `ai`; `ai-export` binds only
its alias `ai-export-internal`. No published ports.

1. Mirror the nginx image and pin its digest in `compose.yaml`.
2. Create the secret: `reeldex ai-link-secret` (add `--force` to rotate; it prints only the path).
   Run it with `REELDEX_AI_LINK_SECRET_FILE=${REELDEX_ROOT}/secrets/app/ai_link/ai_link_secret.conf`.
   The file is read by `web` (signs) and `ai-link` (verifies), both run as uid 1000: owner 1000,
   mode 600. Without the file the buttons are hidden. Restart `web` and `ai-link`
   after a rotation (old links stop working).
3. Infra: Traefik routes `/api/retrieve/` on the public host to `reeldex-ai-link:8080` (alias on the Traefik
   network), with higher priority than the web-auth route. `/api/retrieve/` must NOT go through oauth2-proxy:
   the signed link is the authorization.
4. `REELDEX_PUBLIC_URL` (or `REELDEX_AI_LINK_BASE_URL`) is the origin in the links;
   `REELDEX_AI_LINK_TTL_S` (default 900) is how long a link works.

## Host layout (bind mounts under `${REELDEX_ROOT}`, default `/opt/docker/reeldex`)

All state uses bind mounts (no named volumes). Create directories before first start, owner 1000:1000
unless noted (the app containers run as 1000).

Read-write state, `var/<name>`:

| Path | Used by | Dev equivalent | Notes |
|---|---|---|---|
| `var/pgdata` | postgres | docker volume `pgdata` | owner 999, mode 700; migrate with pg_dump/restore, not a file copy across versions |
| `var/media` | worker, bot (rw), web (ro) | `var/media` | |
| `var/vault` | worker, bot | `var/vault` | |
| `var/entry-images` | worker, web | `var/entry-images` | |
| `var/avatars` | web | `var/avatars` | |
| `var/calendar/collections` | worker (rw), radicale | `var/calendar/collections` | |
| `var/calendar/users` | web, worker (rw), radicale (ro) | `var/calendar/users` | logins file |
| `var/matrix-store` | bot | `var/matrix-store` | only ONE bot may use it |
| `var/logs` | all app services | `var/logs` | |

External read-mostly data, `data/<name>`:

| Path | Content |
|---|---|
| `data/tiles/basemap.pmtiles` | basemap tiles (web, ro) |
| `data/photon/photon-0.7.2.jar` and `data/photon/de/` | Photon jar and Germany dump (the index dir is mounted rw: Photon writes to it) |
| `data/models/bge-m3-q8_0.gguf` | embedding model (embed, ro) |
| `data/searxng/settings.yml` | copy of `deploy/searxng/settings.yml` (ro) |

Migration from dev: stop dev, copy `var/*` with `rsync -a` (keep uid 1000), restore Postgres with
`pg_dump | psql` into the new instance, copy tiles, Photon dump and model.

## Secrets (files under `${REELDEX_ROOT}/secrets`)

| File | Used by | Owner/mode |
|---|---|---|
| `postgres_password` | postgres (`POSTGRES_PASSWORD_FILE`, compose secret) | 999, 400/600 |
| `web_oidc_client_secret` | web-auth (`--client-secret-file`) | 1000, 400/600 |
| `web_oidc_cookie_secret` | web-auth (`--cookie-secret-file`), 32 random bytes base64url | 1000, 400/600 |
| `app/llm/llm_api_key` | worker/bot (via `app/` mount) and web (mount of `app/llm`) | 1000 |
| `app/matrix.json` | bot | 1000 |
| `app/reddit_api` | worker (Reddit app, one line `client_id:client_secret`, optional) | 1000, 600 |
| `app/<platform>.cookies.txt` | worker (yt-dlp cookies, optional) | 1000 |
| `ca/<STACK_LLM_CA_NAME>` | internal root CA PEM (public certificate) for the LLM endpoint | 1000 |

Compose secrets are plain bind mounts of the host file, so owner and mode on the host are what the
container sees (hence owner 999 for the Postgres password). The LLM key sits in its own directory
because `token-rotate` replaces the file (new inode); a single-file mount would keep the old key.

| `pg_app_password` | postgres, worker, bot | 1000:999, 440 |
| `pg_web_password` | postgres, web | 1000:999, 440 |
| `pg_export_password` | postgres, ai-export | 1000:999, 440 |

Only `SEARXNG_SECRET` must be in `.env`. Keep `.env` mode 600.

## Database roles

No service uses the Postgres superuser. The postgres image makes the roles at each start, before it
accepts connections.

| Role | Used by | Rights |
|---|---|---|
| `POSTGRES_USER` | the administrator only | superuser |
| `reeldex_app` | worker, bot, telegram, migrations | owns the tables |
| `reeldex_web` | web | reads and writes rows; cannot change the schema |
| `reeldex_export` | ai-export | reads the tables of the export only |

The image also installs and updates the `vector` extension.

The web app does not migrate. If the schema is older than the web app, the web app logs
`database schema is older than this code` and waits. It does not listen until the worker has applied
the migrations. Its health check fails during that time.

### Roll out on a running stack

1. Make a backup:
   `docker compose --env-file .env exec postgres sh -c 'pg_dumpall -U "$POSTGRES_USER"' > backup.sql`.
   The file has all data and password hashes. Keep it safe.
2. Make the three password files. Do not reuse a password.

   ```
   cd /opt/docker/reeldex/secrets          # or ${REELDEX_ROOT}/secrets
   for r in app web export; do
     (umask 077; openssl rand -hex 32 > pg_${r}_password)
     sudo chown 1000:999 pg_${r}_password
     sudo chmod 440 pg_${r}_password
   done
   ```

3. Keep a copy of the old `compose.yaml` and `.env`.
4. Install the new `compose.yaml`. Put the new image digests into `.env`.
5. Keep `REELDEX_DATABASE_URL` in `.env` until the check is complete. The new `compose.yaml` does not
   read it.
6. Stop the services that use the database:
   `docker compose --env-file .env --profile bot stop worker bot web ai-export`
7. Start postgres first: `docker compose --env-file .env up -d postgres`
8. Look at the log: `docker compose --env-file .env logs postgres`. It must show
   `reeldex roles: reeldex_app, _web and _export are set up`.
9. Start the services: `docker compose --env-file .env --profile bot --profile radicale up -d`
10. Do the checks below. Then remove `REELDEX_DATABASE_URL` from `.env`.

The new `compose.yaml` mounts the three files as secrets: without them, the stack does not start.
If postgres stops with `error: reeldex roles`, a password file is missing, empty or not readable.
Correct the file and start postgres again.

### Checks

Set a short name for `psql` first:

```
P='docker compose --env-file .env exec postgres sh -c'
```

1. Roles. Only `POSTGRES_USER` has the attribute `Superuser`:
   `$P 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\du"'`
2. Owner of the tables. All tables belong to `reeldex_app`:
   `$P 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dt"'`
3. A schema change as `reeldex_web` must fail with `permission denied`:
   `$P 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SET ROLE reeldex_web; CREATE TABLE t (x int)"'`
4. A write as `reeldex_export` must fail with `permission denied`:
   `$P 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SET ROLE reeldex_export; DELETE FROM sources"'`
5. Open the web app and save one link. Open one AI link.

### Roll back

1. Put back the old `compose.yaml` and `.env` (with `REELDEX_DATABASE_URL` and the old digests).
2. `docker compose --env-file .env up -d`

The old services log in as the superuser. The superuser can use all objects, so the change of owner
does not stop them. The roles stay in the database and do no harm. A data restore is not necessary.

## Update

Take the new digests from the CI job summary, put them into `.env` (`REELDEX_*_DIGEST`), then
`docker compose --env-file .env up -d`. Migrations run on start of the worker and the bot
(`REELDEX_AUTO_MIGRATE`, default on). The web app waits for them. Roll back by putting the old digests back (a forward migration
is not undone: take a `pg_dump` first). One-off CLI:
`docker compose --env-file .env run --rm --no-deps worker status <id>`.

## Image security

CI runs Trivy on every image before its push and fails on any HIGH or CRITICAL finding; there is no
ignore file, no `--ignore-unfixed` and no allowlist. Harbor blocks such images as well.
The job prints the date of the Trivy database before the scans. It fails when the database is
older than 48 hours.

Scan state on 2026-11-12 (Trivy 0.76.2, HIGH+CRITICAL):

| Image | Base | Findings |
|---|---|---|
| reeldex-web | alpine:3.24 + Alpine's Python 3.14 and SQLite, venv from the build stage, no pip, no apk-tools | to be re-scanned by CI |
| reeldex-radicale | alpine:3.24 + Alpine's Python 3.14, venv from the build stage, no pip, no apk-tools | to be re-scanned by CI |
| reeldex-worker | alpine:3.24 + Alpine's Python, SQLite, onnxruntime, opencv; ffmpeg built from pinned source; no pip, no apk-tools | to be re-scanned by CI |
| reeldex-postgres | alpine:3.24 + distro PostgreSQL 17 + pgvector 1.0.0 built from the pinned source tarball (`deploy/postgres/Dockerfile`), `apk upgrade`, no gosu, own entrypoint | to be re-scanned by CI |
| oauth2-proxy v7.15.6 (upstream) | Debian 13 + Go 1.26.10 binary | 0 |
| llama.cpp server-b12316 (upstream) | Ubuntu 24.04 | 0 |
| eclipse-temurin 21.0.13_9-jre-noble (upstream, rebuilt tag, digest 0d57a8e) | Ubuntu 24.04 | 0 |
| searxng 2026.11.11 (upstream) | | 0 |

The official `python:*` images (slim and alpine) are not used: their Debian base packages and the pip
packages they vendor (msgpack, setuptools, urllib3) carry HIGH findings, and the registry blocks even the
`FROM` pull. web, radicale and the worker start from plain `alpine:3.24` (digest-pinned) and use Alpine's
own Python 3.14 (Alpine 3.23 only has 3.12, the project needs 3.14). The build stage installs the PyPI
packages (musllinux wheels) into a venv at `/opt/venv`; only the venv is copied to the final stage, so
the final images have no pip, setuptools, wheel or compiler. `apk upgrade` runs in the final stage to
pick up fixes newer than the pinned base digest, and `apk-tools` is removed at the end (nothing installs
packages at runtime). busybox stays, so there is a shell for debugging. `deploy/worker/Dockerfile`:

- onnxruntime and opencv have no musl wheels on PyPI. The worker uses Alpine's `py3-onnxruntime`,
  `py3-opencv`, `py3-numpy` and `py3-pyclipper`; the venv is created with `--system-site-packages` and
  rapidocr is installed with `--no-deps` plus its pure dependencies. So the onnxruntime version
  (currently 1.24.4) follows Alpine, not the pin in `pyproject.toml`.
- ffmpeg/ffprobe (`FFMPEG_VERSION`, 9.0.x) are built in a builder stage (on musl) from the upstream tarball (pinned by
  sha256) with `--disable-everything` and an explicit list: native decoders for h264, hevc, vp8, vp9,
  mpeg4, mpeg2, mjpeg, png, webp, gif, bmp and aac, mp3, opus, vorbis, flac, alac, ac3, pcm; AV1 through
  dav1d (`DAV1D_VERSION`, static, pinned by sha256); the mp4/mov/matroska/webm/ogg/wav/flv/mpegts/avi/image
  demuxers; mp4, matroska, webm, wav, image2 muxers (yt-dlp merge) and the pcm_s16le, mjpeg, rawvideo
  encoders; the filters the pipeline uses (scale, select, showinfo, format, aresample, fps, rotation).
  No network or TLS code (ffmpeg only reads local files), no other external libraries than zlib.
- SQLite is Alpine's `sqlite-libs` (3.53.x, current, FTS5 included) in web and worker; no own build.

The FFMPEG/DAV1D versions and hashes are build args at the top of the worker Dockerfile. Updatecli
bumps them (`updatecli.d/tools.yaml`). The build needs internet access to ffmpeg.org, download.videolan.org, PyPI, the OCR model host
and the Alpine mirror. The upstream images are pinned to tags that pass the gate today (see the
table); a new upstream tag must be re-scanned before it is adopted (images get new findings over time).
The postgres image is built from `deploy/postgres/Dockerfile` (below); its base digest and the pgvector
version/sha256 (build args) are bumped like the others.

### reeldex-postgres

The upstream `pgvector/pgvector` images fail the gate (0.8.1-pg17: 197 findings on Debian 12;
0.8.7-pg17-trixie: 151, mostly unfixed Debian packages plus a gosu binary built with Go 1.24.6), and the
official `postgres:17-alpine` is blocked by the registry proxy (1 Critical and 25 High, all in its gosu
binary, no upstream fix yet), so it cannot even be a build stage. `deploy/postgres/Dockerfile` therefore
starts from plain `alpine:3.24` and installs the distro's `postgresql17` package. pgvector 1.0.0
(sha256-pinned source tarball, no JIT bitcode) is built in a separate stage against `postgresql17-dev`,
because the Alpine pgvector package is older. There is no gosu and no su-exec. Consequences:

- The image must run as `user: 999:999` (as in `compose.yaml`), never as root. The small POSIX sh
  `docker-entrypoint.sh` replaces the official one: on an empty data directory it runs `initdb` (superuser
  `POSTGRES_USER`, password from `POSTGRES_PASSWORD_FILE` or `POSTGRES_PASSWORD`, scram-sha-256 for
  host connections, `listen_addresses='*'`, UTF-8 / `C.UTF-8`), creates `POSTGRES_DB` and runs
  `/docker-entrypoint-initdb.d/*.sql|*.sh` through a temporary socket-only server; it refuses to
  initialise without a password. On every start it runs `roles.sh` (see "Database roles") on a
  second socket-only server, if a `pg_*_password` file exists. Then it `exec`s `postgres`.
- It is musl-based. A data directory created by a Debian (glibc) Postgres, such as the dev stack's, must
  not be reused: text indexes using a non-C collation would be inconsistent. Restore from `pg_dump`.

## yt-dlp egress proxy (`ytdlp-egress`)

yt-dlp is the one component that fetches attacker-influenced URLs and follows extractor redirects,
so it may only talk to the video platforms reeldex supports and their media CDNs. The worker sets
`REELDEX_YTDLP_PROXY=http://ytdlp-egress:3128` and gives it to every yt-dlp call; the proxy is
Canonical's `ubuntu/squid` (pinned by digest, pulled as `${REGISTRY}/dockerhub/ubuntu/squid`).

- It sits on the internal network `ytdlp` (shared only with the worker) and on `ytdlp-out`, the only
  network with internet access. No published port, no secrets. Docker picks the subnets.
- Policy (`deploy/ytdlp-egress/squid.conf`): ports 80/443 only, destination must match a domain suffix
  in `deploy/ytdlp-egress/allowed-domains.txt`, and any destination IP in private, loopback,
  link-local, CGNAT or ULA ranges is refused even for a listed name (DNS tricks). No caching; the log
  has method, host:port and result, no paths or query strings.
- Both files are mounted read-only from `${REELDEX_ROOT}/data/ytdlp-egress/` (copies of the repo files).
- Other worker traffic (homepage fetching, LLM, ASR, Reddit stages) does not use this proxy.

Add a platform or CDN: append `.example.com` (leading dot = the domain and all subdomains) to
`allowed-domains.txt`, copy it to the host, `docker compose restart ytdlp-egress`. To find the missing
host, look at `docker compose logs ytdlp-egress` for `TCP_DENIED` lines (yt-dlp reports "403
Forbidden" / "Tunnel connection failed" for them). Only add hosts that serve media for a platform
in `src/reeldex/urls.py`.

## Upstream images

All pulled through the Harbor proxy projects and pinned by digest (digests read from the images
present on the maintainer machine / `docker buildx imagetools inspect`).

| Compose path | Upstream |
|---|---|
| `dockerhub/library/alpine` | `alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf` (base of reeldex-postgres) |
| `dockerhub/library/eclipse-temurin` | `eclipse-temurin:21.0.13_9-jre-noble@sha256:0d57a8e90c2bb844c5a8e1b2b71e11eff06dad7edcfd803cd21ed4ae203b2515` |
| `dockerhub/ubuntu/squid` | `ubuntu/squid@sha256:6a097f68bae708cedbabd6188d68c7e2e7a38cedd05a176e1cc0ba29e3bbe029` (Squid 6.13) |
| `dockerhub/searxng/searxng` | `searxng/searxng:2026.11.11-626105eec@sha256:606fc8852a53f0be4ac05116950ff480f6f56b8ef7d77b366868cc76478036e5` |
| `quay/oauth2-proxy/oauth2-proxy` | `quay.io/oauth2-proxy/oauth2-proxy:v7.15.6@sha256:c3415e8660af553f5e18f5d90db050614c02493c0ac6260ac59442f6d9b12048` |
| `ghcr/nachtalb/redlib` | `ghcr.io/nachtalb/redlib:sha-60c8fcd@sha256:6d2148ade189a0b21358152456b86640c89948a730e7e8d9ff96752bbcffae50` |
| `ghcr/ggml-org/llama.cpp` | `ghcr.io/ggml-org/llama.cpp:server-b12316@sha256:2103d1f4f2e2e223ad80587dcb39fc15a9f912f29ae1fa9fc1193fe8c1aea82f` |
| `dockerhub/library/alpine` (base of web/worker/radicale, build arg `ALPINE_PYTHON_IMAGE`) | `alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf` |
| `dockerhub/library/python` (CI test container only) | `python:3.14-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f` |
| CI job container | `alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf` |

## TODO for infra / app

- Harbor proxy projects `ghcr` and `quay` must exist (the `ghcr` name follows other repos; `quay` is a
  guess: adjust the path in `compose.yaml` for oauth2-proxy if it differs).
- Redlib: no special runtime in prod (dev uses sysbox-runc; prod relies on non-root + hardening).
  Optional later: `REDLIB_REDDIT_COOKIE` (a Reddit session) only if the
  owner decides; it would be a secret.
- Forgejo repo: variables `REGISTRY`, `INTERNAL_CA` (and optionally `TRIVY_DB_REPOSITORY`, a mirror of
  the Trivy DB if ghcr.io is not reachable from the runner), secret `REGISTRY_TOKEN` (push token of
  `ci-images`, same as other repos). The runner needs github.com (Trivy tarball, sha256-pinned) and PyPI.
- Fill `TRAEFIK_NETWORK`, `REELDEX_TRUSTED_PROXY_CIDR`, OIDC client `${OIDC_CLIENT_ID}` with redirect
  `${REELDEX_PUBLIC_URL}/oauth2/callback`; Traefik route to `reeldex-web-auth:4180`.
- ASR: `REELDEX_ASR_BASE_URL` must be reachable from the `default` network (dev used the external
  network `reeldex-asr_default`; not carried over).
- SearXNG has no secret file variant: `SEARXNG_SECRET` in `.env`.
- oauth2-proxy has no shell/curl in its image: no container healthcheck for `web-auth`.
- Healthchecks of embed and photon use `curl`; verify it exists in the CPU llama.cpp image (the
  Vulkan image used in dev has it).
- Radicale needs the network `${CALENDAR_EDGE_NETWORK}` and a Traefik route (profile `radicale`).
- No Photon dump, tiles or model are included: provision `data/` first.
