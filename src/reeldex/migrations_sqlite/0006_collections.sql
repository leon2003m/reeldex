-- SQLite counterpart of Postgres migration 0033 (same tables, own numbering): collections, the
-- named lists of a user's entries.
CREATE TABLE collections (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name text NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    updated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
CREATE UNIQUE INDEX collections_user_name_idx ON collections (user_id, lower(name));

CREATE TABLE collection_entries (
    collection_id uuid TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    entry_id uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    added_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (collection_id, entry_id)
);
CREATE INDEX collection_entries_entry_idx ON collection_entries (entry_id);
CREATE INDEX collection_entries_user_idx ON collection_entries (user_id);
