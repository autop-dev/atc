"""Receiver-owned per-target automerge, performed as Autop ATC.

Ported from targetmerge.py @48839d0: `_detail` (the `gh pr view --json …` +
timeline read, here one GraphQL query plus the REST timeline and files),
`_latest_needs_human_remover`, `_request_designated_human`, `_arm`, `consider`
(470), `_resume_withheld_review`, `_orphaned_revise_context` (generalised
here to `_orphaned_statuses`, control spec 037) and `sweep` (673); the
decision itself is `mergepolicy.evaluate`. The merge is the core's
`gh pr merge --squash --match-head-commit <head>`: REST merge with
`sha = headRefOid`, so a push after the evaluation can never be merged. One
of the approvals every receiver-owned rule requires by default is the
Autop Reviewer App's approval of the current head (`bot_reviewer_approve_needed`).

Called from a `merge_consider` plane action (an approval, a green run) and
from the board sweep for every open reactive PR, whatever the automerge
policy: an orphaned Autop status is finalised first (control spec 037,
FR-007), then a disabled policy stops the evaluation. A child PR into an `epic/*`
integration branch follows its matching target rule like any other PR; the
root epic's `epic-automerge` label neither grants nor withholds a merge
(control spec 009).
"""

from __future__ import annotations

import contextlib
import fnmatch
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

from atc import projectconfig
from atc.flows import ci_rerun, declared_gates, epic_routing, gatedecl, review_rounds
from atc.flows import mergepolicy as mp
from atc.flows.intake import planned
from atc.github import issues, pulls, reads
from atc.github.client import GitHubError, GitHubUnavailable
from atc.store import actions as outbox

_DETAIL = """
query PullDetail($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequest(number: $number) {
      id number title state baseRefName headRefName headRefOid isDraft
      mergeable mergeStateStatus body
      autoMergeRequest { enabledAt }
      labels(first: 100) { nodes { name } }
      reviews(last: 100) { nodes { state author { login } commit { oid } } }
      reviewRequests(first: 100) {
        nodes { requestedReviewer { __typename ... on User { login } ... on Team { slug } } }
      }
      commits(last: 1) { nodes { commit { statusCheckRollup {
        contexts(first: 100) { nodes {
          __typename
          ... on CheckRun { databaseId name status conclusion detailsUrl }
          ... on StatusContext { context state }
        } }
      } } } }
    }
  }
}
""".strip()

_AUTO_MERGE = """
mutation Arm($id: ID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH}) {
    pullRequest { number }
  }
}
""".strip()

_DISABLE_AUTO_MERGE = """
mutation Disarm($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) {
    pullRequest { number }
  }
}
""".strip()


def detail(client, token: str, repo: str, number: int) -> dict[str, Any] | None:
    """The PR in the core's `gh pr view --json` shape, plus the review-request
    history and the last needs-human remover from the timeline."""
    owner, _, name = repo.partition("/")
    try:
        data = client.graphql(
            _DETAIL,
            {"owner": owner, "name": name, "number": int(number)},
            bearer=token,
            what="pullRequest detail",
        )
        repository = data["repository"]
        pr = repository["pullRequest"]
    except (GitHubError, KeyError, TypeError):
        return None
    if not isinstance(pr, dict):
        return None
    commits = ((pr.get("commits") or {}).get("nodes")) or []
    rollup = (
        ((commits[0].get("commit") or {}).get("statusCheckRollup") or {})
        if commits
        else {}
    )
    out = {
        **{
            k: v
            for k, v in pr.items()
            if k not in {"labels", "reviews", "reviewRequests", "commits"}
        },
        "labels": list((pr.get("labels") or {}).get("nodes") or []),
        "reviews": list((pr.get("reviews") or {}).get("nodes") or []),
        "reviewRequests": list((pr.get("reviewRequests") or {}).get("nodes") or []),
        "statusCheckRollup": list(((rollup.get("contexts") or {}).get("nodes")) or []),
        "defaultBranchRefName": (
            (repository.get("defaultBranchRef") or {}).get("name")
        ),
    }
    files = pulls.changed_files(client, token, repo, number)
    # A truncated file list cannot prove no restricted path is touched; the
    # synthetic path decides policy only and is never shown as a change.
    out["files"] = (
        [{"path": f} for f in files] if files is not None else [{"path": ".env"}]
    )
    out["filesKnown"] = files is not None
    try:
        events = client.paginate_list(
            f"/repos/{repo}/issues/{int(number)}/timeline",
            bearer=token,
            what="GET /repos/{repo}/issues/{number}/timeline",
        )
        failed = False
    except GitHubError:
        events, failed = [], True
    humans, unsupported = mp.review_request_history(events)
    out["requestedReviewers"] = sorted(humans)
    out["unsupportedHistoricalReviewRequest"] = failed or unsupported
    out["needsHumanRemovedBy"] = _needs_human_remover(events)
    return out


def _needs_human_remover(events) -> str:
    transition = None
    for event in events or []:
        if (event.get("label") or {}).get("name") == "needs-human" and event.get(
            "event"
        ) in {"labeled", "unlabeled"}:
            transition = event
    if not transition or transition.get("event") != "unlabeled":
        return ""
    return str((transition.get("actor") or {}).get("login") or "")


