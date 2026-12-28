"""Local counterparts for GitHub reads backed by a registered git directory."""

from __future__ import annotations

import os
import posixpath
import re

import httpx

from atc.github.client import GitHubError, GitHubUnavailable
from atc.solo import gitread
from atc.solo.ops import op

_SHA = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")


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


def _confirm_loose_ref_absent(directory: str, candidate: str) -> None:
    path = directory
    for part in candidate.split("/"):
        try:
            with os.scandir(path) as entries:
                entry = next((entry for entry in entries if entry.name == part), None)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as exc:
            raise GitHubUnavailable(0, "local git branch") from exc
        if entry is None:
            return
        path = entry.path
    try:
        with open(path, "rb"):
            pass
    except IsADirectoryError:
        try:
            with os.scandir(path) as entries:
                next(entries, None)
        except OSError as exc:
            raise GitHubUnavailable(0, "local git branch") from exc
        return
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        raise GitHubUnavailable(0, "local git branch") from exc
    raise GitHubUnavailable(0, "local git branch")


def _resolve_commit(directory: str, ref: str) -> str:
    gitread.validate(ref)
    is_sha = _SHA.fullmatch(ref) is not None
    candidate = ref if is_sha else f"refs/heads/{ref}"
    if not is_sha:
        expected = b"\t" + candidate.encode()
        refs = gitread.run(directory, "for-each-ref", candidate).splitlines()
        if not any(line.endswith(expected) for line in refs):
            _confirm_loose_ref_absent(directory, candidate)
            raise GitHubError(404, "local git branch")
    try:
        return (
            gitread.run(directory, "rev-parse", f"{candidate}^{{commit}}")
            .decode()
            .strip()
        )
    except GitHubError as exc:
        if not is_sha and exc.status == 404:
            raise GitHubUnavailable(0, "local git branch") from exc
        raise


def _branch_sha(forge, repo: str, branch: str) -> str:
    return _resolve_commit(_directory(forge, repo), branch)


def _tree_entry(raw: bytes, name: str, hash_bytes: int) -> tuple[bytes, str] | None:
    wanted = name.encode("utf-8", errors="surrogateescape")
    offset = 0
    while offset < len(raw):
        space = raw.index(b" ", offset)
        nul = raw.index(b"\0", space + 1)
        end = nul + 1 + hash_bytes
        if raw[space + 1 : nul] == wanted:
            return raw[offset:space], raw[nul + 1 : end].hex()
        offset = end
    return None


def _read_object(
    directory: str, kind: str, object_sha: str, cap: int | None = None
) -> bytes:
    try:
        return gitread.run(directory, "cat-file", kind, object_sha, cap=cap)
    except GitHubUnavailable:
        raise
    except GitHubError as exc:
        raise GitHubUnavailable(0, f"local git {kind}") from exc


def _blob_sha(directory: str, ref: str, path: str) -> str | None:
    root = _resolve_commit(directory, ref)
    hash_bytes = len(root) // 2
    current = path
    for _ in range(40):
        parts = current.split("/")
        tree = root
        parents: list[str] = []
        for index, part in enumerate(parts):
            entry = _tree_entry(_read_object(directory, "tree", tree), part, hash_bytes)
            if entry is None:
                return None
            mode, object_sha = entry
            if mode == b"120000":
                target = _read_object(directory, "blob", object_sha).decode(
                    "utf-8", errors="surrogateescape"
                )
                if target.startswith("/"):
                    return None
                resolved = posixpath.normpath(
                    posixpath.join("/".join(parents), target, *parts[index + 1 :])
                )
                if resolved in {".", ".."} or resolved.startswith("../"):
                    return None
                current = resolved
                break
            if index == len(parts) - 1:
                return object_sha if mode in {b"100644", b"100755"} else None
            if mode != b"40000":
                return None
            tree = object_sha
            parents.append(part)
        else:
            return None
    return None


def _read_blob(directory: str, ref: str, path: str, cap: int | None = None):
    object_sha = _blob_sha(directory, ref, path)
    if object_sha is None:
        return None
    return _read_object(directory, "blob", object_sha, cap=cap)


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
        body = _read_blob(_directory(forge, repo), ref, path)
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise
    if body is None:
        return None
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
        return _read_blob(_directory(forge, repo), ref, path, cap=cap)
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
    return files


@op("pulls.compare")
def compare(forge, client, token: str, repo: str, base: str, head: str) -> dict:
    gitread.validate(base)
    gitread.validate(head)
    directory = _directory(forge, repo)
    base = _resolve_commit(directory, base)
    head = _resolve_commit(directory, head)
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
        "files": _files(directory, merge_base, head)[:300],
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
