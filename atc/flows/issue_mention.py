"""`issue_mention`: a trusted `@autop-coder` (or `/autop`, D98) instruction on
a plain issue.

The plane's half of the core's `issue_mention` (f10f526, #414 / spec 298
US2): app.py `_dispatch_issue_coder_mention` (the intake gates),
dispatcher.py `MENTION_ISSUE_REFUSALS`, `issue_mention_job_key`,
`issue_conversation` and the bookkeeping tail of `issue_mention` (the
counter charge and its logged cap bypass, the reactions, the new-or-advanced
PR's label and publication, the one failure notice). Its own job kind
because neither neighbour fits (D86): `address_issue_comment` is reply-only
in a detached checkout and forbids implementation; `implement` moves the
card and labels at every step, which a mention does only on a hand-back (C84).

* Intake runs after the bot / marker / empty-body guards and *before* the
  priority, `needs-human` and `blocked-on-question` gates: a maintainer's
  explicit request may act on an otherwise held issue, but never without
  write standing, and never on a closed issue (one marked refusal). A
  parent epic's `human-task` hold (D85) is honoured — refused once with
  reason `human-task` (operator default for D86's open question; the core
  bypassed the issue's *own* holds and had no epic hold yet), and so is a
  pending post-release follow-up's gate (spec 023 US6). A matched
  mention always consumes the delivery, so an untrusted command never falls
  through into a reply-only job.
* The builder re-reads the issue (open, not a PR) and the comment (on this
  issue, not by a bot, still mentioning the coder); only ids crossed the
  intake. The instruction and the bounded, untrusted mention context
  (`mention_context.build_issue`) ride in the packet with the implement
  route, prompt append and conventions, and `min_protocol` = 4: an older
  runner has no executor and must never claim it.
* Claim: the `issuecomment:` counter is charged, never capped (a trusted
  mention bypasses the cap; the core logged it), and `eyes` goes on the
  comment.
* Settle, from the runner's `completion {replied, pr, advanced}`: a new or
  advanced PR gets `autop` and then pre-review (without the issue, so no
  card move) or ready + obligatory reviewers; success resets the counter
  and reacts `hooray`; any failure posts one marked notice naming the
  failure kind and any recovery branch, and reacts `confused`.
* Hand-back (C84, narrowing D86): when the issue carried `needs-human` at
  build and the run published or advanced its PR, the maintainer's mention
  was the human decision the hand-off asked for. The hold is removed, the
  card goes Blocked → In Progress, and the publication carries the issue so
  the approval moves it on to Ready for Review, as an implement's would.
  A reply, a failure or an epic leaves the labels and the card alone: the
  hand-off then still stands.

Divergence (D44, as implement): the core turned a failed label/ready write
into a `publication_failed` notice; here those writes are plane actions
after the report, visible on the job.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from atc import projectconfig, protocol, routing
from atc.db import Rejected
from atc.flows import implement, mention_context, read_repos
from atc.flows import review_context as rc
from atc.flows.outcomes import (
    MARKER,
    MAX_ISSUE_COMMENT_ATTEMPTS,
    Job,
    Plan,
    finish_run,
)
from atc.github import issues, pulls, queries, reads, threads
from atc.github.client import GitHubError
from atc.redact import redact_text
from atc.services import Services
from atc.store import counters
from atc.store.records import JobRecord, Project

if TYPE_CHECKING:
    from atc.flows.intake import Delivery, Work

log = logging.getLogger("atc.issue_mention")

KIND = "issue_mention"
MENTION_CONTEXT_MAX_BYTES = 16_000
MENTION_CONVERSATION_FALLBACK = 5
# The core's MENTION_ISSUE_REFUSALS, plus the D85 epic hold.
REFUSALS = {
    "closed": "Autop: `@{handle}` was mentioned but this issue is not open. "
    "Reopen it and mention the coder again.",
    "human-task": "Autop: `@{handle}` was mentioned but this issue belongs to "
    "epic {epic}, which is labeled `human-task`: a person owns that work. "
    "Remove the label from the epic, then mention the coder again.",
    "post-release-pending": "Autop: `@{handle}` was mentioned but this issue "
    "is a post-release follow-up still waiting for its release pull requests "
    "to merge. Mention the coder again once it has moved to Todo.",
}
# The core's failure-kind words (`issue_mention`'s notice), keyed by the
# runner's wire subtype.
_FAILURE_KINDS = {
    "completion_missing": "completion not observed",
    "spawn_failed": "invalid implement route",
    "publication_failed": "publication failed",
    "publication_auth_failed": "publication failed",
    "publication_check_failed": "publication failed",
    "publication_check_auth_failed": "publication failed",
    "unpublished_work": "publication failed",
}
_NOTICE_MAX_CHARS = 1_000
_ZWSP = "​"


def job_key(repo_id: int, issue: int, comment_id: int) -> str:
    """One delivery's durable identity (`issue_mention_job_key`): a redelivery
    or a re-sent webhook for the same comment never buys a second run."""
    return f"{KIND}:{int(repo_id)}#{int(issue)}:{int(comment_id)}"


# D98: GitHub Apps are not offered by @-autocomplete, so `/autop` at the very
# start of a comment is the same request as the mention. Only the start
# counts, as Markdown would render a paragraph there: blank lines and up to
# three spaces of indent may precede it (four, or a tab, is an indented code
# block). Mid-line text, inline code, fences and `> ` quoted replies all put
# something else first and never trigger. `(?=\s|\Z)` keeps `/autopilot`,
# `/autop-coder` and `/autop:` out.
CODER_COMMAND = r"\A(?:[ \t]*\r?\n)*[ ]{0,3}/autop(?=\s|\Z)"


def coder_pattern(coder_bot: str) -> re.Pattern:
    """`config.CODER_MENTION_RE` for this plane's Coder App, widened by the
    `/autop` command (D98). The one coder-request matcher: `intake_pr` and
    this module's intake and builder all `.search` a body with it."""
    handle = re.escape(coder_bot.removesuffix("[bot]"))
    return re.compile(rf"@{handle}(?![\w-])|{CODER_COMMAND}", re.IGNORECASE)


