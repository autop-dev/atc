-- Profile IDs are project configuration, so the database can constrain their
-- stored shape but cannot enumerate their values. Keep the original constraint
-- name stable for schema inspection and future migrations.
ALTER TABLE authoring_sessions
    DROP CONSTRAINT authoring_sessions_model_check;

ALTER TABLE authoring_sessions
    ADD CONSTRAINT authoring_sessions_model_check
        CHECK (model IS NULL OR char_length(model) BETWEEN 1 AND 64);
