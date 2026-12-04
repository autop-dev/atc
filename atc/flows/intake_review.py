"""Webhook intake, `pr_review` dispatch: the review gates and the job's
deterministic endings (split out of `intake_pr`, which keeps the comment,
review and `pull_request` event routing).

Ported from app.py @48839d0: `_dispatch_forced_pr_review`,
`_dispatch_pr_review` / `_dispatch_pr_rereview` (1063, 1158) with the
terminal gate (`_gate_pr_review_head` 943), legacy CI-wait recovery
(`_dispatch_ci_ready_pr_review` 1010), and the pr_review job's own
deterministic endings the builder refuses: the wrong-base policy hold
(dispatcher.py 17116) and the round-cap hand-off (17245).

C15 dispatches review before CI completes; CI remains a merge gate. The old
`review_ci` setting is accepted for config compatibility but no longer delays
review. Existing CI-wait records can still release on a workflow event.
"""

from __future__ import annotations

import dataclasses
import uuid

from atc.db import Rejected
from atc.flows import review_context as rc
from atc.flows import review_wait
from atc.flows.intake import Delivery, Work, labels_of, planned, reactive
from atc.github import pulls
from atc.github.client import GitHubError, GitHubUnavailable
from atc.store import counters
from atc.store.records import JobRecord


def state(conn_w: Work, key: str) -> dict:
    with conn_w.svc.database().transaction() as conn:
        return counters.evidence(
            conn, conn_w.project.workspace_id, conn_w.project.id, key
        )


def _review_configured(w: Work) -> bool:
    from atc import routing

    try:
        routing.flow_route(w.config, "pr_review")
    except Rejected:
        return False
    return True


def terminal_review_decision(
    evidence: dict,
    head_sha: str,
    base_ref: str | None = None,
    merge_base: str | None = None,
) -> str:
    """The normal decision for a terminal hold scoped to the effective diff.

    Callers without a live base snapshot retain the legacy head-only decision.
    """
    if not evidence:
        return "open"
    if evidence.get("head") != head_sha:
        return "rearm"
    for field, current in (("base_ref", base_ref), ("merge_base", merge_base)):
        previous = evidence.get(field)
        if current is not None and previous is not None and previous != current:
            return "rearm"
    return "held"


def _review_basis(w: Work, number: int, head_sha: str) -> tuple[str | None, str | None]:
    """Read the base ref and merge-base used by the PR's effective diff."""
    try:
        pull = pulls.pull(w.svc.github, w.token, w.repo, number)
    except GitHubError:
        return None, None
    base = pull.get("base") or {}
    base_ref = str(base["ref"]) if base.get("ref") else None
    base_sha = str(base["sha"]) if base.get("sha") else None
    if not base_sha or not head_sha:
        return base_ref, None
    try:
        comparison = pulls.compare(w.svc.github, w.token, w.repo, base_sha, head_sha)
    except GitHubError:
        return base_ref, None
    merge = comparison.get("merge_base_commit") or {}
    merge_base = str(merge["sha"]) if merge.get("sha") else None
    return base_ref, merge_base


def forced_review(w: Work, d: Delivery, pr: int, *, note: str, forced_by: str) -> None:
    """`_dispatch_forced_pr_review`: bypasses draft, terminal and CI gates and
    the round cap; clears the terminal record."""
    if not _review_configured(w):
        w.note("no reviewer configured")
        return
    try:
        pull = pulls.pull(w.svc.github, w.token, w.repo, pr)
    except GitHubError:
        w.note(f"could not resolve refs for PR #{pr}")
        return
    clear(w, f"prreview-terminal:{w.repo}#{pr}")
    if pull.get("state") == "open" and pull.get("draft") and note.strip():
        _vouched_pre_review(w, d, pr, pull, note=note)
        return
    if "needs-human" in pulls.labels_of(pull):
        # The job itself cleared the hold in the core (step 10).
        w.act(
            f"intake:{d.delivery}",
            [
                planned(
                    "unlabel",
                    f"forced-unhold:{d.delivery}:{pr}",
                    w.repo_id,
                    pr,
                    label="needs-human",
                )
            ],
        )
    if w.job(
        {
            "kind": "pr_review",
            "number": pr,
            "forced": True,
            "note": note,
            "priority": "P1",
        }
    ):
        w.note(f"pr_review forced by @{forced_by}")


