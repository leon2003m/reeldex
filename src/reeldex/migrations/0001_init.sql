CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE users (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE sources (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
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
    meta jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, source_key)
);

CREATE TABLE media_assets (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('video', 'audio', 'frame')),
    path text NOT NULL,            -- relative to REELDEX_MEDIA_DIR, '/' separators
    expires_at timestamptz,
    keep boolean NOT NULL DEFAULT false,
    meta jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX media_assets_source_idx ON media_assets (source_id, kind);

CREATE TABLE transcripts (
    source_id uuid PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id),
    language text,
    segments jsonb NOT NULL DEFAULT '[]',
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ocr_texts (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    frame_id uuid REFERENCES media_assets(id) ON DELETE CASCADE,
    text text NOT NULL
);

CREATE TABLE entries (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    type text NOT NULL CHECK (type IN ('tool', 'place', 'idea')),
    natural_key text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}',
    confidence real,
    embedding vector(1024),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, type, natural_key)
);

CREATE TABLE evidence (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    entry_id uuid NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    t_start real,
    t_end real,
    frame_id uuid REFERENCES media_assets(id) ON DELETE SET NULL,
    quote text
);

CREATE TABLE links (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    url text NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    fetched_text text,
    UNIQUE (source_id, url)
);

CREATE TABLE jobs (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    stage text NOT NULL,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'done', 'failed')),
    attempts int NOT NULL DEFAULT 0,
    max_attempts int NOT NULL DEFAULT 4,
    last_error text,
    run_after timestamptz NOT NULL DEFAULT now(),
    locked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, stage)
);
CREATE INDEX jobs_claim_idx ON jobs (run_after) WHERE state = 'queued';

CREATE TABLE memory_sync (
    user_id uuid NOT NULL REFERENCES users(id),
    object_kind text NOT NULL,
    object_id uuid NOT NULL,
    sink text NOT NULL,
    external_id text,
    synced_hash text,
    PRIMARY KEY (object_kind, object_id, sink)
);
