-- Authoring sessions: the console's issue-authoring chat (control spec 042).
--
-- A conversation about work for one project used to have no home: every job
-- is one headless run and nothing kept a transcript, a pinned runner, a
-- proposal or what was filed from it. A session is one such conversation,
-- workspace-scoped like every tenant table; its messages are an ordered,
-- dense transcript. Both survive page reloads and runner and plane restarts,
-- and neither is ever deleted by the feature (a member closes a session).
--
-- * `state` is the state machine of FR-004; `atc/store/authoring.py` refuses
--   any other transition and audits each one in its own transaction.
-- * `spec` is the pin `{repo, sha, path}`, `proposal` the current proposal
--   (with `discarded`), `validation` its reasons, `filing` the per-item
--   result `{items: {index: {issue | error}}, merge}`; each read back verbatim.
-- * The pinned runner, the live turn job and every message's job reference
--   their parents through composite (workspace_id, id) keys, as `0004` and
--   `0008` do, so no row can point across a tenant boundary.
-- Additive only: two new tables and their indexes; no existing row changes.

CREATE TABLE authoring_sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id UUID NOT NULL,
    created_by UUID REFERENCES tenants(id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT '' CHECK (length(title) <= 100),
    state TEXT NOT NULL DEFAULT 'open'
        CHECK (state IN ('open', 'turn_queued', 'turn_running', 'proposed',
                         'filing', 'filed', 'failed', 'closed')),
    branch TEXT NOT NULL,
    runner_id UUID,
    provider_session TEXT,
    spec JSONB,
    proposal JSONB,
    validation JSONB NOT NULL DEFAULT '[]'::jsonb,
    filing JSONB,
    confirmed_by UUID REFERENCES tenants(id) ON DELETE SET NULL,
    turn_job_id UUID,
    turn_seq INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE SET NULL (runner_id),
    FOREIGN KEY (workspace_id, turn_job_id)
        REFERENCES jobs(workspace_id, id) ON DELETE SET NULL (turn_job_id)
);
CREATE INDEX authoring_sessions_project_idx
    ON authoring_sessions (workspace_id, project_id, updated_at DESC);
-- One session per turn job: the settler finds its session by the job.
CREATE UNIQUE INDEX authoring_sessions_turn_job_idx
    ON authoring_sessions (workspace_id, turn_job_id);

CREATE TABLE authoring_messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL,
    session_id UUID NOT NULL,
    seq INTEGER NOT NULL CHECK (seq > 0),
    role TEXT NOT NULL CHECK (role IN ('person', 'assistant', 'plane')),
    content TEXT NOT NULL CHECK (octet_length(content) BETWEEN 1 AND 65536),
    choices JSONB NOT NULL DEFAULT '[]'::jsonb,
    job_id UUID,
    author_id UUID REFERENCES tenants(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (session_id, seq),
    FOREIGN KEY (workspace_id, session_id)
        REFERENCES authoring_sessions(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, job_id)
        REFERENCES jobs(workspace_id, id) ON DELETE SET NULL (job_id)
);
CREATE INDEX authoring_messages_job_idx
    ON authoring_messages (workspace_id, job_id);
