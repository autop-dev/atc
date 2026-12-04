"""Select a single repository credential for nested plane reads."""

from atc.github.client import GitHubRefused


def token_for_repo(svc, installation_id: int, repo: str) -> str:
    """Resolve identity within the installation's organisation, never globally.

    Project and write authorization stays with the caller. Dependency reads
    can name another installed repository of the same organisation.
    """
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT r.id FROM github_repos r JOIN app_installations i "
            "ON i.account_id = r.account_id "
            "WHERE i.installation_id = %s AND i.app = 'atc' "
            "AND lower(r.full_name) = lower(%s)",
            (installation_id, repo),
        ).fetchone()
    if row is None:
        raise GitHubRefused("repository outside the installation's organisation")
    return (
        svc.apps["atc"]
        .installation_token(installation_id, repository_ids=[int(row["id"])])
        .token
    )