def _labels(pr: dict) -> set[str]:
    return {(x or {}).get("name") for x in pr.get("labels") or []}


def consider(ctx, repo_id: int, repo: str, number: int) -> str:
    """One evaluation of one PR (the core's `consider_number` + `consider`)."""
    config = projectconfig.parse(ctx.config)[0]
    policy = config.automerge
    gh, token = ctx.svc.github, ctx.token
    pr = detail(gh, token, repo, number)
    if pr is None:
        return "detail-fetch-failed" if policy.get("target") else "disabled"
    # FR-007: every evaluation of an open reactive PR finalises its orphans,
    # whatever the automerge policy or the PR's epic routing.
    orphaned = _orphaned_statuses(ctx, repo_id, repo, pr)
    if orphaned:
        reasons = [f"orphaned-autop-status-finalized:{c}" for c in orphaned]
        _record(ctx, repo_id, pr, "wait", reasons)
        return "wait:orphaned-autop-status-finalized:" + ",".join(orphaned)
    if not policy.get("target"):
        return "disabled"
    if refusal := epic_routing.check_pr(ctx, repo, pr):
        _record(ctx, repo_id, pr, "wait", [refusal])
        return f"wait:{refusal}"
    direct = epic_routing.direct_story(ctx, repo, pr)
    reviewer_bot = f"{ctx.svc.apps['reviewer'].slug}[bot]"
    _resume_withheld_review(ctx, repo_id, repo, pr)
    rule = mp.effective_rule(
        policy,
        pr.get("baseRefName"),
        pr.get("headRefName"),
        repo=repo,
        release=direct,
    )
    restricted = rule is not None and _request_designated_human(
        ctx, repo, pr, policy, rule
    )
    if direct and not _epic_release_released(ctx, repo, number):
        _record(ctx, repo_id, pr, "wait", ["epic-release-pending"])
        return "wait:epic-release-pending"
    if _deploy_gate_pending(ctx, repo, number):
        # Spec 300 / D94: a final epic PR opened past open human-task
        # blockers waits for them — read from the plane's own record, so
        # neither a missing status (best effort) nor a head the status has
        # not reached yet can let it through; never armed on GitHub either.
        _record(ctx, repo_id, pr, "wait", ["deploy-blockers-pending"])
        return "wait:deploy-blockers-pending"
    if _findings_gate_pending(ctx, repo, number):
        # Spec 060: the record is authoritative even when the best-effort
        # status has not landed on this head.
        _record(ctx, repo_id, pr, "wait", ["epic-findings-pending"])
        return "wait:epic-findings-pending"
    if _release_order_pending(ctx, repo, number):
        # Control spec 012: an epic's `Release order:` holds this release
        # PR until the releases before it merged and deployed — from the
        # plane's record, so an approval that arrives first never merges it.
        _record(ctx, repo_id, pr, "wait", ["release-order-pending"])
        return "wait:release-order-pending"
    # C15 requests routine humans after automated approval. The approval's
    # webhook can arrive before that outbox write, so merge must consult the
    # configured obligation even when GitHub has no request/history yet.
    human_wait = _obligatory_review_wait(config.reviewers_for(repo), pr)
    if human_wait:
        _record(ctx, repo_id, pr, "wait", human_wait)
        return "wait:" + ",".join(human_wait)
    base = str(pr.get("baseRefName") or "")
    try:
        # C56: PRs into an epic integration branch run no CI; children merge
        # on Autop's statuses and the epic's release PR into the default
        # branch carries the declared CI gates. Holding a child on a CI check
        # that never runs there would stall every epic whose branch carries
        # the declaration (it inherits it from main).
        declared = (
            None
            if mp.is_epic_base(base)
            else gatedecl.read(
                ctx.svc.apps,
                gh,
                ctx.installation.installation_id,
                repo,
                base,
                token=token,
            )
        )
    except GitHubUnavailable:
        if pr.get("autoMergeRequest") is not None:
            gh.graphql(
                _DISABLE_AUTO_MERGE,
                {"id": pr["id"]},
                bearer=token,
                what="disablePullRequestAutoMerge",
            )
        raise
    if declared_gates.clear_passed_hold(ctx, repo_id, repo, pr, declared):
        reasons = ["declared-ci-gate-hold-clearing"]
        _record(ctx, repo_id, pr, "wait", reasons)
        return "wait:" + ",".join(reasons)
    if rule is not None and rule.get("arm_github_automerge"):
        declared_ci = declared.ci() if declared else ()
        declared_checks = {gate.ci_check for gate in declared_ci}
        pending = [
            context
            for context in mp.pending_contexts(pr.get("statusCheckRollup"))
            if context in declared_checks
        ]
        reasons = [f"checks-pending:{','.join(pending)}"] if pending else []
        reasons.extend(mp.declared_check_reasons(pr.get("statusCheckRollup"), declared))
        if reasons:
            if pr.get("autoMergeRequest") is not None:
                gh.graphql(
                    _DISABLE_AUTO_MERGE,
                    {"id": pr["id"]},
                    bearer=token,
                    what="disablePullRequestAutoMerge",
                )
            _escalate_missing_declared_gate(ctx, repo_id, repo, pr, declared, reasons)
            _record(ctx, repo_id, pr, "wait", reasons)
            return "wait:" + ",".join(reasons)
        return _arm(ctx, repo_id, repo, pr, head_fenced=bool(declared_ci))
    decision, reasons = mp.evaluate(
        pr,
        policy=policy,
        rule=rule,
        reviewer_bot=reviewer_bot,
        repo=repo,
        declared=declared,
    )
    if (
        pr.get("autoMergeRequest") is not None
        and declared is not None
        and declared.ci()
    ):
        gh.graphql(
            _DISABLE_AUTO_MERGE,
            {"id": pr["id"]},
            bearer=token,
            what="disablePullRequestAutoMerge",
        )
    _escalate_missing_declared_gate(ctx, repo_id, repo, pr, declared, reasons)
    snapshot = list(reasons) + (
        ["restricted-path-human-review-required"] if restricted else []
    )
    _record(ctx, repo_id, pr, decision, snapshot)
    if decision != "merge":
        return f"{decision}:" + ",".join(reasons)
    if not epic_routing.unchanged_pr(ctx, repo, pr):
        _record(ctx, repo_id, pr, "wait", ["epic-base: PR changed before merge"])
        return "wait:epic-base: PR changed before merge"
    if stale := _freshen(ctx, repo_id, repo, pr):
        return stale
    try:
        gh.request(
            "PUT",
            f"/repos/{repo}/pulls/{int(number)}/merge",
            what="PUT /repos/{repo}/pulls/{number}/merge",
            bearer=token,
            json={"merge_method": "squash", "sha": pr["headRefOid"]},
            ok=(200,),
        )
    except GitHubError as exc:
        _record(
            ctx, repo_id, pr, "merge-failed", [f"merge-command-failed:{exc.status}"]
        )
        return f"merge-failed:{exc.status}"
    _forget(ctx, repo_id, number)
    return "merged"


