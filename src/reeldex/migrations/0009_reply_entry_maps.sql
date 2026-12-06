-- Which entries a bot reply listed under which number, so that a reply like "weg 2 4" removes
-- exactly those entries. Numbers are never trusted without this mapping. Idempotent.
CREATE TABLE IF NOT EXISTS reply_entry_maps (
    room_id text NOT NULL,
    event_id text NOT NULL,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    entry_ids jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, event_id, source_id)
);
CREATE INDEX IF NOT EXISTS reply_entry_maps_source_idx ON reply_entry_maps (source_id, created_at);
