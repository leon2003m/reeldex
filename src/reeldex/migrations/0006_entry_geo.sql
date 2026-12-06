-- Coordinates for place entries (stage `geocode`, Photon). Idempotent.
-- lat/lon NULL means "not resolved": the geocoder never guesses.
-- geo_confidence: 'exact' = the named place (or its street address) was found in the right
--   city/country; 'city' = only the city resolved, so lat/lon is the city centre (show as area,
--   not as a pin on the place itself).
-- geo_label: Photon's display name of the accepted result; geo_source: 'photon'.
-- geo_query: normalized query the last attempt used; the stage skips an entry whose query is
--   unchanged (also when it resolved to NULL), so re-runs do not re-geocode.
ALTER TABLE entries ADD COLUMN IF NOT EXISTS lat double precision;
ALTER TABLE entries ADD COLUMN IF NOT EXISTS lon double precision;
ALTER TABLE entries ADD COLUMN IF NOT EXISTS geo_label text;
ALTER TABLE entries ADD COLUMN IF NOT EXISTS geo_source text;
ALTER TABLE entries ADD COLUMN IF NOT EXISTS geo_confidence text;
ALTER TABLE entries ADD COLUMN IF NOT EXISTS geocoded_at timestamptz;
ALTER TABLE entries ADD COLUMN IF NOT EXISTS geo_query text;

DO $$ BEGIN
    ALTER TABLE entries ADD CONSTRAINT entries_geo_confidence_check
        CHECK (geo_confidence IS NULL OR geo_confidence IN ('exact', 'city'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

CREATE INDEX IF NOT EXISTS entries_geo_idx ON entries (user_id) WHERE lat IS NOT NULL;
