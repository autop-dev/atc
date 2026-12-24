"""Building `pr_review` and `pre_review` jobs: the plane's half before dispatch.

Ported from dispatcher.py @48839d0 `pr_review` (16843) up to the reviewer
invocation — the label/hold gates, the round cap, the changed-file manifest,
continuity and the previous Reviewer-App verdict, the incremental range, and
the `_anchor` blocks (`_pr_spec_block` 15508, the trusted pre-review comment,
`_with_prior_blockers`) — and `pre_review` (14933) up to the reviewer call
(hold labels, the second-model route rule `config.pre_review_route`, "already
pre-reviewed this head", the branch and the spec anchor).

Everything is read with the ATC App's installation token. The runner gets the
result in the packet (D36) and reads only the PR text and diff itself, with a
read-only per-job token. What the plane cannot yet decide deterministically is
refused with a reason instead of guessed: the wrong-base policy hold, the
round-cap escalation and the pre-review attempt cap are phase-4 intake actions.

Routes come from the project's resolved routing (`atc.routing`): pr_review is
opt-in (no runtime named → no review job), pre_review is refused when it
resolves to implement's runtime and model.
"""

from __future__ import annotations

import re
import uuid
from json import JSONDecodeError
from typing import Any

from atc import projectconfig, protocol, routing
from atc.db import Rejected
from atc.flows import (
    arbitration,
    epic_routing,
    implement,
    implementation_hold,
    mergepolicy,
    read_repos,
    review_range,
    review_rounds,
    rubric,
)
from atc.flows import review_context as rc
from atc.github import pulls, queries, repo_auth
from atc.github.client import GitHubError
from atc.projectconfig import ProjectConfig
from atc.services import Services
from atc.store import intake
from atc.store.records import JobRecord, Project

# The core's AUTOPILOT_PR_REVIEW_MAX_DIFF_BYTES / _MAX_INVOCATIONS defaults.
DEFAULT_LIMITS = {"max_diff_bytes": 200_000, "max_invocations": 8}
# 2026-10-19: an epic release PR (head `epic/…`) carries every child of the
# epic, each already reviewed on its own PR; spec 052's release (32 stories)
# needed 20 invocations against the story-sized 8 and could not be approved
# (Constitution IV: incomplete coverage is no approval). The release budget
# is a multiple of the story budget; the per-file plan is unchanged.
RELEASE_INVOCATION_FACTOR = 3


def review_limits(pull: dict[str, Any]) -> dict[str, int]:
    """`DEFAULT_LIMITS`, with the release invocation budget for an epic head."""
    limits = dict(DEFAULT_LIMITS)
    head = str((pull.get("head") or {}).get("ref") or "")
    if head.startswith("epic/"):
        limits["max_invocations"] = (
            DEFAULT_LIMITS["max_invocations"] * RELEASE_INVOCATION_FACTOR
        )
    return limits


_REQ_RE = re.compile(r"\b(?:FR|SC)-\d{3}\b")


def bots(svc: Services) -> dict[str, str]:
    """The Apps' bot logins: authorship is how trusted context is recognised."""
    return {
        name: f"{svc.apps[name].slug}[bot]" for name in ("atc", "coder", "reviewer")
    }


def extract_requirements(spec_md: str) -> str:
    return "\n".join(
        line for line in (spec_md or "").splitlines() if _REQ_RE.search(line)
    )


# ── shared reads ─────────────────────────────────────────────────────────────


