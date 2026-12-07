"""One deterministic board sweep of one project, as Autop ATC.

Ported from boardsweep.py @48839d0 `run_sweep` (2255) and `Fx` (2028) with
scheduler.py `sweep` (971) around it: a GraphQL budget check, the snapshot,
the rules in the core's order, the effects, the post-hygiene view, the pick
within the project's free slots, the claim (card → In Progress) and the
dispatch of implement / conflict_fix / epic_finalize / pre_review jobs (an
unchanged `needs_human` implement whose fingerprint still matches is
suppressed and counted instead: `suppression`, core ca2c722 / b24bb7f; a
verified timeout-draft hand-off retries its Blocked move and stays out of
pre-review: `timeout_handoff`, core eef7e7b; a pending exact-SHA credential
recovery is queued for its runner or handed off instead of picked:
`credential_recovery`, core 5885ecf); then
target automerge and the review replay over the project's open PRs
(targetmerge.py `sweep` 673, reviewreplay.py `sweep`); then the due
worktree reaps of the project's repos (`reap`, spec 306 / D94). An open
final epic PR's deploy gate is reconciled before the merge pass
(`deploy_gate`, spec 300 / D94). Open Autop PRs known only by inference get
one durable native-link repair per observed missing pair, and the Ready for
Review backstop re-proves the native link live before it moves a card
(`pr_linkage`, control spec 007). An epic released from other repositories
than its own gets one finalize per target and is closed by the plane once
every release merged; a refused finalize escalates once (`epic_release`,
control spec 012). A filed post-release follow-up stays Blocked until its
exact release PRs all merged (`human_followup_gate`, control spec 023).

What the core kept in process memory is the store here: the "working" set is
the refs of this project's live jobs (an implement job of an epic's
sub-issue covers the whole epic, as the core's epic lock did); free slots are
`scheduler.max_agents` minus the live implement jobs; the report is a
`sweep_runs` row. Board writes are never read back within the sweep (spike
finding): the view is updated from the writes that succeeded, as the core
did, and the next sweep reconciles.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from atc import projectconfig
from atc.db import Rejected
from atc.flows import (
    authoring_filing,
    autop_blocker,
    boardsnap,
    credential_recovery,
    deploy_gate,
    epic,
    epic_findings,
    epic_release,
    epic_release_hold,
    findings_gate,
    followups,
    human_followup_gate,
    human_followup_jobs,
    implement,
    pr_linkage,
    reap,
    release_ready,
    suppression,
    timeout_handoff,
)
from atc.flows import boardrules as rules
from atc.github import board, issues, pulls, reads
from atc.github.client import GitHubError
from atc.services import Services
from atc.store import actions as outbox
from atc.store import counters, intake
from atc.store.records import JobRecord, Project

log = logging.getLogger("atc.sweep")

GRAPHQL_MIN_REMAINING = 1000
PRE_REVIEW_GRACE_MINUTES = 10
MAX_TRACE = 400
LIVE = ("queued", "leased", "reconciling")
EPIC_BASE_REFUSAL_POLICY = "implement-epic-base-refused"


def _split_ref(ref: str) -> tuple[str, int]:
    repo, _, number = ref.rpartition("#")
    return repo, int(number)


class Sweep:
    def __init__(
        self, svc: Services, project: Project, *, now: dt.datetime | None = None
    ):
        self.svc = svc
        self.project = project
        self.config = projectconfig.for_project(project)
        self.now = now or dt.datetime.now(dt.UTC)
        self.id = str(uuid.uuid4())
        self.notes: list[str] = []
        self.report: dict[str, Any] = {
            "blocked": [],
            "unblocked": [],
            "ready_for_review": [],
            "closed": [],
            "dispatched": [],
        }
        with svc.database().transaction() as conn:
            inst = intake.live_installation(conn, "atc", project.account_id)
        if inst is None or inst.status != "active":
            raise Rejected("Autop ATC is not installed on the organisation")
        self.installation_id = inst.installation_id
        self.coder_bot = f"{svc.apps['coder'].slug}[bot]"
        self.reviewer_bot = f"{svc.apps['reviewer'].slug}[bot]"

    @property
    def token(self) -> str:
        return self.svc.apps["atc"].installation_token(self.installation_id).token

    # ── inputs from the store ────────────────────────────────────────────────

    def _live_jobs(self) -> list[dict[str, Any]]:
        with self.svc.database().transaction() as conn:
            rows = conn.execute(
                "SELECT kind, target, packet FROM jobs WHERE workspace_id = %s "
                "AND project_id = %s AND state = ANY(%s)",
                (self.project.workspace_id, self.project.id, list(LIVE)),
            ).fetchall()
        return [dict(r) for r in rows]

    def working(self, cards: list[dict]) -> set[str]:
        """Refs covered by live work; an epic sub-issue's run covers the epic
        and every sibling (the core's whole-epic lock). A live job on one of
        a card's open PRs covers the card too: since draft-first (C15) the
        card stays In Progress while its draft is pre-reviewed in the same
        `feat/issue-N` worktree, and an implement picked beside it was
        abandoned on the busy tree three times in seconds, then escalated
        as needs-human (atc#7, control C25)."""
        covered: set[str] = set()
        epics: set[str] = set()
        live = self._live_jobs()
        pr_jobs: set[str] = set()
        branches: set[tuple[str, str]] = set()
        for j in live:
            if j["kind"] in {"implement", "epic_finalize"}:
                continue
            target = str(j["target"]).lower()
            pr_jobs.add(target)
            # By head branch too: a draft without a native closing link
            # (runner#16) is not among the card's linked PRs.
            packet = j["packet"] or {}
            pr = packet.get("pr")
            branch = packet.get("branch") or (
                pr.get("branch") if isinstance(pr, dict) else None
            )
            if isinstance(branch, str) and branch:
                branches.add((target.split("#")[0], branch))
        for c in cards:
            if (str(c["repo"]).lower(), f"feat/issue-{c['number']}") in branches or any(
                p.get("state") == "OPEN"
                and f"{p.get('repo')}#{p.get('number')}".lower() in pr_jobs
                for p in c.get("prs") or ()
            ):
                covered.add(c["ref"])
        for job in live:
            if job["kind"] not in {"implement", "epic_finalize"}:
                continue
            covered.add(job["target"])
            epic = (job["packet"] or {}).get("epic")
            if epic:
                epics.add(str(epic))
            if job["kind"] == "epic_finalize":
                epics.add(job["target"])
        for c in cards:
            if c["ref"] in epics or c.get("parent") in epics:
                covered.add(c["ref"])
        return covered | epics

    def slots(self) -> int:
        running = sum(1 for j in self._live_jobs() if j["kind"] == "implement")
        return max(0, self.config.max_agents - running)

    # ── the sweep ────────────────────────────────────────────────────────────

    def budget_ok(self) -> bool:
        """`_guard_graphql_budget`: skip below the floor (fail open when the
        quota is unreadable)."""
        try:
            body = self.svc.github.request(
                "GET", "/rate_limit", what="GET /rate_limit", bearer=self.token
            ).json()
            quota = (body.get("resources") or {}).get("graphql") or {}
            remaining = int(quota["remaining"])
        except (GitHubError, KeyError, TypeError, ValueError):
            return True
        if remaining < GRAPHQL_MIN_REMAINING:
            self.notes.append(
                f"rate-limited: {remaining} GraphQL points remaining, below the "
                f"floor {GRAPHQL_MIN_REMAINING}"
            )
            return False
        return True

    def run(self) -> dict[str, Any]:
        if not self.budget_ok():
            return self._finish("skipped")
        # Before the board read: a link step done since holds its item.
        with self.svc.database().transaction() as conn:
            read_at = conn.execute("SELECT CURRENT_TIMESTAMP AS t").fetchone()["t"]
        try:
            snap = boardsnap.fetch(
                self.svc.github,
                self.token,
                self.project.org_login,
                self.project.board_number,
                project_repos=self._project_repos(),
            )
        except boardsnap.SnapshotError as exc:
            self.notes.append(f"deterministic sweep failed: {exc}")
            return self._finish("failed")
        self.meta, cards, rows = snap["meta"], snap["cards"], snap["pr_rows"]
        self.cards = {c["ref"]: c for c in cards}
        self.rows, self.pr_list_complete = rows, snap["pr_list_complete"]
        self.report.update(
            graphql_cost=snap["graphql_cost"],
            graphql_remaining=snap["graphql_remaining"],
        )
        token, gh = self.token, self.svc.github
        resumed = autop_blocker.resume_closed(self.svc, self.project, token)
        if resumed:
            self.notes.append(f"resumed {resumed} Autop-blocker target(s)")
        # Before the pick (core 5885ecf, D78): a pending exact-SHA recovery
        # is queued for its runner or handed off, and either way its issue
        # counts as worked on — never picked for a fresh agent run.
        recovering, notes = credential_recovery.sweep(
            self.svc, self.project, self._recovery_job, self.cards
        )
        self.notes.extend(notes)
        working = self.working(cards) | recovering
        # Spec 023 US6: a pending post-release follow-up leaves Blocked only
        # through its exact-merge gate, never through the ordinary unblock.
        held = human_followup_gate.plan(self, self.cards)
        # Spec 300 / D94: epics with an open final PR are read too, whatever
        # their status, and blocker labels tell a `human-task` apart.
        direct = deploy_gate.direct_candidates(cards, rows)
        gated = (
            [
                (c, c["repo"], number, sha)
                for c, number, sha in deploy_gate.candidates(cards, rows)
            ]
            + deploy_gate.release_candidates(cards, rows)
            + direct
        )
        unread: set[str] = set()
        native = boardsnap.native_blockers(
            gh,
            token,
            cards,
            also={c["ref"] for c, _repo, _pr, _sha in gated},
            failed=unread,
        )
        # A Blocked card that lost its structured blockers to a person is
        # released, not escalated as freeform (atc#10).
        released, timeline_failed = boardsnap.blockers_removed(
            gh,
            token,
            rules.freeform_blocked(
                cards, native=native, working=working, unread=unread, held=held
            ),
        )
        unread |= timeline_failed
        refs = rules.blocker_refs(cards, native).union(
            *(rules.card_blocker_refs(c, native) for c, _repo, _pr, _sha in gated)
        )
        states, human_tasks, ready = boardsnap.ref_details(gh, token, refs)
        blockers = rules.open_blockers(cards, native=native, states=states, ready=ready)
        previous = self._previous_holds()
        with self.svc.database().transaction() as conn:
            handoffs = timeout_handoff.load(
                conn, self.project.workspace_id, self.project.id
            )
        effects = [
            *rules.rule_close_merged(cards),
            *rules.rule_reconcile_closed_cards(cards),
            *timeout_handoff.rule_repairs(cards, handoffs),
            *rules.rule_ready_for_review_backstop(cards),
            *rules.rule_link_repairs(cards, coder_bot=self.coder_bot),
            *rules.rule_reparent(cards),
            *rules.rule_block_todo(cards, blockers=blockers),
            *rules.rule_unblock(
                cards,
                native=native,
                states=states,
                working=working,
                released=released,
                unread=unread,
                held=held,
                ready=ready,
            ),
            *rules.rule_update_stale_prs(cards, rows),
            *rules.rule_finalize_epic(
                cards, blockers=blockers, human_tasks=human_tasks
            ),
            *rules.rule_pre_review_stranded_drafts(
                rows,
                now=self.now,
                grace_minutes=PRE_REVIEW_GRACE_MINUTES,
                coder_bot=self.coder_bot,
                reported_holds=previous,
                timeout_drafts=timeout_handoff.held_draft_refs(cards, handoffs),
                orphaned=rules.orphaned_coder_drafts(
                    rows, cards, coder_bot=self.coder_bot
                ),
            ),
        ]
        self.report["stranded_draft_holds"] = sorted(
            rules.stranded_draft_hold_refs(rows, coder_bot=self.coder_bot)
        )
        if self.pr_list_complete is True:
            # Only a complete open-PR list can prove a draft is gone.
            self._human_drafts(
                rules.stalled_human_drafts(rows, cards, coder_bot=self.coder_bot)
            )
        changed = self._apply(effects)
        self.notes.extend(
            pr_linkage.plan_repairs(
                self.svc.database(), self.project, self.id, effects, self._repo_id
            )
        )
        view = []
        for c in cards:
            if c["card_id"] in changed.get("closed", set()):
                continue
            status = changed.get("status", {}).get(c["card_id"], c["status"])
            view.append({**c, "status": status})
        # A pending follow-up a person dragged to Todo is never picked, nor
        # an authoring item before its links are in the cards and blockers
        # read above (spec 042, constitution IV).
        with self.svc.database().transaction() as conn:
            filing = authoring_filing.unsettled(
                conn, self.project.workspace_id, self.project.id, read_at
            )
        blockers = {
            **{
                c["ref"]: (human_followup_gate.PICK_HOLD,)
                for c in cards
                if c["ref"].lower() in held
            },
            **dict.fromkeys(
                authoring_filing.held(cards, filing), (authoring_filing.PICK_HOLD,)
            ),
            **blockers,
        }
        picks, todo_left, trace = rules.pick_with_trace(
            view, working=working, slots=self.slots(), blockers=blockers
        )
        self.report["todo_left"] = todo_left
        if len(trace) > MAX_TRACE:
            self.notes.append(
                f"decision trace truncated to {MAX_TRACE} of {len(trace)} cards"
            )
        self.report["trace"] = trace[:MAX_TRACE]
        self._dispatch_picks(picks)
        self.report["queue"] = self._waiting(view, trace, working, blockers)
        self._followups(effects)
        human_followup_jobs.retry(self, epic_release._state)
        # Before the merge pass: a gate that turned pending holds this
        # sweep's merge_consider already.
        epic_release_hold.sweep_holds(self, direct)
        release_ready.sweep_labels(self, cards)
        self._deploy_gates(gated, native, states)
        self._findings_gates(gated, states)
        self._merge_and_replay(rows)
        self.report["worktree_reaps"] = self._worktree_reaps()
        with self.svc.database().transaction() as conn:
            self.report["suppressed_implement_repeats"] = (
                suppression.suppressed_repeats(
                    conn, self.project.workspace_id, self.project.id
                )
            )
        return self._finish("succeeded")

    # ── effects (`Fx`) ───────────────────────────────────────────────────────

    def _apply(self, effects: list[tuple]) -> dict[str, Any]:
        gh, token = self.svc.github, self.token
        status: dict[str, str] = {}
        closed: set[str] = set()
        for effect in effects:
            op = effect[0]
            try:
                if op == "ready_backstop":
                    db = self.svc.database()
                    effect = pr_linkage.backstop(db, gh, token, self.project, effect)
                    op = effect[0]
                if op == "note":
                    self.notes.append(effect[1])
                elif op == "close_and_done":
                    repo, number, merged, card_id = effect[1:5]
                    comment = (
                        effect[5]
                        if len(effect) > 5
                        else f"Closing: merged via {merged} (deterministic sweep)"
                    )
                    issues.comment(gh, token, repo, number, comment)
                    issues.close_issue(gh, token, repo, number)
                    board.set_status(gh, token, self.meta, card_id, "Done")
                    closed.add(card_id)
                    self.report["closed"].append(f"{repo}#{number}")
                elif op == "set_status":
                    card_id, target = effect[1], effect[2]
                    if card_id in closed:
                        continue
                    board.set_status(gh, token, self.meta, card_id, target)
                    status[card_id] = target
                    if target == "Ready for Review":
                        self.report["ready_for_review"].append(card_id)
                elif op == "blocked" and effect[1]:
                    self.report["blocked"].append(effect[1])
                    self.notes.append(
                        f"{effect[1]}: moved to Blocked; open blockers: {', '.join(effect[2])}"
                    )
                elif op == "unblocked":
                    self.report["unblocked"].append(effect[1])
                elif op == "reconciled_closed":
                    self.notes.append(f"{effect[1]}: reconciled CLOSED card to Done")
                elif op == "escalate_needs_human":
                    self._escalate(effect[1], effect[2], effect[3])
                elif op == "escalate_orphan_draft":
                    repo, number, refs = effect[1], effect[2], effect[3]
                    self._escalate(
                        repo,
                        number,
                        rules.orphaned_draft_reason(number, refs),
                        rules.ORPHANED_DRAFT_POLICY,
                        entity="pr",
                    )
                    self.notes.append(f"{repo}#{number}: draft for closed {refs}")
                elif op == "reparent":
                    self.notes.append(
                        f"re-parented {effect[1]}"
                        if self._reparent(effect[1])
                        else f"reparent {effect[1]} FAILED"
                    )
            except (GitHubError, board.BoardError) as exc:
                self.notes.append(f"{op} {effect[1:]} FAILED: {exc}")
        return {"status": status, "closed": closed}

    def _escalate(
        self,
        repo: str,
        number: int,
        reason: str,
        policy_id: str = "blocked-card-freeform",
        *,
        entity: str = "issue",
        dedup: str | None = None,
        rearm: tuple[str, ...] = (),
    ) -> None:
        repo_id = self._repo_id(repo)
        if repo_id is None:
            return
        with self.svc.database().transaction() as conn:
            outbox.plan(
                conn,
                self.project.workspace_id,
                self.project.id,
                f"sweep:{repo}#{number}",
                [
                    outbox.Planned(
                        kind="escalate",
                        dedup=dedup or f"sweep:{self.id}:escalate:{repo}#{number}",
                        repo_id=repo_id,
                        number=number,
                        payload={
                            "entity": entity,
                            "policy_id": policy_id,
                            "reason": reason,
                        },
                    )
                ],
                rearm=rearm,
            )

    def escalate_epic(self, repo: str, number: int, policy_id: str, reason: str):
        """Spec 012: a refused epic finalize is a person's problem — one
        marked comment and `needs-human` on the epic (the action skips an
        epic already held; the hold keeps later sweeps from planning it)."""
        self.notes.append(f"{repo}#{number}: {reason} — escalated")
        self._escalate(repo, number, reason, policy_id)

    def _reparent(self, ref: str) -> bool:
        """Move a sub-sub-issue under its top-level epic (nesting is one level)."""
        gh, token = self.svc.github, self.token
        repo, _, num = ref.partition("#")
        try:
            sub_id = issues.issue(gh, token, repo, int(num))["id"]
            cur = gh.request(
                "GET",
                f"/repos/{repo}/issues/{num}/parent",
                what="GET /repos/{repo}/issues/{number}/parent",
                bearer=token,
            ).json()
        except (GitHubError, KeyError):
            return False
        cur_repo = (
            "/".join(str(cur.get("repository_url") or "").rsplit("/", 2)[-2:]) or repo
        )
        top = reads.root_epic(gh, token, cur_repo, int(cur["number"]))
        top_repo, top_n = (
            (top["repo"], top["number"]) if top else (cur_repo, cur["number"])
        )
        if (top_repo, top_n) == (cur_repo, cur["number"]):
            return True
        try:
            gh.request(
                "DELETE",
                f"/repos/{cur_repo}/issues/{cur['number']}/sub_issue",
                what="DELETE /repos/{repo}/issues/{number}/sub_issue",
                bearer=token,
                json={"sub_issue_id": sub_id},
                ok=(200, 204),
            )
            gh.request(
                "POST",
                f"/repos/{top_repo}/issues/{top_n}/sub_issues",
                what="POST /repos/{repo}/issues/{number}/sub_issues",
                bearer=token,
                json={"sub_issue_id": sub_id},
                ok=(200, 201),
            )
        except GitHubError:
            return False
        return True

    # ── dispatch ─────────────────────────────────────────────────────────────

    def _project_repos(self) -> set[str]:
        with self.svc.database().transaction() as conn:
            rows = conn.execute(
                "SELECT full_name FROM github_repos WHERE id = ANY(%s)",
                ([*self.project.repo_ids, self.project.control_repo_id],),
            ).fetchall()
        return {r["full_name"] for r in rows}

    def _repo_id(self, repo: str) -> int | None:
        with self.svc.database().transaction() as conn:
            row = conn.execute(
                "SELECT id FROM github_repos WHERE lower(full_name) = lower(%s)",
                (repo,),
            ).fetchone()
        if row is None or int(row["id"]) not in {
            *self.project.repo_ids,
            self.project.control_repo_id,
        }:
            return None
        return int(row["id"])

    def _job(
        self, spec: dict[str, Any], *, escalate_on: tuple[str, int] | None = None
    ) -> str | None:
        """Build and create one follow-up; an `epic.Escalate` refusal is
        escalated on `escalate_on` (the epic) instead of only noted."""
        record, _refused = self._build_job(spec, escalate_on=escalate_on)
        if record is None:
            return None
        created, _refused = self._create_job(record, spec, escalate_on=escalate_on)
        return created.id if created is not None else None

    def _build_job(
        self, spec: dict[str, Any], *, escalate_on: tuple[str, int] | None = None
    ) -> tuple[JobRecord | None, Rejected | None]:
        try:
            return followups.build(self.svc, self.project, spec), None
        except epic.Escalate as exc:
            if escalate_on is None:
                self.notes.append(f"{spec['kind']} {spec.get('number')} refused: {exc}")
            else:
                reason = str(exc)
                self.escalate_epic(
                    *escalate_on,
                    exc.policy_id,
                    self._epic_base_explanation(reason)
                    if reason.startswith("epic-base:")
                    else reason,
                )
            return None, exc
        except Rejected as exc:
            self.notes.append(f"{spec['kind']} {spec.get('number')} refused: {exc}")
            return None, exc

    def _create_job(
        self,
        record: JobRecord,
        spec: dict[str, Any],
        *,
        escalate_on: tuple[str, int] | None = None,
    ) -> tuple[JobRecord | None, Rejected | None]:
        try:
            created = followups.create(self.svc, self.project, record)
        except epic.Escalate as exc:
            if escalate_on is None:
                self.notes.append(f"{spec['kind']} {spec.get('number')} refused: {exc}")
            else:
                reason = str(exc)
                self.escalate_epic(
                    *escalate_on,
                    exc.policy_id,
                    self._epic_base_explanation(reason)
                    if reason.startswith("epic-base:")
                    else reason,
                )
            return None, exc
        except Rejected as exc:
            self.notes.append(f"{spec['kind']} {spec.get('number')} refused: {exc}")
            return None, exc
        self.report["dispatched"].append(
            {"kind": created.kind, "target": created.target, "state": created.state}
        )
        return created, None

    def _escalate_epic_base_refusal(self, repo: str, number: int, refusal: str) -> None:
        """Make a picked story's human-fixable routing refusal visible once."""
        reason = self._epic_base_explanation(refusal)
        digest = hashlib.sha256(refusal.encode()).hexdigest()[:16]
        self.notes.append(f"{repo}#{number}: {refusal} — escalated")
        self._escalate(
            repo,
            number,
            reason,
            EPIC_BASE_REFUSAL_POLICY,
            dedup=f"sweep:implement-refused:{repo}#{number}:{digest}",
            rearm=("done",),
        )

    @staticmethod
    def _epic_base_explanation(refusal: str) -> str:
        """The exact routing refusal and the action that can resolve it."""
        if refusal == (
            "epic-base: direct story blocks a sibling in another repository"
        ):
            fix = (
                "Remove the cross-repository blocker and hold the sibling without "
                "`autop`, or make the epic an integration epic with `Release order:`."
            )
        elif refusal == "epic-base: direct repository has more than one story":
            fix = (
                "Combine that repository's direct work into one story, or make the "
                "repository an integration repository."
            )
        else:
            fix = (
                "Correct the epic relationship, integration/direct repository "
                "declarations, blockers, or branch state named by the refusal so "
                "this story has one valid route."
            )
        return (
            f"Implement build refused: {refusal}\n\nFix: {fix} Then remove "
            "`needs-human` and leave the story in Todo to retry."
        )

    def _recovery_job(self, record: dict[str, Any]):
        """`credential_recovery`'s builder: the issue's own implement job,
        carrying the exact-SHA instruction for the runner that kept it."""
        return implement.build_job(
            self.svc,
            self.project,
            int(record["repo_id"]),
            int(record["number"]),
            str(record.get("priority") or "P1"),
            base=record.get("base"),
            epic=record.get("epic"),
            recover=record,
        )

    def _human_drafts(self, stalled: dict[str, str]) -> None:
        """Mirror `stalled_human_drafts` into the console's "Needs a human"
        list (C30): an escalation row per PR, opened while the condition
        holds and resolved once the draft is marked ready, merged or closed.
        Plane-only: no comment or label on a person's own PR."""
        ws, pid = self.project.workspace_id, self.project.id
        reason = rules.HUMAN_DRAFT_REASON
        wanted = {f"pr:{pr}": card for pr, card in stalled.items()}
        with self.svc.database().transaction() as conn:
            for target, card in wanted.items():
                number = target.rpartition("#")[2]
                text = (
                    f"Draft PR #{number} for {card} was opened by a person, and "
                    f"{card}'s card is Ready for Review. Autop only pre-reviews "
                    "its own drafts and never reviews or merges a draft: mark "
                    "the PR ready for review, or close it."
                )
                conn.execute(
                    """
                    INSERT INTO escalations (workspace_id, scope, reason, status,
                                             evidence, project_id)
                    VALUES (%s, %s, %s, 'open', %s, %s)
                    ON CONFLICT (workspace_id, scope, reason) DO UPDATE
                    SET evidence = EXCLUDED.evidence, status = 'open',
                        resolved_at = NULL,
                        created_at = CASE WHEN escalations.status = 'open'
                                          THEN escalations.created_at
                                          ELSE CURRENT_TIMESTAMP END
                    """,
                    (ws, target, reason, Jsonb({"reason": text}), pid),
                )
            conn.execute(
                "UPDATE escalations SET status = 'resolved', "
                "resolved_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                "AND project_id = %s AND reason = %s AND status = 'open' "
                "AND NOT (scope = ANY(%s))",
                (ws, pid, reason, list(wanted)),
            )
        self.report["human_draft_holds"] = sorted(stalled)

    def _dispatch_picks(self, picks: list[tuple]) -> None:
        """Persist a picked job before claiming its card In Progress.

        A builder refusal leaves the card in Todo and is written back into the
        pick trace. A failed board claim still leaves the created job runnable,
        preserving the core's fail-open claim behaviour.
        """
        epics: set[str] = set()
        for _op, repo, number, priority, parent, card_id in picks:
            if parent and parent in epics:
                # The core's whole-epic lock: a sibling waits for the run
                # this sweep just dispatched.
                self.notes.append(f"{repo}#{number}: deferred behind epic {parent}")
                self._retrace(f"{repo}#{number}", "deferred", f"epic {parent}")
                continue
            repo_id = self._repo_id(repo)
            if repo_id is None:
                self.notes.append(f"{repo}#{number}: repository is not in the project")
                continue
            if not self._coder_covers(repo, number, repo_id):
                continue  # before the claim: no board write, no epic lock
            if self._suppressed(repo, number):
                continue  # before the claim: no board write, no epic lock
            spec = {
                "kind": "implement",
                "repo_id": repo_id,
                "number": number,
                "priority": priority if priority != "P?" else "P3",
                "epic": parent,
            }
            record, refused = self._build_job(
                spec, escalate_on=_split_ref(parent) if parent else None
            )
            if record is None:
                reason = str(refused or "implement build refused")
                self._retrace(f"{repo}#{number}", "refused", reason)
                if reason.startswith("epic-base:") and not isinstance(
                    refused, epic.Escalate
                ):
                    self._escalate_epic_base_refusal(repo, number, reason)
                continue
            created, refused = self._create_job(
                record, spec, escalate_on=_split_ref(parent) if parent else None
            )
            if created is None:
                reason = str(refused or "implement creation refused")
                self._retrace(f"{repo}#{number}", "refused", reason)
                if reason.startswith("epic-base:") and not isinstance(
                    refused, epic.Escalate
                ):
                    self._escalate_epic_base_refusal(repo, number, reason)
                continue
            if parent:
                epics.add(parent)
            try:
                board.set_status(
                    self.svc.github, self.token, self.meta, card_id, "In Progress"
                )
            except (GitHubError, board.BoardError) as exc:
                self.notes.append(f"claim {repo}#{number} FAILED: {exc}")

    def _coder_covers(self, repo: str, number: int, repo_id: int) -> bool:
        """The core's optional pre-dispatch credential check (f597b8d, #469),
        answered from what the plane already knows: an implement whose repo
        no live Autop Coder installation covers would only be refused its
        token (`LeaseStore.publishing_scope`), so it is not dispatched. The
        card stays where it is; installing the App re-arms the next sweep."""
        with self.svc.database().transaction() as conn:
            if intake.covering_installation(conn, "coder", repo_id) is not None:
                return True
        ref = f"{repo}#{number}"
        self.notes.append(f"{ref}: Autop Coder is not installed on this repository")
        self._retrace(ref, "skipped", "coder_app_uncovered")
        return False

    def _retrace(self, ref: str, decision: str, reason: str) -> None:
        """A picked card the dispatch did not start: its trace row says why
        (the rows are shared with the queue computed after the dispatch)."""
        for entry in self.report.get("trace") or []:
            if entry["ref"] == ref and entry["decision"] == "picked":
                entry.update(decision=decision, reason=reason)

    def _suppressed(self, repo: str, number: int) -> bool:
        """scheduler.py `request_implement`'s `implement_suppression.dispatch_gate`
        (core ca2c722, b24bb7f): an unchanged `needs_human` terminal whose
        fingerprint still matches is skipped and counted, not dispatched.
        The remote branch head is read only for an armed record."""
        ws, pid, ref = self.project.workspace_id, self.project.id, f"{repo}#{number}"
        with self.svc.database().transaction() as conn:
            if not suppression.armed(conn, ws, pid, repo, number):
                return False
        state = suppression.issue_state(
            self.cards.get(ref) or {}, self.rows, self.pr_list_complete
        )
        remote = reads.branch_head(
            self.svc.github, self.token, repo, f"feat/issue-{number}"
        )
        with self.svc.database().transaction() as conn:
            decision = suppression.decide(conn, ws, pid, repo, number, state, remote)
        if decision is None:
            return False
        self.notes.append(f"{ref} → {decision}")
        self.report.setdefault("suppressed", []).append(ref)
        self._retrace(ref, "suppressed", decision)
        return True

    def _waiting(
        self,
        view: list[dict],
        trace: list[dict[str, Any]],
        working: set[str],
        blockers: dict,
    ) -> list[dict[str, Any]]:
        """Every card this sweep would start but did not, in start order —
        core c81652d's `report["queue"]`, persisted with the sweep so the
        queue view never re-reads the board. Beyond the core's deferred rows
        (all of them, not only the free-slot share) it keeps the cards the
        dispatch held back (epic lock, suppression, no Coder App) and the
        epic siblings the whole-epic lock skipped: pickable but for a live
        sibling. Ordered by the pick's own `start_order`."""
        rows = {
            t["ref"]: t
            for t in trace
            if t["decision"] in {"deferred", "suppressed"}
            or (t["decision"], t["reason"]) == ("skipped", "coder_app_uncovered")
        }
        own = {
            j["target"]
            for j in self._live_jobs()
            if j["kind"] in {"implement", "epic_finalize"}
        }
        for c in view:
            if (
                c["ref"] in working
                and c["ref"] not in own
                and c["ref"] not in rows
                and c.get("parent") in working
                and rules.skip_reason(c, set(), blockers) is None
            ):
                rows[c["ref"]] = {
                    "decision": "deferred",
                    "reason": f"epic {c['parent']}",
                }
        waiting = [c for c in view if c["ref"] in rows]
        return [
            {
                "ref": c["ref"],
                "priority": rules.priority_label(c),
                "epic": c.get("parent"),
                "decision": rows[c["ref"]]["decision"],
                "reason": rows[c["ref"]]["reason"],
            }
            for c in rules.start_order(view, waiting, blockers)
        ][:MAX_TRACE]

    def _followups(self, effects: list[tuple]) -> None:
        for effect in effects:
            op = effect[0]
            if op == "epic_release":
                epic_release.release(self, effect)
                continue
            if op not in {"conflict_fix", "epic_finalize", "pre_review"}:
                continue
            repo_id = self._repo_id(effect[1])
            if repo_id is None:
                continue
            if op == "conflict_fix":
                self._job(
                    {"kind": "conflict_fix", "repo_id": repo_id, "number": effect[2]}
                )
            elif op == "epic_finalize" and epic_release.elsewhere(
                self, effect[1], effect[3]
            ):
                # The shared branch name exists in another repository too:
                # a coordinated release, never a lone `Closes #N` here.
                epic_release.release(self, effect)
            elif op == "epic_finalize":
                ref = f"{effect[1]}#{effect[2]}"
                with self.svc.database().transaction() as conn:
                    waiting = epic_findings.unfiled(
                        conn,
                        self.project.workspace_id,
                        self.project.id,
                        ref,
                        effect[1],
                    )
                if waiting is None:
                    self.notes.append(
                        f"{ref}: finalize of `{effect[1]}` waits — "
                        "findings record unreadable"
                    )
                    continue
                if waiting:
                    self.notes.append(
                        f"{ref}: finalize of `{effect[1]}` waits on {waiting} "
                        "finding(s) being filed"
                    )
                    continue
                self._job(
                    {
                        "kind": "epic_finalize",
                        "repo_id": repo_id,
                        "number": effect[2],
                        "branch": effect[3],
                    },
                    escalate_on=(effect[1], effect[2]),
                )
            else:
                self._job(
                    {"kind": "pre_review", "repo_id": repo_id, "number": effect[2]}
                )

    def _deploy_gates(self, gated: list[tuple], native: dict, states: dict) -> None:
        """Spec 300: reconcile each open final epic PR's deploy gate —
        pending while any `Blocked-by:` blocker is open, success once all
        closed, re-posted on a moved head (`deploy_gate.reconcile`; nothing
        is written when nothing changed). An unknown blocker state leaves
        the gate as it is."""
        groups: dict[tuple[str, int], list[tuple]] = {}
        for item in gated:
            groups.setdefault((item[1].lower(), item[2]), []).append(item)
        for claimants in groups.values():
            card, repo, number, head = claimants[0]
            repo_id = self._repo_id(repo)
            if repo_id is None:
                continue
            claimant_refs = [
                deploy_gate.open_refs(claimant, native, states)
                for claimant, _repo, _number, _head in claimants
            ]
            if any(refs is None for refs in claimant_refs):
                self.notes.append(f"{card['ref']}: deploy gate unverifiable — kept")
                continue
            refs = sorted({ref for found in claimant_refs for ref in found or ()})
            with self.svc.database().transaction() as conn:
                planned = deploy_gate.reconcile(
                    conn,
                    self.project.workspace_id,
                    self.project.id,
                    repo_id=repo_id,
                    repo=repo,
                    pr=number,
                    epic=card["number"],
                    refs=refs,
                    head=head,
                )
                if planned:
                    outbox.plan(
                        conn,
                        self.project.workspace_id,
                        self.project.id,
                        f"deploy-gate:{repo_id}#{number}",
                        planned,
                    )
            if planned:
                self.notes.append(
                    f"{repo}#{number}: deploy gate "
                    + ("pending" if refs else "cleared")
                )

    def _findings_gates(self, gated: list[tuple], states: dict) -> None:
        """Spec 060 US3: hold each release PR on findings in its repo."""
        ws, pid = self.project.workspace_id, self.project.id
        epic_refs = {card["ref"] for card, _repo, _number, _head in gated}
        with self.svc.database().transaction() as conn:
            records = {
                ref: counters.evidence(conn, ws, pid, epic_findings.record_key(ref))
                for ref in epic_refs
            }
        missing: set[str] = set()
        for record in records.values():
            entries = record.get("findings")
            if not isinstance(entries, dict):
                continue
            for finding in entries.values():
                if (
                    not isinstance(finding, dict)
                    or type(finding.get("issue")) is not int
                ):
                    continue
                ref = f"{finding.get('repo')}#{finding['issue']}"
                if ref not in states:
                    missing.add(ref)
        live_states = states | boardsnap.ref_states(
            self.svc.github, self.token, missing
        )

        for card, repo, number, head in gated:
            repo_id = self._repo_id(repo)
            if repo_id is None:
                continue
            record = records.get(card["ref"], {})
            if not record:
                continue  # No findings source: the gate is wholly inert.
            current = findings_gate.refs_for(record, repo, live_states)
            if current is None:
                self.notes.append(f"{card['ref']}: findings gate unverifiable — kept")
                continue
            refs, unfiled = current
            with self.svc.database().transaction() as conn:
                planned = findings_gate.reconcile(
                    conn,
                    ws,
                    pid,
                    repo_id=repo_id,
                    repo=repo,
                    pr=number,
                    epic=card["number"],
                    refs=refs,
                    unfiled=unfiled,
                    head=head,
                )
                if planned:
                    outbox.plan(
                        conn,
                        ws,
                        pid,
                        f"findings-gate:{repo_id}#{number}",
                        planned,
                    )
            if planned:
                self.notes.append(
                    f"{repo}#{number}: findings gate "
                    + ("pending" if refs or unfiled else "cleared")
                )

    def _merge_and_replay(self, rows: dict[str, list[dict]]) -> None:
        """targetmerge.sweep: every open reactive PR is considered, whatever
        the automerge policy, so its orphaned Autop statuses are finalised
        (control spec 037, FR-007); the review replay: the latest reviewer
        feedback of an unheld PR that has not been consumed runs as a bot
        round (gated by the retry progress and cap)."""
        with self.svc.database().transaction() as conn:
            for repo, repo_rows in sorted(rows.items()):
                repo_id = self._repo_id(repo)
                if repo_id is None:
                    continue
                for row in repo_rows:
                    p = rules.pr_from_open_row(repo, row)
                    if p is None or not any(
                        x in p["labels"] for x in ("autop", "interactive")
                    ):
                        continue
                    outbox.plan(
                        conn,
                        self.project.workspace_id,
                        self.project.id,
                        f"merge:{repo_id}#{p['number']}",
                        [
                            outbox.Planned(
                                kind="merge_consider",
                                dedup=f"sweep:{self.id}:merge:{repo_id}#{p['number']}",
                                repo_id=repo_id,
                                number=p["number"],
                                payload={},
                            )
                        ],
                    )
        for repo, repo_rows in sorted(rows.items()):
            repo_id = self._repo_id(repo)
            if repo_id is None:
                continue
            for row in repo_rows:
                p = rules.pr_from_open_row(repo, row)
                if (
                    p is None
                    or "autop" not in p["labels"]
                    or "needs-human" in p["labels"]
                ):
                    continue
                self._replay(repo_id, repo, p["number"])

    def _replay(self, repo_id: int, repo: str, number: int) -> None:
        from atc.flows.outcomes import consumed_key
        from atc.store import counters

        try:
            reviews = pulls.reviews(self.svc.github, self.token, repo, number)
        except GitHubError:
            self.notes.append(f"{repo}#{number} → lookup-failed")
            return
        feedback = reads.latest_reviewer_feedback(reviews, self.reviewer_bot)
        if feedback is None:
            return
        with self.svc.database().transaction() as conn:
            if counters.evidence(
                conn,
                self.project.workspace_id,
                self.project.id,
                consumed_key(repo, number, int(feedback["id"])),
            ):
                return
            live = conn.execute(
                "SELECT 1 FROM jobs WHERE workspace_id = %s AND project_id = %s "
                "AND kind = 'address_review' AND target = %s AND state = ANY(%s)",
                (
                    self.project.workspace_id,
                    self.project.id,
                    f"{repo}#{number}",
                    list(LIVE),
                ),
            ).fetchone()
        if live:
            return
        if self._job(
            {
                "kind": "address_review",
                "repo_id": repo_id,
                "number": number,
                "review_id": int(feedback["id"]),
            }
        ):
            self.notes.append(f"{repo}#{number} → replayed")

    def _worktree_reaps(self) -> list[str]:
        """Spec 306 / D94: queue the due `reap_worktrees` jobs of this
        project's repos (`reap.plan`). Best-effort: a failure is a note,
        never a failed sweep."""
        try:
            return reap.plan(
                self.svc, self.project, self.token, list(self.cards.values())
            )
        except Exception as exc:  # noqa: BLE001 — hygiene never fails a sweep
            log.warning("sweep: worktree reap planning failed: %r", exc)
            self.notes.append("worktree reap planning failed")
            return []

    # ── report ───────────────────────────────────────────────────────────────

    def _previous_holds(self) -> set[str]:
        with self.svc.database().transaction() as conn:
            row = conn.execute(
                "SELECT payload FROM sweep_runs WHERE workspace_id = %s AND project_id = %s "
                "AND finished_at IS NOT NULL ORDER BY started_at DESC LIMIT 1",
                (self.project.workspace_id, self.project.id),
            ).fetchone()
        return set(((row or {}).get("payload") or {}).get("stranded_draft_holds") or [])

    def _finish(self, state: str) -> dict[str, Any]:
        self.report.update(state=state, notes="; ".join(self.notes)[:4000])
        with self.svc.database().transaction() as conn:
            conn.execute(
                "INSERT INTO sweep_runs (id, workspace_id, project_id, payload, started_at, "
                "finished_at) VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP)",
                (
                    self.id,
                    self.project.workspace_id,
                    self.project.id,
                    Jsonb(self.report),
                    self.now,
                ),
            )
        return self.report


def run(svc: Services, project: Project) -> dict[str, Any]:
    try:
        return Sweep(svc, project).run()
    except Rejected as exc:
        return {"state": "skipped", "notes": str(exc)}
