-- Branch heads Autop Coder pushed (control decision C32).
--
-- The ownership ledger (D39) learned a runner-created head only from a
-- settled attempt's report, so commits an agent pushed during a run whose
-- lease was then lost (plane unreachable, plane restart, a sleeping Mac)
-- were never recorded, and the next implement run classified the plane's own
-- branch as `foreign` and filed an orphan human task. A `push` delivery by
-- `autop-coder[bot]` to `feat/issue-N` is proof the head came from an Autop
-- job: only the plane mints Coder tokens. Recorded per workspace and project
-- (only where that project has an implement job for the issue), read back
-- into `owned_branch_heads`. Pruned by retention after 90 days.

CREATE TABLE pushed_branch_heads (
    workspace_id UUID NOT NULL,
    project_id UUID NOT NULL,
    repo_id BIGINT NOT NULL,
    branch TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    pushed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, project_id, repo_id, branch, head_sha),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);
