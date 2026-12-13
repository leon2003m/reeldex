-- status: the owner's triage state of an entry, ONE field (no checklist, no task system).
-- new (default) | to_evaluate | done (tried / visited / cooked, by entry type) | dropped.
-- A column on the entry row, so a reprocess (which updates payload/confidence only) keeps it.
-- On a merge the kept entry's status wins unless it is still 'new' (see merge.py).
ALTER TABLE entries
    ADD COLUMN status text NOT NULL DEFAULT 'new'
        CHECK (status IN ('new', 'to_evaluate', 'done', 'dropped'));
CREATE INDEX entries_user_status_idx ON entries (user_id, status);