class Reads:
    """The GitHub reads of one job build, all as the ATC App on the org."""

    def __init__(self, svc: Services, project: Project, repo_id: int):
        if repo_id not in {*project.repo_ids, project.control_repo_id}:
            raise Rejected("repo_id must be one of the project's repositories")
        if project.status != "active":
            raise Rejected("the project is paused")
        self.svc = svc
        self.project = project
        self.repo_id = repo_id
        self.installation_id = implement._atc_installation(svc, project.account_id)
        with svc.database().transaction() as conn:
            if intake.covering_installation(conn, "reviewer", repo_id) is None:
                raise Rejected("Autop Reviewer is not installed on this repository")
        self.repo = implement._repo_name(svc, repo_id)
        self.control = implement._repo_name(svc, project.control_repo_id)
        self.bots = bots(svc)

    @property
    def token(self) -> str:
        return repo_auth.installation_token(
            self.svc,
            "atc",
            self.installation_id,
            repository_ids=[self.repo_id],
        ).token

    def token_for_repo(self, repo: str) -> str:
        return repo_auth.token_for_repo(self.svc, self.installation_id, repo)

    def pull(self, number: int) -> dict[str, Any]:
        try:
            data = pulls.pull(self.svc.github, self.token, self.repo, number)
        except GitHubError as exc:
            if exc.status == 404:
                raise Rejected(
                    f"#{number} is not a pull request of {self.repo}"
                ) from None
            raise
        if data.get("state") != "open":
            raise Rejected(f"PR #{number} is not open — no verdict")
        head = data.get("head") or {}
        sha = rc.commit_oid(head.get("sha"))
        if not sha:
            raise Rejected(f"PR #{number} head SHA unavailable — no verdict")
        if not str(head.get("ref") or "").strip():
            raise Rejected(f"PR #{number} head branch was deleted — no verdict")
        return data

    def pr_spec(
        self, pull: dict[str, Any], fallback: int | None = None
    ) -> dict[str, Any] | None:
        """The pinned spec, declared inputs included, of the issue the PR
        closes (its first closing reference, the feat/issue-N head as
        fallback, as `spec_block` anchors; `fallback` when it closes none)
        for a follow-up job (C39). Unlike the anchor, a spec error refuses
        the job (`implement.followup_spec`)."""
        issues = rc.closing_refs(
            str(pull.get("body") or ""),
            str((pull.get("head") or {}).get("ref") or ""),
            self.repo,
        )
        return implement.followup_spec(
            self.svc,
            self.installation_id,
            self.control,
            self.repo,
            issues[0] if issues else fallback,
            control_repo_id=self.project.control_repo_id,
            token=self.token,
        )

    def spec_block(
        self,
        pull: dict[str, Any],
        *,
        resolved_spec: dict[str, Any] | None = None,
    ) -> str:
        """The reviewer's anchor (the core's `_pr_spec_block`): the pinned
        story from the issue the PR closes, or that issue's acceptance
        criteria. Best-effort, as in the core: an anchor failure degrades to
        an unanchored review, never a failed job. The spec is read only from
        the project's control repo (the implement guard)."""
        try:
            pr_body = str(pull.get("body") or "")
            head_ref = str((pull.get("head") or {}).get("ref") or "")
            issues = rc.closing_refs(pr_body, head_ref, self.repo)
            if not issues:
                return ""
            issue = queries.issue(
                self.svc.apps,
                self.svc.github,
                self.installation_id,
                self.repo,
                issues[0],
                token=self.token,
            )
            body = str((issue or {}).get("body") or "")
            compliance = rubric.compliance_table(pr_body)
            spec = resolved_spec
            if spec is None:
                spec, _error = implement.resolve_spec(
                    self.svc,
                    self.installation_id,
                    self.control,
                    body,
                    control_repo_id=self.project.control_repo_id,
                )
            if spec is None:
                acceptance = rubric.legacy_acceptance(body)
                if not acceptance:
                    return ""
                return rubric.spec_block(
                    ref_line="",
                    story="",
                    requirements="",
                    constitution="",
                    compliance=compliance,
                    legacy_acceptance=acceptance,
                    max_bytes=rc.SPEC_BLOCK_MAX_BYTES,
                )
            files = spec["files"]
            return rubric.spec_block(
                ref_line=spec["ref_line"],
                story=spec["story_text"],
                requirements=extract_requirements(files.get("spec.md", "")),
                constitution=files.get("constitution.md", ""),
                compliance=compliance,
                max_bytes=rc.SPEC_BLOCK_MAX_BYTES,
            )
        except (GitHubError, Rejected):
            return ""


def _classify(config: ProjectConfig, repo: str, pull: dict[str, Any]) -> str:
    """The core's `classify_pr` under this repo's dev/prod branch roles."""
    roles = config.branches_for(repo)
    head = pull.get("head") or {}
    head_repo = str((head.get("repo") or {}).get("full_name") or "")
    fork = head_repo.lower() != repo.lower()
    return rc.classify_pr(
        roles,
        str((pull.get("base") or {}).get("ref") or ""),
        str(head.get("ref") or ""),
        fork,
    )


# ── pr_review ────────────────────────────────────────────────────────────────


