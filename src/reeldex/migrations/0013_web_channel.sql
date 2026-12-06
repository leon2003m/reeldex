-- Web share target (PWA) as a capture channel next to Matrix and Telegram. Drop-and-add keeps it
-- idempotent. Web origins have no chat to notify: the bots ignore them when deciding whether a
-- notification is delivered.
ALTER TABLE capture_origins DROP CONSTRAINT IF EXISTS capture_origins_channel_check;
ALTER TABLE capture_origins
    ADD CONSTRAINT capture_origins_channel_check
    CHECK (channel IN ('matrix', 'telegram', 'web'));
