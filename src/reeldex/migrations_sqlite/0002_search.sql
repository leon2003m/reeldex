-- Full-text search (FTS5), the counterpart of the Postgres tsvector indexes (migrations/0007).
-- One FTS table per searched table, rowid = the base table's rowid, kept current by triggers.
-- 'simple' in PG means no stemming and no stop words; unicode61 without diacritics folding is the
-- same. Queries go through web/queries.py (fts_query).

CREATE VIRTUAL TABLE fts_sources USING fts5(
    head, body, tokenize = "unicode61 remove_diacritics 0");
CREATE VIRTUAL TABLE fts_entries USING fts5(
    summary, rest, tokenize = "unicode61 remove_diacritics 0");
CREATE VIRTUAL TABLE fts_notes USING fts5(
    body, tokenize = "unicode61 remove_diacritics 0");
CREATE VIRTUAL TABLE fts_transcripts USING fts5(
    body, tokenize = "unicode61 remove_diacritics 0");

-- sources: head = title + author, body = caption + summary
CREATE TRIGGER fts_sources_ai AFTER INSERT ON sources BEGIN
    INSERT INTO fts_sources (rowid, head, body) VALUES (
        NEW.rowid,
        coalesce(NEW.title, '') || ' ' || coalesce(NEW.author, ''),
        coalesce(NEW.caption, '') || ' ' || coalesce(NEW.summary, ''));
END;
CREATE TRIGGER fts_sources_au AFTER UPDATE OF title, author, caption, summary ON sources BEGIN
    DELETE FROM fts_sources WHERE rowid = OLD.rowid;
    INSERT INTO fts_sources (rowid, head, body) VALUES (
        NEW.rowid,
        coalesce(NEW.title, '') || ' ' || coalesce(NEW.author, ''),
        coalesce(NEW.caption, '') || ' ' || coalesce(NEW.summary, ''));
END;
CREATE TRIGGER fts_sources_ad AFTER DELETE ON sources BEGIN
    DELETE FROM fts_sources WHERE rowid = OLD.rowid;
END;

-- entries: summary alone (for the snippet) and the other searched payload fields
CREATE TRIGGER fts_entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO fts_entries (rowid, summary, rest) VALUES (
        NEW.rowid,
        coalesce(NEW.payload->>'summary', ''),
        coalesce(NEW.payload->>'title', '') || ' ' || coalesce(NEW.payload->>'name', '') || ' '
        || coalesce(NEW.payload->>'description', '') || ' '
        || coalesce(NEW.payload->>'category', '') || ' ' || coalesce(NEW.payload->>'city', '')
        || ' ' || coalesce(NEW.payload->>'address', ''));
END;
CREATE TRIGGER fts_entries_au AFTER UPDATE OF payload ON entries BEGIN
    DELETE FROM fts_entries WHERE rowid = OLD.rowid;
    INSERT INTO fts_entries (rowid, summary, rest) VALUES (
        NEW.rowid,
        coalesce(NEW.payload->>'summary', ''),
        coalesce(NEW.payload->>'title', '') || ' ' || coalesce(NEW.payload->>'name', '') || ' '
        || coalesce(NEW.payload->>'description', '') || ' '
        || coalesce(NEW.payload->>'category', '') || ' ' || coalesce(NEW.payload->>'city', '')
        || ' ' || coalesce(NEW.payload->>'address', ''));
END;
CREATE TRIGGER fts_entries_ad AFTER DELETE ON entries BEGIN
    DELETE FROM fts_entries WHERE rowid = OLD.rowid;
END;

CREATE TRIGGER fts_notes_ai AFTER INSERT ON source_notes BEGIN
    INSERT INTO fts_notes (rowid, body) VALUES (NEW.rowid, NEW.body);
END;
CREATE TRIGGER fts_notes_au AFTER UPDATE OF body ON source_notes BEGIN
    DELETE FROM fts_notes WHERE rowid = OLD.rowid;
    INSERT INTO fts_notes (rowid, body) VALUES (NEW.rowid, NEW.body);
END;
CREATE TRIGGER fts_notes_ad AFTER DELETE ON source_notes BEGIN
    DELETE FROM fts_notes WHERE rowid = OLD.rowid;
END;

-- transcripts: the text of every segment (segments is a JSON array of {text, start, end, ...})
CREATE TRIGGER fts_transcripts_ai AFTER INSERT ON transcripts BEGIN
    INSERT INTO fts_transcripts (rowid, body) VALUES (
        NEW.rowid,
        coalesce((SELECT group_concat(j.value->>'text', ' ') FROM json_each(NEW.segments) j), ''));
END;
CREATE TRIGGER fts_transcripts_au AFTER UPDATE OF segments ON transcripts BEGIN
    DELETE FROM fts_transcripts WHERE rowid = OLD.rowid;
    INSERT INTO fts_transcripts (rowid, body) VALUES (
        NEW.rowid,
        coalesce((SELECT group_concat(j.value->>'text', ' ') FROM json_each(NEW.segments) j), ''));
END;
CREATE TRIGGER fts_transcripts_ad AFTER DELETE ON transcripts BEGIN
    DELETE FROM fts_transcripts WHERE rowid = OLD.rowid;
END;

-- rows that exist before this migration
INSERT INTO fts_sources (rowid, head, body)
    SELECT rowid, coalesce(title, '') || ' ' || coalesce(author, ''),
           coalesce(caption, '') || ' ' || coalesce(summary, '') FROM sources;
INSERT INTO fts_entries (rowid, summary, rest)
    SELECT rowid, coalesce(payload->>'summary', ''),
           coalesce(payload->>'title', '') || ' ' || coalesce(payload->>'name', '') || ' '
           || coalesce(payload->>'description', '') || ' ' || coalesce(payload->>'category', '')
           || ' ' || coalesce(payload->>'city', '') || ' ' || coalesce(payload->>'address', '')
    FROM entries;
INSERT INTO fts_notes (rowid, body) SELECT rowid, body FROM source_notes;
INSERT INTO fts_transcripts (rowid, body)
    SELECT rowid, coalesce((SELECT group_concat(j.value->>'text', ' ')
                            FROM json_each(transcripts.segments) j), '')
    FROM transcripts;
