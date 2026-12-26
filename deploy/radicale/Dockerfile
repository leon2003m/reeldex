# Radicale (CalDAV) for reeldex's outbound calendar: read-only for the owner, isolated.
# No reeldex code, no database access: it only reads the folder tree and the logins file that the
# worker writes (see deploy/dev/compose.app.yaml, service `radicale`, and src/reeldex/calfeed.py).
# Build from the repo root: docker compose -f deploy/dev/compose.yaml -f deploy/dev/compose.app.yaml build radicale
# Plain Alpine with Alpine's own Python, multi-stage. No pip, setuptools or apk-tools in the final image.
# Base image. CI and production builds pass ALPINE_PYTHON_IMAGE as <registry>/dockerhub/library/alpine:...@sha256:...
# (registry proxy, same digest); the default builds straight from Docker Hub for local development.
ARG ALPINE_PYTHON_IMAGE=alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf

FROM ${ALPINE_PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
RUN apk add --no-cache --upgrade python3 py3-pip
RUN python3 -m venv --without-pip /opt/venv
# requirements.txt has the exact version and hash of every package (scripts/lock.sh writes it from
# requirements.in in the same folder).
COPY deploy/radicale/requirements.txt /tmp/requirements.txt
RUN pip --python /opt/venv/bin/python install --require-hashes --no-deps -r /tmp/requirements.txt

FROM ${ALPINE_PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
# apk upgrade pulls fixes newer than the pinned base digest. apk-tools is removed last: nothing installs
# packages at runtime. Healthchecks in the compose files run python directly.
RUN apk add --no-cache --upgrade python3 \
 && apk upgrade --no-cache \
 && rm -rf /usr/lib/python3.14/ensurepip \
 && apk del --no-cache apk-tools
COPY --from=build /opt/venv /opt/venv
COPY deploy/radicale/config /etc/radicale/config
COPY deploy/radicale/rights /etc/radicale/rights
USER 1000:1000
ENV HOME=/tmp
EXPOSE 5232
ENTRYPOINT ["python", "-m", "radicale", "--config", "/etc/radicale/config"]