def counter_key(job: Job) -> str:
    """Charged to the issue-comment counter, as the core (`attempts_key`)."""
    return f"issuecomment:{job.repo}#{job.number}"


# ── intake ───────────────────────────────────────────────────────────────────


def intake(w: Work, d: Delivery, issue: Mapping[str, Any], comment: Mapping) -> bool:
    """`_dispatch_issue_coder_mention`: True when the comment is a coder
    mention (handled, whatever the answer), False to fall through to the
    ordinary issue-comment gates. The caller already refused bots, Autop's
    own marker and an empty body."""
    from atc.flows.intake import _followup_pending, human_task_epic, lacks_write

    body = str(comment.get("body") or "")
    if not coder_pattern(w.bots["coder"]).search(body):
        return False
    number = int(issue.get("number") or 0)
    login = str((comment.get("user") or {}).get("login") or "")
    assoc = str(comment.get("author_association") or "")
    if refused := lacks_write(w, login, assoc):
        w.note(f"coder mention by {refused} — needs write standing on the repo")
        return True
    if issue.get("state") != "open":
        _refuse(w, d, number, "closed")
        return True
    if epic := human_task_epic(w, number):
        # D85 + D86 (operator default): the epic's owner decides every
        # sub-issue, a mention included. The walk runs only here, after the
        # cheap payload gates.
        _refuse(w, d, number, "human-task", epic=epic)
        return True
    if _followup_pending(w, number):
        # Spec 023 US6 (FR-007): only the exact-merge gate releases it.
        _refuse(w, d, number, "post-release-pending")
        return True
    comment_id = int(comment.get("id") or 0)
    if not comment_id:
        w.note("coder mention without a comment id")
        return True
    w.job({"kind": KIND, "number": number, "comment_id": comment_id, "priority": "P1"})
    return True


def _refuse(w: Work, d: Delivery, number: int, reason: str, *, epic: str = "") -> None:
    """One refusal per (issue, reason): the token dedups on GitHub (the
    outbox's `comment_once`) and in the outbox itself."""
    from atc.flows.intake import planned

    token = f"<!-- autop-mention-refused reason={reason} -->"
    text = REFUSALS[reason].format(
        handle=w.bots["coder"].removesuffix("[bot]"), epic=epic
    )
    w.act(
        f"intake:{d.delivery}",
        [
            planned(
                "comment_once",
                f"mention-refused:{w.repo_id}#{number}:{reason}",
                w.repo_id,
                number,
                body=f"{MARKER}\n{token}\n{text}",
                token=token,
            )
        ],
    )
    w.note(f"coder mention on issue #{number}: {reason}")


# ── the job ──────────────────────────────────────────────────────────────────


def build_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    comment_id: int,
    *,
    priority: str = "P1",
) -> JobRecord:
    """Re-read the issue and the comment by id, then the packet D86 lists."""
    return _build_job(
        svc,
        project,
        repo_id,
        number,
        comment_id,
        priority=priority,
    )


