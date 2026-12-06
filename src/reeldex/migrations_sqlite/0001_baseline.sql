-- SQLite baseline: the Postgres schema as it stands after migration 0029, in one file.
--
-- Mapping (see reeldex/sqlite_db.py for the value side):
--   uuid / timestamptz / jsonb / date / time  ->  declared "<name> TEXT". The first word is the
--       converter key (sqlite3 detect_types), the TEXT word gives the column TEXT affinity.
--       Timestamps are UTC ISO-8601 "YYYY-MM-DD HH:MM:SS.ffffff+00:00" (sorts as text).
--   boolean -> boolean (0/1, converted back to bool); bytea -> bytea BLOB
--   now()   -> strftime('%Y-%m-%d %H:%M:%f+00:00', 'now') as column default
--   regex CHECKs (~) -> length() + GLOB
--   GENERATED ALWAYS AS IDENTITY (ask_messages.seq) -> AFTER INSERT trigger (single writer)
--   plpgsql triggers -> SQLite triggers
-- Not here (searched in Python instead): sqlite-vec index for entries.embedding (stored as a float32
-- BLOB for now) and the FTS5 tables replacing the tsvector GIN indexes of PG migration 0007.
-- New PG migrations need a matching change in this set: tests/test_schema_parity.py checks it.

CREATE TABLE users (
    id uuid TEXT PRIMARY KEY,
    name text NOT NULL UNIQUE,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    language text NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'de')),
    avatar_token text CHECK (avatar_token IS NULL
        OR (length(avatar_token) = 32 AND avatar_token NOT GLOB '*[^0-9a-f]*')),
    display_name text,
    disabled_at timestamptz TEXT
);

CREATE TABLE sources (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_key text NOT NULL,
    url text NOT NULL,
    platform text NOT NULL,
    title text,
    author text,
    caption text,
    duration_s real,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'processing', 'done', 'failed')),
    error text,
    meta jsonb TEXT NOT NULL DEFAULT '{}',
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    updated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    summary text,
    -- 'rx-' + 6 random chars from an alphabet without 0/o/1/l/i (PG: reeldex_new_ref())
    ref text NOT NULL DEFAULT ('rx-'
        || substr('abcdefghjkmnpqrstuvwxyz23456789', 1 + abs(random()) % 31, 1)
        || substr('abcdefghjkmnpqrstuvwxyz23456789', 1 + abs(random()) % 31, 1)
        || substr('abcdefghjkmnpqrstuvwxyz23456789', 1 + abs(random()) % 31, 1)
        || substr('abcdefghjkmnpqrstuvwxyz23456789', 1 + abs(random()) % 31, 1)
        || substr('abcdefghjkmnpqrstuvwxyz23456789', 1 + abs(random()) % 31, 1)
        || substr('abcdefghjkmnpqrstuvwxyz23456789', 1 + abs(random()) % 31, 1)),
    reindex text CHECK (reindex IN ('keep', 'failed')),
    UNIQUE (user_id, source_key)
);
CREATE UNIQUE INDEX sources_ref_key ON sources (ref);
-- (full-text index: 0002_search.sql) title, author, caption, summary

CREATE TABLE media_assets (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('video', 'audio', 'frame')),
    path text NOT NULL,
    expires_at timestamptz TEXT,
    keep boolean NOT NULL DEFAULT 0,
    meta jsonb TEXT NOT NULL DEFAULT '{}',
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
CREATE INDEX media_assets_source_idx ON media_assets (source_id, kind);

