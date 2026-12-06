-- Dates of an entry: when a place (a Christmas market), tool, idea or recipe is on. One entry can
-- carry several date ranges (two weekends, a market open for four weeks). Per-user like the
-- other tables: every read filters on user_id, nothing is shared, and a row goes with its entry
-- and with its account (both foreign keys cascade).
--
-- A row is one range of whole days, starts_on to ends_on INCLUSIVE (a single day has both equal).
-- It is all-day unless times are known. Times and dates are floating local time (the wall clock
-- of the place; no zone is stored): a calendar export attaches the zone it wants.
--
-- `id` is the stable id of the range (a calendar UID: the same value for the life of the row, never
-- reused) and `updated_at` moves on every change (a trigger, so any writer keeps it honest).
--
--   origin       extracted  the pipeline found it in a video
--                manual     the owner added it, or changed an extracted one (it is theirs now:
--                           a re-run of the source never overwrites it)
--   source_id    the video an extracted range came from (kept when the owner edits it)
--   extracted_key  'YYYY-MM-DD/YYYY-MM-DD' of the range as extracted, never changed afterwards. It
--                is how a re-run of a source recognises a range it already stored, even one the
--                owner moved to other dates, so nothing is duplicated.
--   year_assumed the video named no year and it was taken from the video's publish date
--   dismissed_at the owner removed it. The row stays as a tombstone (hidden from every read) so a
--                re-run does not bring it back and a calendar sync can see the deletion.
CREATE TABLE entry_dates (
    id uuid PRIMARY KEY,
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    starts_on date NOT NULL,
    ends_on date NOT NULL,
    start_time time NULL,
    end_time time NULL,
    label text NOT NULL DEFAULT '',
    year_assumed boolean NOT NULL DEFAULT false,
    origin text NOT NULL CHECK (origin IN ('extracted', 'manual')),
    source_id uuid NULL REFERENCES sources(id) ON DELETE SET NULL,
    extracted_key text NULL,
    dismissed_at timestamptz NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (ends_on >= starts_on),
    CHECK (end_time IS NULL OR start_time IS NOT NULL),
    CHECK (end_time IS NULL OR ends_on > starts_on OR end_time >= start_time)
);
CREATE INDEX entry_dates_entry_idx ON entry_dates (entry_id);
CREATE INDEX entry_dates_user_idx ON entry_dates (user_id, ends_on) WHERE dismissed_at IS NULL;
CREATE UNIQUE INDEX entry_dates_extracted_uq ON entry_dates (entry_id, extracted_key)
    WHERE extracted_key IS NOT NULL;

CREATE FUNCTION entry_dates_touch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END
$$;

CREATE TRIGGER entry_dates_touch BEFORE UPDATE ON entry_dates
    FOR EACH ROW EXECUTE FUNCTION entry_dates_touch();
