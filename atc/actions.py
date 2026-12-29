"""Execute the plane's planned GitHub actions (the outbox of `store/actions`).

Every action is a plane action authored as Autop ATC (D31) with an ATC-App
installation token on the project's organisation. The kinds, and the core
functions whose GitHub effect each one reproduces:

* `label` / `unlabel` — `_label_pr`, `gh … edit --add-label/--remove-label`;
* `ready` — the draft → ready half of `publish_pr_for_review` (4750): the
  label is an earlier action of the same group, so "label before ready"
  holds, and an already-ready PR is success; with `gate_group` (the round
  cap's hand-off, spec 040) a closed PR is skipped too. A skipped action
  whose payload carries `gate_group` (each of the hand-off's comment, ready
  and card) skips the rest of its group;
* `retarget` — move an open PR back to its expected base, skipping a PR that
  closed or already reached that base before the outbox row runs;
* `status` — `gh_status.post_status`: context `Autop / <kind>`. Autop ATC is
  registered with *Commit statuses: read*; until an installation grants
  write, status actions are skipped with that reason (open item, D45); a
  CI rerun sequence's status is fenced on the sequence (`flows.ci_rerun`),
  and an orphaned status's finalisation on its owner (`targetmerge.orphan_fence`);
* `comment` — a plane comment; carries `<!-- autop-action N -->`; with
  `quote_reviewer_blockers` (the round cap's hand-off, spec 040) the Reviewer
  App's latest BLOCKING findings are read and appended, fenced, at posting;
* `escalate` — `escalate_needs_human` (8249): re-read labels (fail closed),
  post `<!-- autop -->\\n{reason}` once, then add `needs-human`, then the
  optional reviewer request; a label failure after the explanation retries
  only the label (the core's partial hand-off record is this row's result);
* `reaction` — `gh_status.add_reaction` (best effort, as in the core);
* `comment_ack` — `eyes` on an accepted `@autop` comment (control spec 074),
  claimed before older rows; best effort, and skipped for an author without
  write access (never answer strangers) or a repository work cannot run on;
* `reviewers` — `_request_obligatory_reviewers` (best effort); with
  `designated_fallback` (the round cap's hand-off, spec 040) an empty list
  falls back to the automerge target's designated human, and the request
  runs on `epic/*` bases too (C28 narrowed by spec 040);
* `card` — `_move_issue_card_from_in_progress` (4808) / `_claim_…` (4851):
  move the issue's card to a status only from the listed statuses — a status
  outside them is a human's and wins; best effort, never fails the job.
* `incident_task` — `file_credential_human_task` (5885ecf): one marker-backed
  `human-task` per credential incident, in the control repo (`atc.incident_task`);
* `review_abort` — `_explain_review_abort` (core d209ab4): one marked
  explanation per (head, reason) of a pr_review that stopped before a verdict;
* `deploy_gate_comment` — the final epic PR's one deploy-gate comment
  (spec 300 / D94): found by its marker among this bot's comments and edited
  in place, posted only when absent, left alone when unchanged;
* `release_status` — a multi-repository epic's release table (control spec
  012): one comment per issue or PR and epic, found by its marker among
  this bot's comments and edited in place, as `deploy_gate_comment`;
* `board_item` — one release PR of a multi-repository epic (control spec
  012) added to the project's board as its own item, Status set: its
  `Part of` reference is no closing keyword, so the epic's card shows no
  linked PR. Adding existing content is a no-op on GitHub; best effort;
* `audit_report` — a settled audit's report committed to the private control
  repository as Autop Coder (control spec 035 US6, `flows.audit_actions`),
  with a fresh Coder installation token; the Contents read before the
  write makes a retry a no-op once GitHub applied it;
* `audit_file` / `audit_summary` — a settled audit's findings filed as
  issues and its one summary issue (control spec 035 US5,
  `flows.audit_actions`): labels ensured first, the `Audit-finding:` /
  `Audit-run:` lines read back before creating, so a retry files nothing
  twice; a failed filing skips neither the others nor the summary
  (`ISOLATED`); no card (the board's auto-add places them);
* `board_add` — an `autop`-labelled issue onto the board as Todo (control
  spec 033 US7): the complete board-side listing defines membership; an
  issue-side orphan or a board item without Status is deleted and recreated,
  then Status and its Priority are set on the returned item, each write fenced;
  best effort;
* `enqueue` — create a follow-up job (the core's direct `_route_pre_review`
  after an implement PR), through the same builders the console uses;
* `rerun_failed_ci` — re-run the failed jobs of a PR head's failed workflow
  runs (control spec 020, `flows.ci_rerun`): the PR, its head, `needs-human`
  and the durable rerun sequence are re-checked and the runs re-read before
  any request, so a retried row never requests a run already under way;
  one that fails for good hands the PR to a human (`ci_rerun.hand_off`);
* `link_issue_pr` — the native issue ↔ PR association (control spec 007,
  `flows.pr_linkage`): critical, never best effort. `ready` and a card's
  Ready for Review move re-prove it live first, so no planner bypasses it:
  `ready` retries an unproven link, the card move is skipped with the reason
  (never done as best effort) and left to the sweep's backstop;
* `file_epic_human_followup` — one marker-backed post-release human task
  per epic/action identity (control spec 023, `atc.human_followup_task`):
  never best effort, a GitHub or board failure retries (`RETRYABLE`), and
  one that fails for good — also by the claim sweep, after a lapse on its
  last attempt — hands off on the epic through `human_followup_unfiled`,
  which first reconciles the issue the filing may have created;
* `file_epic_finding` — one fingerprint-backed bug per finalize finding
  (`atc.epic_finding_task`): a native sub-issue that blocks its epic, carries
  the epic's body hold, and is Todo at the epic's priority; never best effort;
  an exhausted filing visibly escalates its epic;
* `file_autop_blocker` — one marker-backed bug per refused guard operation
  (`atc.autop_blocker_task`), linked from every parked target;
* `human_followup_release` — that task's pending label off and its card
  Blocked → Todo once its exact release PRs all merged (control spec 023
  US6, `flows.human_followup_gate`): a closed task is left closed; never
  best effort.
* `authoring_issue` / `authoring_branch` / `authoring_link` /
  `authoring_merge` / `authoring_branch_delete` — a confirmed or discarded
  authoring proposal's filing (control spec 042 US13, `atc.authoring_actions`):
  marker-reconciled issues, cards, links and branches; never best effort. A
  paused project files nothing: the rows wait, unclaimed, until it resumes.

An action whose payload names a `hold_issue` is an implement's publication
(pre-review enqueue, ready, reviewers, card Ready for Review): its live holds
are re-read first (`flows.implement_holds`, spec 005 US2). A confirmed hold
fails the action — best-effort kinds included — which skips the rest of its
group, and plans the card's move to Blocked; an unreadable one retries on the
outbox's own bounded schedule and then ends the same way, behind a
`needs-human` escalation that carries the cause.

Reconciliation (D4): a row handed out with `reconcile=True` was interrupted
mid-call. Comments and escalation explanations are looked up by their marker
before posting; all other kinds are idempotent on GitHub and simply re-run.

Nothing runs for a project whose organisation ownership was lost (D23): its
actions are skipped with that reason rather than performed on an org the
tenant no longer owns.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
from collections.abc import Callable
from typing import Any

from psycopg.types.json import Jsonb

from atc import (
    authoring_actions,
    autop_blocker_task,
    epic_finding_task,
    human_followup_task,
)
from atc.db import Rejected, StateStoreError
from atc.flows import (
    ci_rerun,
    comment_guard,
    comment_recovery,
    human_followup_gate,
    implement_holds,
    pr_linkage,
    review_context,
)
from atc.github import board, issues, pulls, reads, repo_auth
from atc.github.board import BoardError
from atc.github.client import GitHubError, GitHubRefused, GitHubUnavailable
from atc.services import Services
from atc.store import WorkspaceStore, intake
from atc.store import actions as store
from atc.store.workspace import OWNERSHIP_LOST

log = logging.getLogger("atc.actions")

NEEDS_HUMAN = "needs-human"
MARKER = "<!-- autop -->"
SOLO_NO_EFFECT = frozenset(
    {"board_add", "board_item", "card", "reviewers", "reaction", "unreact"}
)
# Cosmetic by contract in the core (gh_status "must never disturb a job"):
# a failure is recorded as done-with-a-note and never blocks its group.
BEST_EFFORT = frozenset(
    {
        "reaction",
        "unreact",
        store.COMMENT_ACK,
        "reviewers",
        "card",
        "status",
        "board_item",
        "board_add",
    }
)
NEW_WORK = frozenset(
    {
        "merge_consider",
        "epic_automerge",
        "enqueue",
        store.COMMENT_ACK,
        "audit_report",
        "audit_file",
        "audit_summary",
        "setup_labels",
        "setup_pr",
        ci_rerun.ACTION,
        epic_finding_task.ACTION,
    }
)
# Independent rows that share a group only for their order (an audit's
# filings before its summary, spec 035 S5.5): a permanent failure of one
# skips none of the rest.
ISOLATED = frozenset({"audit_file"})
AUTHORING = {
    "authoring_issue": authoring_actions.issue,
    "authoring_branch": authoring_actions.branch,
    "authoring_link": authoring_actions.link,
    "authoring_merge": authoring_actions.merge,
    "authoring_branch_delete": authoring_actions.branch_delete,
}
# New work that waits out a pause instead of being skipped (spec 042 S13.3).
NEW_WORK |= frozenset(AUTHORING)
HELD_WHILE_PAUSED = frozenset({*AUTHORING, "comment_advance"})
# Never best effort, and a refused write retries within the outbox's bound.
RETRYABLE = frozenset(
    {
        human_followup_task.ACTION,
        epic_finding_task.ACTION,
        human_followup_gate.ACTION,
        "setup_labels",
        "setup_pr",
        *AUTHORING,
    }
)


def action_marker(action_id: int) -> str:
    return f"<!-- autop-action {int(action_id)} -->"


class _Skip(Exception):
    """The action must not run (with a recorded reason)."""


class _Defer(Exception):
    """The action must wait for another row to settle (an audit summary for
    its report's commit): pending again, the claim's attempt not counted.
    Bounded by that row, which settles within its own attempts, or by a
    paused project's resumption (`seconds` later each time)."""

    def __init__(self, reason: str, seconds: int = 30):
        super().__init__(reason)
        self.seconds = seconds


class _Context:
    """What one action needs: the repo, the ATC token, the bot login."""

    def __init__(self, svc: Services, action: store.Action):
        self.svc = svc
        self.action = action
        with svc.database().transaction() as conn:
            project = conn.execute(
                """
                SELECT p.status, p.paused_reason, p.account_id, p.board_number,
                       p.board_node_id, p.control_repo_id, p.config, p.slug,
                       a.login AS org_login, o.role
                FROM projects p
                JOIN github_accounts a ON a.id = p.account_id
                JOIN workspace_orgs o ON o.workspace_id = p.workspace_id
                 AND o.account_id = p.account_id
                WHERE p.workspace_id = %s AND p.id = %s
                """,
                (action.workspace_id, action.project_id),
            ).fetchone()
            if project is None:
                raise _Skip("the project no longer exists")
            if project["role"] != "admin" or (
                project["status"] == "paused"
                and project["paused_reason"] == OWNERSHIP_LOST
            ):
                raise _Skip("organisation ownership is not verified")
            if project["status"] == "paused" and action.kind in HELD_WHILE_PAUSED:
                raise _Defer("the project is paused", 300)
            if project["status"] == "paused" and action.kind in NEW_WORK:
                # A paused project finishes hand-offs already decided but
                # starts nothing new: no merge, no auto-merge, no job.
                raise _Skip("the project is paused")
            inst = intake.live_installation(conn, "atc", int(project["account_id"]))
            if inst is None or inst.status != "active":
                raise _Skip("Autop ATC is not installed on the organisation")
            self.installation = inst
            self.permissions = dict(
                conn.execute(
                    "SELECT permissions FROM app_installations "
                    "WHERE installation_id = %s",
                    (inst.installation_id,),
                ).fetchone()["permissions"]
                or {}
            )
            self.repo = ""
            if action.repo_id is not None:
                row = conn.execute(
                    """
                    SELECT r.full_name FROM github_repos r
                    WHERE r.id = %s AND r.account_id = %s AND (
                        r.id = %s OR EXISTS (
                          SELECT 1 FROM project_repos pr
                          WHERE pr.workspace_id = %s AND pr.project_id = %s
                            AND pr.repo_id = r.id))
                    """,
                    (
                        action.repo_id,
                        project["account_id"],
                        project["control_repo_id"],
                        action.workspace_id,
                        action.project_id,
                    ),
                ).fetchone()
                if row is None:
                    raise _Skip("the repository is no longer part of the project")
                self.repo = row["full_name"]
        self.org = project["org_login"]
        self.board_number = int(project["board_number"])
        self.board_node_id = str(project["board_node_id"] or "")
        self.project_slug = project["slug"]
        self.config = dict(project["config"] or {})
        self.account_id = int(project["account_id"])
        self.control_repo_id = int(project["control_repo_id"])
        self.bot = f"{svc.apps['atc'].slug}[bot]"

    def token_for_repo(self, repo: str) -> str:
        """Scope each cross-repository operation to its own organisation repo.

        Callers retain their project/write guards. Dependency reads may also
        name other installed repositories in this organisation.
        """
        return self.token_for_repos(repo)

    def token_for_repos(self, repo: str, *related: str) -> str:
        """Scope a relationship to its repositories, validating all before minting.

        Callers retain their project/write guards, as for single-repo tokens.
        """
        repository_ids = set()
        with self.svc.database().transaction() as conn:
            for name in (repo, *related):
                row = conn.execute(
                    "SELECT id FROM github_repos "
                    "WHERE lower(full_name) = lower(%s) AND account_id = %s",
                    (name, self.account_id),
                ).fetchone()
                if row is None:
                    raise GitHubRefused("repository outside the action's organisation")
                repository_ids.add(int(row["id"]))
        return repo_auth.installation_token(
            self.svc,
            "atc",
            self.installation.installation_id,
            repository_ids=sorted(repository_ids),
        ).token

    @property
    def token(self) -> str:
        repository_ids = (
            [self.action.repo_id] if self.action.repo_id is not None else None
        )
        return repo_auth.installation_token(
            self.svc,
            "atc",
            self.installation.installation_id,
            repository_ids=repository_ids,
        ).token


# ── handlers ─────────────────────────────────────────────────────────────────


def _label(ctx: _Context, a: store.Action) -> dict[str, Any]:
    issues.add_labels(
        ctx.svc.github, ctx.token, ctx.repo, a.number, list(a.payload["labels"])
    )
    return {}


def _unlabel(ctx: _Context, a: store.Action) -> dict[str, Any]:
    owned = a.payload.get("owned_escalation")
    if isinstance(owned, dict):
        expected = str(owned.get("head") or "")
        pull = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, a.number)
        if str((pull.get("head") or {}).get("sha") or "") != expected:
            raise _Skip("PR head changed before the owned hold was cleared")
        with ctx.svc.database().transaction() as conn:
            rows = conn.execute(
                "SELECT reason, evidence FROM escalations WHERE workspace_id = %s "
                "AND project_id = %s AND scope = %s AND status = 'open'",
                (
                    a.workspace_id,
                    a.project_id,
                    f"pr:{ctx.repo}#{a.number}",
                ),
            ).fetchall()
        policy = str(owned.get("policy_id") or "")
        if len(rows) != 1 or rows[0]["reason"] != policy:
            raise _Skip("another hold now owns the needs-human label")
        if str((rows[0]["evidence"] or {}).get("head") or "") != expected:
            raise _Skip("the owned hold no longer names this PR head")
        from atc.flows import declared_gates

        event_id = owned.get("label_event_id")
        if event_id is None or event_id != declared_gates.label_event(
            ctx.svc.github, ctx.token, ctx.repo, a.number, ctx.bot
        ):
            raise _Skip("the needs-human label application is no longer owned")
    issues.remove_label(
        ctx.svc.github, ctx.token, ctx.repo, a.number, a.payload["label"]
    )
    return {}


