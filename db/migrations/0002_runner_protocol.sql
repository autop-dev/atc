-- Runner protocol v1 (plan.md §Runner protocol v1; 299 plan §Runner Protocol v1).
--
-- * Enrollment: a tenant creates a runner in the console and receives a
--   one-time enrollment token (stored hashed, 24 h). The first `register`
--   consumes it and rotates it into the runner credential (stored hashed in
--   runner_credentials). One outstanding enrollment per runner.
-- * Capability: `runners.policy` is what the tenant allows; the runner's
--   reported readiness is intersected with it into runner_capabilities
--   (FR-009: reports can only narrow).
-- * Jobs gain their routing requirements (repo, runtime) and `mutating`,
--   which decides lease-expiry recovery: read-only work requeues, mutating
--   work goes to `reconciling` and is never blindly retried (D4). The default
--   is the safe one.
-- * Attempts record the negotiated protocol and both build tags (FR-017), and
--   the claim request id that makes a replayed claim return the same lease to
--   its owner only.

ALTER TABLE runners
    ADD COLUMN os TEXT,
    ADD COLUMN arch TEXT,
    ADD COLUMN protocol INTEGER,
    ADD COLUMN labels JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN max_concurrent_jobs INTEGER NOT NULL DEFAULT 1
        CHECK (max_concurrent_jobs BETWEEN 1 AND 16),
    ADD COLUMN drain_requested BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN registered_at TIMESTAMPTZ,
    ADD COLUMN revoked_at TIMESTAMPTZ;

CREATE TABLE runner_enrollments (
    token_hash TEXT PRIMARY KEY,
    workspace_id UUID NOT NULL,
    runner_id UUID NOT NULL UNIQUE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (workspace_id, runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE CASCADE
);

ALTER TABLE jobs
    ADD COLUMN repo_id BIGINT REFERENCES github_repos(id),
    ADD COLUMN runtime TEXT,
    ADD COLUMN mutating BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1);
CREATE INDEX jobs_claimable_idx ON jobs (workspace_id, priority, created_at)
    WHERE state = 'queued';

ALTER TABLE attempts
    ADD COLUMN protocol INTEGER,
    ADD COLUMN runner_tag TEXT,
    ADD COLUMN plane_tag TEXT,
    ADD COLUMN claim_request_id TEXT;
CREATE UNIQUE INDEX attempts_claim_request_idx
    ON attempts (runner_id, claim_request_id) WHERE claim_request_id IS NOT NULL;
CREATE INDEX attempts_runner_state_idx ON attempts (runner_id, state);