def _escalate_missing_declared_gate(
    ctx,
    repo_id: int,
    repo: str,
    pr: dict,
    declared: gatedecl.Declaration | None,
    reasons: list[str],
) -> None:
    """Rerun one cancelled declaration, or plan the head's human hand-off."""
    if declared is None:
        return
    if pr.get("isDraft"):
        # Draft heads run no CI by design (spend review 2026-10-18): every job
        # reports SKIPPED, so a declared check is absent because the PR is not
        # ready, not because the gate is broken. Escalating here labelled each
        # direct story's first draft `needs-human` before pre-review could
        # start (atc#398, #412, #429, #430; runner#205). The merge decision
        # still waits on `draft` and on the missing check; the hand-off is
        # planned once the ready head's CI has had its chance to run.
        return
    missing = next(
        (
            reason.removeprefix("declared-check-missing:")
            for reason in reasons
            if reason.startswith("declared-check-missing:")
        ),
        None,
    )
    gate = next((gate for gate in declared.ci() if gate.ci_check == missing), None)
    head = str(pr.get("headRefOid") or "")
    if gate is None or not head:
        return
    matching = [
        check or {}
        for check in pr.get("statusCheckRollup") or []
        if (check or {}).get("name") == gate.ci_check
        or (check or {}).get("context") == gate.ci_check
    ]
    ran = [
        check
        for check in matching
        if (check.get("conclusion") or check.get("state") or "").upper() != "SKIPPED"
    ]
    cancelled = bool(ran) and all(
        (check.get("status") or "").upper() == "COMPLETED"
        and (check.get("conclusion") or check.get("state") or "").upper() == "CANCELLED"
        for check in ran
    )
    if cancelled and mp.pending_contexts(pr.get("statusCheckRollup")):
        return
    run_ids = {
        int(found.group(1))
        for check in ran
        if (
            found := re.search(
                r"/actions/runs/(\d+)(?:/|$)", str(check.get("detailsUrl") or "")
            )
        )
    }
    observation = ",".join(
        sorted(
            str(check.get("databaseId") or check.get("detailsUrl") or "")
            for check in ran
        )
    )
    if cancelled and len(run_ids) == 1:
        with ctx.svc.database().transaction() as conn:
            state = ci_rerun.schedule_cancelled_gate(
                conn,
                ctx.action.workspace_id,
                ctx.action.project_id,
                repo_id,
                repo,
                int(pr["number"]),
                head,
                gate.name,
                gate.ci_check,
                run_ids.pop(),
                observation,
            )
        if state in {"scheduled", "waiting"}:
            return
    if not ran:
        with ctx.svc.database().transaction() as conn:
            elapsed = declared_gates.grace_elapsed(
                conn,
                ctx.action.workspace_id,
                ctx.action.project_id,
                repo,
                int(pr["number"]),
                head,
            )
        if not elapsed or mp.pending_contexts(pr.get("statusCheckRollup")):
            return
        runs = pulls.workflow_runs(ctx.svc.github, ctx.token, repo, head)
        if any(
            str(run.get("status") or "").lower() in {"queued", "in_progress"}
            for run in runs
        ):
            return
    sha = head[:12]
    dedup = f"declared-gate:{repo}#{int(pr['number'])}:{head}"
    state = "was cancelled" if cancelled else "never ran"
    reason = (
        f"declared CI gate `{gate.name}` (check `{gate.ci_check}`) {state} on "
        f"`{sha}`; the base branch's `{gatedecl.PATH}` holds this PR until it passes"
    )
    with ctx.svc.database().transaction() as conn:
        outbox.plan(
            conn,
            ctx.action.workspace_id,
            ctx.action.project_id,
            dedup,
            [
                outbox.Planned(
                    "escalate",
                    dedup,
                    repo_id,
                    int(pr["number"]),
                    {
                        "entity": "pr",
                        "policy_id": "declared-ci-gate-missing",
                        "reason": reason,
                        "designated_reviewer": True,
                        "head": head,
                        "ci_check": gate.ci_check,
                    },
                )
            ],
        )