def _ready(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import implementation_hold, review_context

    pull = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, a.number)
    approved = a.payload.get("approved_head")
    if approved and (pull.get("head") or {}).get("sha") != approved:
        raise _Skip("PR head changed after local pre-review approval")
    if a.payload.get("issue"):
        linked = [int(a.payload["issue"])]
    else:
        linked = review_context.closing_refs(str(pull.get("body") or ""), "", ctx.repo)
    # A `hold_issue` row's holds were read by `execute` just before this
    # handler; its native link is still re-proved below (spec 007).
    for issue in [] if a.payload.get("hold_issue") else linked:
        held = implementation_hold.check(
            ctx.svc.github, ctx.token_for_repo, ctx.repo, issue
        )
        if held:
            raise _Skip(held)
    if pull.get("state") != "open":
        if a.payload.get("gate_group"):
            raise _Skip("PR is not open")
        return {"note": "PR is not open"}
    if not pull.get("draft"):
        return {"note": "already ready for review"}
    for issue in linked:
        pr_linkage.require(ctx.svc.github, ctx.token, ctx.repo, issue, a.number)
    if not store.claim_current(ctx.svc.database(), a):
        raise _Skip("the action's claim is no longer current")
    pulls.mark_ready(ctx.svc.github, ctx.token, str(pull.get("node_id") or ""))
    return {"note": "ready for review"}


