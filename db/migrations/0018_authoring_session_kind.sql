-- Setup conversations share spec 042's authoring sessions (control spec 044
-- US2) rather than introducing a parallel conversation stack. Existing rows
-- are issue-authoring conversations, so the additive default preserves them.

ALTER TABLE authoring_sessions
    ADD COLUMN kind TEXT NOT NULL DEFAULT 'authoring'
        CHECK (kind IN ('authoring', 'setup'));