def _freshen(ctx, repo_id: int, repo: str, pr: dict) -> str | None:
    """None when the head already contains its base branch's tip; else the
    PR waits, after asking GitHub to merge the base into its head.

    GitHub says BEHIND only when branch protection requires up-to-date
    branches; without it a PR whose green checks ran on an older base reads
    CLEAN and merged into a base that had moved (web#243 after web#242 left
    main red). So the plane asks GitHub itself, right before merging or
    arming. The update is pushed as Autop Coder, like any repair of the
    branch: its `synchronize` re-reviews the new head (only Coder pushes
    re-review) and CI runs on it, so the merge waits for both. Conditioned
    on the evaluated head; a conflict is DIRTY for the sweep's conflict_fix.
    """
    number, head, base = (
        int(pr["number"]),
        str(pr.get("headRefOid") or ""),
        str(pr.get("baseRefName") or ""),
    )
    behind = None
    if base and head:
        try:
            comparison = pulls.compare(
                ctx.svc.github, ctx.token, repo, quote(base, safe="/"), head
            )
        except (GitHubError, ValueError):
            comparison = None
        if isinstance(comparison, dict):
            behind = comparison.get("behind_by")
    if behind == 0:
        return None
    if not isinstance(behind, int) or behind < 0:
        _record(ctx, repo_id, pr, "wait", ["base-freshness-unknown"])
        return "wait:base-freshness-unknown"
    reasons = ["behind"]
    try:
        live = pulls.pull(ctx.svc.github, ctx.token, repo, number)
        live_base = live.get("base") or {}
        base_sha = str(live_base.get("sha") or "")
        if (
            str((live.get("head") or {}).get("sha") or "") != head
            or str(live_base.get("ref") or "") != base
        ):
            base_sha = ""
        token = _coder_token(ctx, repo_id)
        if not outbox.claim_current(ctx.svc.database(), ctx.action):
            reasons.append("branch-update-skipped:claim-lost")
        else:
            with review_rounds.pending_base_update(
                ctx.svc.database(),
                ctx.action.workspace_id,
                ctx.action.project_id,
                repo,
                number,
                before=head,
                base_ref=base,
                base_sha=base_sha,
            ):
                pulls.update_branch(ctx.svc.github, token, repo, number, head)
            reasons.append("branch-updated")
    except _NoCoder as exc:
        reasons.append(f"branch-update-skipped:{exc}")
    except GitHubError as exc:
        reasons.append(f"branch-update-failed:{exc.status}")
    _record(ctx, repo_id, pr, "wait", reasons)
    return "wait:" + ",".join(reasons)


class _NoCoder(Exception):
    pass


def _coder_token(ctx, repo_id: int) -> str:
    """A fresh Coder installation token for this one repository, as the
    plane's setup and audit writes mint it; never stored."""
    from atc.store import intake as installs

    with ctx.svc.database().transaction() as conn:
        covering = installs.covering_installation(conn, "coder", repo_id)
    if covering is None:
        raise _NoCoder("coder-not-installed")
    return (
        ctx.svc.apps["coder"]
        .installation_token(
            covering,
            repository_ids=[repo_id],
            permissions={"contents": "write", "pull_requests": "write"},
            fresh=True,
        )
        .token
    )


def _obligatory_review_wait(reviewers: list[str], pr: dict) -> list[str]:
    if mp.is_epic_base(pr.get("baseRefName")):
        return []  # Child integration PRs do not request obligatory humans.
    latest = mp.latest_reviews(pr.get("reviews"))
    sha = str(pr.get("headRefOid") or "")
    reasons = []
    for reviewer in reviewers:
        login = mp.login_key(reviewer).lstrip("@")
        if "/" in login:
            # As with an unsupported GitHub team request, membership alone
            # cannot prove a named person's current-head approval.
            reasons.append(f"obligatory-team-review-required:{login}")
        elif not sha or latest.get(login) != ("APPROVED", sha):
            reasons.append(f"human-not-approved-current-head:{login}")
    return reasons


