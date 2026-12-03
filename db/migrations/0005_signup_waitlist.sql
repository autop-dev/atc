-- Signup allowlist and waitlist (D99).
--
-- While `ATC_SIGNUP_ALLOWLIST` is set, a GitHub user who has no tenant yet and
-- whose login is not on the list gets no tenant, workspace, or session; the
-- sign-in callback records them here instead, so the operator can see who is
-- waiting and approve them by adding the login to the list. Platform scope,
-- like `tenants`: the row exists precisely because there is no workspace.
-- It holds only what GitHub's `/user` already made public; the user token is
-- revoked exactly as on a normal sign-in. A later successful registration
-- deletes the row in the same transaction that creates the tenant.

CREATE TABLE waitlist (
    github_user_id BIGINT PRIMARY KEY,
    login TEXT NOT NULL,
    name TEXT,
    avatar_url TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX waitlist_first_seen ON waitlist (first_seen_at);
