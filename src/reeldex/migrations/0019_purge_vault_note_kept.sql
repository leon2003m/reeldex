-- Entries the owner removes in the web app: the web container has no vault, so the note is left to
-- the worker (`vault_note_kept` = delete the note unless the owner wrote into it, the rule of
-- `weg N`). `vault_note` stays the account-deletion kind that deletes whatever the note holds.
ALTER TABLE purge_items DROP CONSTRAINT IF EXISTS purge_items_kind_check;
ALTER TABLE purge_items ADD CONSTRAINT purge_items_kind_check
    CHECK (kind IN ('media_dir', 'vault_note', 'vault_note_kept', 'memory_doc', 'entry_image'));