def _build_validated_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    comment_id: int,
    *,
    author: str,
    body_digest: str,
    instruction: str,
    priority: str = "P1",
) -> JobRecord:
    """Build from a unified source already authorized by ``comment_guard``.

    The source body and author are still rebound to GitHub here.  This seam
    deliberately skips only the legacy handle regex: a unified ``@autop``
    source is not an ``@autop-coder`` command, while every other packet and
    publication rule remains the established issue-mention contract.
    """
    if not author or not re.fullmatch(r"[0-9a-f]{64}", body_digest):
        raise Rejected("validated comment source is malformed")
    if not instruction.strip():
        raise Rejected("validated comment instruction is empty")
    return _build_job(
        svc,
        project,
        repo_id,
        number,
        comment_id,
        priority=priority,
        validated=(author, body_digest, instruction),
    )


def _build_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    comment_id: int,
    *,
    priority: str,
    validated: tuple[str, str, str] | None = None,
) -> JobRecord:
    from atc.flows import credential_recovery
    from atc.flows.review import Reads

    r = Reads(svc, project, repo_id)
    config = projectconfig.for_project(project)
    route = routing.flow_route(config, "implement")
    found = queries.issue(
        svc.apps, svc.github, r.installation_id, r.repo, number, token=r.token
    )
    if not isinstance(found, dict):
        raise Rejected(f"issue #{number} is unreadable")
    if "pull_request" in found:
        raise Rejected(f"#{number} is a pull request, not an issue")
    if found.get("state") != "open":
        raise Rejected(f"issue #{number} is not open")
    with svc.database().transaction() as conn:
        if credential_recovery.pending(
            conn, project.workspace_id, project.id, r.repo, number
        ):
            # D78: the kept commit on `feat/issue-N` waits for its exact-SHA
            # republish; a mention run on that branch could overwrite it.
            raise Rejected(
                "an exact-SHA credential recovery of this issue's branch is pending"
            )
    token = r.token
    try:
        comment = pulls.issue_comment(svc.github, token, r.repo, comment_id)
    except GitHubError as exc:
        if exc.status == 404:
            raise Rejected(f"comment {comment_id} does not exist") from None
        raise
    if not str(comment.get("issue_url") or "").endswith(f"/issues/{number}"):
        raise Rejected(f"comment {comment_id} is not on issue #{number}")
    user = comment.get("user") or {}
    author = str(user.get("login") or "")
    if not author or author.endswith("[bot]") or user.get("type") == "Bot":
        raise Rejected("coder mentions by bots are ignored")
    body = str(comment.get("body") or "")
    coder = r.bots["coder"]
    if validated is None:
        instruction = body
    else:
        expected_author, expected_digest, instruction = validated
        if author.casefold() != expected_author.casefold():
            raise Rejected(f"comment {comment_id} author changed")
        if hashlib.sha256(body.encode()).hexdigest() != expected_digest:
            raise Rejected(f"comment {comment_id} body changed")
    if validated is None and not coder_pattern(coder).search(instruction):
        # Edited after delivery: the instruction the job would carry is not
        # the command that was sent.
        raise Rejected(f"comment {comment_id} no longer mentions the coder")
    branch = f"feat/issue-{number}"
    conversation = threads.issue_conversation(svc.github, token, r.repo, number, found)
    packet: dict[str, Any] = {
        "issue": number,
        "instruction": instruction,
        "comment_id": comment_id,
        # `outcomes.trigger_of` reacts on the trigger comment.
        "trigger_comment_id": comment_id,
        "comment_kind": "issue",
        "mention_author": author,
        "branch": branch,
        # The core's prompt rule: an epic takes replies only, never a PR.
        "reply_only": "epic" in issues.label_names(found),
        # Plane-only (C84): the hand-off this mention may resolve on success.
        "hand_back": "needs-human" in issues.label_names(found)
        and "epic" not in issues.label_names(found),
        "mention_context": mention_context.build_issue(
            instruction=instruction,
            author=author,
            comment_id=comment_id,
            title=conversation["title"] if conversation else None,
            body=conversation["body"] if conversation else None,
            comments=conversation["comments"] if conversation else None,
            marker=rc.MARKER,
            completion_marker=rc.REVIEW_COMPLETION_MARKER,
            coder_login=coder,
            fallback_window=MENTION_CONVERSATION_FALLBACK,
            max_bytes=MENTION_CONTEXT_MAX_BYTES,
        ),
        "route": route,
        "prompt_append": config.prompt_append("implement"),
        "conventions": implement.CONVENTIONS,
        "bots": {"coder": coder},
        # Plane-only: what lease-loss reconciliation compares against
        # (`reconcile_decision`). An unreadable read (None) cannot prove "no
        # movement", so lease loss then ends in the notice, never a requeue.
        "reconcile_base": {
            "pr": reads.pr_for_branch(svc.github, token, r.repo, branch),
            "head": reads.branch_head(svc.github, token, r.repo, branch),
        },
        "min_protocol": protocol.ISSUE_MENTION,
    }
    read_repos.add(packet, svc, project, config, r.repo, None, r.token_for_repo)
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=job_key(repo_id, number, comment_id),
        project_id=project.id,
        kind=KIND,
        target=f"{r.repo}#{number}",
        priority=priority,
        state="queued",
        packet=packet,
        repo_id=repo_id,
        runtime=route["full"].get("provider"),
        mutating=True,
    )


