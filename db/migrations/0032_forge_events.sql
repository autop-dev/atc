CREATE TABLE forge_events (
    id BIGSERIAL PRIMARY KEY,
    repo_id BIGINT NOT NULL REFERENCES forge_repos(repo_id) ON DELETE CASCADE,
    event TEXT NOT NULL,
    action TEXT NOT NULL,
    payload JSONB NOT NULL,
    delivery TEXT GENERATED ALWAYS AS ('solo-' || id::TEXT) STORED UNIQUE,
    delivered_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX forge_events_undelivered
    ON forge_events (repo_id, id)
    WHERE delivered_at IS NULL;
