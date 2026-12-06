-- Who may act as which user. The identity is what the channel itself guarantees and never reuses:
-- the Keycloak subject (web), the Matrix ID, the numeric Telegram ID.
CREATE TABLE user_identities (
    channel text NOT NULL CHECK (channel IN ('web', 'matrix', 'telegram')),
    identity text NOT NULL,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel, identity)
);
CREATE INDEX user_identities_user_idx ON user_identities (user_id);

ALTER TABLE users
    ADD COLUMN display_name text,   -- shown in the UI; a label only, never used to identify anyone
    ADD COLUMN disabled_at timestamptz;   -- set: no login and no capture on any channel
