-- Platform account access levels (spec 097 US1).
ALTER TABLE tenants
    ADD COLUMN access_level TEXT NOT NULL DEFAULT 'member'
    CHECK (access_level IN ('pending', 'member', 'admin'));

UPDATE tenants
SET access_level = 'admin'
WHERE github_user_id = 14872445;

ALTER TABLE waitlist
    ADD COLUMN revoked_tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE;
