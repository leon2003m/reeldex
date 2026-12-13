-- SQLite counterpart of Postgres migration 0039: deleted_at stamp and the 14-day grace period
-- for existing video rows (see the Postgres file for the reason).
ALTER TABLE media_assets ADD COLUMN deleted_at timestamptz TEXT;

UPDATE media_assets
   SET expires_at = MAX(expires_at, strftime('%Y-%m-%d %H:%M:%f+00:00', 'now', '+14 days'))
 WHERE kind = 'video' AND keep = 0 AND expires_at IS NOT NULL
   AND source_id IN (SELECT id FROM sources WHERE platform <> 'file');

UPDATE media_assets SET expires_at = NULL
 WHERE kind = 'video'
   AND source_id IN (SELECT id FROM sources WHERE platform = 'file');
