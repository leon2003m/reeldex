-- SQLite counterpart of Postgres migration 0038: the owner's triage state of an entry.
ALTER TABLE entries
    ADD COLUMN status text NOT NULL DEFAULT 'new'
        CHECK (status IN ('new', 'to_evaluate', 'done', 'dropped'));
CREATE INDEX entries_user_status_idx ON entries (user_id, status);
