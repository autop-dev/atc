"""Allowlisted local forge operations for runner jobs."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from atc.db import NotFound, Rejected
from atc.github import issues, pulls, repo_auth
from atc.github.client import GitHubError, GitHubRefused
from atc.redact import redact_text
from atc.solo import gitops
from atc.solo.client import ForgeUnsupported, LocalForge
from atc.solo.pulls import pulls_by_head
from atc.store.leases import branch_of


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Number(_Args):
    number: int = Field(gt=0, le=2**31 - 1)


class _Head(_Args):
    branch: str = Field(min_length=1, pattern=r"^[^\x00]+$")
    state: Literal["open", "all"]


_Text = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]


class _OpenPull(_Args):
    title: _Text = Field(min_length=1)
    body: _Text
    base: _Text = Field(min_length=1)
    labels: list[_Text] = Field(default_factory=list)


class _Comment(_Number):
    body: _Text


class PullAlreadyOpen(Exception):
    def __init__(self, number: int):
        super().__init__("a change request already exists")
        self.number = number


class WriteRefused(Exception):
    pass


def _open_pull(conn, forge, token, scope, *, base, labels, **details):
    branch = scope.packet.get("branch")
    if not branch:
        raise WriteRefused("job has no forge branch")
    identifiers = [base, *labels]
    if any(redact_text(value, max_len=len(value)) != value for value in identifiers):
        raise Rejected("invalid forge arguments")
    # Serialize duplicate detection with local pull creation in this repository.
    conn.execute(
        "SELECT 1 FROM forge_repos WHERE repo_id = %s FOR UPDATE", (scope.repo_id,)
    )
    existing = pulls.open_by_head(forge, token, scope.repo, branch)
    if existing is not None:
        raise PullAlreadyOpen(existing["number"])
    if base == branch:
        raise Rejected("invalid forge arguments")
    directory = gitops._directory(forge, scope.repo)
    try:
        base_sha = gitops._resolve_commit(directory, base)
        head_sha = gitops._resolve_commit(directory, branch)
    except GitHubError as exc:
        if exc.status == 404 or isinstance(exc, GitHubRefused):
            raise Rejected("invalid forge arguments") from None
        raise
    if base_sha == head_sha:
        raise Rejected("invalid forge arguments")
    opened = pulls.create_pull(
        forge, token, scope.repo, head=branch, base=base, draft=True, **details
    )
    number = opened["number"]
    if labels:
        pulls.add_labels(forge, token, scope.repo, number, labels)
    return {"number": number}


def _target_number(value):
    return value.get("number") if isinstance(value, dict) else value


def _comment(conn, forge, token, scope, *, number, body):
    issue = _target_number(scope.packet.get("issue"))
    pr = _target_number(scope.packet.get("pr"))
    if number not in (issue, pr):
        target = conn.execute(
            "SELECT (kind = 'pull' AND state = 'open' AND head_ref = %s) AS allowed "
            "FROM forge_items WHERE repo_id = %s AND number = %s FOR NO KEY UPDATE",
            (branch_of(scope.packet), scope.repo_id, number),
        ).fetchone()
        if target is None:
            raise NotFound("forge record does not exist")
        if not target["allowed"]:
            raise WriteRefused("forge target outside job scope")
    return {"id": issues.comment(forge, token, scope.repo, number, body)["id"]}


def _issue_comments(forge, token, repo, *, number):
    return [
        {key: row[key] for key in ("id", "body", "user", "created_at")}
        for row in pulls.issue_comments(forge, token, repo, number)
    ]


READS = {
    "issue": (_Number, issues.issue),
    "issue_comments": (_Number, _issue_comments),
    "pull": (_Number, pulls.pull),
    "pulls_by_head": (_Head, pulls_by_head),
}
WRITES = {
    "open_pull": (_OpenPull, _open_pull, {"implement"}),
    "comment": (_Comment, _comment, {"implement", "pre_review", "address_review"}),
}


def dispatch(svc, scope, op, args, conn):
    if conn is None:
        if op not in READS:
            raise Rejected("unknown forge operation")
        model, operation = READS[op]
    else:
        model, operation, kinds = WRITES[op]
        if not scope.mutating or scope.kind not in kinds:
            raise WriteRefused("job kind cannot perform this forge operation")
    try:
        validated = model.model_validate(args).model_dump()
    except ValidationError:
        raise Rejected("invalid forge arguments") from None
    if not isinstance(svc.github, LocalForge):
        raise ForgeUnsupported("runner forge")
    token = repo_auth.installation_token(
        svc, "coder", scope.installation_id, repository_ids=[scope.repo_id]
    ).token
    if conn is None:
        return operation(svc.github, token, scope.repo, **validated)
    return operation(conn, svc.github, token, scope, **validated)
