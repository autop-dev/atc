"""Resolve `reconciling` jobs by deterministic GitHub checks (D4, D28).

A mutating job whose lease expired may or may not have changed GitHub. It is
never blindly retried: this module reads GitHub as Autop ATC and decides,
per kind, from the one fact that separates "nothing happened" from
"something happened":

* implement / epic_finalize — is there an open PR from the job's branch? Yes:
  the run published; the job succeeds and the plane's publication actions are
  planned (label, ready, reviewers, card), exactly as a report would have.
  No: requeue (the next runner classifies whatever the branch holds before
  any agent starts, D39 — foreign residue is handed to a human, never
  overwritten).
* ci_fix / conflict_fix / address_review / apply_suggestion / pre_review —
  did the PR head move away from the head the job was built on? No: requeue.
  Yes, through plain pushes by Autop Coder alone (the branch's activity):
  succeeded — the new head is an ordinary new head the sweep or
  `synchronize` picks up. Any other move: ambiguous → needs a human, with a
  `lease-lost-ambiguous` explanation; pre_review additionally publishes the
  draft (never trap a draft).
* address_issue_comment — did the Coder App post its marked reply after the
  job was created? Yes: succeeded. No: requeue.
* issue_mention (D86) — a completion reply since creation: succeeded; the
  issue branch moved or grew a PR since the build: failed with the flow's
  failure notice (never `needs-human`, which would label the issue);
  neither: requeue (`issue_mention.reconcile_decision`).
* authoring_turn — requeue; a turn it ends settles its session
  (`authoring.reconciled`), and `needs_human` holds the session, never a
  GitHub escalation (the turn has no issue or PR).

A requeue past the job's attempt budget is `exhausted`, as for read-only
work. Reads happen outside any transaction; the decision is applied in one
transaction that re-checks the job is still `reconciling`.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from psycopg.types.json import Jsonb

from atc.flows import outcomes as oc
from atc.flows import provider_auth
from atc.github import pulls, reads, repo_auth
from atc.github.client import GitHubError, GitHubUnavailable
from atc.services import Services
from atc.store import counters, intake

log = logging.getLogger("atc.reconcile")

AMBIGUOUS = "lease-lost-ambiguous"


@dataclasses.dataclass
class Decision:
    state: str  # queued | succeeded | needs_human | failed
    note: str
    publish_pr: int | None = None
    escalate: str = ""
    entity: str = "pr"
    publish_draft: bool = False
    notice: str = ""


def _atc_token(svc: Services, workspace_id: str, project_id: str) -> str | None:
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT account_id FROM projects WHERE workspace_id = %s AND id = %s",
            (workspace_id, project_id),
        ).fetchone()
        inst = (
            intake.live_installation(conn, "atc", int(row["account_id"]))
            if row
            else None
        )
    if inst is None or inst.status != "active":
        return None
    return repo_auth.installation_token(svc, "atc", inst.installation_id).token


def decide(svc: Services, job: dict[str, Any], repo: str, token: str) -> Decision:
    kind, packet = job["kind"], dict(job["packet"] or {})
    gh = svc.github
    if kind in {"implement", "epic_finalize"}:
        branch = str(packet.get("branch") or "")
        # A failed read raises (never "no PR"): an unknown effect is no reason
        # to run the work again.
        pr = (
            reads.pr_for_branch(gh, token, repo, branch, strict=True)
            if branch
            else None
        )
        if pr:
            return Decision(
                "succeeded",
                f"reconciled: PR #{pr} is open from {branch}",
                publish_pr=pr,
            )
        return Decision("queued", f"reconciled: no PR from {branch}; requeued")
    if kind in {
        "ci_fix",
        "conflict_fix",
        "address_review",
        "apply_suggestion",
        "pre_review",
    }:
        pr_block = packet.get("pr")
        number = int(
            pr_block.get("number") if isinstance(pr_block, dict) else pr_block or 0
        )
        before = str(
            (pr_block.get("head_sha") if isinstance(pr_block, dict) else "")
            or packet.get("head_sha")
            or ""
        )
        pull_head = pulls.pull(gh, token, repo, number).get("head") or {}
        head = str(pull_head.get("sha") or "")
        if before and head == before:
            return Decision("queued", "reconciled: PR head unchanged; requeued")
        coder = f"{svc.apps['coder'].slug}[bot]"
        branch = str(pull_head.get("ref") or "")
        if (
            before
            and head
            and branch
            and reads.pushed_only_by(
                gh, token, repo, branch, since=before, head=head, actor=coder
            )
        ):
            # Only Autop Coder moved the head, by plain pushes: the run's work
            # is on the branch and the new head is an ordinary new head. The
            # sweep pre-reviews a draft's new head and `synchronize` already
            # re-reviewed a ready PR's, so a `needs-human` hold would only make
            # a person hand the same work straight back (shop-admin#194).
            return Decision(
                "succeeded",
                f"reconciled: Autop Coder pushed {head[:12]}; the new head continues",
            )
        reason = (
            f"Autop lost contact with the runner working on this {kind} after it "
            f"may have pushed (the PR head moved from {before[:12] or 'unknown'} to "
            f"{head[:12] or 'unknown'}). Automation has stopped so the work is not "
            "repeated; inspect the branch, then request a new run if more is needed."
        )
        return Decision(
            "needs_human",
            "lease lost after a push — needs a human",
            escalate=reason,
            publish_draft=kind == "pre_review",
        )
    if kind == "address_issue_comment":
        number = int(packet.get("issue") or 0)
        coder = f"{svc.apps['coder'].slug}[bot]"
        since = job["created_at"].isoformat()
        for comment in gh.paginate_list(
            f"/repos/{repo}/issues/{number}/comments",
            bearer=token,
            what="GET /repos/{repo}/issues/{number}/comments",
        ):
            login = str((comment.get("user") or {}).get("login") or "").lower()
            if (
                login == coder.lower()
                and str(comment.get("body") or "").startswith(oc.MARKER)
                and str(comment.get("created_at") or "") >= since
            ):
                return Decision("succeeded", "reconciled: the reply is on the issue")
        return Decision("queued", "reconciled: no reply yet; requeued")
    if kind == "issue_mention":
        from atc.flows import issue_mention

        state, note, notify = issue_mention.reconcile_decision(svc, job, repo, token)
        return Decision(
            state,
            note,
            entity="issue",
            notice=issue_mention.lease_lost_notice() if notify else "",
        )
    return Decision("queued", "reconciled: requeued")


def resolve(svc: Services, limit: int = 20) -> int:
    """Decide up to `limit` reconciling jobs; returns how many moved on. One
    job's failure never stalls the others: it is logged by type and moved
    behind them."""
    with svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT j.*, r.full_name FROM jobs j JOIN github_repos r ON r.id = j.repo_id "
            "WHERE j.state = 'reconciling' ORDER BY j.updated_at LIMIT %s",
            (limit,),
        ).fetchall()
    moved = 0
    for row in rows:
        job = dict(row)
        try:
            moved += _resolve_one(svc, job)
        except Exception as exc:  # noqa: BLE001 — one job must not stall the rest
            log.warning("reconcile of job %s failed: %s", job["id"], type(exc).__name__)
            with svc.database().transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET updated_at = CURRENT_TIMESTAMP "
                    "WHERE workspace_id = %s AND id = %s AND state = 'reconciling'",
                    (job["workspace_id"], job["id"]),
                )
    return moved


def _resolve_one(svc: Services, job: dict[str, Any]) -> int:
    ws, pid = str(job["workspace_id"]), str(job["project_id"])
    token = _atc_token(svc, ws, pid)
    if token is None:
        return 0  # not installed/owned: wait (the sweep pauses the project)
    try:
        decision = decide(svc, job, job["full_name"], token)
    except GitHubUnavailable:
        return 0
    except GitHubError as exc:
        if job["kind"] == "issue_mention":
            from atc.flows import issue_mention

            # Unknown effect: the flow's failure notice, not a label (D86).
            return _apply(
                svc,
                job,
                Decision(
                    "failed",
                    "reconciliation read failed",
                    entity="issue",
                    notice=issue_mention.lease_lost_notice(),
                ),
            )
        decision = Decision(
            "needs_human",
            "reconciliation read failed",
            escalate=(
                f"Autop could not determine what a {job['kind']} run did before its "
                f"runner went away ({exc}). Automation has stopped; inspect the PR "
                "or issue, then request a new run if needed."
            ),
        )
    return _apply(svc, job, decision)


# A lost lease whose PR head never moved had no effect: the per-head
# pre-review cap must not count it. On atc#68 a closed laptop lid lost three
# leases in a row and the third, charged, claim handed the never-finished
# head to a human as "attempts exhausted on unchanged head" (control C47).
REFUND_EFFECT_FREE = frozenset({"pre_review"})


def _refresh_owned_heads(conn: Any, job: dict[str, Any]) -> None:
    """A requeued implement keeps the packet built before its lost attempt
    ran, so the branch heads that attempt pushed (C32, `pushed_branch_heads`)
    were missing and the next attempt read its own commits as foreign
    (runner#36, control C49). Merge the newest recorded pushes in, first."""
    packet = dict(job["packet"] or {})
    branch = str(packet.get("branch") or "")
    if not branch:
        return
    rows = conn.execute(
        """
        SELECT head_sha FROM pushed_branch_heads
        WHERE workspace_id = %s AND project_id = %s AND repo_id = %s
          AND branch = %s
        ORDER BY pushed_at DESC LIMIT 10
        """,
        (job["workspace_id"], job["project_id"], job["repo_id"], branch),
    ).fetchall()
    pushed = [str(r["head_sha"]) for r in rows]
    if not pushed:
        return
    owned = list(packet.get("owned_branch_heads") or [])
    packet["owned_branch_heads"] = list(dict.fromkeys(pushed + owned))[:20]
    conn.execute(
        "UPDATE jobs SET packet = %s WHERE workspace_id = %s AND id = %s",
        (Jsonb(packet), job["workspace_id"], job["id"]),
    )


def _refund_lost_charge(conn: Any, job: oc.Job) -> None:
    """Undo the claim charge of the job's latest (lost) attempt; the refund
    guard leaves it alone if anything charged the key since."""
    key = oc.charged_key(job)
    if key is None:
        return
    row = conn.execute(
        "SELECT e.detail FROM attempts a JOIN job_events e "
        "ON e.workspace_id = a.workspace_id AND e.attempt_id = a.id "
        "AND e.sequence = 0 "
        "WHERE a.workspace_id = %s AND a.job_id = %s "
        "ORDER BY a.ordinal DESC LIMIT 1",
        (job.workspace_id, job.id),
    ).fetchone()
    charged = ((row or {}).get("detail") or {}).get("charged")
    if isinstance(charged, int):
        counters.refund(conn, job.workspace_id, job.project_id, key, charged)


def _apply(svc: Services, job: dict[str, Any], d: Decision) -> int:
    ws, job_id = str(job["workspace_id"]), str(job["id"])
    with svc.database().transaction() as conn:
        current = conn.execute(
            "SELECT * FROM jobs WHERE workspace_id = %s AND id = %s FOR UPDATE",
            (ws, job_id),
        ).fetchone()
        if current is None or current["state"] != "reconciling":
            return 0
        state = d.state
        if state == "queued":
            used = conn.execute(
                "SELECT count(*) AS n FROM attempts WHERE workspace_id = %s AND job_id = %s",
                (ws, job_id),
            ).fetchone()["n"]
            if used >= current["max_attempts"]:
                state = "exhausted"
        conn.execute(
            "UPDATE jobs SET state = %s, note = %s, updated_at = CURRENT_TIMESTAMP, "
            "finished_at = CASE WHEN %s THEN CURRENT_TIMESTAMP END "
            "WHERE workspace_id = %s AND id = %s",
            (state, d.note[:120], state != "queued", ws, job_id),
        )
        if state == "queued" and job["kind"] == "implement":
            _refresh_owned_heads(conn, current)
        plan = oc.Plan(oc._job(conn, ws, current), "reconcile")
        if state != "queued":
            provider_auth.clear(conn, plan.job)  # spec 029 FR-018: not a fault
        if d.state == "queued" and job["kind"] in REFUND_EFFECT_FREE:
            _refund_lost_charge(conn, plan.job)
        if d.publish_pr is not None and job["kind"] == "implement":
            from atc.flows import outcomes_implement

            outcomes_implement._published(plan, plan.job, d.publish_pr, {})
        elif d.publish_pr is not None:
            plan.add("label", "label", d.publish_pr, labels=["autop"])
            oc.published(plan, plan.job, d.publish_pr)
            oc.single_release(conn, plan.job)
        if d.publish_draft:
            plan.add("label", "label", plan.job.number, labels=["autop"])
            plan.add("ready", "ready", plan.job.number)
        if d.notice:
            # The mention's own failure reply (never a label on the issue).
            plan.add("comment", "lease-lost-notice", body=d.notice)
            comment = int(plan.job.packet.get("comment_id") or 0)
            if comment:
                plan.add(
                    "reaction",
                    "confused",
                    comment_id=comment,
                    comment_kind="issue",
                    content="confused",
                )
        if job["kind"] in ("authoring_turn", "setup_turn"):
            from atc.flows import authoring

            authoring.reconciled(conn, plan.job, state, d.escalate or d.note)
        elif d.escalate:
            entity = "issue" if job["kind"] in oc.ISSUE_KINDS else "pr"
            plan.escalate(entity, AMBIGUOUS, d.escalate, designated_reviewer=True)
        plan.flush(conn)
    log.info("reconciled %s job %s → %s", job["kind"], job_id, state)
    return 1
