-- Explicit read-only workspace membership (control spec 047 US1).
--
-- Ownership remains solely on workspaces.tenant_id.  This table stores only
-- Viewer relations to already-registered identities; either side disappearing
-- removes the relation without changing the other identity's owned data.

CREATE TABLE workspace_viewers (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, tenant_id)
);

CREATE INDEX workspace_viewers_tenant_idx
    ON workspace_viewers (tenant_id, workspace_id);
