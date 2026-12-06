-- Automatic web verification of event dates (datecheck.py).
--
-- entry_dates.origin gets a third value:
--   web          a range the worker found on a web page and verified in code (the quote is on the
--                page, the entry's name stands beside it, the year is explicit or the page is for
--                this season). web_url is the page; it is also set on an extracted range that a
--                verified page confirmed.
-- dismissed_by tells who removed a range: NULL is the owner (or an old row), 'web' the worker,
-- which replaced the range by a verified one. Only the owner's removal keeps the worker away
-- from an entry. The row stays as a tombstone either way, so nothing is destroyed.
--
-- entries.dates_checked_at / dates_checks: when the worker last looked an entry up and how many
-- unsuccessful looks it has had, so a lookup is not repeated endlessly. An outage never sets them.
ALTER TABLE entry_dates DROP CONSTRAINT IF EXISTS entry_dates_origin_check;
ALTER TABLE entry_dates ADD CONSTRAINT entry_dates_origin_check
    CHECK (origin IN ('extracted', 'manual', 'web'));
ALTER TABLE entry_dates ADD COLUMN web_url text NULL;
ALTER TABLE entry_dates ADD COLUMN dismissed_by text NULL CHECK (dismissed_by IN ('web'));

ALTER TABLE entries ADD COLUMN dates_checked_at timestamptz NULL;
ALTER TABLE entries ADD COLUMN dates_checks integer NOT NULL DEFAULT 0;
