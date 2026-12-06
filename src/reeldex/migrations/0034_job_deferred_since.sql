-- When a job first had to wait for an unavailable model server (cleared when it runs through or
-- fails). The worker fails the job once the wait passes llm_defer_max_s, so an outage cannot
-- keep a job queued forever without the owner hearing about it.
ALTER TABLE jobs ADD COLUMN deferred_since timestamptz;
