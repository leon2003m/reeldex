-- Media lifecycle: the retention sweep (retention.py) deletes expired video files and stamps the
-- asset row with deleted_at instead of removing it, so the app can tell "expired" from "never had".
ALTER TABLE media_assets ADD COLUMN deleted_at timestamptz;

-- Grace period: until now nothing read expires_at, so old rows may already be past it. Without
-- this the first sweep would delete the whole backlog at once. Every existing video that is not
-- kept gets at least 14 days from the moment this migration runs.
UPDATE media_assets
   SET expires_at = GREATEST(expires_at, now() + interval '14 days')
 WHERE kind = 'video' AND keep = false AND expires_at IS NOT NULL
   AND source_id IN (SELECT id FROM sources WHERE platform <> 'file');

-- An upload has no origin URL to fetch again, so its video never expires.
UPDATE media_assets SET expires_at = NULL
 WHERE kind = 'video'
   AND source_id IN (SELECT id FROM sources WHERE platform = 'file');
