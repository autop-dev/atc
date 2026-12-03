-- Admissions are platform identity facts.  Deleting either account removes the
-- admission without affecting the admitted account's independently owned data.
CREATE TABLE waitlist_admissions (
    tenant_id      UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    admitted_by    UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    github_user_id BIGINT NOT NULL,
    login          TEXT NOT NULL,
    admitted_at    TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX waitlist_admissions_by_idx ON waitlist_admissions (admitted_by, admitted_at);

-- Membership is scoped to one project and never represents workspace ownership.
-- Deleting the workspace, project, or member account removes only the grant.
CREATE TABLE project_members (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id   UUID NOT NULL,
    tenant_id    UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    granted_by   UUID REFERENCES tenants(id) ON DELETE SET NULL,
    granted_at   TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, project_id, tenant_id),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX project_members_tenant_idx ON project_members (tenant_id, workspace_id);
