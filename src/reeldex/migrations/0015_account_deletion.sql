-- Deleting a user row removes everything the user owns. Until now only 0012 and 0014 cascaded;
-- the foreign keys of 0001-0004 and 0009 did not. Done over the catalog so no table (and no
-- constraint name) can be missed; the user-owned tables reference each other (sources, entries,
-- media_assets) with ON DELETE CASCADE or SET NULL already, so no chain of deletes gets blocked.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT c.conrelid::regclass AS tbl, c.conname, a.attname
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND c.confrelid = 'users'::regclass AND c.confdeltype <> 'c'
    LOOP
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
        EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I FOREIGN KEY (%I) '
                       'REFERENCES users(id) ON DELETE CASCADE', r.tbl, r.conname, r.attname);
    END LOOP;
END $$;

-- Files and remote documents of a deleted account, which only the worker can remove (the web
-- container mounts media read-only). Deliberately no foreign key: it must outlive the user row.
--   media_dir   target = source id        -> <media>/sources/<id>/
--   vault_note  target = source/entry id  -> the vault note carrying that reeldex_id
--   memory_doc  target = document id      -> DELETE at the memory sink
CREATE TABLE purge_items (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('media_dir', 'vault_note', 'memory_doc')),
    target text NOT NULL,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'failed')),
    attempts int NOT NULL DEFAULT 0,
    last_error text,
    run_after timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (kind, target)
);
CREATE INDEX purge_items_due_idx ON purge_items (run_after) WHERE state = 'queued';
