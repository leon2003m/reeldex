-- Collections: named lists a user puts entries in ("Rome trip", "Weeknight dinners"). A collection
-- belongs to one user; collection_entries carries the user id too so every query can name it.
-- Gone with the account; removing an entry or a collection only drops the link rows.
CREATE TABLE collections (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX collections_user_name_idx ON collections (user_id, lower(name));

CREATE TABLE collection_entries (
    collection_id uuid NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (collection_id, entry_id)
);
CREATE INDEX collection_entries_entry_idx ON collection_entries (entry_id);
CREATE INDEX collection_entries_user_idx ON collection_entries (user_id);
