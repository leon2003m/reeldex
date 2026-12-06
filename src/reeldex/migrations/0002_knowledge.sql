ALTER TABLE sources ADD COLUMN IF NOT EXISTS summary text;

-- one description per described keyframe (vision stage)
CREATE TABLE frame_descriptions (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id),
    source_id uuid NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    frame_id uuid NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    description text NOT NULL,
    UNIQUE (source_id, frame_id)
);

-- validated extract-stage output, consumed by upsert (one row per source)
CREATE TABLE extractions (
    source_id uuid PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id),
    result jsonb NOT NULL,
    model text,
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE links ADD COLUMN final_url text;
ALTER TABLE links ADD COLUMN title text;
ALTER TABLE links ADD COLUMN error text;

ALTER TABLE evidence ADD COLUMN confidence real;
CREATE INDEX evidence_entry_idx ON evidence (entry_id);
CREATE INDEX evidence_source_idx ON evidence (source_id);
