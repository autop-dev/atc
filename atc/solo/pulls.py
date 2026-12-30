"""Local change requests exposed through the GitHub pull interfaces."""

from __future__ import annotations

from typing import Any

from atc.github.client import GitHubError
from atc.github.issues import STATUS_DESCRIPTION_MAX
from atc.github.pulls import FILES_LIMIT
from atc.redact import redact_text
from atc.solo import events, gitops
from atc.solo.issues import _actor, _repo
from atc.solo.ops import op


def _payload(
    conn: Any, repo_id: int, repo: str, number: int, *, lock=False
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT i.number, i.title, i.body, i.state, i.author, i.node_id, "
        "i.draft, i.head_ref, i.head_sha, i.base_ref, r.default_branch "
        "FROM forge_items i JOIN github_repos r ON r.id = i.repo_id "
        "WHERE i.repo_id = %s AND i.number = %s AND i.kind = 'pull'"
        + (" FOR NO KEY UPDATE OF i" if lock else ""),
        (repo_id, number),
    ).fetchone()
    if row is None:
        raise GitHubError(404, "GET /repos/{repo}/pulls/{number}")
    labels = conn.execute(
        "SELECT name FROM forge_labels WHERE repo_id = %s AND number = %s "
        "ORDER BY name",
        (repo_id, number),
    ).fetchall()
    return {
        "number": row["number"],
        "state": row["state"],
        "draft": row["draft"],
        "title": row["title"],
        "body": row["body"],
        "labels": [{"name": item["name"]} for item in labels],
        "user": {"login": row["author"]},
        "node_id": row["node_id"],
        "merged": False,
        "head": {
            "ref": row["head_ref"],
            "sha": row["head_sha"],
            "repo": {"full_name": repo},
        },
        "base": {
            "ref": row["base_ref"],
            "repo": {
                "full_name": repo,
                "default_branch": row["default_branch"],
            },
        },
    }


@op("pulls.create_pull")
def create_pull(forge, client, token, repo, *, title, body, head, base, draft=False):
    actor = _actor(forge, token)
    try:
        head_sha = gitops._branch_sha(forge, repo, head)
    except GitHubError as exc:
        if type(exc) is GitHubError and exc.status == 404:
            raise GitHubError(422, "POST /repos/{repo}/pulls") from None
        raise
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        row = conn.execute(
            "SELECT next_number FROM forge_repos WHERE repo_id = %s FOR UPDATE",
            (repo_id,),
        ).fetchone()
        number = int(row["next_number"])
        conn.execute(
            "UPDATE forge_repos SET next_number = next_number + 1 WHERE repo_id = %s",
            (repo_id,),
        )
        conn.execute(
            "INSERT INTO forge_items (repo_id, number, kind, title, body, state, "
            "author, node_id, draft, head_ref, head_sha, base_ref) "
            "VALUES (%s, %s, 'pull', %s, %s, 'open', %s, %s, %s, %s, %s, %s)",
            (
                repo_id,
                number,
                redact_text(title, max_len=len(title) + 1),
                redact_text(body, max_len=len(body) + 1),
                actor,
                f"solo-pull-{repo_id}-{number}",
                bool(draft),
                head,
                head_sha,
                base,
            ),
        )
        created = _payload(conn, repo_id, repo, number)
        events.record(
            conn, repo_id, "pull_request", "opened", events.pull_payload(created, actor)
        )
        return created


@op("pulls.pull")
def pull(forge, client, token, repo, number, *, what=None):
    del what
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        return _payload(conn, repo_id, repo, number)


def pulls_by_head(forge, token, repo, *, branch, state):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        rows = conn.execute(
            "SELECT number, state, draft, head_ref, head_sha FROM forge_items "
            "WHERE repo_id = %s AND kind = 'pull' AND head_ref = %s "
            "AND (%s OR state = 'open') ORDER BY number",
            (repo_id, branch, state == "all"),
        ).fetchall()
        return [
            {
                "number": row["number"],
                "state": row["state"],
                "draft": row["draft"],
                "head": {"ref": row["head_ref"], "sha": row["head_sha"]},
            }
            for row in rows
        ]


def _open_by_head(forge, repo: str, head: str):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        row = conn.execute(
            "SELECT number FROM forge_items WHERE repo_id = %s AND kind = 'pull' "
            "AND state = 'open' AND head_ref = %s ORDER BY number LIMIT 1",
            (repo_id, head),
        ).fetchone()
        return _payload(conn, repo_id, repo, int(row["number"])) if row else None


@op("pulls.open_by_head")
def open_by_head(forge, client, token, repo, head):
    return _open_by_head(forge, repo, head)


@op("reads.pr_for_branch")
def pr_for_branch(forge, client, token, repo, branch, *, strict=False):
    del strict
    found = _open_by_head(forge, repo, branch)
    return int(found["number"]) if found else None