def _vouched_pre_review(
    w: Work, d: Delivery, pr: int, pull: dict, *, note: str
) -> None:
    """C48 (atc#69): a draft is gated by `pre_review`, not `pr_review`, so a
    write-access reviewer mention on it starts a fresh bounded pre-review
    sequence carrying the maintainer's note. A forced `pr_review` there lost
    the ruling twice over: the plane's own unlabel left the per-head cap
    spent (a bot removal never resets it), so the stranded-draft sweep
    re-escalated before the verdict posted, and the pre-reviewer never saw
    the note. The counter reset runs in the delivery's transaction, before
    the job's gate; the vouched build ignores only the hold removed here."""
    from atc.flows import gates

    if "needs-human" in pulls.labels_of(pull):
        w.act(
            f"intake:{d.delivery}",
            [
                planned(
                    "unlabel",
                    f"vouched-unhold:{d.delivery}:{pr}",
                    w.repo_id,
                    pr,
                    label="needs-human",
                )
            ],
        )
    ws, pid = w.project.workspace_id, w.project.id
    repo = w.repo
    w.ops.append(lambda conn: gates.reset_pre_review(conn, ws, pid, repo, pr))
    if w.job(
        {
            "kind": "pre_review",
            "number": pr,
            "priority": "P1",
            "note": note,
            "vouched": True,
        }
    ):
        w.note(f"pre_review vouched on draft PR #{pr}")


def clear(w: Work, key: str) -> None:
    ws, pid = w.project.workspace_id, w.project.id
    w.ops.append(lambda conn: counters.reset(conn, ws, pid, key))


def set_state(w: Work, key: str, value: dict) -> None:
    ws, pid = w.project.workspace_id, w.project.id
    w.ops.append(lambda conn: counters.set_evidence(conn, ws, pid, key, value))


def dispatch_pr_review(w: Work, d: Delivery, pull: dict, *, action: str) -> None:
    """`_dispatch_pr_review` (1063) for opened / reopened / ready_for_review."""
    number = pull.get("number")
    if not _review_configured(w):
        w.note("no reviewer configured")
        return
    if not isinstance(number, int):
        w.note("no PR number")
        return
    if pull.get("draft") and action != "ready_for_review":
        w.note("draft PR")
        return
    _review_head(w, d, number, str((pull.get("head") or {}).get("sha") or ""))


def dispatch_pr_rereview(w: Work, d: Delivery, pull: dict) -> None:
    """`_dispatch_pr_rereview` (1158): a coder push re-reviews a reactive
    feature PR; any push re-reviews an epic-base PR (label still required)
    and a promotion PR (no label gate)."""
    number = pull.get("number")
    if not _review_configured(w):
        w.note("no reviewer configured")
        return
    if not isinstance(number, int):
        w.note("no PR number")
        return
    if pull.get("draft"):
        w.note("draft PR")
        return
    base = str((pull.get("base") or {}).get("ref") or "")
    head = pull.get("head") or {}
    head_repo = str((head.get("repo") or {}).get("full_name") or "")
    pr_class = rc.classify_pr(
        w.config.branches_for(w.repo),
        base,
        str(head.get("ref") or ""),
        head_repo.lower() != w.repo.lower(),
    )
    sender = str((d.payload.get("sender") or {}).get("login") or "")
    default = str((d.payload.get("repository") or {}).get("default_branch") or "")
    epic_base = (
        bool(base) and bool(default) and base != default and pr_class != "promotion"
    )
    if pr_class != "promotion":
        if not epic_base and sender != w.bots["coder"]:
            w.note(f"push by '{sender}' — only coder-bot pushes re-review")
            return
        if not reactive(labels_of(pull)):
            w.note(f"PR #{number} not labeled autop/interactive")
            return
    previous = ""
    expected = ""
    if sender == w.bots["coder"]:
        before = rc.commit_oid(d.payload.get("before"))
        after = rc.commit_oid(d.payload.get("after"))
        current = rc.commit_oid(str(head.get("sha") or ""))
        if before and after and after.lower() == current.lower():
            previous = before
            expected = after
    _review_head(
        w,
        d,
        number,
        str(head.get("sha") or ""),
        round_cap_previous_head=previous,
        round_cap_expected_head=expected,
    )


