-- Calendar access (CalDAV, read-only): one login per person who switched it on in Settings.
-- `username` is random and says nothing about the person. `token_hash` is the bcrypt hash of a
-- random token that is shown once; the token itself is stored nowhere. Radicale (own container,
-- no database access) verifies logins against a users file derived from this table. Deleting the
-- account removes the row; the worker then removes the login and the calendar files.
CREATE TABLE calendar_accounts (
    user_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    username text NOT NULL UNIQUE CHECK (username ~ '^rx[a-z2-7]{12}$'),
    token_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    rotated_at timestamptz NOT NULL DEFAULT now()
);
