-- Automatic duplicate merge (dedupe.py): which pairs of entries were looked at, and what merged.
--
-- entry_pair_checks: one row per pair of entries (entry_a < entry_b) that was compared and NOT
-- merged, so the pair is not looked at again and again.
--   different  the rules or the model said they are different things. Looked at again only when
--              one of the two changed (the `signature` of names, kind and position differs).
--   undecided  the model was unsure, answered badly, or the merge was refused (notes too long).
--              Asked again after dedupe_retry_after_s, at most three times, or when it changed.
--   rejected   the owner said "not the same". Never looked at again, whatever changes.
-- Both ids cascade: when either entry is gone (merged, deleted) its rows go.
CREATE TABLE entry_pair_checks (
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_a uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    entry_b uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    decision text NOT NULL CHECK (decision IN ('different', 'undecided', 'rejected')),
    reason text NOT NULL DEFAULT '',
    signature text NOT NULL DEFAULT '',
    attempts integer NOT NULL DEFAULT 1,
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entry_a, entry_b),
    CHECK (entry_a < entry_b)
);
CREATE INDEX entry_pair_checks_user_idx ON entry_pair_checks (user_id);

-- auto_merges: what the automatic merge did, for the owner and for the log. The ids are plain
-- (the merged entry no longer exists, the kept one may be deleted later); the names are copies.
CREATE TABLE auto_merges (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kept_id uuid NOT NULL,
    kept_name text NOT NULL,
    merged_id uuid NOT NULL,
    merged_name text NOT NULL,
    decided_by text NOT NULL CHECK (decided_by IN ('rule', 'llm')),
    reason text NOT NULL DEFAULT '',
    distance_m real,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX auto_merges_user_idx ON auto_merges (user_id, created_at DESC);
