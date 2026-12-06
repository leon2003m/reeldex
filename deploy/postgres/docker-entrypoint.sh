#!/bin/sh
# First-start setup, then exec postgres. Runs as the postgres user (999); there is no privilege drop.
# Env: POSTGRES_USER (superuser, default postgres), POSTGRES_PASSWORD_FILE or POSTGRES_PASSWORD
# (required on first start), POSTGRES_DB (default: the user name). PGDATA must be writable by 999.
set -eu

case "${1:-}" in ''|-*) set -- postgres "$@" ;; esac

if [ "$1" = postgres ] && [ ! -s "$PGDATA/PG_VERSION" ]; then
    user="${POSTGRES_USER:-postgres}"
    db="${POSTGRES_DB:-$user}"
    if [ -n "${POSTGRES_PASSWORD_FILE:-}" ]; then
        POSTGRES_PASSWORD="$(cat "$POSTGRES_PASSWORD_FILE")"
    fi
    if [ -z "${POSTGRES_PASSWORD:-}" ]; then
        echo "error: PGDATA is empty and no POSTGRES_PASSWORD(_FILE) is set; refusing to initialise without a password" >&2
        exit 1
    fi

    # The password goes to initdb through a pipe (printf is a builtin): never on a command line or in a file.
    printf '%s\n' "$POSTGRES_PASSWORD" | initdb -D "$PGDATA" -U "$user" --pwfile=/dev/stdin \
        --encoding=UTF8 --locale=C.UTF-8 --auth-local=trust --auth-host=scram-sha-256 >/dev/null
    unset POSTGRES_PASSWORD
    echo "listen_addresses = '*'" >> "$PGDATA/postgresql.conf"
    echo "host all all all scram-sha-256" >> "$PGDATA/pg_hba.conf"

    # Temporary server on the unix socket only, for the database and the init scripts.
    pg_ctl -D "$PGDATA" -o "-c listen_addresses=''" -w start >/dev/null
    export PGUSER="$user"
    if [ "$db" != postgres ]; then
        createdb "$db"
    fi
    export PGDATABASE="$db"
    for f in /docker-entrypoint-initdb.d/*; do
        [ -f "$f" ] || continue
        case "$f" in
            *.sql) echo "running $f"; psql -v ON_ERROR_STOP=1 -f "$f" ;;
            *.sh)  echo "running $f"; if [ -x "$f" ]; then "$f"; else . "$f"; fi ;;
            *)     echo "ignoring $f" ;;
        esac
    done
    pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null
    unset PGUSER PGDATABASE
    echo "PostgreSQL init process complete; ready for start up."
fi

exec "$@"
