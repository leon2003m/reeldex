-- Matrix capture channel: where a source was captured from, and the bot's notification outbox.
-- sources.summary is also added by another work package; IF NOT EXISTS keeps both orders safe.
ALTER TABLE sources ADD COLUMN IF NOT EXISTS summary text;

CREATE TABLE capture_origins (
    id uuid PRIMARY KEY,
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id),
    channel text NOT NULL CHECK (channel IN ('matrix')),
    room_id text NOT NULL,
    event_id text NOT NULL,
    -- bot's current status reaction (⏳/✅/❌) on the original event, so it can be redacted
    reaction_event_id text,
    reaction_key text,
    -- last notification already delivered to this origin (idempotent after a bot restart)
    notified_notification_id uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, channel, room_id, event_id)
);
CREATE INDEX capture_origins_source_idx ON capture_origins (source_id);

CREATE TABLE notifications (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('done', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz
);
CREATE INDEX notifications_unsent_idx ON notifications (created_at) WHERE sent_at IS NULL;
