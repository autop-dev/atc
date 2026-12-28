CREATE TABLE forge_reviews (
    id BIGSERIAL PRIMARY KEY,
    repo_id BIGINT NOT NULL,
    number INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED')
    ),
    body TEXT NOT NULL DEFAULT '',
    commit_id TEXT NOT NULL,
    author TEXT NOT NULL,
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (repo_id, number)
        REFERENCES forge_items(repo_id, number) ON DELETE CASCADE
);

CREATE INDEX forge_reviews_pull
    ON forge_reviews (repo_id, number, id);