def _status(ctx: _Context, a: store.Action) -> dict[str, Any]:
    if ctx.permissions.get("statuses") != "write":
        raise _Skip("Autop ATC has no Commit statuses: write permission")
    p = a.payload
    sha = str(p.get("sha") or "")
    if not sha and p.get("claim_head"):
        # Spec 037 FR-004: a legacy claim's ending lands where its pending did
        # (recorded by that claim's own status, earlier in this group).
        sha = _claim_sha(ctx, a.workspace_id, p["claim_head"])
        if not sha:
            raise _Skip("the claim posted no status")
        if sha.lower() in {str(s).lower() for s in p.get("claim_covered") or ()}:
            raise _Skip("the job's own status ended the claim's head")
    if not sha and p.get("claim_attempt"):
        # A retry of a legacy claim's pending reuses the head a first try
        # selected, whatever the PR's head is now.
        sha = _claim_sha(ctx, a.workspace_id, p["claim_attempt"])
    if not sha and a.number:
        # No commit named: report on the PR's current head (the core's
        # `_branch_sha(branch)` for statuses posted before a run).
        sha = str(
            (
                pulls.pull(ctx.svc.github, ctx.token, ctx.repo, a.number).get("head")
                or {}
            ).get("sha")
            or ""
        )
    if not sha:
        raise _Skip("no commit to report on")
    oid = review_context.commit_oid(sha)
    if not oid or oid != sha:
        raise _Skip("status sha is not a commit id")
    sha = oid
    if p.get("claim_attempt"):
        # Spec 037 FR-002, SC-001: a legacy claim's pending (no built head)
        # lands on the head read above; its claim event records that sha
        # before the post, so neither a retry nor the claim's ending can lose
        # the head it reached.
        with ctx.svc.database().transaction() as conn:
            conn.execute(
                "UPDATE job_events SET detail = detail || %s WHERE workspace_id "
                "= %s AND attempt_id = %s AND sequence = 0",
                (Jsonb({"status_sha": sha}), a.workspace_id, p["claim_attempt"]),
            )
    fence = (
        ci_rerun.status_fence(ctx, dataclasses.replace(a, payload={**p, "sha": sha}))
        if "rerun_fence" in p
        else contextlib.nullcontext(None)
    )
    from atc.flows import targetmerge

    # The owner lock first, the rerun lock inside it, for every status.
    with targetmerge.orphan_fence(ctx, a) as orphaned, fence as note:
        if orphaned:
            raise _Skip(orphaned)
        if note and not p.get("rerun_fenced"):
            raise _Skip(note)
        if note:
            # Spec 037 SC-001: a claim's green ending a live rerun sequence
            # fences still ends the claim's pending, as a non-green.
            p = {**p, **p["rerun_fenced"]}
        return _post_status(ctx, p, sha)


def _claim_sha(ctx: _Context, workspace_id: str, attempt_id: str) -> str:
    """The head a legacy claim's pending was posted on ("" before then)."""
    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT detail->>'status_sha' AS sha FROM job_events WHERE "
            "workspace_id = %s AND attempt_id = %s AND sequence = 0",
            (workspace_id, attempt_id),
        ).fetchone()
    return str((row or {}).get("sha") or "")


def _post_status(ctx: _Context, p: dict[str, Any], sha: str) -> dict[str, Any]:
    context = issues.status_context(p["kind"])
    if p.get("only_if_failing"):
        # An approval superseding an earlier Autop failure on this head: re-
        # post only a context that is failing now, never invent one (a
        # person's PR has no implement status) and never touch real CI.
        current = issues.status_state(
            ctx.svc.github, ctx.token, ctx.repo, sha, context=context
        )
        if current not in {"failure", "error"}:
            return {"note": f"{context} is {current or 'absent'}; nothing to supersede"}
    issues.set_status(
        ctx.svc.github,
        ctx.token,
        ctx.repo,
        sha,
        context=context,
        state=p["state"],
        description=p.get("description") or "",
    )
    return {}


def _comment(ctx: _Context, a: store.Action) -> dict[str, Any]:
    marker = action_marker(a.id)
    if a.reconcile:
        found = issues.find_comment(
            ctx.svc.github, ctx.token, ctx.repo, a.number, marker, ctx.bot
        )
        if found is not None:
            return {"comment_id": found.get("id"), "note": "reconciled"}
    body = a.payload["body"]
    if a.payload.get("quote_reviewer_blockers"):
        from atc.flows import pre_review_cap

        stored = a.payload.get("stored_blockers")
        if isinstance(stored, str) and stored:
            quote = pre_review_cap.fenced(stored)
        else:
            reviewer_bot = f"{ctx.svc.apps['reviewer'].slug}[bot]"
            quote = pre_review_cap.blocker_quote(
                ctx.svc.github, ctx.token, ctx.repo, a.number, reviewer_bot
            )
        body += "\n\n" + quote
    posted = issues.comment(
        ctx.svc.github, ctx.token, ctx.repo, a.number, f"{body}\n\n{marker}"
    )
    return {"comment_id": posted.get("id")}


