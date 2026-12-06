-- The automatic picture of a place that has none of its own (no video frame, no upload): found on
-- the internet once (Wikidata / Wikimedia Commons, or the website a video named), stored here on
-- our own disk like the owner's photos (<entry image dir>/<user id>/<token>-<size>.webp) and never
-- hotlinked. One row per entry:
--   set        a picture is stored (token, size, source, author, licence)
--   none       looked up, nothing matched strictly enough; tried again after a while
--   dismissed  the owner removed it; the row stays so no re-run or backfill brings it back
-- It never outranks a video frame, an upload or the owner's cover (the web app only falls back to
-- it), and is skipped for an entry that has any of those.
CREATE TABLE entry_auto_photos (
    entry_id uuid PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('set', 'none', 'dismissed')),
    token text UNIQUE CHECK (token ~ '^[0-9a-f]{32}$'),
    width int,
    height int,
    source text CHECK (source IN ('wikidata', 'commons', 'website')),
    page_url text,       -- where the picture is described (file page / website), for the credit
    author text,
    licence text,
    licence_url text,
    tried_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'set') = (token IS NOT NULL))
);
CREATE INDEX entry_auto_photos_user_idx ON entry_auto_photos (user_id);

-- The files go with the row however it disappears (entry deleted, `weg N`, account deleted): the
-- worker's purge handler for entry_image takes target '<user id>/<token>' (see migration 0016).
CREATE FUNCTION entry_auto_photos_purge() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.token IS NOT NULL THEN
        INSERT INTO purge_items (id, kind, target)
        VALUES (gen_random_uuid(), 'entry_image', OLD.user_id::text || '/' || OLD.token)
        ON CONFLICT (kind, target) DO NOTHING;
    END IF;
    RETURN OLD;
END
$$;

CREATE TRIGGER entry_auto_photos_purge BEFORE DELETE ON entry_auto_photos
    FOR EACH ROW EXECUTE FUNCTION entry_auto_photos_purge();
