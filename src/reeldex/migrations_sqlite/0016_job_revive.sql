-- SQLite counterpart of Postgres migration 0044: revive failed jobs with a temporary cause.
ALTER TABLE jobs ADD COLUMN temporary boolean;
ALTER TABLE jobs ADD COLUMN revive_at timestamptz;
ALTER TABLE jobs ADD COLUMN revivals integer NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN first_failed_at timestamptz;
CREATE INDEX jobs_revive_idx ON jobs (revive_at) WHERE revive_at IS NOT NULL;
