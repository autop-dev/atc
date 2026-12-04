"""Scope hand-off: an issue comment that changed the issue's scope reaches the
issue's open pull request (control spec 072).

`address_issue_comment` is reply/record only (D37): its agent may adopt a
stakeholder's design feedback into the issue body, but never implements.
Before this, nothing carried that change onwards when the issue already had
an open PR — the card sat in Ready for Review, the sweep's implement pass
skipped it, and the coder's own note on the PR is a bot comment intake
ignores. The PR could then merge without the change the issue now asks for
(example-co/admin-web#267 → #270, 2026-11-12).

The decision stays on the plane and never trusts the agent's account of what
it did: the builder digests the issue body (`BODY_DIGEST`, plane-only — the
runner never reads it), the settle of a successful run plans one `enqueue`
of `KIND`, and `build_job` re-reads the body. Only a changed body on an open
issue whose `feat/issue-N` PR is open, Autop's (`autop` label) and not held
becomes an `address_review` on that PR, triggered by the human's issue
comment. Every other answer is a `Rejected` — the normal "nothing to do":

* unchanged body — a question answered, a premise rebutted;
* no open PR — the next implement run reads the new body itself;
* a live implement or coder mention on the branch — it reads the new body;
* a held PR (`needs-human`, …) — a person decides, as for any feedback.

A body edited by a person in the same window also counts as changed: the PR
should match the issue either way.
"""

from __future__ import annotations

import dataclasses
import hashlib
from typing import Any

from atc.db import Rejected
from atc.flows.review import Reads
from atc.github import issues, queries
from atc.github import reads as github_reads
from atc.services import Services
from atc.store.records import JobRecord, Project

KIND = "scope_handoff"
# Plane-only packet field of `address_issue_comment`: the issue body's digest
# when the job was built.
BODY_DIGEST = "issue_body_sha256"
# Live jobs on the branch that read the issue body themselves.
_READS_THE_BODY = frozenset({"implement", "issue_mention"})


def digest(body: Any) -> str:
    return hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()


def settle(plan: Any, job: Any) -> None:
    """A successful `address_issue_comment` run: plan the hand-off check. A
    packet built before this field existed has nothing to compare with."""
    before = str(job.packet.get(BODY_DIGEST) or "")
    comment_id = int(job.packet.get("comment_id") or 0)
    if not before or not comment_id:
        return
    plan.add(
        "enqueue",
        KIND,
        kind=KIND,
        repo_id=job.repo_id,
        number=job.number,
        comment_id=comment_id,
        body_digest=before,
        priority="P1",
    )


def build_job(
    svc: Services,
    project: Project,
    repo_id: int,
    issue: int,
    comment_id: int,
    body_digest: str,
    *,
    priority: str = "P1",
) -> JobRecord:
    from atc.flows import pr_jobs  # it imports this module for the digest

    reads = Reads(svc, project, repo_id)
    found = queries.issue(
        svc.apps,
        svc.github,
        reads.installation_id,
        reads.repo,
        issue,
        token=reads.token,
    )
    if not isinstance(found, dict):
        raise Rejected(f"issue #{issue} is unreadable")
    if found.get("state") != "open":
        raise Rejected(f"issue #{issue} is not open")
    if digest(found.get("body")) == body_digest:
        raise Rejected(f"issue #{issue} body unchanged — no scope change")
    branch = f"feat/issue-{issue}"
    pr = github_reads.pr_for_branch(svc.github, reads.token, reads.repo, branch)
    if pr is None:
        raise Rejected(f"no open PR from {branch} — the implement run reads the body")
    holder = pr_jobs.branch_holder(svc, project, reads.repo_id, branch)
    if holder in _READS_THE_BODY:
        raise Rejected(f"a live {holder} on {branch} reads the new body")
    pull = reads.pull(pr)
    if "autop" not in issues.label_names(pull):
        raise Rejected(f"PR #{pr} is not labeled autop")
    job = pr_jobs.build_address_review_job(
        svc,
        project,
        repo_id,
        pr,
        comment_id=comment_id,
        comment_kind="issue",
        source="human",
        priority=priority,
    )
    packet = {
        **job.packet,
        "feedback": feedback(
            reads.repo, issue, pr, str(job.packet.get("feedback") or "")
        ),
        "scope_issue": issue,  # plane-only: where the change came from
    }
    # Its own key: the same comment id on the PR itself would be another round.
    return dataclasses.replace(
        job,
        packet=packet,
        idempotency_key=f"address_review:{repo_id}#{pr}:scope:{comment_id}",
    )


def feedback(repo: str, issue: int, pr: int, request: str) -> str:
    """The one finding the coder addresses: bring the PR to the issue's
    current scope. The request is the human's words, quoted as data."""
    quoted = "\n".join(f"> {line}" for line in request.strip().splitlines())
    return (
        f"- [BLOCKING] Scope change on issue #{issue}: after PR #{pr} was opened, "
        "a maintainer asked for a change on the issue and Autop recorded it in "
        f"the issue body. Read the current issue (`gh issue view {issue} --repo "
        f"{repo} --comments`) and bring this PR to its scope: implement what the "
        "issue now requires that the PR does not, and nothing it does not ask "
        "for.\n\nThe maintainer's request:\n\n" + quoted
    )
