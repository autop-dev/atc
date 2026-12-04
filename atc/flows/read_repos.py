"""Freeze operator-declared read repositories into agent job packets."""

from atc import protocol
from atc.db import Rejected
from atc.github.client import GitHubError


def for_packet(svc, project, config, repo, base, token) -> list[dict]:
    """Resolve the declaring repository's current, project-bound read set."""
    targets = config.read_repos_for(repo)
    if not targets:
        return []
    with svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT id, full_name, default_branch FROM github_repos "
            "WHERE id = ANY(%s) AND account_id = %s",
            (sorted({*project.repo_ids, project.control_repo_id}), project.account_id),
        ).fetchall()
    members = {str(row["full_name"]).casefold(): row for row in rows}
    entries: list[dict] = []
    for target in targets:
        row = members.get(target.casefold())
        if row is None:
            continue
        target_token = token(str(row["full_name"])) if callable(token) else token
        ref = row["default_branch"]
        if not ref:
            found = svc.github.request(
                "GET",
                f"/repos/{row['full_name']}",
                bearer=target_token,
                what="GET /repos/{repo}",
            ).json()
            ref = found.get("default_branch") if isinstance(found, dict) else None
        if not isinstance(ref, str) or not ref:
            raise Rejected("read_repos: default branch lookup unavailable")
        if base and base.startswith("epic/"):
            try:
                response = svc.github.request(
                    "GET",
                    f"/repos/{row['full_name']}/branches/{base}",
                    bearer=target_token,
                    what="GET /repos/{repo}/branches/{branch}",
                )
            except GitHubError as exc:
                if exc.status != 404:
                    raise
            else:
                try:
                    branch = response.json()
                except ValueError as exc:
                    raise Rejected("read_repos: branch lookup unavailable") from exc
                if not isinstance(branch, dict) or branch.get("name") != base:
                    raise Rejected("read_repos: branch lookup unavailable")
                ref = base
        entries.append(
            {"repo": str(row["full_name"]), "id": int(row["id"]), "ref": ref}
        )
    return entries


def apply(packet: dict, entries: list[dict]) -> None:
    """Add a non-empty read set and its protocol claim gate to ``packet``."""
    if not entries:
        return
    packet["read_repos"] = entries
    packet["min_protocol"] = max(packet.get("min_protocol") or 0, protocol.READ_REPOS)


def add(packet: dict, *args) -> None:
    apply(packet, for_packet(*args))