def _escalate(ctx: _Context, a: store.Action) -> dict[str, Any]:
    p = a.payload
    current = issues.issue(ctx.svc.github, ctx.token, ctx.repo, a.number)
    labels = issues.label_names(current)
    if NEEDS_HUMAN in labels:
        _record_escalation(ctx, a, "open")
        return {"note": "already needs-human"}
    marker = action_marker(a.id)
    commented = bool(a.result.get("commented"))
    if not commented and a.reconcile:
        commented = (
            issues.find_comment(
                ctx.svc.github, ctx.token, ctx.repo, a.number, marker, ctx.bot
            )
            is not None
        )
    if not commented:
        reason = str(p["reason"])
        if a.job_id:
            # Control C77 (mail-admin#94): the hand-off names the job
            # whose events and failure explain it, so the person it reaches
            # does not have to find the job by hand.
            origin = ctx.svc.settings.web_origin.rstrip("/")
            reason += f"\n\nJob: {origin}/jobs/{a.job_id}"
        issues.comment(
            ctx.svc.github,
            ctx.token,
            ctx.repo,
            a.number,
            f"{MARKER}\n{reason}\n\n{marker}",
        )
        # The explanation is on GitHub: never post it again for this row.
        store.save_progress(ctx.svc.database(), a, {"commented": True})
    issues.add_labels(ctx.svc.github, ctx.token, ctx.repo, a.number, [NEEDS_HUMAN])
    ownership = {}
    if p.get("policy_id") == "declared-ci-gate-missing":
        from atc.flows import declared_gates

        ownership["label_event_id"] = declared_gates.label_event(
            ctx.svc.github, ctx.token, ctx.repo, a.number, ctx.bot
        )
    reviewer = str(p.get("reviewer") or "")
    if not reviewer and p.get("designated_reviewer"):
        reviewer = _designated_reviewer(ctx, a.number)
    note = "escalated"
    if p.get("entity") == "pr" and reviewer and _epic_base(ctx, a.number):
        # C28: the label and comment hand off; no reviewer request on a PR
        # into an epic integration branch.
        note = "escalated; epic/ base: no reviewer request"
    elif p.get("entity") == "pr" and reviewer:
        try:
            # Spec 011: the request's explanation joins this row's escalation
            # comment (it states the reason) instead of repeating it.
            if not issues.request_reviewers(
                ctx.svc.github,
                ctx.token,
                ctx.repo,
                a.number,
                [reviewer],
                reason=issues.escalation_reason(
                    str(p["policy_id"]), str(p.get("reason") or "")
                ),
                author=ctx.bot,
                attach=marker,
            ):
                note = "escalated; reviewer request deferred until PR is ready"
        except GitHubError as exc:
            note = f"escalated; reviewer request failed ({exc.status})"
    _record_escalation(ctx, a, "open")
    return {"commented": True, "note": note, **ownership}


def _epic_base(ctx: _Context, number: int) -> bool:
    """Whether the PR targets an epic integration branch; an unreadable PR
    is not, so the request keeps its pre-C28 behaviour."""
    from atc.flows import mergepolicy

    try:
        pull = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, number)
    except GitHubError:
        return False
    return mergepolicy.is_epic_base((pull.get("base") or {}).get("ref"))


def _designated_reviewer(ctx: _Context, number: int, *, outage: bool = False) -> str:
    """`policy_human_reviewer`: the automerge target's designated human for
    this PR's base/head, "" when no target rule is configured. `outage`
    raises any failed PR read (an outage for the outbox to retry, any other
    for the row to record) instead of reading it as no human (a mandatory
    request, spec 040 FR-006)."""
    from atc import projectconfig
    from atc.flows import mergepolicy

    policy = projectconfig.parse(ctx.config)[0].automerge
    if not policy.get("target"):
        return ""
    try:
        pull = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, number)
    except GitHubError:
        if outage:
            raise
        return ""
    return mergepolicy.designated_human(
        policy,
        str((pull.get("base") or {}).get("ref") or ""),
        str((pull.get("head") or {}).get("ref") or ""),
        repo=ctx.repo,
    )


def _record_escalation(ctx: _Context, a: store.Action, status: str) -> None:
    with ctx.svc.database().transaction() as conn:
        conn.execute(
            """
            INSERT INTO escalations (workspace_id, scope, reason, status, evidence,
                                     project_id)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (workspace_id, scope, reason) DO UPDATE
            SET status = EXCLUDED.status, evidence = EXCLUDED.evidence,
                resolved_at = NULL
            """,
            (
                a.workspace_id,
                f"{a.payload.get('entity', 'issue')}:{ctx.repo}#{a.number}",
                a.payload["policy_id"],
                status,
                # `action_id`: the row whose comment states this reason (a
                # request explanation joins only that one, spec 011).
                _json(
                    {
                        "reason": str(a.payload.get("reason") or "")[:2000],
                        "action_id": a.id,
                        **(
                            {"head": str(a.payload["head"])}
                            if a.payload.get("head")
                            else {}
                        ),
                        **(
                            {"ci_check": str(a.payload["ci_check"])}
                            if a.payload.get("ci_check")
                            else {}
                        ),
                    }
                ),
                a.project_id,
            ),
        )


def _json(value: Any) -> str:
    import json

    return json.dumps(value)


def _reaction(ctx: _Context, a: store.Action) -> dict[str, Any]:
    p = a.payload
    issues.add_reaction(
        ctx.svc.github,
        ctx.token,
        ctx.repo,
        int(p["comment_id"]),
        str(p.get("comment_kind") or "issue"),
        str(p["content"]),
    )
    return {}


