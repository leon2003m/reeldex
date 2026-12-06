-- The env allowlist (REELDEX_MATRIX_ALLOWLIST, ...) is only a first-run seed. This records which
-- identities it has seeded, so a user deleted later is not created again on the next bot start.
-- No user_id and no plain identity: only a hash of "channel:identity" outlives the account.
CREATE TABLE seeded_identities (
    key_hash text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);