# ── claim ────────────────────────────────────────────────────────────────────


def on_claim(conn: Any, job: Job) -> None:
    """Before the charge: a trusted mention is never stopped by the
    issue-comment cap, but the bypass is logged (the core's `cap bypassed`)."""
    used = counters.get(conn, job.workspace_id, job.project_id, counter_key(job))
    if used >= MAX_ISSUE_COMMENT_ATTEMPTS:
        log.info(
            "job %s: trusted mention on %s#%s — issue-comment cap bypassed",
            job.id,
            job.repo,
            job.number,
        )


# ── settle ───────────────────────────────────────────────────────────────────


def _completion(detail: Mapping[str, Any]) -> tuple[bool, int | None, bool]:
    """(replied, pr, advanced) from the report; malformed fields read as "not
    observed" (a failure notice, never a false success)."""
    raw = detail.get("completion")
    completion = raw if isinstance(raw, Mapping) else {}
    pr = completion.get("pr")
    pr = pr if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0 else None
    return completion.get("replied") is True, pr, completion.get("advanced") is True


def settle(
    conn: Any,
    plan: Plan,
    job: Job,
    outcome: str,
    detail: Mapping[str, Any],
    charged: int | None,
) -> tuple[str, str | None]:
    run = detail.get("run") if isinstance(detail.get("run"), Mapping) else {}
    replied, pr, _advanced = _completion(detail)
    comment = int(job.packet.get("comment_id") or 0)
    observed = replied or pr is not None
    succeeded = bool(run and run.get("ok") and observed)
    hand_back = succeeded and pr is not None and job.packet.get("hand_back") is True
    if hand_back:
        _hand_back(plan, job)
    if pr is not None:
        # The core published a new or advanced PR before judging the run.
        _publish(plan, job, pr, issue=job.number if hand_back else None)
    if succeeded:
        counters.reset(conn, job.workspace_id, job.project_id, counter_key(job))
        plan.add(
            "reaction",
            "hooray",
            comment_id=comment,
            comment_kind="issue",
            content="hooray",
        )
        return finish_run(run, cap=job.cap)
    if run and run.get("ok"):
        # A clean exit whose effect GitHub does not show (a runner that
        # skipped its own check must not read as success).
        run = {
            **run,
            "ok": False,
            "subtype": "completion_missing",
            "result": "completion not observed: no completion reply, no PR, no push",
        }
    plan.add("comment", "failure-notice", body=_notice(run, detail))
    plan.add(
        "reaction",
        "confused",
        comment_id=comment,
        comment_kind="issue",
        content="confused",
    )
    if not run:
        note = str(detail.get("note") or detail.get("reason") or "")[:120]
        return "failed", note or "no agent ran"
    state, note = finish_run(run, cap=job.cap)
    return ("failed" if state == "succeeded" else state), note


def _hand_back(plan: Plan, job: Job) -> None:
    """C84: the mention answered the issue's hand-off, so the hold goes and
    the card returns to In Progress. Both are idempotent and the move applies
    only from Blocked: a person who already moved the card keeps their
    choice. Planned before the publication, whose card move reads holds."""
    plan.add("unlabel", "hand-back-unhold", job.number, label="needs-human")
    plan.add(
        "card", "hand-back-card", job.number, to="In Progress", **{"from": ["Blocked"]}
    )


