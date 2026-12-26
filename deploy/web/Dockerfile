# reeldex web UI image: only the web runtime (no ASR/OCR/yt-dlp stacks).
# Build from the repo root: docker compose -f deploy/dev/compose.yaml -f deploy/dev/compose.web.yaml build
# Plain Alpine with Alpine's own Python and SQLite, multi-stage. The python:* images are not used: their
# Debian base and vendored pip packages carry HIGH/CRITICAL findings that block the registry gate.
# The final image has no pip, setuptools or wheel, no apk-tools and no compiler. Python packages are
# installed from PyPI (musllinux wheels) into a venv in the build stage; the venv is copied over.
# Base image. CI and production builds pass ALPINE_PYTHON_IMAGE as <registry>/dockerhub/library/alpine:...@sha256:...
# (registry proxy, same digest); the default builds straight from Docker Hub for local development.
ARG ALPINE_PYTHON_IMAGE=alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf

FROM ${ALPINE_PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
RUN apk add --no-cache --upgrade python3 py3-pip
RUN python3 -m venv --without-pip /opt/venv
WORKDIR /src
# Exactly what the web app imports, before the code: a code change reuses this layer.
# requirements.txt has the exact version and hash of every package (scripts/lock.sh writes it from
# requirements.in in the same folder).
COPY deploy/web/requirements.txt /tmp/requirements.txt
RUN pip --python /opt/venv/bin/python install --require-hashes --no-deps -r /tmp/requirements.txt
COPY pyproject.toml README.md ./
COPY src ./src
# The package itself without its pipeline dependencies.
RUN pip --python /opt/venv/bin/python install --no-deps .

FROM ${ALPINE_PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
# sqlite-libs: the dev/test backend of reeldex imports sqlite3 (Alpine's SQLite is current, no own build).
# apk upgrade pulls fixes newer than the pinned base digest. apk-tools is removed last: nothing installs
# packages at runtime. Healthchecks in the compose files run python directly.
# ca-certificates-bundle: the public trust store; without it no HTTPS call to the internet verifies
# (Reddit share links are resolved here). The test stops the build if the bundle is missing.
RUN apk add --no-cache --upgrade python3 sqlite-libs ca-certificates-bundle \
 && apk upgrade --no-cache \
 && test -s /etc/ssl/cert.pem \
 && rm -rf /usr/lib/python3.14/ensurepip \
 && apk del --no-cache apk-tools
COPY --from=build /opt/venv /opt/venv
USER 1000:1000
EXPOSE 18170
# Optional: the commit this image is built from, shown on the /source page (AGPL-3.0 section 13).
ARG REELDEX_GIT_COMMIT=""
ENV REELDEX_GIT_COMMIT=${REELDEX_GIT_COMMIT}
ENTRYPOINT ["reeldex", "web", "--host", "0.0.0.0"]
