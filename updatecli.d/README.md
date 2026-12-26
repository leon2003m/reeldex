# Updatecli

Automatic dependency pull requests. A Forgejo Actions workflow
(`.forgejo/workflows/updatecli.yml`) runs Updatecli, which reads the manifests
in this directory, compares the pins in the repository with upstream and opens
pull requests against `main`. It never pushes to `main` and never merges. The
pull requests run `.forgejo/workflows/ci.yml` (ruff + pytest), which is what
makes an update PR worth merging.

Same layout and rules as the house template (Termiplus, branch
`chore/updatecli`): no Node.js, no third-party actions, plain shell on Debian
trixie-slim, every downloaded binary pinned and checked with `sha256sum -c`,
pull requests only, no auto-merge. reeldex has no Go, so the Go install and
`go.yaml` of the template are gone.

## How the pieces fit

| Piece | Role |
|---|---|
| `.forgejo/workflows/updatecli.yml` | Daily 04:17 UTC and manual run. Mondays it runs every manifest, other days only `yt-dlp.yaml`. Clones the repo with the job token, installs Updatecli (pinned, `sha256sum -c`), runs `updatecli pipeline apply`. |
| `updatecli-values/values.yaml` | Owner, repository, target branch, bot identity, commit footers. |
| `updatecli-values/local.yaml` | Dry-run override: `scm.enabled: false`. |
| `docker-images.yaml` | Image pins: oauth2-proxy and searxng (tag + digest), pgvector, temurin and llama.cpp (tag only), and the rolling digest of `alpine:3.24`. Covers `deploy/worker`, `deploy/web`, `deploy/postgres`, `deploy/radicale`, `services/asr` Dockerfiles, `deploy/dev/*.yaml`, `scripts/photon_country.sh`, and the CI workflow. |
| `pypi.yaml` | Every exact `==` pin (pyproject.toml, `deploy/radicale/requirements.in`, `services/asr/pyproject.toml`, `requirements*.txt` of ASR) except yt-dlp. A new pin needs a new source and target here, and its id in the `dependson` list of the `lock` target. One PR. Ranged dependencies are not touched. |
| `yt-dlp.yaml` | The yt-dlp pin alone, so it can have its own daily PR. |
| `tools.yaml` | Version + sha256 in one PR: updatecli (workflow), go-pmtiles (`scripts/fetch_tiles.sh`); whisper.cpp tag + commit (`services/asr/Dockerfile`, `Dockerfile.cuda`); FFmpeg (9.0.x only) and dav1d (`deploy/worker/Dockerfile`); pgvector source (`deploy/postgres/Dockerfile`). Each tool gets its own PR. A pgvector PR also needs a new `ALTER EXTENSION vector UPDATE` migration; add it by hand. |

One YAML document is one pipeline is one pull request. The manifest files are
Go templates: do not write double curly braces in comments.

## Python lock files

The `lock` target of `pypi.yaml` and `yt-dlp.yaml` runs `scripts/lock.sh`, so the pull request has the
new pins and the new lock files. CI fails when a lock file does not match its inputs. If the target
fails, run `scripts/lock.sh` on the PR branch and commit the result.

The lock target keeps the versions of indirect packages. To get their newest releases (for example
after a CVE report), run `scripts/lock.sh --upgrade` and open a pull request.

## Secrets and variables

| Name | Kind | Purpose |
|---|---|---|
| `UPDATECLI_TOKEN` | secret | Forgejo token of the bot user: write access to the repo (push branches, open PRs), nothing else. Without it the workflow only does a dry run. |
| `REGISTRY` | variable | Registry host; the jobs pull `REGISTRY/dockerhub/library/...`. Shared with the CI workflow. |
| `INTERNAL_CA` | variable, optional | PEM of the internal root CA (public certificate) when Forgejo uses it. |

`scm.username` in the values file must be the user that owns the token. The
runner must reach Docker Hub, quay.io, ghcr.io, PyPI, github.com and
hub.docker.com directly (Updatecli reads tags and digests upstream, not from
the proxy).

## Run it

Dry run, no token, no Forgejo (what the workflow does without the secret):

```sh
updatecli pipeline diff --config updatecli.d \
  --values updatecli-values/values.yaml --values updatecli-values/local.yaml
```

A dry run needs `curl`, `git` and `grep` and writes nothing. In the workflow,
"Run workflow" with `dry_run: true` forces a dry run and `scope` picks `all` or
`yt-dlp`. Scheduled workflows run from the default branch, so this directory
and the workflow have to exist on `main`.

## Findings and what is not covered

* **Version filters.** In v0.123.0 the `regex/semver` filter returned "versions
  list empty" for Docker tags in every form tried. The manifests use `semver`
  with the constraint `>=0.0.0-0` where the tag carries a suffix Updatecli
  reads as a semver pre-release (`0.8.1-pg17`, `2026.9.25-d8ae3abd5`), a
  `tagfilter` for llama.cpp (`server-vulkan-b12345`, picked as text order,
  fine while the build number has five digits; the filter pins that), and a
  shell source for temurin (`21.0.13_9-jre-noble` is not semver and text order
  puts 21.0.9 after 21.0.13).
* **Cargo (`tools/xsign`) is not automated.** The `cargo` autodiscovery would
  rewrite `matrix-sdk = "=0.19.1"` to `0.19.1`, dropping the exact pin, turn
  the ranged `"1"` pins into exact versions, and needs a pinned Rust toolchain
  in the runner to refresh `Cargo.lock`. A hand-written manifest would need
  the same toolchain. Bump it by hand.
* **Vendored JS/CSS** (`src/reeldex/web/static/vendor`): the versions are
  literals inside `scripts/fetch_vendor.sh` (npm tarball URLs, the
  basemaps-assets commit) and `VENDOR.md`, and `SHA256SUMS` has to be
  regenerated with `GENERATE=1 scripts/fetch_vendor.sh`. A manifest would need
  a shell target that edits the script, runs the fetch and rewrites `VENDOR.md`;
  not done, because a bump replaces vendored files and needs a human check in
  the browser.
* **Photon** (`photon-0.7.2.jar` in `scripts/photon_country.sh` and
  `deploy/dev/compose.yaml`) is tied to the Elasticsearch-era data dump; its
  version, sha256 and dump must change together. Not automated.
* Not pins, so not covered: ranged Python dependencies (`psycopg`,
  `pydantic-settings`, `pytest>=8`, `ruff>=0.8`), the whisper/VAD models, the
  sherpa-onnx diarization model files, and the `reeldex*:dev` local images.
* Updatecli's gitea action cannot set labels, reviewers or auto-merge.