def _deploy_gate_pending(ctx, repo: str, number: int) -> bool:
    from atc.flows import deploy_gate

    with ctx.svc.database().transaction() as conn:
        return deploy_gate.pending(
            conn, ctx.action.workspace_id, ctx.action.project_id, repo, number
        )


def _findings_gate_pending(ctx, repo: str, number: int) -> bool:
    from atc.flows import findings_gate

    with ctx.svc.database().transaction() as conn:
        return findings_gate.pending(
            conn, ctx.action.workspace_id, ctx.action.project_id, repo, number
        )


def _release_order_pending(ctx, repo: str, number: int) -> bool:
    from atc.flows import release_order

    with ctx.svc.database().transaction() as conn:
        return release_order.pending(
            conn, ctx.action.workspace_id, ctx.action.project_id, repo, number
        )


def _epic_release_released(ctx, repo: str, number: int) -> bool:
    from atc.flows import epic_release_hold

    with ctx.svc.database().transaction() as conn:
        return epic_release_hold.released(
            conn, ctx.action.workspace_id, ctx.action.project_id, repo, number
        )


def _request_designated_human(
    ctx, repo: str, pr: dict, policy: dict, rule: dict
) -> bool:
    if mp.is_epic_base(pr.get("baseRefName")):
        # C28: an epic child never requests a human; its release PR does.
        return False
    patterns = mp.restricted_paths_for(policy, repo)
    # `mp.restricted`'s match, keeping the matching paths for the explanation.
    paths = [
        path
        for path in ((f or {}).get("path", "") for f in pr.get("files") or [])
        if any(fnmatch.fnmatchcase(path, p) for p in patterns)
    ]
    restricted = bool(paths)
    if restricted or "needs-human" in _labels(pr):
        human = mp.default_human(policy, rule, repo=repo)
        if human and mp.login_key(human) not in mp.requested_humans(pr):
            known = pr.get("filesKnown", True)
            reason, attach = (
                (issues.restricted_reason(paths if known else None), "")
                if restricted
                else _hold_reason(ctx, repo, int(pr["number"]))
            )
            # The core's `gh pr edit --add-reviewer` was best effort.
            with contextlib.suppress(GitHubError):
                issues.request_reviewers(
                    ctx.svc.github,
                    ctx.token,
                    repo,
                    pr["number"],
                    [human],
                    reason=reason,
                    author=ctx.bot,
                    attach=attach,
                    head=str(pr.get("headRefOid") or ""),
                )
    return restricted


def _hold_reason(ctx, repo: str, number: int) -> tuple[issues.ReviewReason, str]:
    """The open escalation behind `needs-human`, and its comment's marker when
    that escalation's own action commented (the explanation joins it; an
    earlier escalation's comment states another cause); else only the label
    is known (spec 011)."""
    from atc.actions import action_marker

    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT e.reason AS policy, e.evidence->>'reason' AS text, "
            "(SELECT a.id FROM plane_actions a JOIN github_repos r ON r.id = "
            "a.repo_id AND r.full_name = %s WHERE a.workspace_id = "
            "e.workspace_id AND a.project_id = e.project_id AND a.kind = "
            "'escalate' AND a.payload->>'policy_id' = e.reason AND a.number = %s "
            "AND a.id::text = e.evidence->>'action_id' "
            "AND a.result->>'commented' = 'true') "
            "AS action_id FROM escalations e WHERE e.workspace_id = %s AND "
            "e.project_id = %s AND e.scope = %s AND e.status = 'open' "
            "ORDER BY e.created_at DESC LIMIT 1",
            (
                repo,
                number,
                ctx.action.workspace_id,
                ctx.action.project_id,
                f"pr:{repo}#{number}",
            ),
        ).fetchone()
    if row is None:
        return issues.NEEDS_HUMAN_REASON, ""
    reason = issues.escalation_reason(row["policy"], str(row["text"] or ""))
    attach = action_marker(row["action_id"]) if row["action_id"] else ""
    return reason, attach


