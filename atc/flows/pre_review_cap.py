"""The pre-review round cap's hand-off to review (control spec 040, US1).

C50 bounds a draft's review-and-repair loop at `MAX_PRE_REVIEW_ROUNDS`
rounds per PR. Six productive rounds mean the Reviewer App and the coder
disagree on judgment calls, which is what a human reviewer is for, so the
cap (C50 narrowed by spec 040) no longer holds the draft behind
`needs-human`: it hands the draft to review the way an approved draft goes,
in one action group and in this order — a plane comment quoting the
Reviewer App's latest BLOCKING findings, the existing `ready` action (its
hold, native-link and claim checks intact, spec 007), the linked issue's
Ready for Review card move, and the human reviewer request. The request
comes last so it can never reach a draft (C19); `request_reviewers` re-reads
the PR and posts its explanation first (spec 011). It runs on `epic/*` bases
too (C28 narrowed by spec 040: a capped draft must not wait unseen).

The cap is not an approval (C15): nothing here records `approved` evidence
or plans an `Autop / pre-review` status; the final review and merge policy
judge the readied PR as any human-readied draft.
"""

from __future__ import annotations

from typing import Any

from atc import projectconfig
from atc.flows import review_context as rc
from atc.flows import rubric
from atc.flows.outcomes import Job, Plan
from atc.github import pulls
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text

POLICY = "pre-review-round-cap"
HANDOFF_NOTE = "pre-review round cap: handed to review"
ALREADY_HANDED_NOTE = "pre-review round cap already handed this head to review"
UNREADABLE_HEAD_NOTE = "pre-review round cap: PR head unreadable"
# The plane's clip marker for this bound, as `rubric.clip` writes it.
_CLIP_MARKER = rubric.clip(
    "x" * (rc.PRIOR_CONTEXT_MAX_BYTES + 1), rc.PRIOR_CONTEXT_MAX_BYTES
).lstrip("x")
NO_FINDINGS_LINE = (
    "No BLOCKING findings could be quoted from the Reviewer App's latest review."
)


def plan_handoff(plan: Plan, job: Job, rounds: int, *, blockers: str = "") -> None:
    """comment → ready → card → reviewers. The hand-off never bypasses a
    publication check: every prerequisite gates the group (FR-002, S5), so a
    skipped promotion (a held issue, an unproven link, a closed PR, a stale
    claim) leaves the PR a draft and skips the card move and the request,
    and a skipped comment or card move skips the rows after it."""
    issue = job.packet.get("issue")
    quote = {"stored_blockers": blockers} if blockers else {}
    plan.add(
        "comment",
        "round-cap-comment",
        body=handoff_body(rounds),
        quote_reviewer_blockers=True,
        gate_group=True,
        **quote,
    )
    plan.add(
        "ready",
        "round-cap-ready",
        gate_group=True,
        **({"issue": int(issue)} if issue else {}),
    )
    if issue:
        # No `approved_head`: the cap approved nothing (C15). `reviewed_pr`
        # makes the card's native-link proof name this PR (spec 007).
        plan.add(
            "card",
            "round-cap-card",
            int(issue),
            to="Ready for Review",
            reviewed_pr=job.number,
            gate_group=True,
            **{"from": ["In Progress"]},
        )
    config = projectconfig.parse(job.config)[0]
    plan.add(
        "reviewers",
        "round-cap-reviewers",
        reviewers=config.reviewers_for(job.repo),
        designated_fallback=True,
        reason=POLICY,
        rounds=rounds,
    )


def handoff_body(rounds: int) -> str:
    """Receiver-owned prose: no mention and no packet or config value beyond
    the round count, so nothing untrusted renders outside the fence."""
    return (
        f"Autop stopped pre-reviewing this draft after {int(rounds)} "
        "review-and-repair rounds without an approval. It is now marked ready "
        "for review and the human reviewers are requested. The latest "
        "pre-review's BLOCKING findings are quoted below for the reviewers.\n\n"
        "To get another bounded pre-review sequence instead, convert this PR "
        "back to a draft and push a new commit."
    )


def blocker_quote(
    client: Any, token: str, repo: str, number: int, reviewer_bot: str
) -> str:
    """The Reviewer App's newest verdict's BLOCKING lines, read when the
    comment is posted: redacted, clipped to the prior-context bound and
    fenced so no mention notifies and no tag or link renders."""
    try:
        reviews = pulls.reviews(client, token, repo, number)
    except GitHubUnavailable:
        raise  # the outbox retries an outage
    except GitHubError:
        # The quote is context for the reviewers, not the hand-off itself: a
        # refused read must not fail the comment and skip ready and request.
        return NO_FINDINGS_LINE
    verdict = rc.latest_reviewer_verdict(reviews, reviewer_bot, None)
    lines = rubric.blocking_only(verdict.findings) if verdict else ""
    if not lines:
        return NO_FINDINGS_LINE
    text = clip(lines)
    return fenced(text)


def fenced(text: str) -> str:
    """Render inert reviewer evidence without mentions, tags or links."""
    fence = "`" * max(4, _longest_backtick_run(text) + 1)
    return f"{fence}text\n{text}\n{fence}"


def clip(lines: str) -> str:
    """Redact, then clip to the prior-context bound with the plane's marker.

    Redaction can shorten the text, so it reads twice the clip bound, cut
    here rather than by redaction's own marker, at the last whitespace so a
    credential split by the cut is dropped rather than left unmatched. A cut
    text that redaction shrank back under the bound still carries the clip
    marker (FR-005)."""
    limit = rc.PRIOR_CONTEXT_MAX_BYTES
    bound = 2 * limit
    cut = len(lines) > bound
    if cut:
        head = lines[:bound]
        lines = head[: max(head.rfind(" "), head.rfind("\n"), head.rfind("\t"), 0)]
    text = redact_text(lines, max_len=bound)
    clipped = rubric.clip(text, limit)
    if not cut or clipped != text:
        return clipped
    room = limit - len(_CLIP_MARKER.encode("utf-8"))
    return text.encode("utf-8")[:room].decode("utf-8", "ignore") + _CLIP_MARKER


def _longest_backtick_run(text: str) -> int:
    longest = run = 0
    for char in text:
        run = run + 1 if char == "`" else 0
        longest = max(longest, run)
    return longest
