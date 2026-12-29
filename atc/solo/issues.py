from typing import Any

from atc.github.client import GitHubError
from atc.redact import redact_text
from atc.solo import events
from atc.solo.ops import op


def _actor(forge, token: str) -> str:
    return {
        "solo-local-atc": "autop-atc[bot]",
        "solo-local-coder": "autop-coder[bot]",
        "solo-local-reviewer": "autop-reviewer[bot]",
    }.get(token, forge.solo_user)


def _repo(conn: Any, name: str) -> int:
    row = conn.execute(
        "SELECT r.id FROM github_repos r JOIN forge_repos f ON f.repo_id = r.id "
        "WHERE lower(r.full_name) = lower(%s)",
        (name,),
    ).fetchone()
    if row is None:
        raise GitHubError(404, "GET /repos/{owner}/{repo}")
    return int(row["id"])


def _payload(
    conn: Any, repo_id: int, number: int, *, lock: bool = False
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT number, kind, title, body, state, author, node_id "
        "FROM forge_items WHERE repo_id = %s AND number = %s"
        + (" FOR NO KEY UPDATE" if lock else ""),
        (repo_id, number),
    ).fetchone()
    if row is None:
        raise GitHubError(404, "GET /repos/{repo}/issues/{number}")
    labels = conn.execute(
        "SELECT name FROM forge_labels WHERE repo_id = %s AND number = %s "
        "ORDER BY name",
        (repo_id, number),
    ).fetchall()
    answer = {
        "number": row["number"],
        "title": row["title"],
        "body": row["body"],
        "state": row["state"],
        "labels": [{"name": item["name"]} for item in labels],
        "user": {"login": row["author"]},
        "node_id": row["node_id"],
        "html_url": "",
    }
    if row["kind"] == "pull":
        answer["pull_request"] = {}
    return answer


def _comment(row: Any, repo: str, number: int) -> dict[str, Any]:
    return {
        "id": row["id"],
        "body": row["body"],
        "user": {"login": row["author"]},
        "created_at": row["created_at"].isoformat(),
        "issue_url": f"/repos/{repo}/issues/{number}",
        "html_url": f"https://solo.invalid/{repo}/issues/{number}#issuecomment-{row['id']}",
    }


def _path(path: str) -> tuple[str, int]:
    parts = path.split("/")
    if len(parts) < 5 or parts[0] != "repos" or parts[3] != "issues":
        raise ValueError("invalid issue path")
    return "/".join(parts[1:3]), int(parts[4])


@op("issues.issue")
def issue(forge, client, token: str, repo: str, number: int):
    with forge.db.transaction() as conn:
        return _payload(conn, _repo(conn, repo), number)


@op("queries.issue")
def query_issue(forge, apps, client, installation_id, repo, number, *, token=None):
    try:
        return issue(forge, client, token or "", repo, number)
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise


@op("queries.repository_id")
def repository_id(forge, apps, client, installation_id, repo, *, token=None):
    with forge.db.transaction() as conn:
        row = conn.execute(
            "SELECT r.id FROM github_repos r JOIN forge_repos f ON f.repo_id = r.id "
            "WHERE lower(r.full_name) = lower(%s)",
            (repo,),
        ).fetchone()
        return int(row["id"]) if row else None


@op("issues.create_issue")
def create_issue(forge, client, token, repo, *, title, body, labels):
    actor = _actor(forge, token)
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        row = conn.execute(
            "SELECT next_number FROM forge_repos WHERE repo_id = %s FOR UPDATE",
            (repo_id,),
        ).fetchone()
        if row is None:
            raise GitHubError(404, "POST /repos/{repo}/issues")
        number = int(row["next_number"])
        conn.execute(
            "UPDATE forge_repos SET next_number = next_number + 1 WHERE repo_id = %s",
            (repo_id,),
        )
        conn.execute(
            "INSERT INTO forge_items "
            "(repo_id, number, kind, title, body, state, author, node_id) "
            "VALUES (%s, %s, 'issue', %s, %s, 'open', %s, %s)",
            (
                repo_id,
                number,
                redact_text(title, max_len=len(title) + 1),
                redact_text(body, max_len=len(body) + 1),
                actor,
                f"solo-issue-{repo_id}-{number}",
            ),
        )
        _add_labels(conn, repo_id, number, labels)
        created = _payload(conn, repo_id, number)
        events.record(
            conn, repo_id, "issues", "opened", events.issue_payload(created, actor)
        )
        return created


def _add_labels(conn, repo_id: int, number: int, labels: list[str]) -> list[str]:
    added = []
    for label in labels:
        row = conn.execute(
            "INSERT INTO forge_labels (repo_id, number, name) VALUES (%s, %s, %s) "
            "ON CONFLICT DO NOTHING RETURNING name",
            (repo_id, number, label),
        ).fetchone()
        if row is not None:
            added.append(str(row["name"]))
    return added