def _arm(ctx, repo_id: int, repo: str, pr: dict, *, head_fenced: bool = False) -> str:
    """Hand a reactive, non-draft PR to GitHub's native squash auto-merge;
    merge now (head-conditioned) when GitHub already says it is clean.

    A declared CI gate is evaluated for one head, so it never grants native
    auto-merge permission that could survive a push to a different head.
    """
    labels = _labels(pr)
    if not any(name in mp.REACTIVE_LABELS for name in labels):
        _record(ctx, repo_id, pr, "wait", ["not-autop-labeled"])
        return "wait:not-autop-labeled"
    if pr.get("isDraft"):
        _record(ctx, repo_id, pr, "wait", ["draft"])
        return "wait:draft"
    if (pr.get("state") or "OPEN").upper() != "OPEN":
        return "wait:not-open"
    if not epic_routing.unchanged_pr(ctx, repo, pr):
        _record(ctx, repo_id, pr, "wait", ["epic-base: PR changed before arming"])
        return "wait:epic-base: PR changed before arming"
    gh, token = ctx.svc.github, ctx.token
    if pr.get("autoMergeRequest") is not None and head_fenced:
        gh.graphql(
            _DISABLE_AUTO_MERGE,
            {"id": pr["id"]},
            bearer=token,
            what="disablePullRequestAutoMerge",
        )
    elif pr.get("autoMergeRequest") is not None:
        _record(ctx, repo_id, pr, "already-armed", [])
        return "already-armed"
    if stale := _freshen(ctx, repo_id, repo, pr):
        return stale
    try:
        if (pr.get("mergeStateStatus") or "").upper() in mp.SAFE_MERGE_STATES:
            gh.request(
                "PUT",
                f"/repos/{repo}/pulls/{int(pr['number'])}/merge",
                what="PUT /repos/{repo}/pulls/{number}/merge",
                bearer=token,
                json={"merge_method": "squash", "sha": pr["headRefOid"]},
                ok=(200,),
            )
            _forget(ctx, repo_id, pr["number"])
            return "merged"
        if head_fenced:
            state = (pr.get("mergeStateStatus") or "missing").lower()
            reasons = [f"merge-state-not-safe:{state}"]
            _record(ctx, repo_id, pr, "wait", reasons)
            return "wait:" + ",".join(reasons)
        gh.graphql(
            _AUTO_MERGE,
            {"id": pr["id"]},
            bearer=token,
            what="enablePullRequestAutoMerge",
        )
    except GitHubError as exc:
        _record(ctx, repo_id, pr, f"arm-failed:{exc.status}", [])
        return f"arm-failed:{exc.status}"
    _record(ctx, repo_id, pr, "armed", [])
    return "armed"


# Control spec 037: an Autop status the plane owns, its job kind, and the
# state and words that finalise it when nothing will post its outcome.
ORPHANS = {
    "Autop / ci-fix": (
        "ci_fix",
        "success",
        "no fix job running; repository CI decides",
    ),
    "Autop / revise": ("address_review", "failure", "orphaned revise status"),
}
# A failed finalisation (a GitHub outage outlasted the outbox's retries, or
# GitHub refused it before access was restored) is re-armed once this long
# has passed (SC-002).
ORPHAN_RETRY_AFTER_SECONDS = 900
# Its re-arms are capped (`outbox.MAX_EXHAUSTED_REARMS`); past the cap the PR
# is handed to a human instead (constitution IV).
ORPHAN_FAILED_POLICY = "orphaned-status-finalize-failed"


def _orphaned_statuses(ctx, repo_id: int, repo: str, pr: dict) -> list[str]:
    """Our `Autop / ci-fix` / `Autop / revise` still pending on the current
    head of an open reactive PR with no live job of the kind, no status
    action about to post its outcome and (ci-fix) no rerun sequence live on
    the head, finalised through the outbox once per head and context (never
    another provider's check, whatever else is pending). The row carries
    `orphan`, so `orphan_fence` re-checks all of it when it executes. Returns
    the contexts newly planned: a head whose finalisation already ran is
    evaluated as usual, unless its fence skipped it or the context went
    pending again since (SC-002): the finalisation is planned again, as it is
    once a cool-down after it failed (an outage outlasted its attempts, or
    GitHub refused it), up to the outbox's re-arm cap; past it the PR is escalated once per head and
    context."""
    head = str(pr.get("headRefOid") or "")
    if (
        not head
        or (pr.get("state") or "OPEN").upper() != "OPEN"
        or not _labels(pr) & set(mp.REACTIVE_LABELS)
    ):
        return []
    # A posted commit status only: a check run of the same name is someone
    # else's, and an EXPECTED required context was never posted by anyone.
    pending = {
        str(node.get("context") or "")
        for node in pr.get("statusCheckRollup") or []
        if (node or {}).get("__typename") == "StatusContext"
        and (node.get("state") or "").upper() == "PENDING"
    }
    if not pending & set(ORPHANS):
        return []
    number = int(pr["number"])
    ws, pid = ctx.action.workspace_id, ctx.action.project_id
    finalised = []
    with ctx.svc.database().transaction() as conn:
        for context, (kind, state, description) in ORPHANS.items():
            if context not in pending:
                continue
            if _owner_live(conn, ws, kind, repo_id, repo, number):
                continue
            fence: dict = {}
            if kind == "ci_fix":
                if _rerun_live(conn, ws, repo, number, head):
                    continue  # the rerun sequence owns this pending
                fence = {"rerun_fence": {}}  # `ci_rerun.status_fence`
            status = planned(
                "status",
                f"orphan:{repo_id}#{number}:{head}:{kind}",
                repo_id,
                number,
                kind=kind,
                state=state,
                description=description,
                sha=head,
                orphan=True,  # `orphan_fence`
                **fence,
            )
            group = f"merge:{repo_id}#{number}"
            if (
                outbox.plan(conn, ws, pid, group, [status])
                or outbox.rearm(
                    conn,
                    ws,
                    group,
                    status.dedup,
                    _fence_notes(kind, context, ctx.permissions),
                    exhausted_after=ORPHAN_RETRY_AFTER_SECONDS,
                )
                or _repeat_orphan(ctx, conn, group, status.dedup, repo, head, context)
            ):
                finalised.append(context)
            elif outbox.exhausted(conn, ws, status.dedup):
                escalation = {
                    "entity": "pr",
                    "policy_id": ORPHAN_FAILED_POLICY,
                    "reason": _orphan_failed_reason(context, head),
                    "designated_reviewer": True,
                }
                outbox.plan(
                    conn,
                    ws,
                    pid,
                    f"{group}:orphan-failed",
                    [
                        outbox.Planned(
                            "escalate",
                            f"{status.dedup}:escalate",
                            repo_id,
                            number,
                            escalation,
                        )
                    ],
                )
    return finalised


