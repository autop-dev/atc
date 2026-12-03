-- Review verdicts posted by the plane (299 D5, FR-025, D36).
--
-- The runner computes a verdict bound to (repo, PR, head SHA); the plane
-- revalidates it and posts it once as Autop Reviewer. One row per job records
-- that post so it happens once:
--
-- * `posting` is written, under the job's live lease, *before* the GitHub
--   call. A row still `posting` after a crash is reconciled by looking for the
--   job's hidden marker (`<!-- autop-verdict job=… -->`) on the PR before any
--   second post — never a blind retry (D4).
-- * `posted` / `withheld` / `failed` are terminal for the row. `withheld`
--   means the plane deliberately posted no verdict (labels, hold, moved head).
-- * `github_ids` keeps the formal review / comment ids; `policy_hold` marks a
--   receiver-authored REQUEST_CHANGES (restricted paths) that address_review
--   must never treat as coder work (the core's policy-holds file).

CREATE TABLE review_posts (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    job_id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('pr_review', 'pre_review')),
    repo_id BIGINT NOT NULL REFERENCES github_repos(id),
    pr_number INTEGER NOT NULL CHECK (pr_number > 0),
    head_sha TEXT NOT NULL,
    attempt_id UUID NOT NULL,
    epoch BIGINT NOT NULL CHECK (epoch > 0),
    state TEXT NOT NULL DEFAULT 'posting'
        CHECK (state IN ('posting', 'posted', 'withheld', 'failed')),
    verdict TEXT,
    policy_hold BOOLEAN NOT NULL DEFAULT FALSE,
    github_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, job_id),
    FOREIGN KEY (workspace_id, job_id)
        REFERENCES jobs(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX review_posts_pr_idx
    ON review_posts (workspace_id, repo_id, pr_number, created_at);
