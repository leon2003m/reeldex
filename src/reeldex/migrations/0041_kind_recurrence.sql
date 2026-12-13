-- Recurrence gate for kinds (entrykinds.py): a coined label is a pending kind until a second
-- entry proposes it. A pending kind is never shown and does not count toward the kind limit.
-- An entry that proposed a pending kind sits on the default kind of its shape and remembers the
-- proposal in kind_proposal_id.
ALTER TABLE kinds ADD COLUMN state text NOT NULL DEFAULT 'active'
    CHECK (state IN ('active', 'pending'));
ALTER TABLE entries ADD COLUMN kind_proposal_id uuid NULL REFERENCES kinds(id) ON DELETE SET NULL;
CREATE INDEX entries_kind_proposal_idx ON entries (user_id, kind_proposal_id)
    WHERE kind_proposal_id IS NOT NULL;

-- Clean up libraries that were filed before: a coined kind (not a seed) with exactly one entry
-- becomes pending, and its entry moves to the default kind of the shape.
UPDATE entries SET kind_proposal_id = kind_id,
    kind_id = (SELECT d.id FROM kinds k JOIN kinds d ON d.user_id = k.user_id
               AND d.label_key = CASE k.shape WHEN 'thing' THEN 'tool' WHEN 'howto' THEN 'how to'
                                 ELSE 'idea' END
               WHERE k.id = entries.kind_id)
WHERE kind_id IN (
    SELECT k.id FROM kinds k
    WHERE k.label_key NOT IN ('tool', 'product', 'hardware', 'model', 'recipe', 'routine',
                              'technique', 'how to', 'idea')
      AND (SELECT count(*) FROM entries x WHERE x.kind_id = k.id) = 1);

UPDATE kinds SET state = 'pending'
WHERE id IN (SELECT kind_proposal_id FROM entries WHERE kind_proposal_id IS NOT NULL);
