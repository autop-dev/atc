"""Webhook intake: Autop ATC deliveries → the job kinds the core enqueued.

Ported from app.py @48839d0 `_dispatch` (1283-1616) and its helpers, per
tenant and project instead of per `/hooks/<project>`:

* a delivery concerns every *active* project (any workspace) whose repos or
  control repo include the delivery's repository, in an organisation still
  linked as owned (D23) — two tenants owning one org each get their own
  jobs; a paused project gets none (D23: ownership loss, or the tenant's
  pause);
* per project, the handler runs the core's gates in order and produces a
  `Work` — jobs to create (through the phase-3 builders and the attempt-cap
  gates) and plane actions to plan — doing its GitHub reads *outside* any
  transaction;
* two card moves the core left to GitHub's built-in Projects workflows are
  planned here (F033-3): `issues` `closed` moves the issue's card to Done
  from Todo, In Progress, Ready for Review or Blocked, and `reopened` moves a
  Done card back to Todo; both are `card` actions whose `from` guard skips any
  other column, and a missing card is a recorded note;
* one transaction then claims the delivery id (FR-004: a concurrent duplicate
  blocks and loses) and applies every project's work, so a crash before
  commit leaves neither and GitHub's redelivery is processed normally.

This module holds the dispatcher, `issues`, `issue_comment` on issues,
`workflow_run` and the tenancy-upkeep events; `push` (C32: the Coder heads
the ownership ledger records) is `intake_push`; the PR-side handlers
(`issue_comment` on PRs, reviews, review comments, `pull_request`, the
pr_review CI gate) are `intake_pr` and `intake_review`. What the core did
with in-memory locks and deferral queues is the store's idempotency keys and
the claim path here.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import re
from collections.abc import Callable
from typing import Any

from atc import projectconfig
from atc.db import Conflict, Rejected
from atc.flows import autop_blocker, comment_intake, followups, issue_mention, prepare
from atc.flows.outcomes import MARKER, MAX_QUESTION_RESUMES
from atc.github import reads as github_reads
from atc.github import repo_auth
from atc.github.client import GitHubError, GitHubUnavailable
from atc.services import Services
from atc.store import WorkspaceStore, counters, coverage, intake
from atc.store import actions as outbox
from atc.store.records import JobRecord, Project

log = logging.getLogger("atc.intake")

QUESTION_LABEL = "blocked-on-question"
AUTOP_LABEL = "autop"
PRIORITY_LABELS = ("P0", "P1", "P2", "P3")
EPIC_LABEL = "epic"
REACTIVE_LABELS = ("autop", "interactive")
HOLD_LABELS = ("needs-human",)
WORKING_COLUMNS = ("Todo", "In Progress", "Ready for Review", "Blocked")
MENTION_TRIGGER_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
OK_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
WORK_EVENTS = frozenset(
    {
        "issues",
        "issue_comment",
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
        "push",
        "workflow_run",
    }
)


def lacks_write(w: Work, login: str, assoc: str) -> str | None:
    """None when `login` may command Autop on `w.repo`; else who was refused,
    for the caller's "… — needs write standing on the repo" note.

    The payload's `author_association` is only a cheap pre-filter: MEMBER and
    COLLABORATOR include read-only and triage users. The repository's live
    permission (admin | maintain | write) decides, as the unified `@autop`
    guard does (spec 074). An unreadable permission refuses: a comment from
    someone who cannot push must never start work that pushes."""
    if assoc not in MENTION_TRIGGER_ASSOCIATIONS:
        return assoc or "unknown"
    try:
        allowed = github_reads.has_write_access(
            w.svc.github, w.token, w.repo, login, strict=True
        )
    except GitHubError:
        return f"{assoc} (permission unreadable)"
    return None if allowed else f"{assoc} without write access"


def labels_of(payload_item: dict[str, Any]) -> list[str]:
    return [
        str(label.get("name"))
        for label in payload_item.get("labels") or []
        if isinstance(label, dict) and label.get("name")
    ]


def reactive(labels) -> bool:
    return any(name in REACTIVE_LABELS for name in labels)


def priority_of(labels) -> str:
    return next((p for p in PRIORITY_LABELS if p in labels), "P?")


# ── one project's share of a delivery ────────────────────────────────────────


class Work:
    """The jobs and plane actions one delivery implies for one project. The
    GitHub reads happen while this is built; `apply` only writes."""

    def __init__(self, svc: Services, project: Project, repo_id: int, repo: str):
        self.svc = svc
        self.project = project
        self.repo_id = repo_id
        self.repo = repo
        self.config = projectconfig.for_project(project)
        self.bots = {
            name: f"{svc.apps[name].slug}[bot]" for name in ("atc", "coder", "reviewer")
        }
        self.jobs: list[tuple[JobRecord, Callable[[Any, JobRecord], None] | None]] = []
        self.plans: list[tuple[str, list[outbox.Planned], str | None]] = []
        self.ops: list[Callable[[Any], None]] = []
        self.notes: list[str] = []

    @property
    def installation_id(self) -> int:
        with self.svc.database().transaction() as conn:
            inst = intake.live_installation(conn, "atc", self.project.account_id)
        if inst is None or inst.status != "active":
            raise Rejected("Autop ATC is not installed on the organisation")
        return inst.installation_id

    @property
    def token(self) -> str:
        return repo_auth.installation_token(self.svc, "atc", self.installation_id).token

    def note(self, text: str) -> None:
        self.notes.append(text)

    def job(
        self,
        spec: dict[str, Any],
        *,
        after: Callable[[Any, JobRecord], None] | None = None,
        on_refusal: Callable[[str], None] | None = None,
    ) -> bool:
        """Build a job now (its reads and gates); False with a note when a
        builder refused."""
        try:
            record = followups.build(
                self.svc, self.project, {"repo_id": self.repo_id, **spec}
            )
        except Rejected as exc:
            self.note(f"{spec['kind']} refused: {exc}")
            if on_refusal is not None:
                on_refusal(str(exc))
            return False
        self.jobs.append((record, after))
        self.note(f"queued {record.kind} {record.target}")
        return True

    def stopped(self, record: JobRecord, planned: list[outbox.Planned]) -> None:
        """A job recorded terminal at intake with its hand-off actions (the
        core's `jobs.start` + `jobs.finish` pair around an escalation)."""
        self.jobs.append((record, None))
        self.plans.append((f"job:{record.id}", planned, record.id))
        self.note(f"{record.kind} {record.target}: {record.note}")

    def act(self, group: str, planned: list[outbox.Planned]) -> None:
        self.plans.append((group, planned, None))

    def apply(self, conn: Any) -> None:
        ws, pid = self.project.workspace_id, self.project.id
        for op in self.ops:
            op(conn)
        for record, after in self.jobs:
            created = followups.create_in(conn, self.svc, self.project, record)
            if after is not None:
                after(conn, created)
        for group, planned, job_id in self.plans:
            outbox.plan(conn, ws, pid, group, planned, job_id=job_id)


def planned(
    action: str, dedup: str, repo_id: int, number: int, /, **payload: Any
) -> outbox.Planned:
    return outbox.Planned(
        kind=action, dedup=dedup, repo_id=repo_id, number=number, payload=payload
    )


def escalation(
    delivery: str,
    repo_id: int,
    number: int,
    *,
    entity: str,
    policy_id: str,
    reason: str,
    designated_reviewer: bool = False,
) -> outbox.Planned:
    return planned(
        "escalate",
        f"escalate:{entity}:{repo_id}#{number}:{policy_id}:{delivery}",
        repo_id,
        number,
        entity=entity,
        policy_id=policy_id,
        reason=reason,
        designated_reviewer=designated_reviewer,
    )


# ── dispatch ─────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class Delivery:
    svc: Services
    delivery: str
    event: str
    action: str | None
    payload: dict[str, Any]
    recovered_at: dt.datetime | None = None


def projects_for_repo(svc: Services, repo_id: int) -> list[Project]:
    """Active projects (any workspace) that include the repository, whose
    organisation is still linked as owned."""
    with svc.database().transaction() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT p.workspace_id, p.id FROM projects p
            JOIN workspace_orgs o ON o.workspace_id = p.workspace_id
             AND o.account_id = p.account_id AND o.role = 'admin'
            LEFT JOIN project_repos pr ON pr.workspace_id = p.workspace_id
             AND pr.project_id = p.id AND pr.repo_id = %s
            WHERE p.status = 'active'
              AND (p.control_repo_id = %s OR pr.repo_id IS NOT NULL)
            ORDER BY p.workspace_id, p.id
            """,
            (repo_id, repo_id),
        ).fetchall()
    return [
        WorkspaceStore(svc.database(), str(r["workspace_id"])).project(str(r["id"]))
        for r in rows
    ]


def handle(
    svc: Services,
    delivery: str,
    event: str,
    action: str | None,
    payload: dict,
    *,
    recovered_at: dt.datetime | None = None,
) -> str:
    """Map one verified, not-yet-seen ATC delivery to work. Returns the
    delivery outcome recorded for it."""
    from atc.flows import intake_pr, intake_push

    handlers: dict[str, Callable[[Work, Delivery], None]] = {
        "issues": issues_event,
        "issue_comment": issue_comment_event,
        "workflow_run": workflow_run_event,
        "pull_request": intake_pr.pull_request_event,
        "pull_request_review": intake_pr.review_event,
        "pull_request_review_comment": intake_pr.review_comment_event,
        "push": intake_push.push_event,
    }
    repository = payload.get("repository") or {}
    repo_id = repository.get("id")
    d = Delivery(svc, delivery, event, action, payload, recovered_at)
    works: list[Work] = []
    if isinstance(repo_id, int):
        projects = projects_for_repo(svc, repo_id)
        invocation = comment_intake.active_invocation(d)
        ambiguous = invocation is not None and len(projects) > 1
        # A unified request never fans out. The stable first project owns only
        # the public refusal; it is not selected as the request's project. An
        # approval still reaches each project's independent automerge policy.
        approved_review = (
            ambiguous
            and event == "pull_request_review"
            and action == "submitted"
            and str((payload.get("review") or {}).get("state") or "").lower()
            == "approved"
        )
        selected = (
            projects if approved_review else projects[:1] if ambiguous else projects
        )
        for project in selected:
            work = Work(svc, project, repo_id, str(repository.get("full_name") or ""))
            if ambiguous:
                if not works:
                    comment_intake.refuse_ambiguous_project(work, d, invocation)
                if approved_review:
                    pull = payload.get("pull_request") or {}
                    intake_pr.target_automerge(
                        w=work, d=d, number=int(pull.get("number") or 0)
                    )
            else:
                try:
                    if recovered_at is not None and not _refresh_recovered(work, d):
                        work.note(f"superseded recovered {event} {action}")
                        works.append(work)
                        continue
                    handlers[event](work, d)
                except Rejected as exc:
                    work.note(f"refused: {exc}")
                except GitHubUnavailable:
                    raise  # 502: the whole delivery can be redelivered
                except GitHubError as exc:
                    # One project's unreadable context must not lose the others'.
                    work.jobs.clear()
                    work.plans.clear()
                    work.ops.clear()
                    work.note(f"GitHub read failed ({exc.status}); nothing queued")
            works.append(work)
    with svc.database().transaction() as conn:
        if not intake.record_delivery(conn, "atc", delivery, event, action, "applied"):
            return "duplicate"
        for work in works:
            work.apply(conn)
        notes = "; ".join(n for w in works for n in w.notes) or (
            "no project" if not works else "ignored"
        )
        intake.set_delivery_outcome(conn, "atc", delivery, notes[:500])
    return "applied" if works else "no project"


def _refresh_recovered(w: Work, d: Delivery) -> bool:
    """Re-read mutable issue/PR state before applying an older replay.

    Comment/review evidence and pushes are immutable or append-only in their
    handlers. Issue and PR actions can move cards or release state, so only an
    action still true in GitHub's current representation is applied.
    """
    if d.event == "issues":
        from atc.github import queries

        old = d.payload.get("issue") or {}
        current = queries.issue(
            w.svc.apps,
            w.svc.github,
            w.installation_id,
            w.repo,
            int(old.get("number") or 0),
            token=w.token,
        )
        if current is None:
            return False
        labels = set(labels_of(current))
        changed = str((d.payload.get("label") or {}).get("name") or "")
        if d.action == "closed" and current.get("state") != "closed":
            return False
        if d.action in {"opened", "reopened"} and current.get("state") != "open":
            return False
        if d.action == "labeled" and changed not in labels:
            return False
        if d.action == "unlabeled" and changed in labels:
            return False
        d.payload["issue"] = current
    elif d.event == "pull_request":
        from atc.github import pulls

        old = d.payload.get("pull_request") or {}
        current = pulls.pull(w.svc.github, w.token, w.repo, int(old.get("number") or 0))
        labels = set(labels_of(current))
        changed = str((d.payload.get("label") or {}).get("name") or "")
        if d.action == "labeled" and changed not in labels:
            return False
        if d.action == "unlabeled" and changed in labels:
            return False
        if d.action == "closed" and current.get("state") != "closed":
            return False
        if d.action in {"opened", "reopened"} and current.get("state") != "open":
            return False
        if d.action == "ready_for_review" and current.get("draft"):
            return False
        if d.action == "converted_to_draft" and not current.get("draft"):
            return False
        d.payload["pull_request"] = current
    return True


def human_task_epic(w: Work, number: int) -> str | None:
    """app.py `_human_task_epic` (core 5484f86, #433): the ref of the issue's
    root epic when that epic carries `human-task`, else None. The label on an
    epic covers every sub-issue: a person owns the whole arc, so no webhook
    may start work, resume a question, or answer a comment on any of them.
    No parent or a failed lookup keeps today's behaviour (fail open, as the
    core); the sweep applies the same rule from its snapshot. Called after
    every cheaper payload gate, so the parent walk runs only when it matters."""
    from atc.github import reads

    root = reads.root_epic(w.svc.github, w.token, w.repo, number)
    if root and "human-task" in root["labels"]:
        return str(root["ref"])
    return None


# ── issues ───────────────────────────────────────────────────────────────────


def issues_event(w: Work, d: Delivery) -> None:
    issue = d.payload.get("issue") or {}
    number = int(issue.get("number") or 0)
    labels = labels_of(issue)
    if d.action == "unlabeled":
        if (d.payload.get("label") or {}).get("name") == "needs-human":
            resolve_escalations(w, f"issue:{w.repo}#{number}")
            release_freeform_block(w, d, issue)
            resume_epic_finalize(w, d, issue)
            return
        question_resume(w, d, issue)
        return
    if d.action in {"opened", "labeled"}:
        # Spec 033 US7: an `autop` issue arriving goes on the board as Todo
        # whatever else this delivery does (epics and held issues included).
        added = (d.payload.get("label") or {}).get("name")
        adds_autop = (d.action == "opened" and AUTOP_LABEL in labels) or (
            d.action == "labeled" and added == AUTOP_LABEL
        )
        add = (
            [
                planned(
                    "board_add",
                    # Per project: two projects of one workspace may
                    # cover the repository, each with its board.
                    f"board-add:{d.delivery}:{w.project.id}:{w.repo_id}#{number}",
                    w.repo_id,
                    number,
                    priority=priority_of(labels),
                )
            ]
            if adds_autop
            else []
        )
        if QUESTION_LABEL in labels:
            # The implement run in flight ends paused on its own; the label
            # removal is the resume signal.
            w.note(f"issue {w.repo}#{number} labeled {QUESTION_LABEL}")
            return _plan_add(w, d, add)
        priority = priority_of(labels)
        if priority != "P0":
            w.note(
                f"issue {w.repo}#{number} priority {priority} — the sweep will "
                "pick it up"
            )
            return _plan_add(w, d, add)
        if EPIC_LABEL in labels:
            w.note(f"Epic {w.repo}#{number} is not implementable")
            return _plan_add(w, d, add)
        # Autop gates (D52): only a P0 arriving — the issue opened, or the P0
        # label itself added — by a person, on an open issue without a hold.
        # The core re-requested on any label event and relied on its locks;
        # here the plane's own `needs-human` would otherwise restart the run
        # its hand-off just stopped.
        sender = str((d.payload.get("sender") or {}).get("login") or "")
        if d.action == "labeled" and added != "P0":
            w.note(f"issue {w.repo}#{number} labeled {added} — not a new P0")
            return _plan_add(w, d, add)
        if sender.endswith("[bot]"):
            w.note("bot sender")
            return _plan_add(w, d, add)
        if issue.get("state") != "open":
            w.note(f"issue #{number} is closed")
            return _plan_add(w, d, add)
        held = [x for x in ("needs-human", "human-task") if x in labels]
        if held:
            w.note(f"issue #{number} labeled {held[0]}")
            return _plan_add(w, d, add)
        try:
            epic = human_task_epic(w, number)
            # Spec 023 US6: a pending post-release follow-up waits for its
            # exact-merge gate; the add still goes on the board.
            waits = bool(epic) or _followup_pending(w, number)
            # P0: implement now, claiming the Todo card the sweep would claim
            # — after the add in the same group, so the claim finds the card
            # (the add's own item when the board listing still lags it).
            started = not waits and w.job(
                {
                    "kind": "implement",
                    "number": number,
                    "priority": "P0",
                    "direct": True,
                }
            )
        except GitHubUnavailable:
            raise
        except GitHubError as exc:
            # As `handle`: nothing of the P0 start is queued — but the add
            # needs none of these reads and still goes on the board (FR-024).
            w.jobs.clear()
            w.plans.clear()
            w.ops.clear()
            w.note(f"GitHub read failed ({exc.status}); no P0 start queued")
            return _plan_add(w, d, add)
        if epic:
            w.note(f"issue {w.repo}#{number} belongs to human-task epic {epic}")
            return _plan_add(w, d, add)
        if not started:
            return _plan_add(w, d, add)
        claim = planned(
            "card",
            # Per project, as the add: each claims its own board's card.
            f"claim:{d.delivery}:{w.project.id}:{w.repo_id}#{number}",
            w.repo_id,
            number,
            to="In Progress",
            **{"from": ["Todo"]},
        )
        return _plan_add(w, d, [*add, claim])
    if d.action == "closed":
        autop_blocker.resume(
            w.svc,
            w.project,
            w.token,
            w.repo,
            number,
            str(issue.get("body") or ""),
            ops=w.ops,
        )
        # F033-3: Done from any working column; a card already Done (the
        # sweep's `close_and_done`) is skipped by the `from` guard.
        plan_issue_card(w, d, number, "done", "Done", WORKING_COLUMNS)
        try:
            maybe_finalize_epic(w, number)
        except GitHubUnavailable:
            raise  # 502: the whole delivery is redelivered
        except GitHubError as exc:
            # A failed finalize read must not drop the card move; the sweep
            # re-checks the epic each poll.
            w.note(f"epic finalize check failed ({exc.status}); the sweep re-checks")
        return
    if d.action == "reopened":
        # F033-3: only a Done card returns to Todo; any other column is a
        # person's or the plane's current decision.
        plan_issue_card(w, d, number, "reopen", "Todo", ("Done",))
        w.note(f"issue {w.repo}#{number} reopened — a Done card returns to Todo")
        return
    w.note(f"issues {d.action} ignored")


def plan_issue_card(
    w: Work, d: Delivery, number: int, step: str, to: str, allowed: tuple[str, ...]
) -> None:
    """One `card` move of the delivery's issue, in its transaction and keyed
    by the delivery, the project and the issue (a redelivery plans nothing;
    two projects of a workspace sharing the repository each move their own
    board's card)."""
    dedup = f"{step}:{d.delivery}:{w.project.id}:{w.repo_id}#{number}"
    move = planned("card", dedup, w.repo_id, number, to=to, **{"from": list(allowed)})
    w.act(f"intake:{d.delivery}", [move])


def _plan_add(w: Work, d: Delivery, group: list[outbox.Planned]) -> None:
    """The delivery's board add (and, on the P0 path, the claim after it) as
    one ordered group; nothing when the delivery adds nothing."""
    if not group:
        return
    w.act(f"intake:{d.delivery}", group)
    if group[0].kind == "board_add":
        w.note(f"board add planned for {w.repo}#{group[0].number}")


def resolve_escalations(w: Work, scope: str) -> None:
    """A human removed `needs-human`: this project's open hand-offs for the
    target are resolved (the console's list shows what is still open)."""
    from atc.flows import provider_auth

    ws, pid = w.project.workspace_id, w.project.id

    def resolve(conn: Any) -> None:
        conn.execute(
            "UPDATE escalations SET status = 'resolved', resolved_at = "
            "CURRENT_TIMESTAMP WHERE workspace_id = %s AND project_id = %s "
            "AND scope = %s AND status = 'open'",
            (ws, pid, scope),
        )
        provider_auth.release(conn, ws, pid, scope)  # spec 029 FR-018

    w.ops.append(resolve)
    w.note(f"needs-human removed from {scope}")


def resume_epic_finalize(w: Work, d: Delivery, issue: dict[str, Any]) -> None:
    """A person with write access removing `needs-human` from an epic vouches
    for a fresh bounded finalize sequence: reset every finalize counter of the
    epic in the delivery's transaction, as `_resume_pre_review` does for a
    draft. The next sweep then builds the finalize again."""
    from atc.flows import epic, epic_findings
    from atc.github import reads

    if EPIC_LABEL not in labels_of(issue) or issue.get("state") != "open":
        return
    sender = str((d.payload.get("sender") or {}).get("login") or "")
    if sender.lower().endswith("[bot]"):
        return
    if not reads.has_write_access(w.svc.github, w.token, w.repo, sender):
        w.note("could not verify write standing for the epic finalize resume")
        return
    ws, pid, repo, number = (
        w.project.workspace_id,
        w.project.id,
        w.repo,
        issue["number"],
    )
    w.ops.append(
        lambda conn: epic.reset_finalize_counters(conn, ws, pid, repo, int(number))
    )
    ref = f"{repo}#{number}"
    w.ops.append(lambda conn: epic_findings.clear_unfiled(conn, ws, pid, ref))
    w.note(f"{repo}#{number}: epic finalize attempts reset by {sender}")


def release_freeform_block(w: Work, d: Delivery, issue: dict[str, Any]) -> None:
    """A person removing `needs-human` from a Blocked card with no structured
    blocker resolved it: move the card to Todo. Without this the sweep's
    freeform-blocker rule (`boardrules.rule_unblock`) re-labels the card on
    its next pass and the removal never sticks. A card with structured
    blockers stays Blocked — the sweep releases it when they close. Any
    failed read keeps the card where it is (fail closed); the `from` guard
    makes the move a no-op unless the card is still Blocked."""
    from atc.flows.boardrules import parse_blockers

    number = int(issue.get("number") or 0)
    sender = str((d.payload.get("sender") or {}).get("login") or "")
    if sender.endswith("[bot]") or issue.get("state") != "open":
        return
    if parse_blockers(str(issue.get("body") or ""), w.repo):
        return
    if _followup_pending(w, number):
        return
    try:
        native = w.svc.github.paginate_list(
            f"/repos/{w.repo}/issues/{number}/dependencies/blocked_by",
            bearer=w.token,
            what="GET /repos/{repo}/issues/{n}/dependencies/blocked_by",
        )
    except (GitHubError, GitHubUnavailable, Rejected) as exc:
        w.note(f"{w.repo}#{number}: blocker read failed ({type(exc).__name__})")
        return
    if native:
        return
    w.act(
        f"intake:{d.delivery}",
        [
            planned(
                "card",
                f"unblock:{d.delivery}:{w.repo_id}#{number}",
                w.repo_id,
                number,
                to="Todo",
                **{"from": ["Blocked"]},
            )
        ],
    )
    w.note(f"{w.repo}#{number}: freeform block released to Todo")


def _followup_pending(w: Work, number: int) -> bool:
    """A pending post-release follow-up (spec 023 US6): only its exact-merge
    gate releases it, whatever a person did to its labels or body."""
    from atc.flows import human_followup_gate

    with w.svc.database().transaction() as conn:
        if not human_followup_gate.holds(
            conn, w.project.workspace_id, w.project.id, f"{w.repo}#{number}"
        ):
            return False
    w.note(f"{w.repo}#{number} is a pending post-release follow-up")
    return True


def question_resume(w: Work, d: Delivery, issue: dict[str, Any]) -> None:
    """app.py `_dispatch_question_resume` (811): a human removing the question
    label resumes the implement run, at most `MAX_QUESTION_RESUMES` times."""
    number = int(issue.get("number") or 0)
    labels = labels_of(issue)
    if (d.payload.get("label") or {}).get("name") != QUESTION_LABEL:
        w.note("different label removed")
        return
    sender = str((d.payload.get("sender") or {}).get("login") or "")
    if sender.endswith("[bot]"):
        w.note("bot sender")
        return
    if issue.get("state") != "open":
        w.note(f"issue #{number} is closed")
        return
    priority = priority_of(labels)
    if priority == "P?":
        w.note(f"issue #{number} has no priority label")
        return
    if EPIC_LABEL in labels:
        w.note(f"Epic {w.repo}#{number} is not implementable")
        return
    for hold in ("needs-human", "human-task"):
        if hold in labels:
            w.note(f"issue #{number} labeled {hold}")
            return
    if _followup_pending(w, number):
        return
    if epic := human_task_epic(w, number):
        w.note(f"issue {w.repo}#{number} belongs to human-task epic {epic}")
        return
    key = f"question:{w.repo}#{number}"
    ws, pid = w.project.workspace_id, w.project.id
    with w.svc.database().transaction() as conn:
        used = counters.get(conn, ws, pid, key)
    if used >= MAX_QUESTION_RESUMES:
        w.act(
            f"intake:{d.delivery}",
            [
                escalation(
                    d.delivery,
                    w.repo_id,
                    number,
                    entity="issue",
                    policy_id="question-resume-cap",
                    reason="The ask-on-issue question/resume loop reached its cap of "
                    f"{MAX_QUESTION_RESUMES} resumes. Review the issue's answers and "
                    "set a clear human-owned direction before resuming work.",
                )
            ],
        )
        w.note(f"question resume cap for {w.repo}#{number}")
        return

    def charge(conn: Any, created: JobRecord) -> None:
        # Charged unless the resume folded into a run already in flight.
        if created.state == "queued" and created.id in {r.id for r, _ in w.jobs}:
            counters.bump(conn, ws, pid, key)

    if w.job(
        {"kind": "implement", "number": number, "priority": priority},
        after=charge,
    ):
        w.act(
            f"intake:{d.delivery}",
            [
                planned(
                    "card",
                    f"resume-claim:{d.delivery}:{w.repo_id}#{number}",
                    w.repo_id,
                    number,
                    to="In Progress",
                    **{"from": ["Todo", "Blocked"]},
                )
            ],
        )


def maybe_finalize_epic(w: Work, number: int) -> None:
    """dispatcher.py `maybe_finalize_epic` (2925): the last closed sub-issue of
    an open epic starts its finalize; every lookup fails closed (the sweep
    re-checks each poll)."""
    from atc.github import reads

    token = w.token
    root = reads.root_epic(w.svc.github, token, w.repo, number)
    if not root or root["state"] != "open":
        w.note("no open parent epic")
        return
    if "human-task" in root["labels"]:
        # 5484f86 (#433): a person owns a human-task epic end to end,
        # including its final epic→main PR — the sweep's rule, which this
        # webhook path must not bypass (the builder refuses it too).
        w.note(f"epic {root['ref']} labeled human-task — not finalizing")
        return
    subs = reads.sub_issues(w.svc.github, token, root["repo"], root["number"])
    if not subs or any(str(s.get("state") or "").lower() != "closed" for s in subs):
        w.note(f"epic {root['ref']} still has open sub-issues")
        return
    with w.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT id FROM github_repos WHERE lower(full_name) = lower(%s)",
            (root["repo"],),
        ).fetchone()
    if row is None:
        w.note(f"epic {root['ref']} is outside the project")
        return
    epic = Work(w.svc, w.project, int(row["id"]), root["repo"])
    if epic.job({"kind": "epic_finalize", "number": root["number"]}):
        w.jobs.extend(epic.jobs)
    w.notes.extend(epic.notes)


# ── issue comments on issues ─────────────────────────────────────────────────


def issue_comment_event(w: Work, d: Delivery) -> None:
    if d.action != "created":
        w.note("issue_comment ignored")
        return
    issue = d.payload.get("issue") or {}
    if "pull_request" in issue:
        from atc.flows import intake_pr

        intake_pr.pr_conversation_comment(w, d)
        return
    comment = d.payload.get("comment") or {}
    number = int(issue.get("number") or 0)
    body = str(comment.get("body") or "")
    login = str((comment.get("user") or {}).get("login") or "")
    labels = labels_of(issue)
    # app.py `_dispatch_issue_comment` (774), gates in the core's order.
    invocation = comment_intake.active_invocation(d)
    if invocation is not None and comment_intake.consume(w, d, invocation):
        pass
    elif login.endswith("[bot]"):
        w.note("bot author")
    elif MARKER in body:
        w.note("Autop's own comment (marker)")
    elif not body.strip():
        w.note("empty body — nothing to address")
    elif issue_mention.intake(w, d, issue, comment):
        # f10f526 (#414, D86): a trusted coder mention precedes the priority,
        # hold and question gates; handle-free comments keep every gate.
        pass
    elif priority_of(labels) == "P?":
        w.note(f"issue #{number} has no priority label — not Autop-managed")
    elif "needs-human" in labels:
        w.note(f"issue #{number} labeled needs-human")
    elif QUESTION_LABEL in labels:
        w.note(f"issue #{number} labeled {QUESTION_LABEL}")
    elif issue.get("state") != "open":
        w.note(f"issue #{number} is closed")
    elif epic := human_task_epic(w, number):
        w.note(f"issue {w.repo}#{number} belongs to human-task epic {epic}")
    elif _followup_pending(w, number):
        pass
    elif refused := lacks_write(w, login, str(comment.get("author_association") or "")):
        # Last, after the cheap gates: the only one that reads GitHub.
        w.note(f"issue comment by {refused} — needs write standing on the repo")
    else:
        w.job(
            {
                "kind": "address_issue_comment",
                "number": number,
                "comment_id": int(comment["id"]),
                "priority": "P2",
            }
        )


# ── workflow runs ────────────────────────────────────────────────────────────


def workflow_run_event(w: Work, d: Delivery) -> None:
    """app.py 1289: a green run releases a CI-gated review (and target
    automerge, `intake_pr`); a red one on a reactive PR is a `ci_fix`; a red
    `push` run on the default branch with no PR is filed as a P1 issue."""
    from atc.flows import intake_pr, intake_review
    from atc.github import reads

    if d.action != "completed":
        w.note("not a completed run")
        return
    run = d.payload.get("workflow_run") or {}
    conclusion = str(run.get("conclusion") or "").upper()
    head_branch = str(run.get("head_branch") or "")
    prs = run.get("pull_requests") or []
    number = None
    if prs and isinstance(prs[0], dict) and prs[0].get("number"):
        number = int(prs[0]["number"])
    elif head_branch:
        number = reads.pr_for_branch(w.svc.github, w.token, w.repo, head_branch)
    if conclusion in OK_CONCLUSIONS:
        if number:
            intake_pr.target_automerge(w, d, number)
            intake_review.ci_ready_pr_review(
                w, d, number, str(run.get("head_sha") or "")
            )
            _end_rerun_sequence(w, d, number, str(run.get("head_sha") or ""))
        else:
            from atc.flows import main_ci

            main_ci.plan_recovery(w, d, run)
            w.note("not a failing run")
        return
    if conclusion != "FAILURE":
        w.note("not a failing run")
        return
    default = str((d.payload.get("repository") or {}).get("default_branch") or "")
    if number is None:
        if head_branch and head_branch == default and run.get("event") == "push":
            report_main_failure(
                w,
                d,
                head_branch,
                str(run.get("name") or ""),
                str(run.get("html_url") or ""),
            )
        else:
            w.note("failure not on a resolvable PR")
        return
    try:
        from atc.github import pulls

        live = pulls.labels_of(pulls.pull(w.svc.github, w.token, w.repo, number))
    except GitHubError:
        w.note(f"PR #{number} labels unreadable")
        return
    if not reactive(live):
        w.note(f"PR #{number} not labeled autop/interactive")
        return
    w.job({"kind": "ci_fix", "number": number, "priority": "P1"})


def _end_rerun_sequence(w: Work, d: Delivery, number: int, head_sha: str) -> None:
    """A green head ends its CI rerun sequence (control spec 020, FR-017):
    only a live sequence pays for the rollup read, and only a complete
    success rollup removes it — the sequence read before the rollup, at the
    position read with it, never one restarted on the same head or advanced
    by a classification since."""
    from atc.flows import ci_rerun
    from atc.github import reads

    key = ci_rerun.key(w.repo, number)
    ws, pid = w.project.workspace_id, w.project.id
    with w.svc.database().transaction() as conn:
        live = counters.get(conn, ws, pid, key)
        seen = str(counters.evidence(conn, ws, pid, key).get("sequence") or "")
    if live > 0 and (
        reads.checks_state(w.svc.github, w.token, w.repo, number, head_sha) == "success"
    ):

        def end(conn: Any) -> None:
            # Only the green head's own sequence, the one read before the
            # rollup: a newer head's, one restarted on this head, or one a
            # classification advanced during the read (its rerun is newer
            # than the green run) stays. The row stays locked from this
            # comparison to the reset, so no settlement lands between them.
            if counters.lock(conn, ws, pid, key) != live:
                return  # already ended, or advanced since the read
            current = counters.evidence(conn, ws, pid, key)
            if current.get("head") not in ("", None, head_sha):
                return
            if str(current.get("sequence") or "") != seen:
                return
            counters.reset(conn, ws, pid, key)
            # The rerun's pending `Autop / ci-fix` status would hold
            # automerge; one success per ended sequence, so a same-head
            # restart's own green posts again.
            status = planned(
                "status",
                f"cirerun-green:{w.repo_id}#{number}:{head_sha}:{seen}",
                w.repo_id,
                number,
                kind="ci_fix",
                state="success",
                description="CI green after a rerun",
                sha=head_sha,
                rerun_fence={"sequence": seen},  # `ci_rerun.status_fence`
            )
            outbox.plan(conn, ws, pid, f"intake:{d.delivery}", [status])

        w.ops.append(end)


def report_main_failure(
    w: Work, d: Delivery, branch: str, workflow: str, run_url: str
) -> None:
    """dispatcher.py `report_main_failure` (11021): one P1 issue per red
    (repo, workflow) while it stays open, put on the project's board as Todo."""
    title = f"{branch} is red: {workflow} failed"
    from atc.flows import main_ci

    body = main_ci.report_body(w.repo, branch, workflow, run_url)
    w.act(
        f"intake:{d.delivery}",
        [
            planned(
                "file_issue",
                f"main-red:{w.repo_id}:{workflow}:{d.delivery}",
                w.repo_id,
                0,
                title=title,
                body=body,
                labels=["P1", "autop"],
                board_status="Todo",
                board_priority="P1",
            )
        ],
    )
    w.note(f"report_main_failure {w.repo}@{branch}")


# ── tenancy upkeep: repository renames/transfers, org renames ────────────────


_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def repository_event(
    svc: Services,
    delivery: str,
    action: str | None,
    payload: dict,
    *,
    recovered_at: dt.datetime | None = None,
) -> str:
    """Keep `github_repos` true to GitHub: a rename or transfer changes the
    name (and, for a transfer, the owning account — a repo that left the org
    no longer passes the coverage and binding checks); archive flags; a
    deletion records the repo absent and reconciles its organisation."""
    repo = payload.get("repository") or {}
    owner = repo.get("owner") or {}
    changes: list[dict] = []
    with svc.database().transaction() as conn:
        if not intake.record_delivery(
            conn, "atc", delivery, "repository", action, "applied"
        ):
            return "duplicate"
        if not isinstance(repo.get("id"), int) or not _REPO_NAME.fullmatch(
            str(repo.get("full_name") or "")
        ):
            intake.set_delivery_outcome(conn, "atc", delivery, "ignored")
            return "ignored"
        if action == "deleted":
            # Match coverage refresh's organisation-before-repository order.
            # The unlocked lookup is only a hint: a transfer may land while
            # we wait for the coverage lock, so revalidate under the row lock.
            owner_row = conn.execute(
                "SELECT account_id FROM github_repos WHERE id = %s", (repo["id"],)
            ).fetchone()
            if owner_row is not None:
                coverage.serialize(conn, int(owner_row["account_id"]))
        known = conn.execute(
            "SELECT account_id, updated_at FROM github_repos WHERE id = %s FOR UPDATE",
            (repo["id"],),
        ).fetchone()
        if known is None:
            intake.set_delivery_outcome(conn, "atc", delivery, "unknown repo")
            return "ignored"
        if action == "deleted" and (
            owner_row is None or known["account_id"] != owner_row["account_id"]
        ):
            raise Conflict("the repository changed organisation during deletion")
        if recovered_at is not None and known["updated_at"] > recovered_at:
            intake.set_delivery_outcome(conn, "atc", delivery, "superseded")
            return "superseded"
        if action in {"renamed", "transferred"} and isinstance(owner.get("id"), int):
            intake.upsert_account(
                conn,
                {
                    "id": owner["id"],
                    "login": owner.get("login"),
                    "type": owner.get("type") or "Organization",
                },
            )
            conn.execute(
                "UPDATE github_repos SET full_name = %s, account_id = %s, "
                "absent_since = NULL, updated_at = clock_timestamp() WHERE id = %s",
                (repo["full_name"], owner["id"], repo["id"]),
            )
        elif action in {"archived", "unarchived"}:
            conn.execute(
                "UPDATE github_repos SET archived = %s, updated_at = clock_timestamp() "
                "WHERE id = %s",
                (action == "archived", repo["id"]),
            )
        elif action == "deleted":
            # A deleted repository is absent (FR-008): covered by nothing, as
            # if a fresh listing omitted it, and the organisation's projects
            # follow in this transaction, under the coverage lock the sweep's
            # refresh writes under too (spec 032 US2).
            conn.execute(
                "UPDATE github_repos SET archived = TRUE, "
                "absent_since = COALESCE(absent_since, clock_timestamp()), "
                "updated_at = clock_timestamp() WHERE id = %s",
                (repo["id"],),
            )
            changes = coverage.reconcile_account(conn, int(known["account_id"]))
    prepare.plan_resumed(svc, changes)
    return "applied"


def installation_target_event(
    svc: Services,
    delivery: str,
    action: str | None,
    payload: dict,
    *,
    recovered_at: dt.datetime | None = None,
) -> str:
    """An organisation renamed: the account's login follows."""
    account = payload.get("account") or {}
    with svc.database().transaction() as conn:
        if not intake.record_delivery(
            conn, "atc", delivery, "installation_target", action, "applied"
        ):
            return "duplicate"
        if (
            action == "renamed"
            and isinstance(account.get("id"), int)
            and account.get("login")
        ):
            if recovered_at is not None:
                current = conn.execute(
                    "SELECT updated_at FROM github_accounts WHERE id = %s FOR UPDATE",
                    (account["id"],),
                ).fetchone()
                if current is not None and current["updated_at"] > recovered_at:
                    intake.set_delivery_outcome(conn, "atc", delivery, "superseded")
                    return "superseded"
            conn.execute(
                "UPDATE github_accounts SET login = %s, updated_at = clock_timestamp() "
                "WHERE id = %s",
                (account["login"], account["id"]),
            )
    return "applied"
