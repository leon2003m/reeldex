-- The owner's own photos on an entry (uploaded in the web UI). Metadata only: the re-encoded WebP
-- files live in the web app's writable images directory, <dir>/<user id>/<token>-<size>.webp.
-- `token` is random and names the files; nothing of the upload (name, EXIF) is stored.
CREATE TABLE entry_images (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    token text NOT NULL UNIQUE CHECK (token ~ '^[0-9a-f]{32}$'),
    width int NOT NULL,
    height int NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX entry_images_entry_idx ON entry_images (entry_id, created_at);

-- Files of a deleted image are removed by the worker as well (target = '<user id>/<token>'), so
-- they are gone however the row went: deleted by the owner, with its entry (`weg N`, a reprocess),
-- or with the whole account (also `reeldex user delete`, which runs no web code). A trigger,
-- because every one of those paths is a plain DELETE or a cascade. purge_items has no foreign key
-- on purpose, so the item outlives the rows.
ALTER TABLE purge_items DROP CONSTRAINT IF EXISTS purge_items_kind_check;
ALTER TABLE purge_items ADD CONSTRAINT purge_items_kind_check
    CHECK (kind IN ('media_dir', 'vault_note', 'memory_doc', 'entry_image'));

CREATE FUNCTION entry_images_purge() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO purge_items (id, kind, target)
    VALUES (gen_random_uuid(), 'entry_image', OLD.user_id::text || '/' || OLD.token)
    ON CONFLICT (kind, target) DO NOTHING;
    RETURN OLD;
END
$$;

CREATE TRIGGER entry_images_purge BEFORE DELETE ON entry_images
    FOR EACH ROW EXECUTE FUNCTION entry_images_purge();
