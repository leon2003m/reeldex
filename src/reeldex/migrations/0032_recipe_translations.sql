-- Cache of recipe translations (web/recipe_translate.py): derived data, never an edit of the entry.
-- One row per entry and language. src_hash is the hash of the recipe text that was translated:
-- when the entry is edited or extracted again the hash differs, the row is not used and a new
-- translation replaces it. Gone with the entry or the account.
CREATE TABLE recipe_translations (
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    lang text NOT NULL CHECK (lang IN ('en', 'de')),
    src_hash text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entry_id, lang, src_hash)
);
CREATE INDEX recipe_translations_user_idx ON recipe_translations (user_id);
