-- Event type of an entry (eventtype.py): a short free-text label the model coins ("what kind of
-- event is this"), shown as a filter chip on the calendar. NULL until the worker has set it.
--
-- event_type_checked_at / event_type_checks: when the worker last tried and how many unsuccessful
-- tries (unusable answer) an entry has had, so a bad entry cannot loop forever. An outage of the
-- model never sets them.
ALTER TABLE entries ADD COLUMN event_type text NULL;
ALTER TABLE entries ADD COLUMN event_type_checked_at timestamptz NULL;
ALTER TABLE entries ADD COLUMN event_type_checks integer NOT NULL DEFAULT 0;
