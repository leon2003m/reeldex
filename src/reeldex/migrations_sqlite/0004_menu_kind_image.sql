-- menu_kind 'image' (menu read by OCR from pictures, see the PostgreSQL migration 0031). SQLite
-- cannot change a CHECK in place: the table is rebuilt with the same columns (0001 + 0003).
CREATE TABLE entry_websites_new (
    entry_id uuid TEXT PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('set', 'none')),
    url text,
    source text CHECK (source IN ('osm', 'wikidata', 'source', 'search', 'agent')),
    food boolean NOT NULL DEFAULT 0,
    checked_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    menu_state text CHECK (menu_state IN ('set', 'none')),
    menu_url text,
    menu_kind text CHECK (menu_kind IN ('html', 'pdf', 'image')),
    menu_text text,
    menu_pdf bytea BLOB,
    menu_hash text,
    menu_fetched_at timestamptz TEXT,
    menu_checked_at timestamptz TEXT,
    menu_fails integer NOT NULL DEFAULT 0,
    menu_origin text NOT NULL DEFAULT 'site' CHECK (menu_origin IN ('site', 'portal')),
    menu_rules integer NOT NULL DEFAULT 0,
    CHECK ((state = 'set') = (url IS NOT NULL)),
    CHECK ((menu_state = 'set') = (menu_url IS NOT NULL))
);
INSERT INTO entry_websites_new (entry_id, user_id, state, url, source, food, checked_at,
    menu_state, menu_url, menu_kind, menu_text, menu_pdf, menu_hash, menu_fetched_at,
    menu_checked_at, menu_fails, menu_origin, menu_rules)
SELECT entry_id, user_id, state, url, source, food, checked_at, menu_state, menu_url, menu_kind,
    menu_text, menu_pdf, menu_hash, menu_fetched_at, menu_checked_at, menu_fails, menu_origin,
    menu_rules
FROM entry_websites;
DROP TABLE entry_websites;
ALTER TABLE entry_websites_new RENAME TO entry_websites;
CREATE INDEX entry_websites_user_idx ON entry_websites (user_id);
