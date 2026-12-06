-- SQLite counterpart of Postgres migration 0037: claim fencing token and last defer time.
ALTER TABLE jobs ADD COLUMN claim_token uuid TEXT;
ALTER TABLE jobs ADD COLUMN deferred_at timestamptz TEXT;
