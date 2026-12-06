-- SQLite counterpart of Postgres migration 0036.
ALTER TABLE capture_origins ADD COLUMN notify_attempts integer NOT NULL DEFAULT 0;
