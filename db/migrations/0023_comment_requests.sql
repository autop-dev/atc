-- Durable unified-comment requests and their bounded logical steps (spec 074).
-- The workspace appears in every relationship so a foreign tenant identifier
-- cannot be attached even when its UUID is otherwise valid.

CREATE TABLE comment_requests (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id UUID NOT NULL,
    repo_id BIGINT NOT NULL REFERENCES github_repos(id),
    source_surface TEXT NOT NULL
        CHECK (source_surface IN ('issue_comment', 'review_body', 'review_comment')),
    source_id BIGINT NOT NULL CHECK (source_id > 0),
    source_author TEXT NOT NULL CHECK (octet_length(source_author) BETWEEN 1 AND 255),
    source_digest TEXT NOT NULL CHECK (source_digest ~ '^[0-9a-f]{64}$'),
    source_updated_at TIMESTAMPTZ NOT NULL,
    source_permalink TEXT NOT NULL
        CHECK (octet_length(source_permalink) BETWEEN 1 AND 2048),
    number INTEGER NOT NULL CHECK (number > 0),
    target_kind TEXT NOT NULL CHECK (target_kind IN ('issue', 'pr')),
    target_head TEXT CHECK (target_head ~ '^[0-9a-f]{40}$'),
    template TEXT CHECK (template IN
        ('code', 'review', 'explain', 'code_review', 'review_fix_review')),
    state TEXT NOT NULL DEFAULT 'received' CHECK (state IN
        ('received', 'interpreting', 'ready', 'running', 'waiting',
         'needs_clarification', 'succeeded', 'refused', 'failed', 'blocked',
         'superseded')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    result JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (octet_length(result::text) <= 8192),
    reason TEXT CHECK (octet_length(reason) <= 2000),
    next_check_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, repo_id, source_surface, source_id),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX comment_requests_due_idx ON comment_requests (next_check_at)
    WHERE next_check_at IS NOT NULL
      AND state NOT IN ('succeeded', 'refused', 'failed', 'superseded');

CREATE TABLE comment_request_steps (
    workspace_id UUID NOT NULL,
    request_id UUID NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal BETWEEN 0 AND 2),
    action TEXT NOT NULL CHECK (octet_length(action) BETWEEN 1 AND 64),
    condition TEXT CHECK (octet_length(condition) <= 255),
    target_number INTEGER CHECK (target_number > 0),
    target_head TEXT CHECK (target_head ~ '^[0-9a-f]{40}$'),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN
        ('pending', 'running', 'succeeded', 'skipped', 'blocked', 'failed')),
    job_id UUID,
    evidence_ref TEXT CHECK (octet_length(evidence_ref) <= 512),
    source_revision INTEGER NOT NULL CHECK (source_revision > 0),
    result_evidence JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (octet_length(result_evidence::text) <= 8192),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (request_id, ordinal),
    FOREIGN KEY (workspace_id, request_id)
        REFERENCES comment_requests(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, job_id)
        REFERENCES jobs(workspace_id, id) ON DELETE SET NULL (job_id)
);
CREATE INDEX comment_request_steps_job_idx
    ON comment_request_steps (workspace_id, job_id) WHERE job_id IS NOT NULL;
