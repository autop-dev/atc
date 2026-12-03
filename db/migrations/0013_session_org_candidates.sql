-- Organisations visible through this sign-in's ATC App user grant. The OAuth
-- token is revoked immediately; only these public account ids survive so the
-- person can choose which organisation to link from the console.
ALTER TABLE sessions ADD COLUMN org_candidates JSONB NOT NULL DEFAULT '[]'::jsonb;
