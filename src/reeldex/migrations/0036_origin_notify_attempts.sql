-- Failed delivery attempts of the current notification to this origin. The bots give up on an
-- origin after a bounded number of attempts, so one dead room cannot block the outbox forever.
ALTER TABLE capture_origins ADD COLUMN notify_attempts integer NOT NULL DEFAULT 0;
