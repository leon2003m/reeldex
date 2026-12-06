-- SQLite counterpart of Postgres migration 0035: identities the env allowlist has seeded.
CREATE TABLE seeded_identities (
    key_hash text TEXT PRIMARY KEY,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
