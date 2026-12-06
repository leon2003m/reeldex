-- Two owner edits on an entry: the main image, and a typed note.
--
-- cover_image_id: one of the owner's own photos (entry_images) shown instead of the automatic
-- photo. A column on the entry row, so a reprocess (which updates payload/confidence only) keeps
-- it. When the photo is deleted the cover falls back to the automatic image (SET NULL). The web
-- app only ever sets it to a photo of the same user and entry.
ALTER TABLE entries
    ADD COLUMN cover_image_id uuid NULL REFERENCES entry_images(id) ON DELETE SET NULL;

-- entry_notes: the owner's own words on an entry, one per user and entry, typed text only (2000
-- characters at most, the same cap as source notes). Goes with the entry or the account. An
-- entry with a note survives reprocessing (see stages/upsert.py).
CREATE TABLE entry_notes (
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    body text NOT NULL CHECK (char_length(body) BETWEEN 1 AND 2000),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, entry_id)
);
CREATE INDEX entry_notes_entry_idx ON entry_notes (entry_id);