def _publish(plan: Plan, job: Job, pr: int, *, issue: int | None = None) -> None:
    """`_label_pr` then the pre-review route or `publish_pr_for_review`. The
    issue rides along only on a hand-back (C84): otherwise the publication
    never moves the issue's card."""
    plan.add("label", "label", pr, labels=["autop"])
    config = projectconfig.parse(job.config)[0]
    try:
        routing.flow_route(config, "pre_review")
    except Rejected:
        plan.add("ready", "ready", pr)
        reviewers = config.reviewers_for(job.repo)
        if reviewers:
            plan.add(
                "reviewers", "reviewers", pr, reviewers=reviewers, skip_epic_base=True
            )
        if issue is not None:
            plan.add(
                "card",
                "card-ready",
                issue,
                to="Ready for Review",
                pr=pr,
                **{"from": ["In Progress"]},
            )
        return
    plan.add(
        "enqueue",
        "pre_review",
        pr,
        kind="pre_review",
        repo_id=job.repo_id,
        number=pr,
        priority="P1",
        **({"issue": issue} if issue is not None else {}),
    )


def failure_kind(run: Mapping[str, Any], detail: Mapping[str, Any]) -> str:
    if not run:
        return "setup failed" if detail.get("setup") else "agent error"
    return _FAILURE_KINDS.get(str(run.get("subtype") or ""), "agent error")


def _neutral(text: str) -> str:
    """Runner text becomes an issue comment: no pings, no forged markers."""
    text = redact_text(text, max_len=4 * _NOTICE_MAX_CHARS).strip()
    text = text.replace("<!--", f"<!{_ZWSP}--").replace("@", f"@{_ZWSP}")
    return " ".join(text.split())[:_NOTICE_MAX_CHARS]


def _notice(run: Mapping[str, Any], detail: Mapping[str, Any]) -> str:
    """The core's one failure reply: marker, failure kind, what happened, "will
    not retry", and the recovery branch when the runner preserved work."""
    what = _neutral(
        str(
            run.get("result")
            or detail.get("note")
            or detail.get("reason")
            or detail.get("error")
            or "no detail reported"
        )
    )
    body = (
        f"{MARKER}\nAutop attempt failed ({failure_kind(run, detail)}) — "
        f"{what} / will not retry."
    )
    saved = str(detail.get("preserved_branch") or "")
    if re.fullmatch(r"[A-Za-z0-9._/-]{1,240}", saved):
        body += f"\nUnverified work was pushed to recovery branch `{saved}`."
    return body


# ── lease loss (D4) ──────────────────────────────────────────────────────────


def reconcile_decision(
    svc: Services, job: Mapping[str, Any], repo: str, token: str
) -> tuple[str, str, bool]:
    """(state, note, notify) for an `issue_mention` whose lease expired.

    A new coder completion reply since the job was created is the run's
    effect: succeeded. A branch that moved or grew a PR since the build is
    an effect of unknown completion: failed, with the failure notice
    (`notify`) — never `needs-human`, which would label the issue. Nothing
    observed: requeue. Reads raise on failure (never "nothing happened")."""
    packet = dict(job.get("packet") or {})
    number = int(packet.get("issue") or 0)
    branch = str(packet.get("branch") or f"feat/issue-{number}")
    coder = str((packet.get("bots") or {}).get("coder") or "").lower()
    since = job["created_at"].isoformat()
    for comment in svc.github.paginate_list(
        f"/repos/{repo}/issues/{number}/comments",
        bearer=token,
        what="GET /repos/{repo}/issues/{number}/comments",
    ):
        login = str((comment.get("user") or {}).get("login") or "").lower()
        lines = str(comment.get("body") or "").splitlines()
        if (
            coder
            and login == coder
            and lines[:2] == [MARKER, rc.REVIEW_COMPLETION_MARKER]
            and str(comment.get("created_at") or "") >= since
        ):
            return (
                "succeeded",
                "reconciled: the completion reply is on the issue",
                False,
            )
    base = packet.get("reconcile_base") or {}
    pr = reads.pr_for_branch(svc.github, token, repo, branch, strict=True)
    head = reads.branch_head(svc.github, token, repo, branch)
    if head is None or base.get("head") is None:
        moved = True  # an unreadable head cannot prove "nothing pushed"
    else:
        moved = head != base.get("head") or pr != base.get("pr")
    if moved:
        return "failed", "lease lost after the branch moved — see the issue", True
    return "queued", "reconciled: no reply and no push; requeued", False


def lease_lost_notice() -> str:
    return (
        f"{MARKER}\nAutop attempt failed (lease lost) — the runner stopped "
        "reporting after the issue branch changed, so the outcome is unknown "
        "/ will not retry. Inspect the branch, then mention the coder again "
        "if more is needed."
    )
