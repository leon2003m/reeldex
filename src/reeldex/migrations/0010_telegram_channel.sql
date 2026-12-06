-- Telegram as a second capture channel next to Matrix: widen the channel check on
-- capture_origins. Drop-and-add keeps it idempotent. source_notes.channel has no check, and
-- reply_entry_maps keys on (room_id, event_id, source_id) where Matrix room ids start with '!'
-- and Telegram ones are numeric chat ids, so the two cannot collide.
ALTER TABLE capture_origins DROP CONSTRAINT IF EXISTS capture_origins_channel_check;
ALTER TABLE capture_origins
    ADD CONSTRAINT capture_origins_channel_check CHECK (channel IN ('matrix', 'telegram'));
