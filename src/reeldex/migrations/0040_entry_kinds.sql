-- Kinds of entries (entrykinds.py): an open, per-user vocabulary inside the fixed shapes
-- thing (type tool), howto (type recipe) and note (type idea). label is the first spelling,
-- label_key its folded form (matching and the filter URL). An entry points at its kind; places
-- have none. The seed kinds are given to every existing user here, new accounts get them from
-- entrykinds.ensure_seeds. Entries of the old types get the seed kind of their type, so old data
-- needs no hand edit: a recipe is a how-to of kind "recipe".
CREATE TABLE kinds (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label text NOT NULL,
    label_key text NOT NULL,
    shape text NOT NULL CHECK (shape IN ('thing', 'howto', 'note')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, label_key)
);
ALTER TABLE entries ADD COLUMN kind_id uuid NULL REFERENCES kinds(id) ON DELETE SET NULL;
CREATE INDEX entries_kind_idx ON entries (user_id, kind_id);

INSERT INTO kinds (id, user_id, label, label_key, shape)
SELECT gen_random_uuid(), u.id, s.label, s.label_key, s.shape FROM users u CROSS JOIN (
    SELECT 'tool' AS label, 'tool' AS label_key, 'thing' AS shape
    UNION ALL SELECT 'product', 'product', 'thing'
    UNION ALL SELECT 'hardware', 'hardware', 'thing'
    UNION ALL SELECT 'model', 'model', 'thing'
    UNION ALL SELECT 'recipe', 'recipe', 'howto'
    UNION ALL SELECT 'routine', 'routine', 'howto'
    UNION ALL SELECT 'technique', 'technique', 'howto'
    UNION ALL SELECT 'how-to', 'how to', 'howto'
    UNION ALL SELECT 'idea', 'idea', 'note'
) s;

UPDATE entries SET kind_id = k.id FROM kinds k
WHERE k.user_id = entries.user_id AND entries.kind_id IS NULL
  AND k.label_key = CASE entries.type WHEN 'tool' THEN 'tool' WHEN 'recipe' THEN 'recipe'
                    WHEN 'idea' THEN 'idea' END;