def _orphan_failed_reason(context: str, head: str) -> str:
    """The `orphaned-status-finalize-failed` escalation: every attempt budget
    of a finalisation failed, so nothing retries it."""
    budgets = 1 + outbox.MAX_EXHAUSTED_REARMS
    return (
        f"`{context}` is still pending on `{head[:12]}` with no job to post its "
        "outcome, and Autop could not finalise it: GitHub refused or kept "
        f"failing it through all {budgets} retry budgets, so Autop will not try "
        "again and the pending status "
        "holds the merge. Re-run the job that owns it or push a new commit, "
        "then remove `needs-human`."
    )


def _repeat_orphan(
    ctx, conn, group: str, dedup: str, repo: str, head: str, context: str
) -> bool:
    """SC-002: the head's finalisation already posted, and a later owner set
    the context pending again and ended without an outcome. Confirmed against
    GitHub's latest status (a stale rollup still shows the pending the
    finalisation replaced), the same row runs again: still one row per head
    and context."""
    if outbox.state(conn, ctx.action.workspace_id, dedup) != "done":
        return False
    latest = issues.status_state(ctx.svc.github, ctx.token, repo, head, context=context)
    return latest == "pending" and outbox.rearm(
        conn, ctx.action.workspace_id, group, dedup, (), done=True
    )


def _fence_notes(kind: str, context: str, permissions: dict) -> list[str]:
    """The skips of `orphan_fence` and the rerun fence: an owner was live, or
    the context was not pending, when the finalisation executed. Also the
    executor's pause skips (SC-002): the merge pass runs only for an active
    project whose ownership is verified, so a finalisation skipped while the
    project was paused runs once it is resumed. A missing *Commit statuses:
    write* only once the installation grants it: before, it would only skip
    again."""
    granted = permissions.get("statuses") == "write"
    return [
        *(["Autop ATC has no Commit statuses: write permission"] if granted else []),
        f"a {kind} job or status is live for the PR",
        "a rerun sequence is live on this head",
        "organisation ownership is not verified",
        "the project is paused",
        *(
            f"{context} is {state}; nothing to finalise"
            for state in ("success", "failure", "error", "absent")
        ),
    ]


def _owner_live(
    conn,
    ws: str,
    kind: str,
    repo_id: int,
    repo: str,
    number: int,
    *,
    besides: int = 0,
) -> bool:
    """A job of `kind` live for the PR, or a status action for the PR and
    kind (other than `besides`) still to post: its outcome is coming. In any
    project of the workspace (FR-009): projects that share a repository share
    its status contexts."""
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE workspace_id = %(ws)s "
        "AND kind = %(kind)s AND repo_id = %(repo_id)s AND target = %(target)s "
        "AND state IN ('queued', 'leased', 'reconciling') "
        "UNION ALL SELECT 1 FROM plane_actions WHERE workspace_id = %(ws)s "
        "AND kind = 'status' AND repo_id = %(repo_id)s "
        "AND number = %(number)s AND payload->>'kind' = %(kind)s "
        "AND id <> %(besides)s AND state IN ('pending', 'running') LIMIT 1",
        {
            "ws": ws,
            "kind": kind,
            "repo_id": repo_id,
            "target": f"{repo}#{number}",
            "number": number,
            "besides": besides,
        },
    ).fetchone()
    return row is not None


def _rerun_live(conn, ws: str, repo: str, number: int, head: str) -> bool:
    """A CI rerun sequence live on `head`, in any project of the workspace
    that shares the repository (the sequence record is project-scoped)."""
    row = conn.execute(
        "SELECT 1 FROM retry_state WHERE workspace_id = %s AND state_key = %s "
        "AND attempts > 0 AND evidence->>'head' = %s LIMIT 1",
        (ws, ci_rerun.key(repo, number), head),
    ).fetchone()
    return row is not None


