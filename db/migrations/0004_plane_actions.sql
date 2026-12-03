-- The plane half of every flow (phase 4, D44).
--
-- * `plane_actions` is an outbox of the plane's own GitHub actions (D31:
--   authored as Autop ATC): labels, draft → ready, commit statuses, comments,
--   needs-human escalations, reactions, reviewer requests, card moves. A row is
--   written in the transaction that decided it — for a job, the one that
--   accepted the runner's terminal report under the current lease epoch — so
--   an action exists only if its decision committed, and a crash before commit
--   leaves neither (D4, D7). Rows of one `group_key` run strictly in `seq`
--   order (label before ready; explanation before the needs-human label); a
--   permanently failed row skips the rest of its group.
-- * Each row is executed at most once *successfully*: comments carry a hidden
--   `<!-- autop-action … -->` marker and a row found `running` after a crash is
--   reconciled by that marker before anything is posted again; every other
--   action is idempotent on GitHub (set a label, set a status, set a field).
-- * `retry_state` gains a timestamp; it holds the core's attempt counters
--   (`_bump_attempts` / `_reset_attempts`) per project.
-- * `escalations` records every needs-human hand-off per project (the core's
--   escalations file held only partial ones), so the console can list them.
-- * `jobs.note` is the core's one-line finish note (`jobs.finish(key, state,
--   note)`), `jobs.finished_at` when the job reached a terminal state.

ALTER TABLE jobs
    ADD COLUMN note TEXT,
    ADD COLUMN finished_at TIMESTAMPTZ;

CREATE TABLE plane_actions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id UUID NOT NULL,
    project_id UUID NOT NULL,
    job_id UUID,
    dedup_key TEXT NOT NULL,
    group_key TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    repo_id BIGINT REFERENCES github_repos(id),
    number INTEGER,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'running', 'done', 'failed', 'skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    not_before TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error TEXT,
    result JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, dedup_key),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, job_id)
        REFERENCES jobs(workspace_id, id) ON DELETE SET NULL (job_id)
);
CREATE INDEX plane_actions_due_idx ON plane_actions (not_before)
    WHERE state IN ('pending', 'running');
CREATE INDEX plane_actions_group_idx
    ON plane_actions (workspace_id, group_key, seq);
CREATE INDEX plane_actions_job_idx ON plane_actions (workspace_id, job_id);

ALTER TABLE retry_state
    ADD COLUMN updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP;

ALTER TABLE escalations
    ADD COLUMN project_id UUID,
    ADD COLUMN created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ADD FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE;
