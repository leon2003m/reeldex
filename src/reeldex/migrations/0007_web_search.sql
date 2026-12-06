-- Full-text indexes for the web UI search (`reeldex web`). 'simple' config: the content is
-- mixed German/English, so no stemming/stop words. The expressions here must match the ones in
-- src/reeldex/web/queries.py exactly for the planner to use the indexes. Idempotent.
CREATE INDEX IF NOT EXISTS sources_fts_idx ON sources USING gin (
    to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(author, '') || ' '
                || coalesce(caption, '') || ' ' || coalesce(summary, '')));

CREATE INDEX IF NOT EXISTS entries_fts_idx ON entries USING gin (
    to_tsvector('simple', coalesce(payload->>'title', '') || ' ' || coalesce(payload->>'name', '')
                || ' ' || coalesce(payload->>'summary', '') || ' '
                || coalesce(payload->>'description', '') || ' ' || coalesce(payload->>'category', '')
                || ' ' || coalesce(payload->>'city', '') || ' ' || coalesce(payload->>'address', '')));

CREATE INDEX IF NOT EXISTS source_notes_fts_idx ON source_notes USING gin (
    to_tsvector('simple', body));

CREATE INDEX IF NOT EXISTS transcripts_fts_idx ON transcripts USING gin (
    jsonb_to_tsvector('simple', segments, '["string"]'));
