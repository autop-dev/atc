"""Local counterparts for GitHub reads backed by a registered git directory."""

from __future__ import annotations

import httpx

from atc.github.client import GitHubError
from atc.solo import gitread
from atc.solo.ops import op


def _directory(forge, repo: str) -> str:
    if forge.db is None:
        raise GitHubError(404, "GET /repos/{repo}")
    with forge.db.transaction() as conn:
        row = conn.execute(
            "SELECT f.git_dir FROM forge_repos f "
            "JOIN github_repos r ON r.id = f.repo_id "
            "WHERE lower(r.full_name) = lower(%s)",
            (repo,),
        ).fetchone()
    if row is None:
        raise GitHubError(404, "GET /repos/{repo}")
    return str(row["git_dir"])


def _branch_sha(forge, repo: str, branch: str) -> str:
    gitread.validate(branch)
    return (
        gitread.run(_directory(forge, repo), "rev-parse", f"refs/heads/{branch}")
        .decode()
        .strip()
    )


@op("queries.repo_file")
def repo_file(
    forge,
    apps,
    client,
    atc_installation_id,
    repo: str,
    path: str,
    ref: str,
    *,
    token: str | None = None,
) -> str | None:
    del token
    gitread.validate(ref)
    gitread.validate(path)
    try:
        body = gitread.run(_directory(forge, repo), "cat-file", "blob", f"{ref}:{path}")
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise
    return body.decode("utf-8", errors="replace")


@op("queries.repo_bytes")
def repo_bytes(
    forge,
    apps,
    client,
    atc_installation_id,
    repo: str,
    path: str,
    ref: str,
    cap: int,
    *,
    token: str | None = None,
) -> bytes | None:
    del token
    gitread.validate(ref)
    gitread.validate(path)
    try:
        return gitread.run(
            _directory(forge, repo), "cat-file", "blob", f"{ref}:{path}", cap=cap
        )
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise


@op("refs.branch_sha")
def branch_sha(forge, client, token: str, repo: str, branch: str) -> str | None:
    try:
        return _branch_sha(forge, repo, branch)
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise


@op("refs.branch_status")
def branch_status(forge, client, token: str, repo: str, branch: str) -> httpx.Response:
    sha = _branch_sha(forge, repo, branch)
    return httpx.Response(200, json={"name": branch, "commit": {"sha": sha}})


@op("reads.branch_head")
def branch_head(forge, client, token: str, repo: str, branch: str) -> str | None:
    gitread.validate(branch)
    try:
        return _branch_sha(forge, repo, branch).lower()
    except GitHubError as exc:
        if exc.status == 404:
            return ""
        return None


def _decode(value: bytes) -> str:
    return value.decode("utf-8", errors="replace")


def _numstat(raw: bytes) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    parts = iter(raw.split(b"\0"))
    for record in parts:
        if not record:
            break
        additions, deletions, name = record.split(b"\t", 2)
        if not name:  # A rename is followed by its old and new names.
            next(parts)
            name = next(parts)
        add = int(additions) if additions.isdigit() else 0
        delete = int(deletions) if deletions.isdigit() else 0
        result[_decode(name)] = (add, delete)
    return result


def _files(directory: str, merge_base: str, head: str) -> list[dict]:
    stats = _numstat(
        gitread.run(directory, "diff", "--numstat", "-z", merge_base, head)
    )
    records = iter(
        gitread.run(directory, "diff", "--name-status", "-z", merge_base, head).split(
            b"\0"
        )
    )
    files: list[dict] = []
    statuses = dict(
        zip(
            "ACDMRT",
            ("added", "copied", "removed", "modified", "renamed", "changed"),
            strict=True,
        )
    )
    for raw_status in records:
        if not raw_status:
            break
        status = _decode(raw_status)
        previous = _decode(next(records)) if status[0] in "CR" else None
        filename = _decode(next(records))
        additions, deletions = stats.get(filename, (0, 0))
        item = {
            "filename": filename,
            "status": statuses.get(status[0], "modified"),
            "additions": additions,
            "deletions": deletions,
            "changes": additions + deletions,
        }
        if previous is not None:
            item["previous_filename"] = previous
        files.append(item)
    return files[:300]


@op("pulls.compare")
def compare(forge, client, token: str, repo: str, base: str, head: str) -> dict:
    gitread.validate(base)
    gitread.validate(head)
    directory = _directory(forge, repo)
    merge_base = _decode(gitread.run(directory, "merge-base", base, head)).strip()
    counts = _decode(
        gitread.run(
            directory, "rev-list", "--left-right", "--count", f"{base}...{head}"
        )
    ).split()
    behind, ahead = (int(value) for value in counts)
    status = {
        (False, False): "identical",
        (True, False): "ahead",
        (False, True): "behind",
    }.get((bool(ahead), bool(behind)), "diverged")
    commits = _decode(
        gitread.run(directory, "rev-list", "--reverse", f"{base}..{head}")
    ).splitlines()
    return {
        "merge_base_commit": {"sha": merge_base},
        "ahead_by": ahead,
        "behind_by": behind,
        "status": status,
        "files": _files(directory, merge_base, head),
        "commits": [{"sha": sha} for sha in commits],
    }


@op("pulls.commit")
def commit(forge, client, token: str, repo: str, sha: str) -> dict:
    gitread.validate(sha)
    raw = gitread.run(
        _directory(forge, repo), "show", "-s", f"--format={gitread.COMMIT_FORMAT}", sha
    )
    commit_sha, parents, authored, committed, message = _decode(raw).split("\0", 4)
    return {
        "sha": commit_sha,
        "parents": [{"sha": parent} for parent in parents.split()],
        "commit": {
            "message": message.rstrip("\n"),
            "author": {"date": authored},
            "committer": {"date": committed},
        },
    }
