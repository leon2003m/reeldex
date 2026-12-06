-- SQLite counterpart of Postgres migration 0034: when a job first waited for the model server.
ALTER TABLE jobs ADD COLUMN deferred_since timestamptz TEXT;
