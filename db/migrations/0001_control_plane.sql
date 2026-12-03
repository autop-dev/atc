-- ATC control plane, schema revision 1.
--
-- Ported from the Autopilot core's db/migrations/001_control_plane.sql
-- (example-org/autopilot-core@bfd28f6, epic/299-control-plane-runner-split) with tenancy
-- added before anything is built on it (plan.md §PostgreSQL data model):
--
--   * Tenant data carries `workspace_id` and every uniqueness rule that used to
--     be global (idempotency keys, lock keys, runner names, reservations, holds)
--     is now scoped by workspace, so two tenants can never contend for, or even
--     observe, each other's claims and locks (SC-001).
--   * Child rows reference their parent through a composite
--     (workspace_id, id) foreign key, so a row can never point across a tenant
--     boundary even if application code passes a foreign id.
--   * Platform tables hold facts that exist before (or independently of) any
--     tenant — GitHub accounts, App installations, repositories, webhook
--     deliveries — and identity/auth rows keyed by tenant. They are reachable
--     from tenant-facing code only through `workspace_orgs` (decision D20).
--   * The legacy JSON import tables are dropped (D8 no longer applies).
--
-- The runner applies this file inside one transaction under an advisory lock and
-- records (version, name, checksum) in schema_migrations.

-- ─── identity ────────────────────────────────────────────────────────────────