CREATE TABLE transcripts (
    source_id uuid TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    language text,
    segments jsonb TEXT NOT NULL DEFAULT '[]',
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
-- (full-text index: 0002_search.sql) the segment texts

CREATE TABLE ocr_texts (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    frame_id uuid TEXT REFERENCES media_assets(id) ON DELETE CASCADE,
    text text NOT NULL
);

-- SQLite resolves foreign keys at DML time, so entry_images and entries may reference each other.
CREATE TABLE entry_images (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_id uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    token text NOT NULL UNIQUE CHECK (length(token) = 32 AND token NOT GLOB '*[^0-9a-f]*'),
    width int NOT NULL,
    height int NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
CREATE INDEX entry_images_entry_idx ON entry_images (entry_id, created_at);

CREATE TABLE entries (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type text NOT NULL CHECK (type IN ('tool', 'place', 'idea', 'recipe')),
    natural_key text NOT NULL,
    payload jsonb TEXT NOT NULL DEFAULT '{}',
    confidence real,
    embedding bytea BLOB,  -- float32[1024]; cosine search is done in Python (web/queries.py)
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    updated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    lat real,
    lon real,
    geo_label text,
    geo_source text,
    geo_confidence text CHECK (geo_confidence IS NULL OR geo_confidence IN ('exact', 'city')),
    geocoded_at timestamptz TEXT,
    geo_query text,
    cover_image_id uuid TEXT REFERENCES entry_images(id) ON DELETE SET NULL,
    dates_checked_at timestamptz TEXT,
    dates_checks integer NOT NULL DEFAULT 0,
    event_type text,
    event_type_checked_at timestamptz TEXT,
    event_type_checks integer NOT NULL DEFAULT 0,
    UNIQUE (user_id, type, natural_key)
);
CREATE INDEX entries_geo_idx ON entries (user_id) WHERE lat IS NOT NULL;
-- (full-text index: 0002_search.sql) payload title/name/summary/description/category/city/address

CREATE TABLE evidence (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_id uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    t_start real,
    t_end real,
    frame_id uuid TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    quote text,
    confidence real
);
CREATE INDEX evidence_entry_idx ON evidence (entry_id);
CREATE INDEX evidence_source_idx ON evidence (source_id);

CREATE TABLE links (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    url text NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    fetched_text text,
    final_url text,
    title text,
    error text,
    UNIQUE (source_id, url)
);

CREATE TABLE jobs (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    stage text NOT NULL,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'done', 'failed')),
    attempts int NOT NULL DEFAULT 0,
    max_attempts int NOT NULL DEFAULT 4,
    last_error text,
    run_after timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    locked_at timestamptz TEXT,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    updated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    UNIQUE (source_id, stage)
);
CREATE INDEX jobs_claim_idx ON jobs (run_after) WHERE state = 'queued';

CREATE TABLE memory_sync (
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    object_kind text NOT NULL,
    object_id uuid TEXT NOT NULL,
    sink text NOT NULL,
    external_id text,
    synced_hash text,
    PRIMARY KEY (object_kind, object_id, sink)
);

CREATE TABLE frame_descriptions (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    frame_id uuid TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    description text NOT NULL,
    UNIQUE (source_id, frame_id)
);

CREATE TABLE extractions (
    source_id uuid TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    result jsonb TEXT NOT NULL,
    model text,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);

CREATE TABLE capture_origins (
    id uuid TEXT PRIMARY KEY,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    channel text NOT NULL CHECK (channel IN ('matrix', 'telegram', 'web')),
    room_id text NOT NULL,
    event_id text NOT NULL,
    reaction_event_id text,
    reaction_key text,
    notified_notification_id uuid TEXT,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    UNIQUE (source_id, channel, room_id, event_id)
);
CREATE INDEX capture_origins_source_idx ON capture_origins (source_id);

CREATE TABLE notifications (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('done', 'failed')),
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    sent_at timestamptz TEXT
);
CREATE INDEX notifications_unsent_idx ON notifications (created_at) WHERE sent_at IS NULL;

CREATE TABLE source_notes (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    channel text NOT NULL DEFAULT 'matrix',
    room_id text NOT NULL,
    event_id text NOT NULL,
    body text NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    UNIQUE (source_id, channel, room_id, event_id)
);
CREATE INDEX source_notes_source_idx ON source_notes (source_id, created_at, id);
-- (full-text index: 0002_search.sql) body

