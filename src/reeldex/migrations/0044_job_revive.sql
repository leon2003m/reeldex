-- Failed jobs with a temporary cause start again by themselves (queue.revive_failed).
-- temporary: how the failure was classified; NULL = not classified (rows from before).
-- revive_at: when to requeue the failed job; NULL = never.
-- revivals, first_failed_at: how often it was revived and since when it has been failing.
ALTER TABLE jobs ADD COLUMN temporary boolean;
ALTER TABLE jobs ADD COLUMN revive_at timestamptz;
ALTER TABLE jobs ADD COLUMN revivals integer NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN first_failed_at timestamptz;
CREATE INDEX jobs_revive_idx ON jobs (revive_at) WHERE revive_at IS NOT NULL;
