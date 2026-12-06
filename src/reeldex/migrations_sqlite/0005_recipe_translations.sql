-- SQLite counterpart of Postgres migration 0032 (same table, own numbering): the cache of recipe
-- translations, keyed by entry + language + hash of the translated recipe text.
CREATE TABLE recipe_translations (
    entry_id uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    lang text NOT NULL CHECK (lang IN ('en', 'de')),
    src_hash text NOT NULL,
    payload jsonb TEXT NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (entry_id, lang, src_hash)
);
CREATE INDEX recipe_translations_user_idx ON recipe_translations (user_id);
