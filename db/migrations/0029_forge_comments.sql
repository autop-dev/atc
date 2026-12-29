CREATE TABLE forge_comments (
    id BIGSERIAL PRIMARY KEY,
    repo_id BIGINT NOT NULL,
    number INTEGER NOT NULL,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (repo_id, number)
        REFERENCES forge_items(repo_id, number) ON DELETE CASCADE
);