def _review_head(
    w: Work,
    d: Delivery,
    number: int,
    head_sha: str,
    *,
    round_cap_previous_head: str = "",
    round_cap_expected_head: str = "",
) -> None:
    """The terminal gate, then review; C15 leaves CI to the merge stage."""
    dependency = review_wait.waiting_on(w, w.repo, number)
    saved_dependency = dependency
    if dependency is None:
        try:
            pull = pulls.pull(w.svc.github, w.token, w.repo, number)
        except GitHubUnavailable:
            raise
        except GitHubError:
            w.note(f"could not read PR #{number} for dependency wait")
            return
        dependency = rc.waits_on_line(str(pull.get("body") or ""))
    if dependency is not None:
        if dependency == number:
            w.note(f"ignored Waits-on: #{dependency} (self reference)")
        else:
            try:
                waiting_for = pulls.pull(w.svc.github, w.token, w.repo, dependency)
            except GitHubUnavailable:
                raise
            except GitHubError:
                w.note(f"ignored Waits-on: #{dependency} (not a pull request)")
            else:
                if waiting_for.get("state") == "open":
                    review_wait.park(w, w.repo, number, dependency, head_sha)
                    w.note(f"pr_review waiting for #{dependency}")
                    return
                if (
                    saved_dependency is not None
                    and waiting_for.get("state") == "closed"
                ):
                    try:
                        pull = pulls.pull(w.svc.github, w.token, w.repo, number)
                    except GitHubUnavailable:
                        raise
                    except GitHubError:
                        w.note(f"could not read PR #{number} for dependency wait")
                        return
                    current_dependency = rc.waits_on_line(str(pull.get("body") or ""))
                    if current_dependency in {None, dependency}:
                        w.note(f"pr_review waiting for #{dependency} resume")
                        return
                w.note(f"ignored Waits-on: #{dependency} (not open)")
        if saved_dependency is not None:
            review_wait.clear(w, w.repo, number)
            try:
                pull = pulls.pull(w.svc.github, w.token, w.repo, number)
            except GitHubUnavailable:
                raise
            except GitHubError:
                w.note(f"could not read PR #{number} for dependency wait")
                return
            current_dependency = rc.waits_on_line(str(pull.get("body") or ""))
            if current_dependency is not None and current_dependency != dependency:
                if current_dependency == number:
                    w.note(f"ignored Waits-on: #{current_dependency} (self reference)")
                else:
                    try:
                        waiting_for = pulls.pull(
                            w.svc.github, w.token, w.repo, current_dependency
                        )
                    except GitHubUnavailable:
                        raise
                    except GitHubError:
                        w.note(
                            f"ignored Waits-on: #{current_dependency} "
                            "(not a pull request)"
                        )
                    else:
                        if waiting_for.get("state") == "open":
                            review_wait.park(
                                w,
                                w.repo,
                                number,
                                current_dependency,
                                head_sha,
                            )
                            w.note(f"pr_review waiting for #{current_dependency}")
                            return
                        w.note(f"ignored Waits-on: #{current_dependency} (not open)")
    terminal = state(w, f"prreview-terminal:{w.repo}#{number}")
    basis = _review_basis(w, number, head_sha) if terminal else None
    terminal_decision = terminal_review_decision(
        terminal, head_sha, *(basis or (None, None))
    )
    if terminal_decision == "held":
        if basis:
            established = dict(terminal)
            for field, current in zip(("base_ref", "merge_base"), basis, strict=True):
                if (
                    field in terminal
                    and terminal[field] is None
                    and current is not None
                ):
                    established[field] = current
            if established != terminal:
                set_state(w, f"prreview-terminal:{w.repo}#{number}", established)
        w.note("pr_review needs-human on unchanged head")
        return
    basis_rearm = terminal_decision == "rearm" and terminal.get("head") == head_sha
    if basis_rearm:
        w.act(
            f"intake:{d.delivery}",
            [
                planned(
                    "unlabel",
                    f"terminal-rearm:{d.delivery}:{number}",
                    w.repo_id,
                    number,
                    label="needs-human",
                )
            ],
        )
    clear(w, f"review-ci:{w.repo}#{number}")
    try:
        record = _build_review(
            w,
            number,
            terminal_rearm=basis_rearm,
            round_cap_previous_head=round_cap_previous_head,
            round_cap_expected_head=round_cap_expected_head,
        )
    except Rejected as exc:
        _review_refused(w, d, number, head_sha, str(exc), basis=basis)
        return
    if terminal_decision == "rearm":
        # Keep the re-arm available if a transient build refusal needs a retry.
        # The reset and queued review commit in the same delivery transaction.
        clear(w, f"prreview-terminal:{w.repo}#{number}")
    w.jobs.append((record, None))
    w.note(f"queued pr_review {record.target}")


def _build_review(
    w: Work,
    number: int,
    *,
    terminal_rearm: bool = False,
    round_cap_previous_head: str = "",
    round_cap_expected_head: str = "",
) -> JobRecord:
    from atc.flows import followups

    return followups.build(
        w.svc,
        w.project,
        {
            "kind": "pr_review",
            "repo_id": w.repo_id,
            "number": number,
            "priority": "P1",
            "terminal_rearm": terminal_rearm,
            "round_cap_previous_head": round_cap_previous_head,
            "round_cap_expected_head": round_cap_expected_head,
        },
    )


