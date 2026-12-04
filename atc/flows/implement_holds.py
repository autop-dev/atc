"""The outbox boundary guard for an implement's publication (spec 005 US2).

A published implement plans its publication in the terminal transaction
(pre-review enqueue, or ready → reviewers → card Ready for Review) and the
outbox performs it later. A person can hold the worked issue in between, so
each of those actions carries the worked issue (`payload.hold_issue`, an
explicit key no other planner uses) and `atc.actions.execute` calls `guard`
right before the handler, with the action's own scoped token and repository.

The read itself is `implementation_hold.check` (labels, native blockers,
`Blocked-by:` body refs; never a title or prose). Nothing here writes: a hold
is never removed or downgraded.

A stopped publication is handed off by the outbox itself (`hand_off`): the
card moves to Blocked, and holds that stayed unreadable through the retry
bound are escalated under `UNVERIFIED_POLICY`.
"""

from __future__ import annotations

from collections.abc import Callable

from atc.flows import implementation_hold
from atc.github.client import GitHubClient
from atc.store.actions import Action, Planned

UNVERIFIED_POLICY = "implement-hold-unverified"
NO_CAUSE = "the runner recorded no reason"


def unverified_reason(
    issue: int,
    *,
    runner: str | None = None,
    cause: str | None = None,
    plane: bool = False,
) -> str:
    """The escalation text for holds that could not be read
    (`contracts/escalation-comment.md`). The outbox's own hand-off passes no
    keyword; a runner-reported ending (spec 026 US1) names the runner that ran
    the attempt and its redacted recorded cause, and `plane` words the plane's
    own failed terminal re-check. Runner-supplied text is one inline code span
    each, so it renders no mention or markup and carries no hidden comment
    marker the outbox matches by substring."""

    def code(text: str) -> str:
        text = text.replace("`", "'").replace("<!--", "<!- -")
        return "`" + " ".join(text.split()) + "`"

    told = cause is not None and bool(cause.strip())
    if not runner:
        ran = " Check"
    elif plane:
        said = f"recorded: {code(cause)}" if told else "recorded no reason"
        ran = (
            " The control plane's own re-check could not read the holds (no "
            "usable installation token or a rejected read); the runner "
            f"{code(runner)} {said}. Check the runner and"
        )
    else:
        said = code(cause) if told else NO_CAUSE
        ran = f" Runner {code(runner)} recorded: {said}. Check the runner and"
    return (
        f"Autop could not verify the holds on issue #{issue} (its labels, "
        "blocked-by dependencies and `Blocked-by:` references) before "
        "publishing its pull request, so the publication was stopped where it "
        f"stood.{ran} the issue's blockers and references, then "
        "publish the draft by hand, or remove the needs-human label and return "
        "the card to Todo."
    )


class Held(Exception):
    """The action must not run: `issue` is held, or (`confirmed` false) its
    holds could not be read — and unknown is not clear."""

    def __init__(self, issue: int, reason: str):
        super().__init__(reason)
        self.issue = issue
        self.confirmed = reason != implementation_hold.UNKNOWN


def guard(
    gh: GitHubClient, token: str | Callable[[str], str], repo: str, issue: object
) -> None:
    """Raise `Held` unless the worked issue is readably free of holds. An
    action without a `hold_issue` is not an implement publication."""
    if not issue:
        return
    reason = implementation_hold.check(gh, token, repo, int(issue))
    if reason:
        raise Held(int(issue), reason)


def hand_off(a: Action, held: Held) -> tuple[str, list[Planned]]:
    """The outbox group that follows a publication stopped by `guard`: the
    worked card leaves In Progress for Blocked (retried like any action). A
    confirmed hold is already a person's; holds that stayed unreadable are
    not visible on the issue, so that ending is escalated with its cause
    first."""
    steps = []
    if not held.confirmed:
        escalation = {
            "entity": "issue",
            "policy_id": UNVERIFIED_POLICY,
            "reason": unverified_reason(held.issue),
        }
        steps.append(
            Planned(
                "escalate", f"held:{a.id}:escalate", a.repo_id, held.issue, escalation
            )
        )
    move = {"to": "Blocked", "from": ["In Progress"]}
    steps.append(
        Planned("card", f"held:{a.id}:card-blocked", a.repo_id, held.issue, move)
    )
    return f"held:{a.id}", steps
