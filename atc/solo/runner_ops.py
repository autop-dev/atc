"""Allowlisted local forge reads for runner jobs."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from atc.db import Rejected
from atc.github import issues, pulls, repo_auth
from atc.solo.client import ForgeUnsupported, LocalForge
from atc.solo.pulls import pulls_by_head


class _ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Number(_ReadArgs):
    number: int = Field(gt=0, le=2**31 - 1)


class _Head(_ReadArgs):
    branch: str = Field(min_length=1, pattern=r"^[^\x00]+$")
    state: Literal["open", "all"]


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


def read(svc, scope, op, args):
    entry = READS.get(op)
    if entry is None:
        raise Rejected("unknown forge operation")
    model, operation = entry
    try:
        validated = model.model_validate(args)
    except ValidationError:
        raise Rejected("invalid forge arguments") from None
    if not isinstance(svc.github, LocalForge):
        raise ForgeUnsupported("runner forge reads")
    token = repo_auth.installation_token(
        svc, "coder", scope.installation_id, repository_ids=[scope.repo_id]
    ).token
    return operation(svc.github, token, scope.repo, **validated.model_dump())
