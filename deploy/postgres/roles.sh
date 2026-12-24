#!/bin/sh
# Least-privilege database roles. Idempotent; runs as the superuser on EVERY start of the postgres
# image (docker-entrypoint.sh, socket-only server) and as a one-shot service in the dev stack.
#
#   reeldex_app     owns the schema objects: worker, bot, telegram and the migrations
#   reeldex_web     web app: read and write rows, no DDL, owns nothing
#   reeldex_export  ai-export: SELECT on the tables of the export only, read-only sessions
#
# Env: PGHOST/PGUSER/... (libpq, a superuser), PGDATABASE (the app database), REELDEX_SECRETS
# (directory with pg_app_password, pg_web_password, pg_export_password; default /run/secrets),
# REELDEX_ROLE_PREFIX (default reeldex; tests use their own, roles are cluster-wide).
# Without any of the three files the script does nothing: the stack keeps its single superuser.
# Passwords are read by psql itself, so they are never on a command line or in the output.
set -eu

dir="${REELDEX_SECRETS:-/run/secrets}"
found=0
for name in app web export; do
    if [ -e "$dir/pg_${name}_password" ]; then found=$((found + 1)); fi
done
if [ "$found" = 0 ]; then
    echo "reeldex roles: no pg_*_password file in $dir, role setup skipped"
    exit 0
fi
for name in app web export; do
    f="$dir/pg_${name}_password"
    if [ ! -r "$f" ] || [ -z "$(cat "$f")" ]; then
        echo "error: reeldex roles: $f is missing, empty or not readable by uid $(id -u)" >&2
        exit 1
    fi
done
export REELDEX_SECRETS="$dir"

psql -X -q -v ON_ERROR_STOP=1 -v p="${REELDEX_ROLE_PREFIX:-reeldex}" <<'SQL'
-- Keep the passwords out of the server log, also when a statement fails.
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
SET log_min_duration_statement = -1;
SET password_encryption = 'scram-sha-256';
SET client_min_messages = warning;

\set app :p _app
\set web :p _web
\set export :p _export
\set app_pw `cat "$REELDEX_SECRETS/pg_app_password"`
\set web_pw `cat "$REELDEX_SECRETS/pg_web_password"`
\set export_pw `cat "$REELDEX_SECRETS/pg_export_password"`

BEGIN;

SELECT format('CREATE ROLE %I', r)
FROM unnest(ARRAY[:'app', :'web', :'export']) AS r
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) \gexec

ALTER ROLE :"app" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'app_pw';
ALTER ROLE :"web" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'web_pw';
ALTER ROLE :"export" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'export_pw';
ALTER ROLE :"export" SET default_transaction_read_only = on;

-- The extension is not "trusted": only a superuser can create or update it, so it is done here.
CREATE EXTENSION IF NOT EXISTS vector;
ALTER EXTENSION vector UPDATE;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO :"app";
GRANT USAGE ON SCHEMA public TO :"web", :"export";

-- Hand the app's objects (those a superuser owns in `public`, extension members excluded) to the
-- app role. Sequences of serial/identity columns follow their table.
SELECT format('ALTER %s %s OWNER TO %I',
              CASE c.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                             WHEN 'S' THEN 'SEQUENCE' WHEN 'f' THEN 'FOREIGN TABLE'
                             ELSE 'TABLE' END,
              c.oid::regclass, :'app')
FROM pg_class c JOIN pg_roles o ON o.oid = c.relowner
WHERE c.relnamespace = 'public'::regnamespace AND o.rolsuper
  AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                    AND (d.deptype = 'e' OR (c.relkind = 'S' AND d.deptype IN ('a', 'i'))))
\gexec

SELECT format('ALTER ROUTINE %s OWNER TO %I', f.oid::regprocedure, :'app')
FROM pg_proc f JOIN pg_roles o ON o.oid = f.proowner
WHERE f.pronamespace = 'public'::regnamespace AND o.rolsuper
  AND NOT EXISTS (SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_proc'::regclass AND d.objid = f.oid AND d.deptype = 'e')
\gexec

-- Free-standing types only: row types and array types follow their table or element type.
SELECT format('ALTER %s %s OWNER TO %I',
              CASE t.typtype WHEN 'd' THEN 'DOMAIN' ELSE 'TYPE' END, t.oid::regtype, :'app')
FROM pg_type t JOIN pg_roles o ON o.oid = t.typowner
LEFT JOIN pg_class c ON c.oid = t.typrelid
WHERE t.typnamespace = 'public'::regnamespace AND o.rolsuper
  AND (t.typtype IN ('d', 'e', 'r') OR (t.typtype = 'c' AND c.relkind = 'c'))
  AND NOT EXISTS (SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid AND d.deptype = 'e')
\gexec

-- The migration runner's table, created here so that the web role never gets write access to it.
SET ROLE :"app";
CREATE TABLE IF NOT EXISTS public.schema_migrations (
    version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
RESET ROLE;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"web";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"web";
REVOKE INSERT, UPDATE, DELETE ON public.schema_migrations FROM :"web";
ALTER DEFAULT PRIVILEGES FOR ROLE :"app" IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"web";
ALTER DEFAULT PRIVILEGES FOR ROLE :"app" IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO :"web";
-- The same for tables the superuser creates (a migration run by hand, a rolled-back stack); the
-- next start hands them to the app role.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"web";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO :"web";

-- The export role gets NO default privileges, only the tables that export.py, dates.py and
-- aiexport.py read. On a fresh cluster they do not exist yet (the migrations run later), so an
-- event trigger grants them as they are created. A new table for the export: add it here.
CREATE SCHEMA IF NOT EXISTS reeldex_admin;
GRANT USAGE ON SCHEMA reeldex_admin TO :"app";
SELECT format($def$
CREATE OR REPLACE FUNCTION reeldex_admin.grant_export() RETURNS void LANGUAGE plpgsql
    SET search_path = pg_catalog AS $f$
DECLARE t regclass;
BEGIN
    FOR t IN
        SELECT c.oid::regclass FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
          AND c.relname IN ('users', 'sources', 'source_notes', 'entries', 'evidence',
                            'entry_dates', 'transcripts', 'ocr_texts', 'links')
          AND pg_has_role(current_user, c.relowner, 'USAGE')
    LOOP
        EXECUTE format('GRANT SELECT ON %%s TO %%I', t, %L);
    END LOOP;
END $f$
$def$, :'export') \gexec
-- Fixed search_path: the trigger also fires for superuser DDL, so no object of `public` may shadow
-- a catalog function here.
CREATE OR REPLACE FUNCTION reeldex_admin.on_new_table() RETURNS event_trigger LANGUAGE plpgsql
    SET search_path = pg_catalog AS
$$ BEGIN PERFORM reeldex_admin.grant_export(); END $$;
DROP EVENT TRIGGER IF EXISTS reeldex_export_grants;
CREATE EVENT TRIGGER reeldex_export_grants ON ddl_command_end
    WHEN TAG IN ('CREATE TABLE', 'CREATE TABLE AS', 'ALTER TABLE')
    EXECUTE FUNCTION reeldex_admin.on_new_table();
SELECT reeldex_admin.grant_export() \g /dev/null

COMMIT;
SQL
echo "reeldex roles: ${REELDEX_ROLE_PREFIX:-reeldex}_app, _web and _export are set up"