def _unreact(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """`gh_status.remove_reaction`: take back this plane's own reaction."""
    p = a.payload
    removed = issues.remove_reaction(
        ctx.svc.github,
        ctx.token,
        ctx.repo,
        int(p["comment_id"]),
        str(p.get("comment_kind") or "issue"),
        str(p["content"]),
        author=ctx.bot,
    )
    return {"removed": removed}


def _reviewers(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import mergepolicy as mp
    from atc.flows import pre_review_cap

    reviewers = [str(r) for r in a.payload.get("reviewers") or [] if r]
    if not reviewers and a.payload.get("designated_fallback"):
        reviewers = [r for r in [_designated_reviewer(ctx, a.number, outage=True)] if r]
    if not reviewers:
        return {"note": "no reviewers configured"}
    verified = ""
    if a.payload.get("skip_epic_base"):
        pull = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, a.number)
        if pull.get("draft") or pull.get("state") != "open":
            raise _Skip("PR is not open and ready for review")
        approved_head = a.payload.get("approved_head")
        if approved_head and (pull.get("head") or {}).get("sha") != approved_head:
            raise _Skip("PR head changed after automated approval")
        if approved_head:
            latest = mp.latest_reviews(
                [
                    {
                        **review,
                        "author": review.get("user"),
                        "commit": {"oid": review.get("commit_id")},
                    }
                    for review in pulls.reviews(
                        ctx.svc.github, ctx.token, ctx.repo, a.number
                    )
                ]
            )
            reviewer = mp.login_key(f"{ctx.svc.apps['reviewer'].slug}[bot]")
            if latest.get(reviewer) != ("APPROVED", approved_head):
                raise _Skip("PR no longer has automated approval of this head")
            verified = str(approved_head)
        base = str((pull.get("base") or {}).get("ref") or "")
        if base.startswith("epic/"):
            return {"note": "epic/ base: obligatory reviewers are not requested"}
    if not issues.request_reviewers(
        ctx.svc.github,
        ctx.token,
        ctx.repo,
        a.number,
        reviewers,
        reason=(
            issues.round_cap_reason(int(a.payload["rounds"]))
            if a.payload.get("reason") == pre_review_cap.POLICY
            else issues.obligatory_reason(verified)
        ),
        author=ctx.bot,
        head=verified,
    ):
        raise _Skip("PR is not open and ready for review")
    return {"requested": reviewers}


def _card(ctx: _Context, a: store.Action) -> dict[str, Any]:
    p = a.payload
    token = ctx.token
    if p.get("to") == "Ready for Review":
        from atc.flows import implementation_hold

        if p.get("approved_head"):
            pull = pulls.pull(ctx.svc.github, token, ctx.repo, int(p["reviewed_pr"]))
            if (pull.get("head") or {}).get("sha") != p["approved_head"] or pull.get(
                "draft"
            ):
                raise _Skip("PR is not ready at the pre-reviewed head")
        # A `hold_issue` card was guarded by `execute` just before this.
        if not p.get("hold_issue") and implementation_hold.check(
            ctx.svc.github, ctx.token_for_repo, ctx.repo, a.number
        ):
            p = {**p, "to": "Blocked"}
    guard = p.get("timeout_handoff")
    if isinstance(guard, dict):
        # eef7e7b (#482): the timeout draft's Blocked move happens only while
        # the hand-off still holds; otherwise the sweep decides later.
        from atc.flows import timeout_handoff

        state = timeout_handoff.live_state(
            ctx.svc.github,
            token,
            ctx.repo,
            {"pr": guard.get("pr"), "branch": guard.get("branch"), "issue": a.number},
        )
        if state != "held":
            return {"note": f"card move deferred: hand-off state is {state}"}
    meta = board.meta(ctx.svc.github, token, ctx.org, ctx.board_number)
    cards, _ = board.items(ctx.svc.github, token, ctx.org, ctx.board_number)
    card = board.card_for(cards, ctx.repo, a.number)
    if card is None:
        # Spec 033 US7.5: the listing can lag the board add just before this
        # claim in its group; the add recorded the item. Its Status is read
        # from the item itself: a person may have moved it since the add.
        added = store.earlier_result(ctx.svc.database(), a, "board_add")
        if added.get("item"):
            status = board.item_status(
                ctx.svc.github, token, str(added["item"]), meta["project_id"]
            )
            if status is not None:
                card = {"card_id": added["item"], "status": status}
    if card is None:
        return {"note": f"card not found for {ctx.repo}#{a.number}"}
    allowed = list(p.get("from") or [])
    if allowed and card.get("status") not in allowed:
        return {
            "note": f"card move skipped: status {card.get('status')!r} is not "
            + " or ".join(allowed)
        }
    if p["to"] == "Ready for Review" and not p.get("release_pr"):
        # A release PR in another repository (spec 012) is the plane's own
        # finalize publication; no same-repository native link can prove it.
        pr = p.get("reviewed_pr") or p.get("pr")
        try:  # the sweep's backstop moves the card once the link is proven
            pr_linkage.require(
                ctx.svc.github, token, ctx.repo, a.number, pr, ready=True
            )
        except pr_linkage.Unproven as exc:
            raise _Skip(f"Ready for Review withheld: {exc}") from None
        if not store.claim_current(ctx.svc.database(), a):
            raise _Skip("the action's claim is no longer current")
    board.set_status(ctx.svc.github, token, meta, card["card_id"], p["to"])
    return {"note": f"card → {p['to']}"}


def _board_item(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """A multi-repository epic's release PR onto the board (spec 012): add
    its content node, then set Status on the item the mutation returned —
    never read back (spike finding). A PR no longer open is left off: the
    board item is for the operator to find a release still in flight."""
    gh, token = ctx.svc.github, ctx.token
    pull = pulls.pull(gh, token, ctx.repo, a.number)
    if pull.get("state") != "open":
        raise _Skip("the release PR is no longer open")
    node = str(pull.get("node_id") or "")
    if not node:
        raise _Skip("the release PR has no node id")
    meta = board.meta(gh, token, ctx.org, ctx.board_number)
    # The Status write after an interrupted attempt could undo a person's
    # move of the item; write only under the live claim.
    if not store.claim_current(ctx.svc.database(), a):
        raise _Skip("the action's claim is no longer current")
    item = board.add_issue(gh, token, meta["project_id"], node)
    if not item or item == "None":
        raise BoardError("addProjectV2ItemById returned no item")
    to = str(a.payload.get("to") or "Ready for Review")
    board.set_status(gh, token, meta, item, to)
    return {"item": item, "note": f"release PR on the board → {to}"}


def _board_add(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """An `autop`-labelled issue onto the board (spec 033 US7). Membership is
    read from the complete board-side listing. An issue-side item missing from
    that listing, or a listed item without Status, is suspect: delete it and
    recreate it before setting Todo and Priority. A listed item with Status is
    left alone, so a stale delivery never puts a claimed card back to Todo.
    Every write is fenced by the live action claim.

    An issue opened with `autop` also gets a `labeled autop` delivery: two
    adds in different groups. One advisory lock per issue and project holds
    each add from its membership read to its last write (constitution III),
    so the second reads the first's item and never answers a fresh item
    without Status after the first's claim moved it."""
    with ctx.svc.database().transaction() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"{a.workspace_id}:{a.project_id}:{a.repo_id}#{a.number}:board-add",),
        )
        return _add_to_board(ctx, a)


def _add_to_board(ctx: _Context, a: store.Action) -> dict[str, Any]:
    gh, token = ctx.svc.github, ctx.token
    node, issue_card = board.issue_board_item(
        gh, token, ctx.repo, a.number, ctx.board_node_id
    )
    cards, _telemetry = board.items(gh, token, ctx.org, ctx.board_number)
    card = board.card_for(cards, ctx.repo, a.number)
    repair_item = str(a.result.get("item") or "")
    resuming = bool(
        a.result.get("board_repair") and card and card["card_id"] == repair_item
    )
    if card and card["status"] and not resuming:
        note = "already on the board"
        return {"item": card["card_id"], "status": card["status"], "note": note}
    meta = board.meta(gh, token, ctx.org, ctx.board_number)

    def fence() -> None:  # a stale attempt must not write over a person's move
        if not store.claim_current(ctx.svc.database(), a):
            raise _Skip("the action's claim is no longer current")

    def save(step: dict[str, Any]) -> None:
        if not store.save_progress(ctx.svc.database(), a, step):
            raise _Skip("the action's claim is no longer current")
        a.result.update(step)

    if resuming:
        item, status = card["card_id"], card["status"]
    else:
        suspect = card or issue_card
        if suspect:
            save({"board_repair": True})
            fence()
            board.delete_item(gh, token, meta["project_id"], suspect["card_id"])
        fence()
        item, status = board.add_item(gh, token, meta["project_id"], node)
        if not item or item == "None":
            raise BoardError("addProjectV2ItemById returned no item")
        if status:
            # The board listing did not show this item, so accepting the mutation's
            # old Status would preserve the inconsistency we are repairing.
            raise BoardError("re-added issue still has an existing Status")
        if a.result.get("board_repair"):
            save({"item": item})
    if not status:
        fence()
        board.set_status(gh, token, meta, item, "Todo")
        if a.result.get("board_repair"):
            save({"status": "Todo"})
        status = "Todo"
    option = meta["priority_options"].get(str(a.payload.get("priority") or ""))
    if option and meta.get("priority_field"):
        fence()
        board.set_single_select(
            gh, token, meta["project_id"], item, meta["priority_field"], option
        )
    return {"item": item, "status": status, "note": "added as Todo"}


def _merge_consider(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import targetmerge

    return targetmerge.consider_action(ctx, a)


def _epic_automerge(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import targetmerge

    return targetmerge.epic_automerge_action(ctx, a)


def _orphan_task(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc import orphans

    return orphans.hand_off(ctx, a)


RETRO_LABELS = (
    ("autop", "1d76db", "Worked by Autop / eligible for CI auto-fix"),
    ("retro-proposal", "0e8a16", "Autop retrospective improvement proposal"),
)


def _incident_task(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc import incident_task

    return incident_task.file(ctx, a)


def _retro_file(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """The core's retro filing (dispatcher.py retro 13019, `_retro_ensure_labels`
    12696), into the project's control repo only (D41): ensure the labels,
    skip a fingerprint an open issue already carries, create the issue."""
    p = a.payload
    with ctx.svc.database().transaction() as conn:
        control = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (ctx.control_repo_id,)
        ).fetchone()
    repo = str(p["repo"])
    if control is None or control["full_name"].lower() != repo.lower():
        raise _Skip("retro proposals are filed into the project's control repo only")
    token, gh = ctx.token_for_repo(repo), ctx.svc.github
    for name, color, description in RETRO_LABELS:
        issues.ensure_label(gh, token, repo, name, color, description)
    marker = f"<!-- retro-fp: {p['fingerprint']} -->"
    for item in issues.list_path(
        gh,
        token,
        repo,
        "state=open&labels=retro-proposal",
        "GET /repos/{repo}/issues?labels=retro-proposal",
    ):
        if marker in str(item.get("body") or ""):
            return {"issue": item.get("number"), "note": "already filed"}
    created = issues.create_issue(
        gh,
        token,
        repo,
        title=str(p["title"]),
        body=str(p.get("body") or "").rstrip() + f"\n\n{marker}\n",
        labels=["retro-proposal", "autop"],
    )
    return {"issue": created.get("number")}


def _comment_once(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """A comment posted once per token (the core's mention refusals): any
    earlier comment of this plane's bot carrying the token suppresses it."""
    expected = str(a.payload.get("expected_head") or "")
    if expected:
        pull = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, a.number)
        if str((pull.get("head") or {}).get("sha") or "") != expected:
            raise _Skip("PR head changed before the comment")
    token = str(a.payload["token"])
    if issues.find_comment(
        ctx.svc.github, ctx.token, ctx.repo, a.number, token, ctx.bot
    ):
        return {"note": "already posted"}
    posted = issues.comment(
        ctx.svc.github, ctx.token, ctx.repo, a.number, a.payload["body"]
    )
    return {"comment_id": posted.get("id")}


def _reconcile_comment_once(ctx: _Context, a: store.Action) -> dict[str, Any] | None:
    """A completed uncertain post wins before request authority is rechecked."""
    if a.kind != "comment_once" or not a.reconcile:
        return None
    found = issues.find_comment(
        ctx.svc.github,
        ctx.token,
        ctx.repo,
        a.number,
        str(a.payload["token"]),
        ctx.bot,
    )
    if found is None:
        return None
    return {"comment_id": found.get("id"), "note": "reconciled"}


def _deploy_gate_comment(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """One comment per PR, ever: the marker lookup doubles as the
    reconciliation of an interrupted post (D4)."""
    from atc.flows import deploy_gate

    body = str(a.payload["body"])
    found = issues.find_comment(
        ctx.svc.github, ctx.token, ctx.repo, a.number, deploy_gate.MARKER, ctx.bot
    )
    if found is None:
        posted = issues.comment(ctx.svc.github, ctx.token, ctx.repo, a.number, body)
        return {"comment_id": posted.get("id")}
    if str(found.get("body") or "") == body:
        return {"comment_id": found.get("id"), "note": "unchanged"}
    issues.edit_comment(ctx.svc.github, ctx.token, ctx.repo, int(found["id"]), body)
    return {"comment_id": found.get("id"), "note": "edited"}


def _release_status(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """The epic release table: edited in place under its marker (which also
    reconciles an interrupted post), posted only when absent."""
    body, marker = str(a.payload["body"]), str(a.payload["marker"])
    found = issues.find_comment(
        ctx.svc.github, ctx.token, ctx.repo, a.number, marker, ctx.bot
    )
    if found is None:
        posted = issues.comment(ctx.svc.github, ctx.token, ctx.repo, a.number, body)
        return {"comment_id": posted.get("id")}
    if str(found.get("body") or "") == body:
        return {"comment_id": found.get("id"), "note": "unchanged"}
    issues.edit_comment(ctx.svc.github, ctx.token, ctx.repo, int(found["id"]), body)
    return {"comment_id": found.get("id"), "note": "edited"}


def _review_abort(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """`_explain_review_abort` (core d209ab4): one explanation per (head,
    reason). Planned in its own group (`flows.review_abort`), so a failed
    lookup or post stays on this row; an earlier comment of this bot with
    the token (a retry after an ambiguous post included) suppresses it."""
    from atc.flows import review_abort

    token = review_abort.token(str(a.payload["reason"]), str(a.payload["sha"]))
    if issues.find_comment(
        ctx.svc.github, ctx.token, ctx.repo, a.number, token, ctx.bot
    ):
        return {"note": "already posted"}
    text = review_abort.body(
        a.payload,
        project_name=ctx.project_slug,
        reviewer_bot=f"{ctx.svc.apps['reviewer'].slug}[bot]",
    )
    posted = issues.comment(ctx.svc.github, ctx.token, ctx.repo, a.number, text)
    return {"comment_id": posted.get("id")}


def _retarget_pull(ctx: _Context, a: store.Action) -> dict[str, Any]:
    current = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, a.number)
    state = current.get("state")
    if state not in {"open", "closed"}:
        raise GitHubUnavailable(502, "GET retarget pull request state")
    if state == "closed":
        return {"note": "pull request is closed"}
    base = str(a.payload["base"])
    if (current.get("base") or {}).get("ref") == base:
        return {"note": "already on base"}
    pulls.set_base(ctx.svc.github, ctx.token, ctx.repo, a.number, base)
    return {"base": base}


def _retarget(ctx: _Context, a: store.Action) -> dict[str, Any]:
    dependency = a.payload.get("review_wait_dependency")
    generation = a.payload.get("review_wait_generation")
    if dependency is not None or generation is not None:
        from atc.flows import review_wait

        if type(dependency) is not int or type(generation) is not int:
            raise _Skip("dependency-wait resume has no valid generation")
        with ctx.svc.database().transaction() as conn:
            if not review_wait.matches_in(
                conn,
                a.workspace_id,
                a.project_id,
                ctx.repo,
                a.number,
                dependency,
                generation,
            ):
                raise _Skip("dependency-wait resume was replaced")
            return _retarget_pull(ctx, a)
    return _retarget_pull(ctx, a)


def _close_issue(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """`gh issue close --comment`: the explanation, then the close; an issue
    already closed is done (a human or GitHub got there first)."""
    current = issues.issue(ctx.svc.github, ctx.token, ctx.repo, a.number)
    if current.get("state") == "closed":
        return {"note": "already closed"}
    if a.payload.get("main_ci_recovery"):
        from atc.flows import main_ci

        if not main_ci.recovered(ctx, current, a.payload["main_ci_recovery"]):
            raise _Skip("the original CI run has not recovered or the report changed")
    if a.payload.get("comment"):
        _comment(ctx, dataclasses.replace(a, payload={"body": a.payload["comment"]}))
    issues.close_issue(
        ctx.svc.github,
        ctx.token,
        ctx.repo,
        a.number,
        reason=str(a.payload.get("reason") or "completed"),
    )
    return {"note": "closed"}


def _file_issue(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """`report_main_failure`'s filing: skip while an open `autop` issue has the
    same title; otherwise create it and put it on the board (Status/Priority
    set on the item the mutation returned — never read back, spike finding)."""
    p = a.payload
    gh, token = ctx.svc.github, ctx.token
    for item in issues.list_path(
        gh,
        token,
        ctx.repo,
        "state=open&labels=autop",
        "GET /repos/{repo}/issues?labels=autop",
    ):
        if "pull_request" not in item and item.get("title") == p["title"]:
            return {"issue": item.get("number"), "note": "already filed"}
    created = issues.create_issue(
        gh, token, ctx.repo, title=p["title"], body=p["body"], labels=list(p["labels"])
    )
    note = f"filed #{created.get('number')}"
    try:
        meta = board.meta(gh, token, ctx.org, ctx.board_number)
        item = board.add_issue(gh, token, meta["project_id"], str(created["node_id"]))
        if p.get("board_status"):
            board.set_status(gh, token, meta, item, p["board_status"])
        option = meta["priority_options"].get(p.get("board_priority") or "")
        if option and meta.get("priority_field"):
            board.set_single_select(
                gh, token, meta["project_id"], item, meta["priority_field"], option
            )
    except (GitHubError, BoardError, KeyError) as exc:
        note += f"; not put on the board ({exc})"
    return {"issue": created.get("number"), "note": note}


def _policy_hold_review(ctx: _Context, a: store.Action) -> dict[str, Any]:
    """`_post_policy_hold_review` (7001): a REQUEST_CHANGES review as Autop
    Reviewer, recorded as a policy hold so address_review never treats it as
    coder work (D36)."""
    marker = action_marker(a.id)
    with ctx.svc.database().transaction() as conn:
        installation = intake.covering_installation(conn, "reviewer", a.repo_id)
    if installation is None:
        raise _Skip("Autop Reviewer is not installed on this repository")
    reviewer = repo_auth.installation_token(
        ctx.svc, "reviewer", installation, repository_ids=[a.repo_id]
    ).token
    found = None
    if a.reconcile:
        who = f"{ctx.svc.apps['reviewer'].slug}[bot]".lower()
        for item in pulls.reviews(ctx.svc.github, ctx.token, ctx.repo, a.number):
            login = str((item.get("user") or {}).get("login") or "").lower()
            if login == who and marker in str(item.get("body") or ""):
                found = item
    posted = found or pulls.post_review(
        ctx.svc.github,
        reviewer,
        ctx.repo,
        a.number,
        commit_id=str(a.payload["head_sha"]),
        event="REQUEST_CHANGES",
        body=f"{a.payload['body']}\n\n{marker}",
    )
    if a.job_id:
        with ctx.svc.database().transaction() as conn:
            conn.execute(
                """
                INSERT INTO review_posts (workspace_id, job_id, kind, repo_id, pr_number,
                    head_sha, attempt_id, epoch, state, verdict, policy_hold, github_ids)
                VALUES (%s, %s, 'pr_review', %s, %s, %s, gen_random_uuid(), 1, 'posted',
                        'REQUEST_CHANGES', TRUE, %s::jsonb)
                ON CONFLICT (workspace_id, job_id) DO NOTHING
                """,
                (
                    a.workspace_id,
                    a.job_id,
                    a.repo_id,
                    a.number,
                    str(a.payload["head_sha"]),
                    _json([posted.get("id")]),
                ),
            )
    return {"review_id": posted.get("id")}


def _audit_report(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import audit_actions

    return audit_actions.commit_report(ctx, a)


def _audit_file(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import audit_actions

    return audit_actions.file_finding(ctx, a)


def _audit_summary(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import audit_actions

    return audit_actions.file_summary(ctx, a)


def _enqueue(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import followups  # job builders import this module's peers

    # A settled clone may complete another project's audit set (spec 035
    # S2.1): the payload names that project, looked up in this workspace.
    project_id = str(a.payload.get("project_id") or a.project_id)
    origin = None
    if a.job_id:
        with ctx.svc.database().transaction() as conn:
            parent = conn.execute(
                "SELECT packet FROM jobs WHERE workspace_id = %s AND id = %s",
                (a.workspace_id, a.job_id),
            ).fetchone()
        origin = followups.request_origin((parent or {}).get("packet") or {})
    if not a.payload.get("clear_review_wait"):
        job_id = followups.enqueue(
            ctx.svc, a.workspace_id, project_id, a.payload, origin=origin
        )
        return {"job_id": job_id}

    from atc.flows import review_wait

    dependency = a.payload.get("review_wait_dependency")
    generation = a.payload.get("review_wait_generation")
    if type(dependency) is not int or type(generation) is not int:
        raise _Skip("dependency-wait resume has no valid generation")
    if not review_wait.matches_now(
        ctx.svc.database(),
        a.workspace_id,
        project_id,
        ctx.repo,
        a.number,
        dependency,
        generation,
    ):
        raise _Skip("dependency-wait resume was replaced")

    project = WorkspaceStore(ctx.svc.database(), a.workspace_id).project(project_id)
    try:
        job = followups.build(ctx.svc, project, a.payload)
    except Rejected as exc:
        log.info("follow-up %s refused: %s", a.payload.get("kind"), exc)
        if str(exc).startswith("could not enumerate changed files"):
            raise GitHubUnavailable(
                502, "GET dependency-wait review changed files"
            ) from exc
        raise
    with ctx.svc.database().transaction() as conn:
        if not review_wait.matches_in(
            conn,
            a.workspace_id,
            project_id,
            ctx.repo,
            a.number,
            dependency,
            generation,
        ):
            raise _Skip("dependency-wait resume was replaced")
        created = followups.create_in(conn, ctx.svc, project, job, origin=origin)
        if not review_wait.clear_if_matches_in(
            conn,
            a.workspace_id,
            project_id,
            ctx.repo,
            a.number,
            dependency,
            generation,
        ):
            raise _Skip("dependency-wait resume was replaced")
    return {"job_id": created.id}


def _setup_labels(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import setup_actions

    return setup_actions.ensure_labels(ctx, a)


def _setup_pr(ctx: _Context, a: store.Action) -> dict[str, Any]:
    from atc.flows import setup_actions

    return setup_actions.write_pr(ctx, a)


def _comment_ack(ctx: _Context, a: store.Action) -> dict[str, Any]:
    with ctx.svc.database().transaction() as conn:
        if not comment_guard.covered(conn, int(a.repo_id or 0)):
            raise _Skip("not every Autop App covers the repository")
    if not reads.has_write_access(
        ctx.svc.github, ctx.token, ctx.repo, str(a.payload["author"]), strict=True
    ):
        raise _Skip("the comment author has no write access")
    return _reaction(ctx, a)


def _comment_advance(ctx: _Context, a: store.Action) -> dict[str, Any]:
    return comment_recovery.advance(ctx.svc, a)


HANDLERS: dict[str, Callable[[_Context, store.Action], dict[str, Any]]] = {
    "label": _label,
    "unlabel": _unlabel,
    "ready": _ready,
    "status": _status,
    "comment": _comment,
    "retarget": _retarget,
    "escalate": _escalate,
    "reaction": _reaction,
    "unreact": _unreact,
    "reviewers": _reviewers,
    "orphan_task": lambda ctx, a: _orphan_task(ctx, a),
    "retro_file": lambda ctx, a: _retro_file(ctx, a),
    "incident_task": lambda ctx, a: _incident_task(ctx, a),
    "comment_once": _comment_once,
    store.COMMENT_ACK: _comment_ack,
    "comment_advance": _comment_advance,
    "deploy_gate_comment": _deploy_gate_comment,
    "release_status": _release_status,
    "review_abort": _review_abort,
    "close_issue": _close_issue,
    "file_issue": _file_issue,
    "policy_hold_review": _policy_hold_review,
    "merge_consider": lambda ctx, a: _merge_consider(ctx, a),
    "epic_automerge": lambda ctx, a: _epic_automerge(ctx, a),
    "card": _card,
    "board_item": _board_item,
    "board_add": _board_add,
    "link_issue_pr": pr_linkage.ensure,
    "enqueue": _enqueue,
    "audit_report": _audit_report,
    "audit_file": _audit_file,
    "audit_summary": _audit_summary,
    "setup_labels": _setup_labels,
    "setup_pr": _setup_pr,
    ci_rerun.ACTION: ci_rerun.rerun,
    autop_blocker_task.ACTION: autop_blocker_task.file,
    human_followup_task.ACTION: human_followup_task.file,
    epic_finding_task.ACTION: epic_finding_task.file,
    human_followup_task.UNFILED: human_followup_task.unfiled,
    human_followup_gate.ACTION: human_followup_gate.release,
    **AUTHORING,
}


def _failure_hand_off(action: store.Action):
    return (
        ci_rerun.hand_off(action)
        or human_followup_task.hand_off(action)
        or epic_finding_task.hand_off(action)
    )


def _exhausted_hand_off(action: store.Action):
    return human_followup_task.hand_off(action) or epic_finding_task.hand_off(action)


def execute(svc: Services, action: store.Action) -> str:
    """Run one claimed action and record its outcome; returns the state."""
    db = svc.database()
    if action.kind in SOLO_NO_EFFECT and svc.settings.profile == "solo":
        store.finish(db, action, "done", result={"note": "no local effect"})
        return "done"
    handler = HANDLERS.get(action.kind)
    # New-work publications that fail for good hand off their owning target.
    gave_up = _failure_hand_off(action)
    isolated = action.kind in ISOLATED
    if handler is None:
        store.finish(db, action, "failed", error=f"unknown action kind {action.kind!r}")
        return "failed"
    try:
        if action.kind == "status" and (sha := str(action.payload.get("sha") or "")):
            oid = review_context.commit_oid(sha)
            if not oid or oid != sha:
                raise _Skip("status sha is not a commit id")
        ctx = _Context(svc, action)
        result = _reconcile_comment_once(ctx, action)
        if result is None:
            comment_recovery.guard_action(svc, action)
            hold_issue = action.payload.get("hold_issue")
            if hold_issue:
                implement_holds.guard(
                    svc.github, ctx.token_for_repo, ctx.repo, hold_issue
                )
            result = handler(ctx, action)
    except (_Skip, pr_linkage.Refused) as exc:
        if action.kind == "comment_advance":
            if isinstance(exc, _Skip):
                result = comment_recovery.refuse_advance(svc, action, str(exc))
                store.finish(db, action, "done", result=result)
                return "done"
            store.defer(db, action, str(exc), 300)
            return "pending"
        if action.kind in {human_followup_task.ACTION, epic_finding_task.ACTION}:
            # Fail closed with the epic hand-off, under the claim's fence,
            # also when `_Context` refuses (repo gone, App uninstalled).
            store.finish(db, action, "failed", error=str(exc), then=gave_up)
            return "failed"
        gate = bool(action.payload.get("gate_group"))
        store.finish(db, action, "skipped", error=str(exc), gate_group=gate)
        return "skipped"
    except _Defer as exc:
        store.defer(db, action, str(exc), exc.seconds)
        return "pending"
    except implement_holds.Held as exc:
        # Spec 005 US2: fail closed whatever the kind, so the rest of the
        # publication group is skipped and the cause stays on the row. An
        # unknown read retries first, within the outbox's attempt bound.
        if not exc.confirmed and action.attempts < store.MAX_ATTEMPTS:
            store.finish(
                db, action, "pending", error=str(exc), retry_in=30 * action.attempts
            )
            return "pending"
        # The hand-off commits with the permanent failure, under its fence.
        hand_off = implement_holds.hand_off(action, exc)
        store.finish(db, action, "failed", error=str(exc), then=hand_off)
        return "failed"
    except pr_linkage.Unproven as exc:
        # Spec 007: dependent readiness waits (bounded); never best effort.
        store.finish(
            db, action, "failed", error=str(exc), retry_in=30 * action.attempts
        )
        return "pending" if action.attempts < store.MAX_ATTEMPTS else "failed"
    except GitHubRefused as exc:
        store.finish(
            db, action, "failed", error=str(exc), then=gave_up, isolated=isolated
        )
        return "failed"
    except GitHubUnavailable as exc:
        if action.kind == "comment_advance":
            store.defer(db, action, str(exc), 30)
            return "pending"
        store.finish(
            db,
            action,
            "pending",
            error=str(exc),
            retry_in=30 * action.attempts,
            then=gave_up,
            isolated=isolated,
        )
        return "pending"
    except (GitHubError, BoardError, Rejected) as exc:
        repairing_board = action.kind == "board_add" and bool(
            action.result.get("board_repair")
        )
        if (
            action.kind in BEST_EFFORT
            and not action.payload.get("orphan")
            and not repairing_board
        ):
            # Cosmetic by contract in the core: never disturbs the job. An
            # orphan's finalisation holds the merge, so a refusal fails it
            # into its bounded re-arm budget instead (constitution IV).
            store.finish(db, action, "done", result={"note": f"best effort: {exc}"})
            return "done"
        # A lapsed claim hands nothing off: the row may be another's now.
        then = None if isinstance(exc, Rejected) else gave_up
        if (action.kind in RETRYABLE or repairing_board) and not isinstance(
            exc, Rejected
        ):
            signal_now = isinstance(exc, epic_finding_task.Unsweepable)
            early_hand_off = (
                epic_finding_task.hand_off(action, exhausted=False)
                if signal_now and action.attempts < store.MAX_ATTEMPTS
                else then
            )
            store.finish(
                db,
                action,
                "failed",
                error=str(exc),
                retry_in=30 * action.attempts,
                then=early_hand_off,
                hand_off_while_pending=signal_now,
            )
            return "pending" if action.attempts < store.MAX_ATTEMPTS else "failed"
        store.finish(db, action, "failed", error=str(exc), then=then, isolated=isolated)
        return "failed"
    except StateStoreError:
        raise
    except Exception as exc:  # noqa: BLE001 — a malformed row must not loop
        log.warning(
            "plane action %s (%s) crashed: %s",
            action.id,
            action.kind,
            type(exc).__name__,
        )
        store.finish(
            db,
            action,
            "failed",
            error=f"internal error ({type(exc).__name__})",
            then=gave_up,
            isolated=isolated,
        )
        return "failed"
    store.finish(db, action, "done", result=result)
    return "done"


def run_due(svc: Services, limit: int = 20, max_rounds: int = 50) -> int:
    """Claim and execute due actions until none is runnable; returns how many
    ran. Rows of one group become runnable one after another, so each round
    re-claims; `max_rounds` bounds one call (the loop picks up the rest)."""
    ran = 0
    for _ in range(max_rounds * limit):
        try:
            batch = store.claim_due(svc.database(), 1, exhausted=_exhausted_hand_off)
        except StateStoreError as exc:
            log.warning("plane actions skipped: %s", type(exc).__name__)
            return ran
        if not batch:
            return ran
        for action in batch:
            try:
                execute(svc, action)
            except StateStoreError as exc:
                log.warning("plane action %s not recorded: %s", action.id, exc)
            ran += 1
    return ran
