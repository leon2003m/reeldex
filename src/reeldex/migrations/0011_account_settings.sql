-- Per-user web account settings: UI language and avatar photo.
-- language: 'en' (default) or 'de'; labels only, content stays as stored.
-- avatar_token: random hex naming the current files <avatar dir>/<user id>/<token>-{256,64}.webp
-- (NULL = no photo, the UI shows the initial). Idempotent.
ALTER TABLE users ADD COLUMN IF NOT EXISTS language text NOT NULL DEFAULT 'en'
    CHECK (language IN ('en', 'de'));
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_token text
    CHECK (avatar_token IS NULL OR avatar_token ~ '^[0-9a-f]{32}$');
