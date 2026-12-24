# PostgreSQL 17 with the pgvector extension, on plain Alpine with the distro's PostgreSQL 17 packages.
# Not based on the official postgres image: its gosu binary (old Go runtime) is flagged by the registry's
# HIGH/CRITICAL gate and blocks even the FROM. The upstream pgvector/pgvector images carry Debian
# packages with unfixed findings. Here there is no gosu/su-exec at all: the image is always started
# as user 999:999 (see deploy/prod/compose.yaml) and docker-entrypoint.sh (small POSIX sh) does the
# first-start work the official entrypoint does: initdb, password, database, init scripts.
# pgvector (PGVECTOR_VERSION) is built from the sha256-pinned source tarball against postgresql17-dev,
# because the Alpine package is older. Nothing from the build stage except the extension files is copied.
# roles.sh runs on every start (when its secrets exist) and also updates the extension. A new
# pgvector version still needs a migration like 0042 for stacks without the role secrets.
# Build: docker build -f deploy/postgres/Dockerfile -t local/reeldex-postgres deploy/postgres
# Base image. CI builds pass ALPINE_IMAGE as <registry>/dockerhub/library/alpine:...@sha256:... (registry
# proxy, same digest); the default builds straight from Docker Hub for local development.
ARG ALPINE_IMAGE=alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
ARG PGVECTOR_VERSION=1.0.0
ARG PGVECTOR_SHA256=4c51677b5620bce4544f06b34e354805ce05662be58927ae6119ce54c4d15952

FROM ${ALPINE_IMAGE} AS build
ARG PGVECTOR_VERSION
ARG PGVECTOR_SHA256
RUN apk add --no-cache --upgrade build-base curl postgresql17 postgresql17-dev
# with_llvm=no: skips the JIT bitcode (needs a matching clang); the extension itself is complete.
RUN set -eu; \
    curl -fsSL -o /tmp/pgvector.tar.gz "https://github.com/pgvector/pgvector/archive/refs/tags/v${PGVECTOR_VERSION}.tar.gz"; \
    echo "${PGVECTOR_SHA256}  /tmp/pgvector.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/pgvector.tar.gz -C /tmp; \
    cd "/tmp/pgvector-${PGVECTOR_VERSION}"; \
    make PG_CONFIG=/usr/libexec/postgresql17/pg_config with_llvm=no OPTFLAGS="" -j"$(nproc)"; \
    make PG_CONFIG=/usr/libexec/postgresql17/pg_config with_llvm=no OPTFLAGS="" install DESTDIR=/out

FROM ${ALPINE_IMAGE}
# uid/gid 999 as in the compose file; created before the package so its install script reuses them.
# The base image gives gid 999 to the unused "ping" group; replace it.
# apk upgrade pulls fixes newer than the pinned base digest (for example busybox), as in the other images.
RUN delgroup ping \
 && addgroup -S -g 999 postgres \
 && adduser -S -D -H -u 999 -G postgres -h /var/lib/postgresql -s /bin/sh postgres \
 && apk add --no-cache --upgrade postgresql17 \
 && apk upgrade --no-cache \
 && mkdir -p /var/lib/postgresql/data /run/postgresql /docker-entrypoint-initdb.d \
 && chown postgres:postgres /var/lib/postgresql /var/lib/postgresql/data /run/postgresql \
 && chmod 700 /var/lib/postgresql/data
COPY --from=build /out/ /
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY --chmod=755 roles.sh /usr/local/bin/reeldex-roles.sh
ENV PGDATA=/var/lib/postgresql/data
USER 999:999
EXPOSE 5432
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["postgres"]
