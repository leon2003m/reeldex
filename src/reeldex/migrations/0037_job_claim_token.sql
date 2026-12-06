-- claim_token: set by every claim, checked by complete/fail/defer, so a worker whose claim was
-- taken over (lock timeout) cannot finish or fail the job under the new owner.
-- deferred_at: the last time the job was deferred for an unavailable model server. A gap since
-- then means the outage ended, and the llm_defer_max_s budget starts over.
ALTER TABLE jobs ADD COLUMN claim_token uuid;
ALTER TABLE jobs ADD COLUMN deferred_at timestamptz;