CREATE TABLE reply_entry_maps (
    room_id text NOT NULL,
    event_id text NOT NULL,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    entry_ids jsonb TEXT NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (room_id, event_id, source_id)
);
CREATE INDEX reply_entry_maps_source_idx ON reply_entry_maps (source_id, created_at);

CREATE TABLE ask_chats (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title text NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    updated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
CREATE INDEX ask_chats_user_idx ON ask_chats (user_id, updated_at DESC, id);

CREATE TABLE ask_messages (
    id uuid TEXT PRIMARY KEY,
    seq bigint,  -- filled by the trigger below (PG: GENERATED ALWAYS AS IDENTITY)
    chat_id uuid TEXT NOT NULL REFERENCES ask_chats(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('user', 'assistant')),
    content jsonb TEXT NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
CREATE INDEX ask_messages_chat_idx ON ask_messages (chat_id, seq);
CREATE TRIGGER ask_messages_seq AFTER INSERT ON ask_messages
BEGIN
    UPDATE ask_messages
    SET seq = (SELECT coalesce(max(seq), 0) + 1 FROM ask_messages)
    WHERE rowid = NEW.rowid;
END;

CREATE TABLE user_identities (
    channel text NOT NULL CHECK (channel IN ('web', 'matrix', 'telegram')),
    identity text NOT NULL,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (channel, identity)
);
CREATE INDEX user_identities_user_idx ON user_identities (user_id);

CREATE TABLE purge_items (
    id uuid TEXT PRIMARY KEY,
    kind text NOT NULL
        CHECK (kind IN ('media_dir', 'vault_note', 'vault_note_kept', 'memory_doc', 'entry_image')),
    target text NOT NULL,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'failed')),
    attempts int NOT NULL DEFAULT 0,
    last_error text,
    run_after timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    UNIQUE (kind, target)
);
CREATE INDEX purge_items_due_idx ON purge_items (run_after) WHERE state = 'queued';

-- PG gen_random_uuid() as a v4 expression
CREATE TRIGGER entry_images_purge BEFORE DELETE ON entry_images
BEGIN
    INSERT INTO purge_items (id, kind, target)
    VALUES (lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4'
                  || substr(hex(randomblob(2)), 2) || '-'
                  || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2)
                  || '-' || hex(randomblob(6))),
            'entry_image', OLD.user_id || '/' || OLD.token)
    ON CONFLICT (kind, target) DO NOTHING;
END;

CREATE TABLE entry_notes (
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_id uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    body text NOT NULL CHECK (length(body) BETWEEN 1 AND 2000),
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    updated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (user_id, entry_id)
);
CREATE INDEX entry_notes_entry_idx ON entry_notes (entry_id);

CREATE TABLE entry_auto_photos (
    entry_id uuid TEXT PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('set', 'none', 'dismissed')),
    token text UNIQUE
        CHECK (token IS NULL OR (length(token) = 32 AND token NOT GLOB '*[^0-9a-f]*')),
    width int,
    height int,
    source text CHECK (source IN ('wikidata', 'commons', 'website')),
    page_url text,
    author text,
    licence text,
    licence_url text,
    tried_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    CHECK ((state = 'set') = (token IS NOT NULL))
);
CREATE INDEX entry_auto_photos_user_idx ON entry_auto_photos (user_id);

CREATE TRIGGER entry_auto_photos_purge BEFORE DELETE ON entry_auto_photos
WHEN OLD.token IS NOT NULL
BEGIN
    INSERT INTO purge_items (id, kind, target)
    VALUES (lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4'
                  || substr(hex(randomblob(2)), 2) || '-'
                  || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2)
                  || '-' || hex(randomblob(6))),
            'entry_image', OLD.user_id || '/' || OLD.token)
    ON CONFLICT (kind, target) DO NOTHING;
END;

CREATE TABLE removed_entries (
    source_id uuid TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type text NOT NULL,
    natural_key text NOT NULL,
    removed_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (source_id, type, natural_key)
);
CREATE INDEX removed_entries_user_idx ON removed_entries (user_id);