def build_pr_review_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    *,
    forced: bool = False,
    operator_note: str = "",
    priority: str = "P1",
    arbitration_head: str = "",
    terminal_rearm: bool = False,
    round_cap_previous_head: str = "",
    round_cap_expected_head: str = "",
) -> JobRecord:
    reads = Reads(svc, project, repo_id)
    config = projectconfig.for_project(project)
    route = routing.flow_route(config, "pr_review")
    pull = reads.pull(number)
    sha = rc.commit_oid((pull.get("head") or {}).get("sha")).lower()
    if arbitration_head and sha != arbitration_head.lower():
        # Spec 045 FR-013: the operator note is a ruling on that head only;
        # the new head's own review starts afresh.
        raise Rejected("PR head moved past the disputed head")
    pr_class = _classify(config, reads.repo, pull)
    if pr_class == "wrong_base":
        raise Rejected(
            "wrong-base PRs get a deterministic policy hold, not a review "
            "(an intake action, phase 4)"
        )
    labels = pulls.labels_of(pull)
    if not forced and not rc.has_reactive_label(labels):
        raise Rejected("PR not labeled autop/interactive — no verdict")
    held = sorted(
        label
        for label in labels.intersection(rc.HOLD_LABELS)
        if not (terminal_rearm and label == "needs-human")
    )
    if held and not forced:
        raise Rejected(f"on hold ({', '.join(held)}) — verdict withheld")
    if not forced:
        parents = [
            parent for _, parent in epic_routing._parents(reads, reads.repo, pull)
        ]
        if any(parent is not None for parent in parents):
            expected = epic_routing.expected_base(reads, reads.repo, pull)
            actual = str((pull.get("base") or {}).get("ref") or "")
            if actual != expected:
                raise Rejected(f"epic-base: expected `{expected}`, found `{actual}`")
    token = reads.token
    gh = svc.github
    files = pulls.changed_files(gh, token, reads.repo, number)
    if files is None:
        raise Rejected("could not enumerate changed files — no verdict")
    reviews = pulls.reviews(gh, token, reads.repo, number)
    exception = None
    if not forced and not terminal_rearm:
        # An unknown count fails closed for automatic reviews; the escalation
        # that labels needs-human is a phase-4 intake action.
        count = rc.reviewer_review_count(reviews, reads.bots["reviewer"])
        cap = config.limits["reviewer_rounds"]
        if count >= cap and round_cap_previous_head:
            exception = review_rounds.cap_exception(
                database=svc.database(),
                github=gh,
                token=token,
                workspace_id=project.workspace_id,
                project_id=project.id,
                repo=reads.repo,
                number=number,
                reviews=reviews,
                reviewer_bot=reads.bots["reviewer"],
                count=count,
                cap=cap,
                previous_head=round_cap_previous_head,
                expected_head=round_cap_expected_head,
                current_head=sha,
                pull=pull,
            )
        if count >= cap and exception is None:
            raise Rejected(
                f"review rounds exhausted ({count} of {cap}) — "
                "needs a human; ask for a forced re-review"
            )
    comments = pulls.issue_comments(gh, token, reads.repo, number)
    base_sha = rc.commit_oid((pull.get("base") or {}).get("sha"))
    try:
        comparison = (
            pulls.compare(gh, token, reads.repo, base_sha, sha) if base_sha else None
        )
    except (GitHubError, JSONDecodeError):
        comparison = None
    continuity = rc.continuity_from(pull, comparison)
    previous = rc.latest_reviewer_verdict(reviews, reads.bots["reviewer"], continuity)
    incremental = None
    if (
        not forced
        and previous is not None
        and previous.incremental
        and previous.commit
        and previous.commit != sha
    ):
        try:
            delta = pulls.compare(gh, token, reads.repo, previous.commit, sha)
            delta_files = rc.compare_changed_files(delta)
        except (GitHubError, JSONDecodeError):
            delta_files = None
        if delta_files is not None:
            full = review_range.last_full_review_commit(
                reviews, reads.bots["reviewer"], continuity
            )
            if full:
                try:
                    since_full = (
                        delta
                        if full == previous.commit
                        else pulls.compare(gh, token, reads.repo, full, sha)
                    )
                except (GitHubError, JSONDecodeError):
                    since_full = None
                if since_full is not None and not review_range.requires_full(
                    since_full,
                    mergepolicy.restricted_paths_for(config.automerge, reads.repo),
                    config.review_skip_files,
                ):
                    incremental = {"start": previous.commit, "files": delta_files}
    try:
        # Protocol 32 (control C90): the reviewer gets the pinned files, not
        # only the anchor's excerpt. Best-effort, as the anchor is: a spec
        # error leaves the excerpt (or nothing) and never refuses a review.
        spec = reads.pr_spec(pull)
    except (GitHubError, Rejected):
        spec = None
    anchors = [reads.spec_block(pull, resolved_spec=spec)]
    anchors.append(
        rc.pre_review_anchor(
            rc.latest_pre_review_comment(comments, reads.bots["reviewer"])
        )
    )
    gate = config.approval_gate_for(reads.repo)
    if previous is not None:
        anchors.append(
            rc.prior_blockers_block(
                previous.findings,
                rc.latest_coder_status_table(comments, reads.bots["coder"]),
                gate,
            )
        )
    packet = {
        "pr": {
            "number": number,
            "head_sha": sha,
            "branch": str((pull.get("head") or {}).get("ref") or ""),
            "base": str((pull.get("base") or {}).get("ref") or ""),
        },
        "pr_class": pr_class,
        "forced": forced,
        "operator_note": operator_note,
        "files": files,
        "incremental": incremental,
        "anchors": [a for a in anchors if a],
        "skip_files": list(config.review_skip_files),
        "limits": review_limits(pull),
        "route": route,
        "prompt_append": config.prompt_append("pr_review"),
        # Plane-owned: composed into the posted review, never by the runner.
        "continuity": rc.continuity_wire(continuity),
        "approval_gate": gate,
    }
    if exception == review_rounds.LAST_FIX:
        # Plane-only: settlement must enforce the boundary without another push.
        packet["review_round_exception"] = exception
    if spec:
        # Not gated (`protocol.REVIEW_SPEC`): an older runner ignores it and
        # reviews from the anchor.
        packet["spec"] = spec
    if gate != "blocking":
        # A runner below 14 would approve past a gated finding (spec 018).
        packet["min_protocol"] = protocol.APPROVAL_GATE
    read_repos.add(
        packet,
        svc,
        project,
        config,
        reads.repo,
        packet["pr"]["base"],
        reads.token_for_repo,
    )
    key = f"pr_review:{repo_id}#{number}@{sha}"
    if forced:
        key += f":forced:{uuid.uuid4()}"
    elif terminal_rearm:
        key += f":terminal-rearm:{uuid.uuid4()}"
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=key,
        project_id=project.id,
        kind="pr_review",
        target=f"{reads.repo}#{number}",
        priority=priority,
        state="queued",
        packet=packet,
        repo_id=repo_id,
        runtime=route["full"].get("provider"),
        # Computing a verdict mutates nothing; the plane posts it on complete.
        mutating=False,
    )


