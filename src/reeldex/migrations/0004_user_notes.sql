-- Personal notes the owner attaches to a source (same message as the link, a Matrix reply to it,
-- or a short follow-up message). A table (not a column) keeps several notes in order, with the
-- Matrix event id for dedup of re-delivered events. Idempotent.
CREATE TABLE IF NOT EXISTS source_notes (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    channel text NOT NULL DEFAULT 'matrix',
    room_id text NOT NULL,
    event_id text NOT NULL,
    body text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, channel, room_id, event_id)
);
CREATE INDEX IF NOT EXISTS source_notes_source_idx ON source_notes (source_id, created_at, id);
