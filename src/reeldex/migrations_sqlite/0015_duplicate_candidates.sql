-- Duplicate review page (duplicates.py): pairs of entries of one user and one type that look like
-- the same thing. The worker stores them; the owner decides on /duplicates. "Not the same" is
-- entry_pair_checks.decision = 'rejected', so a pair stays away even when it is found again.
-- dup_scanned_at: the updated_at of the entry when it was last compared. Different = compare again.
ALTER TABLE entries ADD COLUMN dup_scanned_at timestamptz;

CREATE TABLE duplicate_candidates (
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_a uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    entry_b uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    PRIMARY KEY (entry_a, entry_b),
    CHECK (entry_a < entry_b)
);
CREATE INDEX duplicate_candidates_user_idx ON duplicate_candidates (user_id);
CREATE INDEX duplicate_candidates_b_idx ON duplicate_candidates (entry_b);