def _change_records(forge, repo: str, number: int) -> list[dict[str, Any]]:
    found = pull(forge, forge, "", repo, number)
    directory = gitops._directory(forge, repo)
    base = gitops._resolve_commit(directory, found["base"]["ref"])
    head = gitops._resolve_commit(directory, found["head"]["sha"])
    merge_base = gitops._decode(
        gitops.gitread.run(directory, "merge-base", base, head)
    ).strip()
    return gitops._files(directory, merge_base, head)


@op("pulls.changed_files")
def changed_files(forge, client, token, repo, number):
    records = _change_records(forge, repo, number)
    if len(records) >= FILES_LIMIT:
        return None
    return sorted({item["filename"] for item in records})


@op("pulls.set_base")
def set_base(forge, client, token, repo, number, base):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        pull = _payload(conn, repo_id, repo, number, lock=True)
        previous = pull["base"]["ref"]
        if previous == base:
            return
        conn.execute(
            "UPDATE forge_items SET base_ref = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE repo_id = %s AND number = %s",
            (base, repo_id, number),
        )
        pull["base"]["ref"] = base
        payload = events.pull_payload(pull, _actor(forge, token))
        payload["changes"] = {"base": {"ref": {"from": previous}}}
        events.record(conn, repo_id, "pull_request", "edited", payload)


@op("pulls.mark_ready")
def mark_ready(forge, client, token, node_id):
    with forge.db.transaction() as conn:
        row = conn.execute(
            "SELECT repo_id, number, draft FROM forge_items "
            "WHERE node_id = %s AND kind = 'pull' FOR NO KEY UPDATE",
            (node_id,),
        ).fetchone()
        if row is None:
            raise GitHubError(404, "markPullRequestReadyForReview")
        if not row["draft"]:
            return
        repo_id, number = row["repo_id"], row["number"]
        conn.execute(
            "UPDATE forge_items SET draft = FALSE, updated_at = CURRENT_TIMESTAMP "
            "WHERE repo_id = %s AND number = %s",
            (repo_id, number),
        )
        repo = events.repository(conn, repo_id)
        ready = _payload(conn, repo_id, repo["full_name"], number)
        payload = events.pull_payload(ready, _actor(forge, token))
        events.record(conn, repo_id, "pull_request", "ready_for_review", payload)


@op("pulls.native_links")
def native_links(forge, client, token, repo, issue):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        item = conn.execute(
            "SELECT node_id FROM forge_items WHERE repo_id = %s AND number = %s "
            "AND kind = 'issue'",
            (repo_id, issue),
        ).fetchone()
        if item is None:
            return None
        rows = conn.execute(
            "SELECT p.number, p.state, p.draft FROM forge_links l "
            "JOIN forge_items p ON p.repo_id = l.repo_id AND p.number = l.pull "
            "WHERE l.repo_id = %s AND l.issue = %s ORDER BY p.number",
            (repo_id, issue),
        ).fetchall()
        links = [
            {
                "repo": repo,
                "number": r["number"],
                "state": str(r["state"]).upper(),
                "draft": r["draft"],
            }
            for r in rows
        ]
        return str(item["node_id"]), links, True


@op("pulls.add_native_link")
def add_native_link(forge, client, token, issue_id, pr_id):
    with forge.db.transaction() as conn:
        rows = conn.execute(
            "SELECT repo_id, number, kind FROM forge_items WHERE node_id IN (%s, %s)",
            (issue_id, pr_id),
        ).fetchall()
        by_id = {row["kind"]: row for row in rows}
        issue, pull_item = by_id.get("issue"), by_id.get("pull")
        if (
            issue is None
            or pull_item is None
            or issue["repo_id"] != pull_item["repo_id"]
        ):
            raise GitHubError(404, "addCloseIssueReferences")
        conn.execute(
            "INSERT INTO forge_links (repo_id, issue, pull) VALUES (%s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (issue["repo_id"], issue["number"], pull_item["number"]),
        )


@op("issues.set_status")
def set_status(forge, client, token, repo, sha, *, context, state, description):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        text = redact_text(description or "")[:STATUS_DESCRIPTION_MAX]
        conn.execute(
            "INSERT INTO forge_statuses (repo_id, sha, context, state, description) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (repo_id, sha, context) "
            "DO UPDATE SET state = EXCLUDED.state, description = EXCLUDED.description, "
            "updated_at = CURRENT_TIMESTAMP",
            (repo_id, sha, context, state, text),
        )


@op("issues.status_state")
def status_state(forge, client, token, repo, sha, *, context):
    with forge.db.transaction() as conn:
        row = conn.execute(
            "SELECT state FROM forge_statuses WHERE repo_id = %s AND sha = %s "
            "AND context = %s",
            (_repo(conn, repo), sha, context),
        ).fetchone()
        return str(row["state"]) if row else ""
