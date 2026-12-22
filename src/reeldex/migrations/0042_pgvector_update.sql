-- The postgres image ships pgvector 1.0. A database created by an older image keeps the old SQL
-- objects until the extension is updated. This does nothing when the extension is already current.
-- SQLite has no extension, so migrations_sqlite has no matching file.
ALTER EXTENSION vector UPDATE;
