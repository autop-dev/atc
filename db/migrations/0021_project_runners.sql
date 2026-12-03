-- A shadow is a runner row of the project's workspace standing in for a
-- member's runner: no credential, no enrollment, no control, no load.
ALTER TABLE runners
    ADD COLUMN source_workspace_id UUID,
    ADD COLUMN source_runner_id    UUID,
    ADD CONSTRAINT runners_source_fk FOREIGN KEY (source_workspace_id, source_runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT runners_source_pair_chk CHECK (
        (source_workspace_id IS NULL) = (source_runner_id IS NULL));
CREATE UNIQUE INDEX runners_one_shadow_idx
    ON runners (workspace_id, source_runner_id) WHERE source_runner_id IS NOT NULL;
CREATE INDEX runners_source_idx
    ON runners (source_workspace_id, source_runner_id) WHERE source_runner_id IS NOT NULL;

CREATE TABLE project_runners (
    workspace_id        UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id          UUID NOT NULL,
    runner_workspace_id UUID NOT NULL,
    runner_id           UUID NOT NULL,
    attached_by         UUID REFERENCES tenants(id) ON DELETE SET NULL,
    attached_at         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, project_id, runner_id),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (runner_workspace_id, runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX project_runners_runner_idx ON project_runners (runner_workspace_id, runner_id);
