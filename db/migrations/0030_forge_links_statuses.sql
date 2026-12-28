CREATE TABLE forge_links (
    repo_id BIGINT NOT NULL REFERENCES forge_repos(repo_id) ON DELETE CASCADE,
    issue INTEGER NOT NULL,
    pull INTEGER NOT NULL,
    PRIMARY KEY (repo_id, issue, pull),
    FOREIGN KEY (repo_id, issue)
        REFERENCES forge_items(repo_id, number) ON DELETE CASCADE,
    FOREIGN KEY (repo_id, pull)
        REFERENCES forge_items(repo_id, number) ON DELETE CASCADE
);

CREATE TABLE forge_statuses (
    repo_id BIGINT NOT NULL REFERENCES forge_repos(repo_id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    context TEXT NOT NULL,
    state TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (repo_id, sha, context)
);
