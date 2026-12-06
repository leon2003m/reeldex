-- The event type step now also reads the video an entry comes from (eventtype.py). Labels coined
-- without that context are cleared here so the worker names every dated entry again.
UPDATE entries SET event_type = NULL, event_type_checked_at = NULL, event_type_checks = 0
WHERE event_type IS NOT NULL OR event_type_checks > 0;
