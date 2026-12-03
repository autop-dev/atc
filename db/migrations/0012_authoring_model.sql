-- Persist a conversation's explicit top-model choice across reloads/retries.
ALTER TABLE authoring_sessions ADD COLUMN model TEXT
    CHECK (model IN ('fable', 'astra'));
