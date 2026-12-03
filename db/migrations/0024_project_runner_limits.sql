CREATE TABLE project_runner_limits (
    workspace_id        UUID NOT NULL,
    project_id          UUID NOT NULL,
    runner_workspace_id UUID NOT NULL,
    runner_id           UUID NOT NULL,
    max_jobs            SMALLINT NOT NULL CHECK (max_jobs BETWEEN 1 AND 16),
    updated_by          UUID REFERENCES tenants(id) ON DELETE SET NULL,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, project_id, runner_id),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (runner_workspace_id, runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE CASCADE
);
