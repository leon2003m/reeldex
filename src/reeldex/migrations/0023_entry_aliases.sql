-- Merged entries. When the owner merges entry B into entry A (the same real thing, extracted from
-- two videos under two names), B's natural_key becomes an alias of A: a re-run of a video that
-- extracts the old name lands on A (stages/upsert.py) instead of creating B again.
--
-- One row says that (user_id, type, natural_key) belongs to an entry; at most one entry per key.
-- A real entry row with that natural_key always wins over an alias. Rows go with the entry and
-- with the account (both foreign keys cascade). Deleting the kept entry records its aliases in
-- removed_entries per supporting source, like its own key (removal.py).
CREATE TABLE entry_aliases (
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type text NOT NULL,
    natural_key text NOT NULL,
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, type, natural_key)
);
CREATE INDEX entry_aliases_entry_idx ON entry_aliases (entry_id);
