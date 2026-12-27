-- Local forge records exist in every profile and remain empty in cloud databases.
CREATE TABLE forge_repos (
    repo_id BIGINT PRIMARY KEY REFERENCES github_repos(id) ON DELETE CASCADE,
    git_dir TEXT NOT NULL,
    next_number INTEGER NOT NULL DEFAULT 1 CHECK (next_number > 0)
);

CREATE TABLE forge_items (
    repo_id BIGINT NOT NULL REFERENCES forge_repos(repo_id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    kind TEXT NOT NULL CHECK (kind IN ('issue', 'pull')),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('open', 'closed')),
    author TEXT NOT NULL,
    node_id TEXT NOT NULL UNIQUE,
    draft BOOLEAN,
    head_ref TEXT,
    head_sha TEXT,
    base_ref TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at TIMESTAMPTZ,
    PRIMARY KEY (repo_id, number)
);

CREATE TABLE forge_labels (
    repo_id BIGINT NOT NULL,
    number INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (repo_id, number, name),
    FOREIGN KEY (repo_id, number)
        REFERENCES forge_items(repo_id, number) ON DELETE CASCADE
);