CREATE TABLE entry_dates (
    id uuid TEXT PRIMARY KEY,
    entry_id uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    starts_on date TEXT NOT NULL,
    ends_on date TEXT NOT NULL,
    start_time time TEXT,
    end_time time TEXT,
    label text NOT NULL DEFAULT '',
    year_assumed boolean NOT NULL DEFAULT 0,
    origin text NOT NULL CHECK (origin IN ('extracted', 'manual', 'web')),
    source_id uuid TEXT REFERENCES sources(id) ON DELETE SET NULL,
    extracted_key text,
    dismissed_at timestamptz TEXT,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    updated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    web_url text,
    dismissed_by text CHECK (dismissed_by IN ('web')),
    CHECK (ends_on >= starts_on),
    CHECK (end_time IS NULL OR start_time IS NOT NULL),
    CHECK (end_time IS NULL OR ends_on > starts_on OR end_time >= start_time)
);
CREATE INDEX entry_dates_entry_idx ON entry_dates (entry_id);
CREATE INDEX entry_dates_user_idx ON entry_dates (user_id, ends_on) WHERE dismissed_at IS NULL;
CREATE UNIQUE INDEX entry_dates_extracted_uq ON entry_dates (entry_id, extracted_key)
    WHERE extracted_key IS NOT NULL;
CREATE TRIGGER entry_dates_touch AFTER UPDATE ON entry_dates
BEGIN
    UPDATE entry_dates SET updated_at = strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')
    WHERE id = NEW.id;
END;

CREATE TABLE entry_aliases (
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type text NOT NULL,
    natural_key text NOT NULL,
    entry_id uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (user_id, type, natural_key)
);
CREATE INDEX entry_aliases_entry_idx ON entry_aliases (entry_id);

CREATE TABLE calendar_accounts (
    user_id uuid TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    username text NOT NULL UNIQUE
        CHECK (length(username) = 14 AND substr(username, 1, 2) = 'rx'
               AND substr(username, 3) NOT GLOB '*[^a-z2-7]*'),
    token_hash text NOT NULL,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    rotated_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);

CREATE TABLE entry_pair_checks (
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_a uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    entry_b uuid TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    decision text NOT NULL CHECK (decision IN ('different', 'undecided', 'rejected')),
    reason text NOT NULL DEFAULT '',
    signature text NOT NULL DEFAULT '',
    attempts integer NOT NULL DEFAULT 1,
    checked_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    PRIMARY KEY (entry_a, entry_b),
    CHECK (entry_a < entry_b)
);
CREATE INDEX entry_pair_checks_user_idx ON entry_pair_checks (user_id);

CREATE TABLE auto_merges (
    id uuid TEXT PRIMARY KEY,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kept_id uuid TEXT NOT NULL,
    kept_name text NOT NULL,
    merged_id uuid TEXT NOT NULL,
    merged_name text NOT NULL,
    decided_by text NOT NULL CHECK (decided_by IN ('rule', 'llm')),
    reason text NOT NULL DEFAULT '',
    distance_m real,
    created_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now'))
);
CREATE INDEX auto_merges_user_idx ON auto_merges (user_id, created_at DESC);

CREATE TABLE entry_websites (
    entry_id uuid TEXT PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('set', 'none')),
    url text,
    source text CHECK (source IN ('osm', 'wikidata', 'source', 'search', 'agent')),
    food boolean NOT NULL DEFAULT 0,
    checked_at timestamptz TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f+00:00', 'now')),
    menu_state text CHECK (menu_state IN ('set', 'none')),
    menu_url text,
    menu_kind text CHECK (menu_kind IN ('html', 'pdf')),
    menu_text text,
    menu_pdf bytea BLOB,
    menu_hash text,
    menu_fetched_at timestamptz TEXT,
    menu_checked_at timestamptz TEXT,
    menu_fails integer NOT NULL DEFAULT 0,
    CHECK ((state = 'set') = (url IS NOT NULL)),
    CHECK ((menu_state = 'set') = (menu_url IS NOT NULL))
);
CREATE INDEX entry_websites_user_idx ON entry_websites (user_id);