def _review_refused(
    w: Work,
    d: Delivery,
    number: int,
    head_sha: str,
    reason: str,
    *,
    basis: tuple[str | None, str | None] | None = None,
) -> None:
    """The builder's refusals that the core turned into deterministic
    endings of the pr_review job; anything else is just a note."""
    pid = w.project.id
    record = JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=f"pr_review:{w.repo_id}#{number}@{head_sha}:{uuid.uuid4()}",
        project_id=pid,
        kind="pr_review",
        target=f"{w.repo}#{number}",
        priority="P1",
        state="needs_human",
        packet={"pr": {"number": number, "head_sha": head_sha}},
        repo_id=w.repo_id,
        mutating=False,
    )
    if reason.startswith("review rounds exhausted"):
        observed = reason.split("(", 1)[-1].split(")", 1)[0]
        text = (
            f"PR-review round policy: the observed count is {observed}. Automation "
            "will not start another automatic review; inspect the existing review "
            "thread and request a deliberate re-review when a human has resolved "
            "the loop."
        )
        note = "review rounds exhausted — needs a human"
        stopped = dataclasses.replace(record, note=note)
        base_ref, merge_base = basis or _review_basis(w, number, head_sha)
        terminal = {
            "head": head_sha,
            "base_ref": base_ref,
            "merge_base": merge_base,
        }
        set_state(w, f"prreview-terminal:{w.repo}#{number}", terminal)
        w.stopped(
            stopped,
            [
                planned(
                    "escalate",
                    f"job:{stopped.id}:escalate",
                    w.repo_id,
                    number,
                    entity="pr",
                    policy_id="pr-review-round-cap",
                    reason=text,
                    designated_reviewer=True,
                ),
                planned(
                    "status",
                    f"job:{stopped.id}:status",
                    w.repo_id,
                    number,
                    kind="pr_review",
                    state="failure",
                    description=note,
                    sha=head_sha,
                ),
            ],
        )
        return
    if reason.startswith("epic-base: expected "):
        from atc.flows import epic_routing

        pull = pulls.pull(w.svc.github, w.token, w.repo, number)
        base = epic_routing.expected_base(w, w.repo, pull)
        stopped = dataclasses.replace(record, state="succeeded", note=reason)
        w.stopped(
            stopped,
            [
                planned(
                    "retarget",
                    f"job:{stopped.id}:retarget",
                    w.repo_id,
                    number,
                    base=base,
                ),
                planned(
                    "status",
                    f"job:{stopped.id}:status",
                    w.repo_id,
                    number,
                    kind="pr_review",
                    state="failure",
                    description=reason,
                    sha=head_sha,
                ),
            ],
        )
        return
    if reason.startswith("wrong-base"):
        roles = w.config.branches_for(w.repo) or {}
        prod, dev = roles.get("prod", ""), roles.get("dev", "")
        try:
            branch = str(
                (
                    pulls.pull(w.svc.github, w.token, w.repo, number).get("head") or {}
                ).get("ref")
                or ""
            )
        except GitHubError:
            branch = ""
        note = "wrong base — blocked"
        stopped = dataclasses.replace(record, state="succeeded", note=note)
        w.stopped(
            stopped,
            [
                planned(
                    "escalate",
                    f"job:{stopped.id}:escalate",
                    w.repo_id,
                    number,
                    entity="pr",
                    policy_id="pr-review-wrong-base",
                    reason=f"PR-review wrong-base policy: promotions into `{prod}` must "
                    f"come from `{dev}`; this PR instead uses `{branch}`. Automation "
                    "will not review or merge it; close the PR and open a new one with "
                    "the required base/source relationship.",
                ),
                planned(
                    "policy_hold_review",
                    f"job:{stopped.id}:hold",
                    w.repo_id,
                    number,
                    body=f"{rc.POLICY_HOLD_MARKER}\n{rc.POLICY_HOLD_PREFIX} promotions "
                    f"into `{prod}` must come from `{dev}`. Close this PR and re-target.",
                    head_sha=head_sha,
                ),
                planned(
                    "status",
                    f"job:{stopped.id}:status",
                    w.repo_id,
                    number,
                    kind="pr_review",
                    state="failure",
                    description=note,
                    sha=head_sha,
                ),
            ],
        )
        return
    w.note(f"pr_review refused: {reason}")


def ci_ready_pr_review(w: Work, d: Delivery, number: int, expected_sha: str) -> None:
    """Release a legacy CI-wait record on its current head (C15)."""
    if not expected_sha:
        w.note("workflow completion missing head SHA")
        return
    latch = state(w, f"review-ci:{w.repo}#{number}")
    if latch.get("state") not in {"pending", "failing", "unknown"}:
        w.note(f"PR #{number} is not waiting for CI")
        return
    try:
        pull = pulls.pull(w.svc.github, w.token, w.repo, number)
    except GitHubError:
        w.note(f"could not resolve refs for PR #{number}")
        return
    if (
        pull.get("state") != "open"
        or (pull.get("head") or {}).get("sha") != expected_sha
    ):
        w.note(f"CI completion is stale for PR #{number}")
        return
    dispatch_pr_review(w, d, pull, action="opened")