@contextlib.contextmanager
def orphan_fence(ctx, a) -> Iterator[str | None]:
    """FR-007/FR-009 when the status executes, not only when it was planned.
    Every `Autop / ci-fix` / `Autop / revise` status of a PR posts under one
    advisory lock per PR and kind, shared by every project of the workspace
    that covers the repository (FR-009); under it an orphan's finalisation
    re-checks that no job of the kind is live, no other status action for the
    PR and kind is still to post and (ci-fix) no rerun sequence is live on its
    head, in any of those projects, and that the context is still pending on
    its head. So a job's outcome posted after the rollup read is never
    overwritten, and a claim's pending planned after it posts after the
    finalisation (constitution III). Yields the note that skips the status,
    or None; the caller posts inside the block."""
    kind = str(a.payload.get("kind") or "")
    if kind not in {k for k, _, _ in ORPHANS.values()} or not a.number:
        yield None
        return
    ws, number = a.workspace_id, int(a.number)
    with ctx.svc.database().transaction() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"{ws}:{ctx.repo}#{number}:{kind}:owner",),
        )
        if not a.payload.get("orphan"):
            yield None
            return
        if _owner_live(conn, ws, kind, a.repo_id, ctx.repo, number, besides=a.id):
            yield f"a {kind} job or status is live for the PR"
            return
        sha = str(a.payload.get("sha") or "")
        if kind == "ci_fix" and _rerun_live(conn, ws, ctx.repo, number, sha):
            yield "a rerun sequence is live on this head"
            return
        context = issues.status_context(kind)
        state = issues.status_state(
            ctx.svc.github, ctx.token, ctx.repo, sha, context=context
        )
        yield (
            None
            if state == "pending"
            else f"{context} is {state or 'absent'}; nothing to finalise"
        )


def _resume_withheld_review(ctx, repo_id: int, repo: str, pr: dict) -> bool:
    """A verdict withheld on hold for this head, whose `needs-human` a writer
    has since removed (and the webhook was lost), gets one forced review."""
    from atc.flows import followups

    head = str(pr.get("headRefOid") or "")
    labels = _labels(pr)
    if (
        not head
        or (pr.get("state") or "OPEN").upper() != "OPEN"
        or pr.get("isDraft")
        or "needs-human" in labels
        or not any(name in mp.REACTIVE_LABELS for name in labels)
    ):
        return False
    ws = ctx.action.workspace_id
    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT job_id FROM review_posts WHERE workspace_id = %s AND repo_id = %s "
            "AND pr_number = %s AND head_sha = %s AND state = 'withheld' "
            "AND detail->>'note' LIKE 'on hold%%' AND NOT (detail ? 'resumed') "
            # A withheld arbitration ruling is not a verdict to resume.
            "AND kind <> 'review_arbitration' "
            "ORDER BY created_at DESC LIMIT 1",
            (ws, repo_id, int(pr["number"]), head),
        ).fetchone()
    remover = str(pr.get("needsHumanRemovedBy") or "")
    if row is None or not remover or remover.lower().endswith("[bot]"):
        return False
    if not reads.has_write_access(ctx.svc.github, ctx.token, repo, remover):
        return False
    with ctx.svc.database().transaction() as conn:
        # Consumed before queueing: the next sweep cannot duplicate it.
        conn.execute(
            "UPDATE review_posts SET detail = detail || '{\"resumed\": true}'::jsonb "
            "WHERE workspace_id = %s AND job_id = %s",
            (ws, row["job_id"]),
        )
    followups.enqueue(
        ctx.svc,
        ws,
        ctx.action.project_id,
        {
            "kind": "pr_review",
            "repo_id": repo_id,
            "number": int(pr["number"]),
            "forced": True,
        },
    )
    return True


def _record(ctx, repo_id: int, pr: dict, decision: str, reasons: list[str]) -> None:
    """The console's per-PR merge snapshot (the core's prview row)."""
    from psycopg.types.json import Jsonb

    with ctx.svc.database().transaction() as conn:
        conn.execute(
            """
            INSERT INTO pr_snapshots (workspace_id, repo_id, pr_number, payload)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (workspace_id, repo_id, pr_number) DO UPDATE
            SET payload = EXCLUDED.payload, captured_at = CURRENT_TIMESTAMP
            """,
            (
                ctx.action.workspace_id,
                repo_id,
                int(pr["number"]),
                Jsonb(
                    {
                        "title": str(pr.get("title") or "")[:200],
                        "head": pr.get("headRefOid"),
                        "base": pr.get("baseRefName"),
                        "decision": decision,
                        "reasons": reasons,
                    }
                ),
            ),
        )


def _forget(ctx, repo_id: int, number: int) -> None:
    with ctx.svc.database().transaction() as conn:
        conn.execute(
            "DELETE FROM pr_snapshots WHERE workspace_id = %s AND repo_id = %s "
            "AND pr_number = %s",
            (ctx.action.workspace_id, repo_id, int(number)),
        )
        row = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (repo_id,)
        ).fetchone()
        if row is not None:
            declared_gates.forget(
                conn,
                ctx.action.workspace_id,
                ctx.action.project_id,
                str(row["full_name"]),
                number,
            )


def consider_action(ctx, a) -> dict[str, Any]:
    return {"decision": consider(ctx, a.repo_id, ctx.repo, a.number)}


def epic_automerge_action(ctx, a) -> dict[str, Any]:
    """An `epic_automerge` action queued before intake stopped producing it
    (control spec 009): the ordinary configured evaluation of the PR's
    current state, never a label-consented native arming."""
    return consider_action(ctx, a)
