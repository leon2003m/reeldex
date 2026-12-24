-- The postgres image ships pgvector 1.0. A database created by an older image keeps the old SQL
-- objects until the extension is updated. Only the owner of the extension (a superuser) may run
-- ALTER EXTENSION, even when there is nothing to do, so it runs only for an outdated extension.
-- With the least-privilege roles the postgres image updates the extension at start
-- (deploy/postgres/roles.sh) and this does nothing.
-- SQLite has no extension, so migrations_sqlite has no matching file.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions
               WHERE name = 'vector' AND installed_version <> default_version) THEN
        ALTER EXTENSION vector UPDATE;
    END IF;
END $$;
