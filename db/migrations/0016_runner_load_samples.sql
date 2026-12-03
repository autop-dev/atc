-- Runner load samples (control spec 028 US8, protocol 21; plan.md shared
-- contract B).
--
-- What a runner process (`source = 'runner'`) or its host helper
-- (`source = 'host'`) can see about the machine: load, memory and disks,
-- labels and numbers only. `sampled_at` is the plane's receive time. Kept
-- 24 hours (`atc.store.retention`). The first index serves the window read,
-- the second the latest sample per source (a runner without a host helper
-- has no `host` row to stop a probe of the first).

CREATE TABLE runner_load_samples (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL,
    runner_id UUID NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('runner', 'host')),
    sampled_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sample JSONB NOT NULL,
    FOREIGN KEY (workspace_id, runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX runner_load_samples_runner_idx
    ON runner_load_samples (workspace_id, runner_id, sampled_at DESC);
CREATE INDEX runner_load_samples_latest_idx
    ON runner_load_samples (workspace_id, runner_id, source, sampled_at DESC);