def _label_events(conn, repo_id, repo, number, sender, action, labels):
    item = _payload(conn, repo_id, number)
    event = "issues"
    if "pull_request" in item:
        from atc.solo.pulls import _payload as pull_payload

        item = pull_payload(conn, repo_id, repo, number)
        event = "pull_request"
    for label in labels:
        events.record(
            conn, repo_id, event, action, events.label_payload(item, sender, label)
        )
    return item["labels"]


@op("issues.add_labels")
@op("pulls.add_labels")
def add_labels(forge, client, token, repo, number, labels):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        _payload(conn, repo_id, number, lock=True)
        added = _add_labels(conn, repo_id, number, labels)
        return _label_events(
            conn, repo_id, repo, number, _actor(forge, token), "labeled", added
        )


@op("issues.remove_label")
def remove_label(forge, client, token, repo, number, label):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        _payload(conn, repo_id, number, lock=True)
        removed = conn.execute(
            "DELETE FROM forge_labels WHERE repo_id = %s AND number = %s AND name = %s",
            (repo_id, number, label),
        ).rowcount
        if removed:
            _label_events(
                conn, repo_id, repo, number, _actor(forge, token), "unlabeled", [label]
            )


@op("issues.ensure_label")
def ensure_label(
    forge, client, token, repo, name, color, description, before_write=None
):
    return None


def _post_comment(forge, token: str, repo: str, number: int, body: str):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        item = _payload(conn, repo_id, number, lock=True)
        actor = _actor(forge, token)
        row = conn.execute(
            "INSERT INTO forge_comments (repo_id, number, author, body) "
            "VALUES (%s, %s, %s, %s) RETURNING id, author, body, created_at",
            (
                repo_id,
                number,
                actor,
                redact_text(body, max_len=len(body) + 1),
            ),
        ).fetchone()
        posted = _comment(row, repo, number)
        payload = events.comment_payload(item, posted, actor)
        events.record(conn, repo_id, "issue_comment", "created", payload)
        return posted


@op("issues.comment")
@op("pulls.post_comment")
def comment(forge, client, token, repo, number, body):
    return _post_comment(forge, token, repo, number, body)


def _comments(forge, repo: str, number: int):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        _payload(conn, repo_id, number)
        rows = conn.execute(
            "SELECT id, author, body, created_at FROM forge_comments "
            "WHERE repo_id = %s AND number = %s ORDER BY id",
            (repo_id, number),
        ).fetchall()
        return [_comment(row, repo, number) for row in rows]


@op("issues._own_comments")
def own_comments(forge, client, token, repo, number, author):
    who = author.strip().lower()
    return [
        row
        for row in _comments(forge, repo, number)
        if row["user"]["login"].strip().lower() == who
    ]


@op("pulls.issue_comments")
def issue_comments(forge, client, token, repo, number):
    return _comments(forge, repo, number)


@op("pulls.issue_comment")
def issue_comment(forge, client, token, repo, comment_id):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        row = conn.execute(
            "SELECT id, number, author, body, created_at FROM forge_comments "
            "WHERE repo_id = %s AND id = %s",
            (repo_id, comment_id),
        ).fetchone()
        if row is None:
            raise GitHubError(404, "GET /repos/{repo}/issues/comments/{id}")
        return _comment(row, repo, int(row["number"]))


def _update(forge, repo: str, number: int, clause: str, values: tuple[Any, ...]):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        if not conn.execute(
            f"UPDATE forge_items SET {clause}, updated_at = CURRENT_TIMESTAMP "
            "WHERE repo_id = %s AND number = %s RETURNING number",
            (*values, repo_id, number),
        ).fetchone():
            raise GitHubError(404, "PATCH /repos/{repo}/issues/{number}")
        return _payload(conn, repo_id, number)


@op("issues.edit_body")
def edit_body(forge, client, token, repo, number, body):
    return _update(
        forge,
        repo,
        number,
        "body = %s",
        (redact_text(body, max_len=len(body) + 1),),
    )


@op("issues.close_issue")
def close_issue(forge, client, token, repo, number, reason="completed"):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        item = _payload(conn, repo_id, number, lock=True)
        if item["state"] == "closed":
            return item
        conn.execute(
            "UPDATE forge_items SET state = 'closed', closed_at = now(), "
            "updated_at = CURRENT_TIMESTAMP WHERE repo_id = %s AND number = %s",
            (repo_id, number),
        )
        item["state"] = "closed"
        payload = events.issue_payload(item, _actor(forge, token))
        events.record(conn, repo_id, "issues", "closed", payload)
        return item


@op("issues.blocked_by")
@op("issues.hold_dependencies")
def dependencies(forge, client, token, repo, number):
    if repo.startswith("repos/"):
        repo, number = _path(repo)
    with forge.db.transaction() as conn:
        _payload(conn, _repo(conn, repo), number)
    return []


@op("issues.hold_issue")
def hold_issue(forge, client, token, path):
    repo, number = _path(path)
    return issue(forge, client, token, repo, number)


@op("reads.issue_parent")
def issue_parent(forge, client, token, repo, number):
    # The local forge has no native issue ancestry.
    raise GitHubError(404, "GET /repos/{repo}/issues/{number}/parent")
