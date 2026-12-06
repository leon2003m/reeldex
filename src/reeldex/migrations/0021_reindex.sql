-- Re-index (owner's "run this item through the current pipeline again").
--
-- sources.reindex marks a source that is being re-run on the owner's request, until the run ends:
--   keep    the source was 'done'. Its status stays 'done' the whole time (it stays readable and
--           is never listed as processing or failed); a failure ends the run quietly and restores
--           the finished look. A video that is gone is not turned into a bookmark.
--   failed  the source was 'failed'. It goes through the normal processing look and the normal
--           non-video handling; failing again leaves it failed.
-- Either way no done or failure notice is sent. NULL: no re-index in flight. The number of
-- non-NULL rows per user is the cap on in-flight re-index runs.
ALTER TABLE sources ADD COLUMN reindex text NULL CHECK (reindex IN ('keep', 'failed'));

-- Entries the owner deleted, remembered per supporting source so a re-run of that same source does
-- not bring them back. Another source naming the same thing creates the entry as usual. Rows go
-- with the source and with the account (both foreign keys cascade).
CREATE TABLE removed_entries (
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type text NOT NULL,
    natural_key text NOT NULL,
    removed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, type, natural_key)
);
CREATE INDEX removed_entries_user_idx ON removed_entries (user_id);