CREATE TABLE tenants (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    github_user_id BIGINT NOT NULL UNIQUE,
    login TEXT NOT NULL,
    name TEXT,
    avatar_url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE workspaces (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX workspaces_tenant_idx ON workspaces (tenant_id);
-- v1 gives each tenant exactly one workspace; the schema allows more, but two
-- concurrent first sign-ins must still converge on one default.
CREATE UNIQUE INDEX workspaces_one_default_idx ON workspaces (tenant_id)
    WHERE is_default;

-- Single-use OAuth state nonces, stored hashed; 10-minute expiry.
CREATE TABLE oauth_states (
    nonce_hash TEXT PRIMARY KEY,
    return_to TEXT NOT NULL DEFAULT '/',
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Opaque sessions: only the SHA-256 of the cookie value is stored.
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TIMESTAMPTZ
);
CREATE INDEX sessions_tenant_idx ON sessions (tenant_id);
CREATE INDEX sessions_expiry_idx ON sessions (expires_at);

-- ─── GitHub intake (platform scope, D20) ─────────────────────────────────────

-- Every GitHub account an installation arrived from. `type` is 'Organization' or
-- 'User'; user accounts are recorded only so their installations can be
-- rejected with a visible reason (FR-003).
CREATE TABLE github_accounts (
    id BIGINT PRIMARY KEY,
    login TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('Organization', 'User')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE app_installations (
    installation_id BIGINT PRIMARY KEY,
    app TEXT NOT NULL CHECK (app IN ('atc', 'coder', 'reviewer')),
    account_id BIGINT NOT NULL REFERENCES github_accounts(id),
    repository_selection TEXT NOT NULL DEFAULT 'selected'
        CHECK (repository_selection IN ('all', 'selected')),
    status TEXT NOT NULL
        CHECK (status IN ('active', 'suspended', 'deleted', 'rejected')),
    status_reason TEXT,
    permissions JSONB NOT NULL DEFAULT '{}'::jsonb,
    events JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- GitHub allows one installation of an App per account; a reinstall after
-- deletion gets a new id, so uniqueness holds only among live rows.
CREATE UNIQUE INDEX app_installations_live_idx ON app_installations (app, account_id)
    WHERE status <> 'deleted';

CREATE TABLE github_repos (
    id BIGINT PRIMARY KEY,
    account_id BIGINT NOT NULL REFERENCES github_accounts(id),
    full_name TEXT NOT NULL,
    node_id TEXT,
    private BOOLEAN NOT NULL DEFAULT TRUE,
    archived BOOLEAN NOT NULL DEFAULT FALSE,
    default_branch TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX github_repos_account_idx ON github_repos (account_id);

CREATE TABLE installation_repos (
    installation_id BIGINT NOT NULL
        REFERENCES app_installations(installation_id) ON DELETE CASCADE,
    repo_id BIGINT NOT NULL REFERENCES github_repos(id) ON DELETE CASCADE,
    PRIMARY KEY (installation_id, repo_id)
);
CREATE INDEX installation_repos_repo_idx ON installation_repos (repo_id);

-- Delivery dedup (FR-004). The row is written in the same transaction as the
-- state change the delivery caused, so a crash mid-handling leaves no row and
-- GitHub's redelivery is processed, while a replay of a handled delivery is not.
CREATE TABLE webhook_deliveries (
    app TEXT NOT NULL CHECK (app IN ('atc', 'coder', 'reviewer')),
    delivery_id TEXT NOT NULL,
    event TEXT NOT NULL,
    action TEXT,
    outcome TEXT NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (app, delivery_id)
);
CREATE INDEX webhook_deliveries_received_idx ON webhook_deliveries (received_at);

-- ─── workspace scope ─────────────────────────────────────────────────────────

-- An organisation linked to a workspace because the tenant was verified as an
-- owner (role 'admin') through the ATC App's Members permission. `role` is
-- re-verified at project creation and on every sweep; a lost ownership pauses
-- the org's projects (FR-005).
CREATE TABLE workspace_orgs (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    account_id BIGINT NOT NULL REFERENCES github_accounts(id),
    role TEXT NOT NULL CHECK (role IN ('admin', 'member', 'none')),
    verified_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, account_id)
);

CREATE TABLE projects (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    account_id BIGINT NOT NULL,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    slug TEXT NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
    paused_reason TEXT,
    board_number INTEGER NOT NULL CHECK (board_number > 0),
    board_node_id TEXT NOT NULL,
    control_repo_id BIGINT NOT NULL REFERENCES github_repos(id),
    config JSONB NOT NULL DEFAULT '{}'::jsonb,
    config_version INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, slug),
    -- A project binds to exactly one organisation linked to *this* workspace.
    FOREIGN KEY (workspace_id, account_id)
        REFERENCES workspace_orgs(workspace_id, account_id)
);

CREATE TABLE project_repos (
    workspace_id UUID NOT NULL,
    project_id UUID NOT NULL,
    repo_id BIGINT NOT NULL REFERENCES github_repos(id),
    PRIMARY KEY (project_id, repo_id),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX project_repos_workspace_idx ON project_repos (workspace_id);

-- Security-relevant events: cross-tenant probes, sign-ins, ownership changes.
CREATE TABLE audit_log (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id UUID REFERENCES workspaces(id) ON DELETE CASCADE,
    tenant_id UUID REFERENCES tenants(id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX audit_log_workspace_idx ON audit_log (workspace_id, occurred_at);

-- ─── runners and work (ported from the core, workspace-scoped) ───────────────

CREATE TABLE runners (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unknown',
    policy JSONB NOT NULL DEFAULT '{}'::jsonb,
    protocol_min INTEGER,
    protocol_max INTEGER,
    build_tag TEXT,
    last_seen_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, name)
);

CREATE TABLE runner_credentials (
    runner_id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL,
    credential_hash TEXT NOT NULL UNIQUE,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (workspace_id, runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE CASCADE
);

CREATE TABLE runner_capabilities (
    runner_id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL,
    inventory JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (workspace_id, runner_id)
        REFERENCES runners(workspace_id, id) ON DELETE CASCADE
);

CREATE TABLE jobs (
    id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id UUID NOT NULL,
    idempotency_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    priority TEXT NOT NULL,
    state TEXT NOT NULL,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    packet JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, idempotency_key),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX jobs_state_priority_idx
    ON jobs (workspace_id, state, priority, created_at);

CREATE TABLE attempts (
    id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL,
    job_id UUID NOT NULL,
    ordinal INTEGER NOT NULL,
    runner_id TEXT NOT NULL,
    state TEXT NOT NULL,
    outcome JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, id),
    UNIQUE (job_id, ordinal),
    FOREIGN KEY (workspace_id, job_id)
        REFERENCES jobs(workspace_id, id) ON DELETE CASCADE
);

CREATE TABLE leases (
    job_id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL,
    attempt_id UUID NOT NULL UNIQUE,
    runner_id TEXT NOT NULL,
    epoch BIGINT NOT NULL CHECK (epoch > 0),
    expires_at TIMESTAMPTZ NOT NULL,
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (workspace_id, job_id)
        REFERENCES jobs(workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, attempt_id)
        REFERENCES attempts(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX leases_expiry_idx ON leases (expires_at);

CREATE TABLE locks (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    lock_key TEXT NOT NULL,
    attempt_id UUID,
    epoch BIGINT NOT NULL DEFAULT 1,
    kind TEXT NOT NULL DEFAULT 'target',
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, lock_key),
    FOREIGN KEY (workspace_id, attempt_id)
        REFERENCES attempts(workspace_id, id) ON DELETE SET NULL (attempt_id)
);
CREATE INDEX locks_expiry_idx ON locks (expires_at);

CREATE TABLE job_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id UUID NOT NULL,
    attempt_id UUID NOT NULL,
    sequence BIGINT NOT NULL,
    kind TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    detail_retained BOOLEAN NOT NULL DEFAULT FALSE,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (attempt_id, sequence),
    FOREIGN KEY (workspace_id, attempt_id)
        REFERENCES attempts(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX job_events_retention_idx ON job_events (detail_retained, occurred_at);

CREATE TABLE reservations (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    resource TEXT NOT NULL,
    owner_attempt_id UUID,
    owner_token TEXT,
    expires_at TIMESTAMPTZ,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (workspace_id, kind, resource),
    FOREIGN KEY (workspace_id, owner_attempt_id)
        REFERENCES attempts(workspace_id, id) ON DELETE SET NULL (owner_attempt_id)
);

CREATE TABLE policy_holds (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    resolved_at TIMESTAMPTZ,
    PRIMARY KEY (workspace_id, scope, reason)
);

CREATE TABLE escalations (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    resolved_at TIMESTAMPTZ,
    PRIMARY KEY (workspace_id, scope, reason)
);

CREATE TABLE retry_state (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    state_key TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    cooldown_until TIMESTAMPTZ,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (workspace_id, scope, state_key)
);

CREATE TABLE provider_circuits (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    circuit_key TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'closed',
    cooldown_until TIMESTAMPTZ,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (workspace_id, provider, circuit_key)
);

CREATE TABLE project_runtime_state (
    workspace_id UUID NOT NULL,
    project_id UUID NOT NULL,
    state_key TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (project_id, state_key),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);

CREATE TABLE board_snapshots (
    workspace_id UUID NOT NULL,
    project_id UUID NOT NULL,
    snapshot_key TEXT NOT NULL,
    payload JSONB NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (project_id, snapshot_key),
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);

CREATE TABLE pr_snapshots (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    repo_id BIGINT NOT NULL REFERENCES github_repos(id),
    pr_number INTEGER NOT NULL,
    payload JSONB NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, repo_id, pr_number)
);

CREATE TABLE sweep_runs (
    id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL,
    project_id UUID NOT NULL,
    payload JSONB NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMPTZ,
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES projects(workspace_id, id) ON DELETE CASCADE
);

CREATE TABLE orphan_handoffs (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    handoff_key TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, handoff_key)
);

CREATE TABLE missed_feedback (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    feedback_key TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, feedback_key)
);
