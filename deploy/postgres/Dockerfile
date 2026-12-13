# PostgreSQL 17 with the pgvector extension, on plain Alpine with the distro's PostgreSQL 17 packages.
# Not based on the official postgres image: its gosu binary (old Go runtime) is flagged by the registry's
# HIGH/CRITICAL gate and blocks even the FROM. The upstream pgvector/pgvector images carry Debian
# packages with unfixed findings. Here there is no gosu/su-exec at all: the image is always started
# as user 999:999 (see deploy/prod/compose.yaml) and docker-entrypoint.sh (small POSIX sh) does the
# first-start work the official entrypoint does: initdb, password, database, init scripts.
# pgvector 0.8.7 is built from the sha256-pinned source tarball against postgresql17-dev, because the
# Alpine package is older (0.8.1). Nothing from the build stage except the extension files is copied.
# Build: docker build -f deploy/postgres/Dockerfile -t local/reeldex-postgres deploy/postgres
# Base image. CI builds pass ALPINE_IMAGE as <registry>/dockerhub/library/alpine:...@sha256:... (registry
# proxy, same digest); the default builds straight from Docker Hub for local development.
ARG ALPINE_IMAGE=alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2
ARG PGVECTOR_VERSION=0.8.7
ARG PGVECTOR_SHA256=cac0b10c360f05b2d521200105ba3697e773d4cd3731f5a915a7e37ebe0bea85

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
ENV PGDATA=/var/lib/postgresql/data
USER 999:999
EXPOSE 5432
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["postgres"]
