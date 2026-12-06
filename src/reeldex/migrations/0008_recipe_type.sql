-- Entry type 'recipe' (cooking / how-to-make-food content). Idempotent.
ALTER TABLE entries DROP CONSTRAINT IF EXISTS entries_type_check;
ALTER TABLE entries ADD CONSTRAINT entries_type_check
    CHECK (type IN ('tool', 'place', 'idea', 'recipe'));
