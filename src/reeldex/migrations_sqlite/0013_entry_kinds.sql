-- SQLite counterpart of Postgres migration 0040 (kinds of entries, see entrykinds.py).
CREATE TABLE kinds (
    id uuid TEXT PRIMARY KEY DEFAULT (gen_random_uuid()),
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label text NOT NULL,
    label_key text NOT NULL,
    shape text NOT NULL CHECK (shape IN ('thing', 'howto', 'note')),
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    UNIQUE (user_id, label_key)
);
ALTER TABLE entries ADD COLUMN kind_id uuid TEXT NULL REFERENCES kinds(id) ON DELETE SET NULL;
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

UPDATE entries SET kind_id = (
    SELECT k.id FROM kinds k WHERE k.user_id = entries.user_id
    AND k.label_key = CASE entries.type WHEN 'tool' THEN 'tool' WHEN 'recipe' THEN 'recipe'
                      WHEN 'idea' THEN 'idea' END)
WHERE kind_id IS NULL AND type IN ('tool', 'recipe', 'idea');
