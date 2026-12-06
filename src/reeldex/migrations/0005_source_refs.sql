-- Short, stable, human-pasteable source references ("rx-k3f9qa") so the owner can hand a saved
-- video to an assistant. Random (not time-ordered), 6 chars from an alphabet without 0/o/1/l/i.
-- A DB default keeps every insert path covered; the backfill retries on a (very rare) collision.
-- Idempotent.
CREATE OR REPLACE FUNCTION reeldex_new_ref() RETURNS text
LANGUAGE sql VOLATILE AS $$
    SELECT 'rx-' || string_agg(
        substr('abcdefghjkmnpqrstuvwxyz23456789', 1 + floor(random() * 31)::int, 1), ''
    ) FROM generate_series(1, 6)
$$;

ALTER TABLE sources ADD COLUMN IF NOT EXISTS ref text;
CREATE UNIQUE INDEX IF NOT EXISTS sources_ref_key ON sources (ref);

DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT id FROM sources WHERE ref IS NULL LOOP
        LOOP
            BEGIN
                UPDATE sources SET ref = reeldex_new_ref() WHERE id = r.id;
                EXIT;
            EXCEPTION WHEN unique_violation THEN
                NULL;  -- collision: draw again
            END;
        END LOOP;
    END LOOP;
END $$;

ALTER TABLE sources ALTER COLUMN ref SET DEFAULT reeldex_new_ref();
ALTER TABLE sources ALTER COLUMN ref SET NOT NULL;
