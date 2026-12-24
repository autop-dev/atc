"""Select installation credentials for plane forge calls."""

from collections.abc import Iterable, Mapping

from atc.github.apps import InstallationToken
from atc.github.client import GitHubError, GitHubRefused


def installation_token(
    svc,
    app: str,
    installation_id: int,
    *,
    repository_ids: Iterable[int] | None = None,
    permissions: Mapping[str, str] | None = None,
    fresh: bool = False,
) -> InstallationToken:
    """Mint through the named App without changing its token-cache inputs."""
    kwargs = {}
    if repository_ids is not None:
        kwargs["repository_ids"] = repository_ids
    if permissions is not None:
        kwargs["permissions"] = permissions
    if fresh:
        kwargs["fresh"] = True
    return svc.apps[app].installation_token(installation_id, **kwargs)


def relationship_token(svc, installation_id: int, repo_ids) -> str:
    """A project-wide, issues-read-only credential for native relationships."""
    ids = sorted(set(repo_ids))
    if not ids:
        raise GitHubRefused("relationship credential requires repositories")
    try:
        return installation_token(
            svc,
            "atc",
            installation_id,
            repository_ids=ids,
            permissions={"issues": "read"},
        ).token
    except ValueError:
        raise GitHubError(
            0, "relationship installation token (unreadable body)"
        ) from None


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
    return installation_token(
        svc, "atc", installation_id, repository_ids=[int(row["id"])]
    ).token