# ── pre_review ───────────────────────────────────────────────────────────────


def _timeout_handoff_state(
    svc: Services, project: Project, reads: Reads, number: int, pull: dict
) -> str:
    """eef7e7b (#482): a pre-review re-checks a timeout-draft hand-off at
    entry — a sweep may have queued it just before the hand-off landed. ""
    when this draft has no record; else `held` / `released` / `unknown`,
    read live (the PR already read here, then its issue)."""
    from atc.flows import timeout_handoff

    with svc.database().transaction() as conn:
        records = timeout_handoff.load(conn, project.workspace_id, project.id)
    handoff = timeout_handoff.for_pr(records, reads.repo, number)
    if handoff is None:
        return ""
    return timeout_handoff.live_state(
        svc.github, reads.token, reads.repo, handoff, pull=pull
    )


OPERATOR_NOTE_MAX = 4000
MAINTAINER_HEADING = (
    "MAINTAINER NOTE (a write-access maintainer's ruling on this draft): "
    "treat it as authoritative on the spec interpretation it addresses; "
    "still review everything else on its merits."
)


def _with_operator_note(
    append: str, note: str, *, heading: str = MAINTAINER_HEADING
) -> str:
    """C48: the draft's gate is `pre_review`, whose reviewer never read PR
    comments, so a maintainer's ruling rides the reviewer's existing
    `prompt_append` (no wire change), bounded and delimited."""
    note = note.strip()[:OPERATOR_NOTE_MAX]
    if not note:
        return append
    block = heading + "\n" + note
    return f"{append}\n\n{block}".strip()


