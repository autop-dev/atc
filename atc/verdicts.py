"""Revalidate a runner-computed review and post it once (299 D5, FR-025, D36).

Ported from dispatcher.py @48839d0 `pr_review` (16843) from the second label
read ("I2") to the end of the Reviewer-App path — the hold/opt-out re-check,
restricted paths and obligatory human reviewers, the scope line and continuity
envelope, the oversized and partial-coverage remediation (core 307aa9d:
never an approval, coverage revalidated against the job's manifest) and body
splitting, the head re-check before APPROVE, the formal review and its
follow-ups. C15 `pre_review` drafts retain only approval-gated publication
(label, then draft → ready), without public findings or fail-open behavior
(control C12/C15). Legacy protocol-9 implementations still review locally.

Called from the runner protocol's terminal report, before the lease is
released. Order of checks: `VerdictStore.begin` confirms the live lease/epoch,
the project, the repo and the installations, and claims the job's post row;
then GitHub is read (ATC token) and the verdict is validated against the job
(repo, PR, head SHA it was bound to); then it is posted as Autop Reviewer
(reviews, review comments) or as Autop ATC (labels, reviewer requests,
draft → ready), D31. Every post carries a hidden job marker so a crash
between post and record is reconciled rather than re-posted.

What the core also did here and phase 4 owns: commit statuses, needs-human
escalations and the terminal/withheld markers, card moves, obligatory
reviewers after ready, and automerge target-rule reviewers.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from typing import Any

from atc import projectconfig
from atc.db import Rejected
from atc.flows import (
    arbitration,
    comment_recovery,
    pr_linkage,
    provider_auth,
    review_rounds,
    review_runtime,
    rubric,
    spec_defect,
)
from atc.flows import mergepolicy as mp
from atc.flows import review_context as rc
from atc.flows.review import bots
from atc.github import issues, pulls
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text
from atc.services import Services
from atc.store.verdicts import VerdictScope, VerdictStore

log = logging.getLogger("atc.verdicts")

_VERDICTS = frozenset({"APPROVE", "REQUEST_CHANGES"})


PRE_REVIEW_HELD_NOTE = "pre-review requires approval after repairs; still draft"


@dataclasses.dataclass
class Posted:
    state: str  # posted | withheld | failed
    note: str
    verdict: str | None = None
    github_ids: list[Any] = dataclasses.field(default_factory=list)
    policy_hold: bool = False
    spec_defect_hold: bool = False
    fail_job: bool = False
    # 307aa9d: the commit-status text of a partial review and its durable,
    # plane-validated coverage record (None: complete coverage).
    description: str = ""
    coverage: dict[str, Any] | None = None
    # Spec 045 FR-010: the posted ruling, kept on its post row.
    rulings: list[dict[str, str]] | None = None
    waits_on: int | None = None
    superseded: bool = False

    def summary(self) -> dict[str, Any]:
        out = {
            "state": self.state,
            "note": self.note,
            "verdict": self.verdict,
            "github_ids": list(self.github_ids),
            "policy_hold": self.policy_hold,
            "spec_defect_hold": self.spec_defect_hold,
        }
        if self.description:
            out["description"] = self.description
        if self.coverage is not None:
            out["review_coverage"] = self.coverage
        if self.rulings is not None:
            out["rulings"] = self.rulings
        if self.waits_on is not None:
            out["waits_on"] = self.waits_on
        if self.superseded:
            out["superseded"] = True
        return out


def process(
    svc: Services,
    workspace_id: str,
    runner_id: str,
    job_id: str,
    attempt_id: str,
    epoch: int,
    outcome: str,
    detail: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    """The terminal report's review side effect. Returns the (outcome, detail)
    to record; raises only what the protocol maps (stale lease, GitHub down —
    the runner retries and the row reconciles)."""
    store = VerdictStore(svc.database(), workspace_id)

    def wants_post(job) -> bool:
        if provider_auth.fault(detail) is not None:
            return False  # spec 029 US4: settled as the runner's login fault
        if job.kind == arbitration.KIND:
            # Spec 045 US3: a ruling is posted once, as a verdict is.
            return outcome == "succeeded" and isinstance(
                detail.get("arbitration"), Mapping
            )
        if job.kind == "pr_review":
            return outcome == "succeeded" and isinstance(detail.get("verdict"), Mapping)
        block = detail.get("pre_review")
        # A repair whose credential was refused (core 0471f06) keeps the draft
        # and its findings: nothing is posted, the next pre-review reruns. So
        # does a clean incomplete repair (core 23baf41): no marker, no
        # publish, the remaining attempt on this head retries it.
        return isinstance(block, Mapping) and block.get("result") not in {
            "cancelled",
            "credential_invalid",
            "fix_retryable",
            "provider_auth_fault",  # spec 029 US4: the runner's login
        }

    try:
        scope = store.begin(
            job_id, attempt_id, epoch, runner_id, outcome, wants_post=wants_post
        )
    except Rejected as exc:
        # Paused project, lost ownership, uninstalled App: no verdict, but the
        # runner's report still lands.
        return outcome, {**detail, "posted": {"state": "refused", "note": str(exc)}}
    if scope is None:
        return outcome, dict(detail)
    if scope.row_state == "none":
        note = str(detail.get("note") or "nothing to post")
        return outcome, {**detail, "posted": {"state": "none", "note": note}}
    # Spec 045 FR-010: a ruling already decided is answered with the rulings
    # its row kept, never with this report's.
    final_verification = (
        scope.job.packet.get("review_round_exception") == review_rounds.LAST_FIX
    )
    kept = (
        {k: scope.row_detail[k] for k in ("note", "rulings") if k in scope.row_detail}
        if scope.job.kind == arbitration.KIND
        else {}
    )
    if final_verification:
        kept = dict(scope.row_detail)
    if scope.row_state != "posting":
        return outcome, {**detail, "posted": {**kept, "state": scope.row_state}}
    poster = _Poster(svc, scope, job_id, workspace_id)
    if scope.reconcile:
        found = poster.find_marked()
        if found:
            github_ids = [item.get("id") for item in found]
            reconciled_verdict = None
            if scope.job.kind == "pr_review":
                states = {
                    str(item.get("state") or "").upper()
                    for item in found
                    if item.get("state")
                }
                reconciled_verdict = {
                    "APPROVED": "APPROVE",
                    "CHANGES_REQUESTED": "REQUEST_CHANGES",
                }.get(next(iter(states)) if len(states) == 1 else "")
                waits = {
                    int(match.group(1))
                    for item in found
                    if (
                        match := rc.REVIEW_WAIT_MARKER_RE.search(
                            str(item.get("body") or "")
                        )
                    )
                }
                reconciled_wait = waits.pop() if len(waits) == 1 else None
            else:
                reconciled_wait = None
            result = Posted(
                "posted",
                "reconciled: already on GitHub",
                verdict=reconciled_verdict,
                github_ids=github_ids,
                spec_defect_hold=any(
                    spec_defect.held(str(item.get("body") or "")) for item in found
                ),
                rulings=kept.get("rulings"),
                waits_on=reconciled_wait,
                superseded=any(
                    rc.SUPERSEDED_REVIEW_MARKER in str(item.get("body") or "")
                    for item in found
                ),
            )
            store.record(
                job_id,
                attempt_id,
                state="posted",
                verdict=result.verdict,
                github_ids=github_ids,
                detail=(
                    result.summary()
                    if final_verification
                    else _row_detail(result)
                    if scope.job.kind == "pr_review" or result.rulings is not None
                    else None
                ),
            )
            return outcome, {**detail, "posted": result.summary()}
    try:
        comment_recovery.authorize_job(svc, workspace_id, job_id)
    except Rejected as exc:
        result = Posted("withheld", str(exc))
        store.record(
            job_id,
            attempt_id,
            state=result.state,
            detail=_row_detail(result),
        )
        return outcome, {**detail, "posted": result.summary()}
    try:
        if scope.job.kind == "pr_review":
            result = poster.pr_review(outcome, detail)
        elif scope.job.kind == arbitration.KIND:
            from atc.flows import arbitration_outcome

            result = arbitration_outcome.post(
                poster,
                detail,
                lambda rulings: store.stage(job_id, attempt_id, {"rulings": rulings}),
            )
        else:
            result = poster.pre_review(detail)
    except GitHubUnavailable:
        # The post may or may not have landed: leave the row `posting` so the
        # runner's retry reconciles it by the job marker.
        raise
    except GitHubError as exc:
        result = Posted("failed", f"review post failed ({exc})", fail_job=True)
    store.record(
        job_id,
        attempt_id,
        state=result.state,
        verdict=result.verdict,
        github_ids=result.github_ids,
        detail=result.summary() if final_verification else _row_detail(result),
        policy_hold=result.policy_hold,
    )
    if result.fail_job and outcome == "succeeded":
        outcome = "failed"
    return outcome, {**detail, "posted": result.summary()}


def _no_verdict_note(block: Mapping[str, Any]) -> str:
    """The withheld note of a pre-review that ended without a verdict: the
    runner's result code and its bounded reason (a failed repair's own
    reason when the review itself completed). Runner text, redacted again
    and bounded: the settler keeps the first 120 characters as the status."""
    result = str(block.get("result") or "no result")
    fix = block.get("fix") if isinstance(block.get("fix"), Mapping) else {}
    why = str(block.get("reason") or fix.get("reason") or "").strip()
    why = " ".join(redact_text(why, max_len=300).split())
    return f"pre-review ended without a verdict ({result})" + (
        f": {why}" if why else ""
    )


def _row_detail(result: Posted) -> dict[str, Any]:
    detail: dict[str, Any] = {"note": result.note}
    if result.spec_defect_hold:
        detail["spec_defect_hold"] = True
    if result.rulings is not None:
        detail["rulings"] = result.rulings
    return detail


_COUNT_MAX = 1_000_000


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _COUNT_MAX else None


@dataclasses.dataclass(frozen=True)
class _Coverage:
    """A reported partial review, revalidated against the job (307aa9d).

    The runner says which paths it did not review; the plane shows only
    paths of the manifest it sent (so a report cannot put arbitrary text in
    the review) and takes the invocation limit from its own packet. Any
    claim of partial coverage forces REQUEST_CHANGES, even one whose paths
    all fail validation: the safe direction never needs proof.
    """

    partial: bool
    paths: tuple[str, ...] = ()
    required: int | None = None
    limit: int | None = None

    @classmethod
    def of(cls, block: Mapping[str, Any], packet: Mapping[str, Any]) -> _Coverage:
        manifest = {str(p) for p in packet.get("files") or ()}
        incremental = packet.get("incremental")
        if isinstance(incremental, Mapping):
            manifest |= {str(p) for p in incremental.get("files") or ()}
        claimed: list[Any] = list(block.get("oversized") or ())
        raw = block.get("review_coverage")
        required = None
        if isinstance(raw, Mapping):
            claimed += list(raw.get("unreviewed_paths") or ())
            required = _count(raw.get("required_invocations"))
        partial = bool(claimed) or isinstance(raw, Mapping)
        paths = tuple(
            dict.fromkeys(p for p in claimed if isinstance(p, str) and p in manifest)
        )
        limits = (
            packet.get("limits") if isinstance(packet.get("limits"), Mapping) else {}
        )
        limit = _count(limits.get("max_invocations"))
        if required is None or limit is None:
            required = limit = None
        return cls(partial, paths, required, limit)

    @property
    def budget(self) -> dict[str, int | None]:
        return {"required_invocations": self.required, "invocation_limit": self.limit}

    @property
    def record(self) -> dict[str, Any] | None:
        if not self.partial:
            return None
        return rc.partial_review_job_coverage(self.required, self.limit, self.paths)


class _Poster:
    def __init__(
        self, svc: Services, scope: VerdictScope, job_id: str, workspace_id: str = ""
    ):
        self.svc = svc
        self.workspace_id = workspace_id
        self.scope = scope
        self.job = scope.job
        self.packet = scope.job.packet
        self.repo = scope.repo
        self.number = int((self.packet.get("pr") or {}).get("number") or 0)
        self.sha = str((self.packet.get("pr") or {}).get("head_sha") or "").lower()
        self.marker = rc.job_marker(job_id)
        self.bots = bots(svc)
        self.gh = svc.github

    # tokens are minted per use: a review can run for many minutes and an
    # installation token lives for sixty.
    def _atc(self) -> str:
        return (
            self.svc.apps["atc"]
            .installation_token(self.scope.atc_installation_id)
            .token
        )

    def _reviewer(self) -> str:
        return (
            self.svc.apps["reviewer"]
            .installation_token(
                self.scope.reviewer_installation_id, repository_ids=[self.job.repo_id]
            )
            .token
        )

    def find_marked(self) -> list[Mapping[str, Any]]:
        """Reviews/comments by the Reviewer App carrying this job's marker."""
        token = self._atc()
        who = rc.login_key(self.bots["reviewer"])
        found = []
        for item in [
            *pulls.reviews(self.gh, token, self.repo, self.number),
            *pulls.issue_comments(self.gh, token, self.repo, self.number),
        ]:
            login = rc.login_key(str((item.get("user") or {}).get("login") or ""))
            if login == who and self.marker in str(item.get("body") or ""):
                found.append(item)
        return found

    def _mark(self, body: str) -> str:
        return f"{body}\n\n{self.marker}"

    def _humans(self, config, pull: Mapping[str, Any]) -> list[str]:
        humans = config.reviewers_for(self.repo)
        if humans:
            return humans
        # The target policy's human is also a configured reviewer. Resolve
        # the actual PR target when only that config form was used (PR #8).
        human = mp.designated_human(
            config.automerge,
            (pull.get("base") or {}).get("ref"),
            (pull.get("head") or {}).get("ref"),
            repo=self.repo,
        )
        return [human] if human else []

    # ── pr_review ────────────────────────────────────────────────────────────

    def pr_review(self, outcome: str, detail: Mapping[str, Any]) -> Posted:
        block = detail.get("verdict") if outcome == "succeeded" else None
        if not isinstance(block, Mapping):
            return Posted("withheld", str(detail.get("note") or "no verdict computed"))
        problem = self._bound(block)
        if problem:
            return Posted("failed", f"verdict rejected: {problem}", fail_job=True)
        verdict = str(block["verdict"])
        config = projectconfig.parse(
            self.scope.project_config, org_login=self.scope.org_login
        )[0]
        gate = config.approval_gate_for(self.repo)
        coverage = _Coverage.of(block, self.packet)
        if coverage.partial:
            # Never an approval, whatever the runner's verdict says: part of
            # the change was not reviewed (core 307aa9d; the oversized case
            # predates it). A REQUEST_CHANGES review is never an automerge
            # approval (`mergepolicy` needs APPROVED on the head).
            verdict = "REQUEST_CHANGES"
        # Spec 018: a finding at or above a non-default approval gate
        # withholds approval; `blocking` posts the runner's verdict as before
        # (FR-012). The gate only ever lowers a verdict.
        gated = (
            verdict == "APPROVE"
            and gate != "blocking"
            and rubric.has_gated(str(block.get("findings") or ""), gate)
        )
        if gated:
            verdict = "REQUEST_CHANGES"
        forced = bool(self.packet.get("forced"))
        pull = pulls.pull(self.gh, self._atc(), self.repo, self.number)
        if pull.get("state") != "open":
            return Posted("withheld", f"PR #{self.number} is not open — no verdict")
        labels = pulls.labels_of(pull)
        # I2: labels are re-read immediately before the verdict.
        if not forced and not rc.has_reactive_label(labels):
            return Posted(
                "withheld", "PR no longer labeled autop/interactive — no verdict"
            )
        held = sorted(labels.intersection(rc.HOLD_LABELS))
        if held:
            return Posted("withheld", f"on hold ({', '.join(held)}) — verdict withheld")
        body = rc.without_review_wait_markers(str(block.get("findings") or ""))
        wait_dependency = (
            rubric.waits_on(body)
            if verdict == "REQUEST_CHANGES" and not coverage.partial
            else None
        )
        ignored_wait = ""
        if wait_dependency == self.number:
            ignored_wait = f"ignored WAITS-ON #{wait_dependency} (self reference)"
            wait_dependency = None
        elif wait_dependency is not None:
            try:
                dependency = pulls.pull(
                    self.gh, self._atc(), self.repo, wait_dependency
                )
            except GitHubUnavailable:
                raise
            except GitHubError:
                ignored_wait = (
                    f"ignored WAITS-ON #{wait_dependency} (not a pull request)"
                )
                wait_dependency = None
            else:
                if dependency.get("state") != "open":
                    ignored_wait = f"ignored WAITS-ON #{wait_dependency} (not open)"
                    wait_dependency = None
        followups: tuple[str, ...] = ()
        project_name = self.scope.project_name
        if coverage.partial:
            remediation, followups = rc.oversized_review_remediation(
                project_name, coverage.paths, **coverage.budget
            )
            body = f"{remediation}\n\n{body}".strip()
        range_start = rc.commit_oid(block.get("range_start")) or None
        body = f"{rc.review_scope_body(range_start, self.sha)}\n\n{body}".strip()
        defect_count = (
            spec_defect.blocking_defects(body)
            if block["verdict"] == "REQUEST_CHANGES"
            and self.packet.get("pr_class") != "promotion"
            else 0
        )
        spec_defect_hold = defect_count > 0
        if spec_defect_hold:
            body = f"{spec_defect.MARKER}\n{spec_defect.NOTICE}\n\n{body}".strip()
        restricted = rc.policy_restricted_files(
            self.packet.get("files") or [], config.automerge, self.repo
        )
        if restricted and self.packet.get("pr_class") == "promotion":
            restricted = []  # releases aggregate already-gated changes
        if restricted and mp.is_epic_base((pull.get("base") or {}).get("ref")):
            # C28: no human review on PRs into an epic integration branch.
            # The epic's release PR into the default branch carries every
            # one of these paths and gets the restricted-path human gate.
            body = (
                "Restricted paths in this PR are reviewed by a human on the "
                "epic's release PR:\n"
                + "\n".join(f"- `{f}`" for f in restricted)
                + (f"\n\n{body}" if body else "")
            )
            restricted = []
        if restricted:
            body = (
                f"{rc.POLICY_HOLD_MARKER}\n"
                f"{rc.POLICY_HOLD_PREFIX} this PR touches restricted paths that "
                "always need a human decision:\n"
                + "\n".join(f"- `{f}`" for f in restricted)
                + (f"\n\n{body}" if body else "")
            )
        if restricted or spec_defect_hold:
            reason = spec_defect.reason(defect_count)
            if restricted:
                policy_reason = issues.restricted_reason(restricted)
                reason = (
                    dataclasses.replace(
                        reason,
                        text=f"{reason.text}\n\n{policy_reason.text}",
                        action=f"{reason.action} {policy_reason.action}",
                        paths=policy_reason.paths,
                    )
                    if spec_defect_hold
                    else policy_reason
                )
            humans = self._humans(config, pull)
            if not humans:
                if restricted:
                    return Posted(
                        "withheld",
                        "human review required for restricted paths; configure an "
                        "obligatory reviewer or target human reviewer",
                        fail_job=True,
                    )
                log.warning(
                    "spec-defect hold has no configured human reviewer; continuing"
                )
            else:
                try:
                    # Both holds ask the same humans. Reconcile the combined
                    # request even after a human has answered (FR-007).
                    requested = pulls.request_reviewers(
                        self.gh,
                        self._atc(),
                        self.repo,
                        self.number,
                        humans,
                        reason=reason,
                        author=self.bots["atc"],
                        head=self.sha,  # the files' head, not a later push
                        once_per_head=spec_defect_hold,
                    )
                    if not requested:
                        if restricted:
                            return Posted(
                                "withheld", "PR is not open and ready for human review"
                            )
                        log.warning("spec-defect reviewer request refused; continuing")
                except GitHubUnavailable:
                    # Leave posting retryable: no verdict has been posted yet.
                    raise
                except GitHubError as exc:
                    if restricted:
                        log.warning("restricted-path reviewer request failed: %s", exc)
                        return Posted(
                            "withheld",
                            "human review required for restricted paths; reviewer "
                            f"request failed ({exc.status})",
                            fail_job=True,
                        )
                    log.warning(
                        "spec-defect reviewer request failed (%s); continuing",
                        exc.status,
                    )
        continuity = rc.continuity_from_wire(self.packet.get("continuity"))
        if continuity is not None:
            body = rc.with_review_continuity(
                body,
                continuity,
                reviewed_commit=self.sha,
                full_scope=self.packet.get("incremental") is None
                and not coverage.partial,
            )
        if coverage.partial:
            body, more = rc.split_oversized_review_body(body, lambda text: text)
            followups += more
        current = rc.commit_oid((pull.get("head") or {}).get("sha")).lower()
        if verdict == "APPROVE":
            if current != self.sha:
                return Posted(
                    "withheld",
                    "PR head changed during review (force-push race) — no verdict",
                )
            text = body or "LGTM — approved by the Autop reviewer."
        else:
            text = body or "Changes requested."
            if current and current != self.sha:
                # Still the reviewed commit's feedback, but the cap does not
                # count it: no revise could have answered it (web#1484).
                text = (
                    f"{text}\n\nThe head moved to `{current[:12]}` during this "
                    "review, so it does not count as a review round.\n"
                    f"{rc.SUPERSEDED_REVIEW_MARKER}"
                )
            elif wait_dependency is not None:
                text = (
                    f"{text}\n\nThis review waits for #{wait_dependency} to merge; "
                    "it does not count as a review round.\n"
                    f"{rc.review_wait_marker(wait_dependency)}"
                )
        reviewer = self._reviewer()
        posted = pulls.post_review(
            self.gh,
            reviewer,
            self.repo,
            self.number,
            commit_id=self.sha,
            event=verdict,
            body=self._mark(text),
        )
        ids = [posted.get("id")]
        try:
            for extra in followups:
                comment = pulls.post_comment(
                    self.gh, reviewer, self.repo, self.number, self._mark(extra)
                )
                ids.append(comment.get("id"))
        except GitHubError as exc:
            if isinstance(exc, GitHubUnavailable):
                raise
            # The review itself is on GitHub: keep its id, fail the job (the
            # core's "review remediation comment post failed").
            return Posted(
                "posted",
                "review remediation comment post failed",
                verdict=verdict,
                github_ids=ids,
                fail_job=True,
                superseded=bool(current and current != self.sha),
            )
        description = ""
        if coverage.partial:
            note = rc.partial_review_status_note(
                project_name, coverage.paths, **coverage.budget
            )
            description = rc.partial_review_status_description(
                project_name, coverage.paths, **coverage.budget
            )
        elif verdict == "APPROVE":
            note = "approved" + (
                " (restricted paths; human review required)" if restricted else ""
            )
        else:
            note = (
                "changes requested"
                + (f" (approval gate: {gate})" if gated else "")
                + (" (restricted paths)" if restricted else "")
            )
            if ignored_wait:
                note = f"{note}; {ignored_wait}"
        return Posted(
            "posted",
            note,
            verdict=verdict,
            github_ids=ids,
            # Restricted paths do not alter the substantive verdict. A real
            # blocker must still reach the coder even when humans also review.
            policy_hold=False,
            spec_defect_hold=spec_defect_hold,
            description=description,
            coverage=coverage.record,
            waits_on=wait_dependency if current == self.sha else None,
            superseded=bool(current and current != self.sha),
        )

    def _runtime_outage(self, detail: Mapping[str, Any]) -> bool:
        with self.svc.database().transaction() as conn:
            return review_runtime.would_wait(
                conn,
                self.workspace_id,
                self.job.project_id,
                self.job.kind,
                self.packet,
                "failed",
                detail,
            )

    def _bound(self, block: Mapping[str, Any]) -> str:
        """The verdict must be the one this job asked for (FR-025)."""
        if str(block.get("repo") or "").lower() != self.repo.lower():
            return "repository does not match the job"
        if int(block.get("pr") or 0) != self.number:
            return "pull request does not match the job"
        if str(block.get("head_sha") or "").lower() != self.sha:
            return "head SHA does not match the job"
        if str(block.get("verdict")) not in _VERDICTS:
            return "unknown verdict"
        return ""

    # ── pre_review ───────────────────────────────────────────────────────────

    def pre_review(self, detail: Mapping[str, Any]) -> Posted:
        """C15: mark a draft ready only after approval of its current head.

        Repairs require a fresh review; failure or a coder decline is never
        approval. Findings stay in run evidence, without a PR comment.
        """
        block = detail.get("pre_review")
        if not isinstance(block, Mapping):
            return Posted("withheld", "no pre-review outcome reported", fail_job=True)
        if block.get("result") != "verdict":
            # web#1434: a run that ended without a verdict (fail_open,
            # fix_failed, ...) carries no `verdict`, so the binding check
            # always answered "unknown verdict" and the status read "does
            # not approve this job" — hiding the runner's reason. Bind it to
            # this job, then name what the runner reported.
            mismatch = self._bound({**block, "verdict": "REQUEST_CHANGES"})
            if mismatch:
                return Posted(
                    "withheld",
                    f"pre-review outcome does not match this job: {mismatch}",
                    fail_job=True,
                )
            return Posted("withheld", _no_verdict_note(block), fail_job=True)
        if self._bound(block):
            return Posted(
                "withheld",
                "pre-review outcome does not approve this job",
                fail_job=True,
            )
        if (
            block.get("result") != "verdict"
            or block.get("verdict") != "APPROVE"
            or block.get("blockers")
            or rubric.blocking_only(str(block.get("body") or ""))
            or block.get("fix")
        ):
            # Spec 017: a completed review that requested changes (or a
            # completed repair) is a successful run whose draft stays held;
            # the settler keys on this note. A non-verdict result, a failed
            # repair or a push without a valid head still fails the job here.
            fix = block.get("fix")
            repaired = not fix or (
                isinstance(fix, Mapping)
                and fix.get("ok") is True
                and (not fix.get("pushed_sha") or rc.commit_oid(fix.get("pushed_sha")))
            )
            return Posted(
                "withheld",
                PRE_REVIEW_HELD_NOTE,
                fail_job=block.get("result") != "verdict" or not repaired,
            )
        pull = pulls.pull(self.gh, self._atc(), self.repo, self.number)
        if rc.commit_oid((pull.get("head") or {}).get("sha")).lower() != self.sha:
            return Posted(
                "withheld", "PR head moved after pre-review; still draft", fail_job=True
            )
        if pull.get("state") != "open" or pulls.labels_of(pull).intersection(
            rc.HOLD_LABELS
        ):
            return Posted(
                "withheld", "PR closed or held; publication withheld", fail_job=True
            )
        from atc.flows import implementation_hold

        linked = (
            [int(self.packet["issue"])]
            if self.packet.get("issue")
            else rc.closing_refs(str(pull.get("body") or ""), "", self.repo)
        )
        for issue in linked:
            held = implementation_hold.check(self.gh, self._atc(), self.repo, issue)
            if held:
                return Posted("withheld", held, fail_job=True)
            try:  # control spec 007: native link proof before publication
                pr_linkage.require(self.gh, self._atc(), self.repo, issue, self.number)
            except pr_linkage.Unproven as exc:
                return Posted("withheld", str(exc), fail_job=True)
        pulls.add_labels(self.gh, self._atc(), self.repo, self.number, ["autop"])
        if pull.get("draft"):
            pulls.mark_ready(self.gh, self._atc(), str(pull.get("node_id") or ""))
        return Posted("posted", "pre-review approved", verdict="APPROVE")