def build_pre_review_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    *,
    issue: int | None = None,
    priority: str = "P1",
    operator_note: str = "",
    vouched: bool = False,
) -> JobRecord:
    reads = Reads(svc, project, repo_id)
    config = projectconfig.for_project(project)
    route = routing.flow_route(config, "pre_review")
    fix_route = routing.flow_route(config, "implement")
    pull = reads.pull(number)
    if pull.get("draft") is not True:
        raise Rejected(f"PR #{number} is no longer a draft")
    held = sorted(pulls.labels_of(pull).intersection(rc.HOLD_LABELS))
    if vouched:
        # A write-access reviewer mention on a capped draft (C48): the same
        # delivery removes `needs-human`, so that hold alone does not refuse.
        held = [h for h in held if h != "needs-human"]
    if held:
        raise Rejected(f"automation hold ({', '.join(held)})")
    head = pull.get("head") or {}
    if (
        str((head.get("repo") or {}).get("full_name") or "").lower()
        != reads.repo.lower()
    ):
        raise Rejected("the PR head lives in a fork the coder cannot push to")
    sha = rc.commit_oid(head.get("sha")).lower()
    comments = pulls.issue_comments(svc.github, reads.token, reads.repo, number)
    if rc.pre_review_already_done(comments, reads.bots["reviewer"], sha):
        raise Rejected("already pre-reviewed this head")
    # Core 307aa9d: the runner splits the draft's diff at these whole-file
    # boundaries under the runtime-safe cap. None (an unreadable listing)
    # fails the review and keeps the draft unready (C15).
    handoff_state = _timeout_handoff_state(svc, project, reads, number, pull)
    linked = (
        [int(issue)]
        if issue
        else rc.closing_refs(
            str(pull.get("body") or ""),
            "",
            reads.repo,
        )
    )
    for worked_issue in linked:
        if handoff_state in {"held", "unknown"}:
            # The existing timeout gate records a skipped job and its reason.
            break
        held = implementation_hold.check(
            svc.github, reads.token_for_repo, reads.repo, worked_issue
        )
        if held:
            raise Rejected(held)
    files = pulls.changed_files(svc.github, reads.token, reads.repo, number)
    spec = reads.pr_spec(pull, fallback=int(issue) if issue else None)
    anchors = [a for a in (reads.spec_block(pull, resolved_spec=spec),) if a]
    from atc.flows import gates

    with svc.database().transaction() as conn:
        declined = gates.pre_review_declined_head(
            conn, project.workspace_id, project.id, reads.repo, number
        )
        # Spec 045 FR-014: a ruling given on this head binds its next review.
        rulings = arbitration.rulings_at(
            conn, project.workspace_id, project.id, reads.repo, number, sha
        )
        blockers, previous_head = gates.pre_review_prior_blockers(
            conn, project.workspace_id, project.id, reads.repo, number
        )
    if declined and declined == sha:
        decline = rc.pre_review_decline_block(comments, reads.bots["coder"])
        if decline:
            anchors.append(decline)
    if rulings:
        anchors.append(rc.arbitration_block(rulings))
    scope = rc.pre_review_scope_block(blockers, previous_head, sha)
    if scope:
        anchors.append(scope)
    packet = {
        "pr": {
            "number": number,
            "head_sha": sha,
            "branch": str(head.get("ref") or ""),
            "base": str((pull.get("base") or {}).get("ref") or ""),
        },
        "issue": issue,
        "anchors": anchors,
        "files": files,
        "skip_files": list(config.review_skip_files),
        "limits": review_limits(pull),
        "route": route,
        "fix_route": fix_route,
        "prompt_append": _with_operator_note(
            config.prompt_append("pre_review"), operator_note
        ),
        "fix_prompt_append": rc.with_upheld_rulings(
            config.prompt_append("implement"), rulings
        ),
        "conventions": implement.CONVENTIONS,
        "bots": {"coder": reads.bots["coder"]},
        "node_id": str(pull.get("node_id") or ""),
    }
    upheld = sorted(fp for fp, r in rulings.items() if r.get("ruling") == "UPHOLD")
    if upheld:
        # FR-016: the upheld findings the repair is given, by their evidence
        # keys (`pr_jobs._with_upheld`): a review that repeats one's bounded
        # text need not re-fingerprint to it.
        packet["arbitration_head"] = sha
        packet["arbitration_upheld"] = upheld
    if handoff_state:
        # Plane-only: the gate (`gates._pre_review`, in the creating
        # transaction) skips the job unless this read released the hand-off.
        packet["timeout_handoff"] = handoff_state
    # C39: the draft's repair runs against the pinned spec of the issue the
    # PR closes, at its current pin (the issue named only when it closes
    # none). Resolved even under a held hand-off: the gate's skip reads the
    # record again, and a job it lets through must not run without its spec.
    implement.ship_spec(packet, spec)
    read_repos.add(
        packet,
        svc,
        project,
        config,
        reads.repo,
        packet["pr"]["base"],
        reads.token_for_repo,
    )
    packet["min_protocol"] = max(
        packet.get("min_protocol", 0), protocol.PRE_REVIEW_BUILTIN
    )
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=f"pre_review:{repo_id}#{number}@{sha}",
        project_id=project.id,
        kind="pre_review",
        target=f"{reads.repo}#{number}",
        priority=priority,
        state="queued",
        packet=packet,
        repo_id=repo_id,
        runtime=route["full"].get("provider"),
        # The repair run pushes to the PR branch.
        mutating=True,
    )
