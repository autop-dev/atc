"""Webhook intake, PR side: comments, reviews and `pull_request` events.

Ported from app.py @48839d0: `_dispatch_review` (459) with the reviewer
mention (`_dispatch_approver_mention` 312 → forced review), the coder mention
(`_dispatch_coder_mention` 348, with the one-time refusal comments of
dispatcher.py `refuse_coder_mention` 2421, plus Autop's default-branch-head
refusal for release PRs; in review bodies and inline diff
comments too since f10f526 #415), `_dispatch_apply_suggestion`
(894), and the `pull_request` branches (1480-1614: needs-human removal →
forced review, reactive label → missed-feedback replay, opened/ready →
review, synchronize → re-review, merged into a non-default base → close
sub-issues). The terminal gate also holds reviewer-bot feedback and is
re-armed by human activity (core c6248f2 #430). The pr_review dispatch
itself — terminal and CI gates, forced review, the builder's deterministic
endings — is `intake_review`.

Identity names are this plane's Apps (`autop-coder[bot]`,
`autop-reviewer[bot]`); mentions are `@autop-reviewer` / `@autop-coder`
(the core's regexes, built from the slugs), and a comment starting with the
`/autop` command is a coder mention too (D98).
"""

from __future__ import annotations

import dataclasses
import re
import uuid
from functools import partial

from atc.db import Rejected
from atc.flows import (
    comment_intake,
    followups,
    review_rounds,
    review_wait,
    spec_defect,
)
from atc.flows import review_context as rc
from atc.flows.intake import (
    HOLD_LABELS,
    MARKER,
    Delivery,
    Work,
    labels_of,
    lacks_write,
    planned,
    reactive,
)
from atc.flows.intake_review import clear as _clear
from atc.flows.intake_review import (
    dispatch_pr_rereview,
    dispatch_pr_review,
    forced_review,
)
from atc.flows.intake_review import state as _state
from atc.flows.issue_mention import coder_pattern
from atc.flows.outcomes import consumed_key
from atc.flows.review_completion import REVIEW_BODY, handled_key
from atc.github import pulls, reads
from atc.github.client import GitHubError
from atc.redact import redact_text
from atc.store import counters
from atc.store.records import JobRecord

MENTION_REFUSALS = {
    "closed": "Autop: `@{handle}` was mentioned but this pull request is not open "
    "(closed or merged). Reopen it and mention the coder again.",
    "fork": "Autop: `@{handle}` was mentioned but its head branch lives in a fork "
    "the coder cannot push to. Push the branch to this repository and open the PR "
    "from it.",
    "default_head": "Autop: `@{handle}` was mentioned but this pull request's head "
    "is the repository's default branch, which the coder never commits to. Make "
    "the change on a branch into the default branch; to ask for a review, mention "
    "`@{reviewer}`.",
    "unreadable": "Autop: `@{handle}` was mentioned but Autop could not read this "
    "pull request. Retry later; if it persists, check the Autop console.",
}
REQUEST_REFUSED = (
    "Autop: the {what} by {login} ({url}) was not started: {reason} "
    "Fix the cause, then ask again with `@{handle}` or `/autop`."
)
REASON_MAX = 500


def _handle(bot: str) -> str:
    return bot.removesuffix("[bot]")


def reviewer_mention(w: Work) -> re.Pattern:
    return re.compile(rf"@{re.escape(_handle(w.bots['reviewer']))}\b", re.IGNORECASE)


def coder_mention(w: Work) -> re.Pattern:
    """The mention or the `/autop` command (D98): one matcher for every
    surface, shared with plain issues."""
    return coder_pattern(w.bots["coder"])


# ── conversation comments, reviews, review comments ──────────────────────────


def pr_conversation_comment(w: Work, d: Delivery) -> None:
    issue = d.payload.get("issue") or {}
    comment = d.payload.get("comment") or {}
    dispatch_review(
        w,
        d,
        pr=int(issue.get("number") or 0),
        body=str(comment.get("body") or ""),
        user=comment.get("user") or {},
        comment_id=int(comment.get("id") or 0) or None,
        comment_kind="issue",
        labels=labels_of(issue),
        assoc=str(comment.get("author_association") or ""),
    )


def review_event(w: Work, d: Delivery) -> None:
    if d.action != "submitted":
        w.note("pull_request_review ignored")
        return
    review = d.payload.get("review") or {}
    pull = d.payload.get("pull_request") or {}
    number = int(pull.get("number") or 0)
    unified = comment_intake.consume(w, d)
    if str(review.get("state") or "").lower() == "approved":
        target_automerge(w, d, number)
    if unified:
        return
    wait = rc.REVIEW_WAIT_MARKER_RE.search(str(review.get("body") or ""))
    if wait is not None and rc.login_key(
        str((review.get("user") or {}).get("login") or "")
    ) == rc.login_key(w.bots["reviewer"]):
        w.note(f"review waits for #{wait.group(1)}")
        return
    dispatch_review(
        w,
        d,
        pr=number,
        body=str(review.get("body") or ""),
        user=review.get("user") or {},
        state=str(review.get("state") or ""),
        review_id=int(review.get("id") or 0) or None,
        labels=labels_of(pull),
        assoc=str(review.get("author_association") or ""),
        unified_checked=True,
    )


def review_comment_event(w: Work, d: Delivery) -> None:
    if d.action != "created":
        w.note("pull_request_review_comment ignored")
        return
    comment = d.payload.get("comment") or {}
    pull = d.payload.get("pull_request") or {}
    number = int(pull.get("number") or 0)
    if comment_intake.consume(w, d):
        return
    if apply_suggestion(w, d, number, comment):
        return
    dispatch_review(
        w,
        d,
        pr=number,
        body=str(comment.get("body") or ""),
        user=comment.get("user") or {},
        comment_id=int(comment.get("id") or 0) or None,
        comment_kind="review",
        labels=labels_of(pull),
        assoc=str(comment.get("author_association") or ""),
        unified_checked=True,
    )


def apply_suggestion(w: Work, d: Delivery, number: int, comment: dict) -> bool:
    """The committable-suggestion fast lane: opted in, authored by a bot, a
    parsable head-side suggestion, a reactive PR (live labels)."""
    from atc.flows import suggestions

    if not w.config.apply_suggestions:
        return False
    login = str((comment.get("user") or {}).get("login") or "")
    if not login.endswith("[bot]") or not number:
        return False
    parsed = suggestions.parse(
        str(comment.get("body") or ""),
        path=str(comment.get("path") or ""),
        start_line=comment.get("start_line"),
        line=comment.get("line"),
        side=str(comment.get("side") or ""),
    )
    if parsed is None:
        return False
    try:
        live = pulls.labels_of(pulls.pull(w.svc.github, w.token, w.repo, number))
    except GitHubError:
        return False
    if not reactive(live):
        return False
    w.job(
        {
            "kind": "apply_suggestion",
            "number": number,
            "comment_id": int(comment["id"]),
            "priority": "P2",
        }
    )
    return True


def dispatch_review(
    w: Work,
    d: Delivery,
    *,
    pr: int,
    body: str,
    user: dict,
    state: str = "",
    comment_id: int | None = None,
    comment_kind: str = "",
    review_id: int | None = None,
    labels: list[str] | None = None,
    assoc: str = "",
    unified_checked: bool = False,
) -> None:
    """app.py `_dispatch_review`, gates in the core's order."""
    login = str(user.get("login") or "")
    reviewer = w.bots["reviewer"]
    if not pr:
        w.note("no PR number")
        return
    if not unified_checked and comment_intake.consume(w, d):
        return
    if login == w.bots["coder"]:
        w.note("Autop coder's own comment")
        return
    actor_type = str(user.get("type") or "")
    # `rc.bot_login`: the webhook names a GitHub App's review by its display
    # login (Copilot's reviewer arrives as `Copilot`), the REST API and the
    # configured list by `<slug>[bot]`; the App slug reconciles the two.
    external = (
        (login.endswith("[bot]") or actor_type == "Bot")
        and login != reviewer
        and rc.bot_login(user) in w.config.feedback_bots_for(w.repo)
    )
    if external and review_id is None:
        w.note(
            "external reviewer inline comment — carried by its review"
            if comment_kind == "review"
            else "bot author"
        )
        return
    # GitHub Apps need not carry a `[bot]` suffix: the payload's actor type
    # says Bot for them (core c6248f2).
    if (
        (login.endswith("[bot]") or actor_type == "Bot")
        and login != reviewer
        and not external
    ):
        w.note("bot author")
        return
    if MARKER in body:
        w.note("Autop's own comment (marker)")
        return
    if actor_type == "User":
        # A GitHub User's PR comment or review is an explicit observation that
        # releases only the plane-owned terminal retry state. `needs-human` is
        # the operator's hold and routing below keeps honouring it. Before the
        # approval and empty-body gates: an APPROVE is often body-less.
        _rearm_terminal_for_human(w, pr)
    if login == reviewer and state.lower() == "approved":
        w.note("reviewer approval — nothing to address")
        return
    if not external and not body.strip():
        w.note("empty body — nothing to address")
        return
    if not external and reviewer_mention(w).search(body):
        if login.endswith("[bot]"):
            w.note(f"reviewer mention by bot {login}")
        elif refused := lacks_write(w, login, assoc):
            w.note(f"reviewer mention by {refused} — needs write standing on the repo")
        else:
            forced_review(w, d, pr, note=body, forced_by=login)
        return
    # f10f526 (#415): a conversation comment, a formal review body or an
    # inline diff comment. The reviewer bot quoting the handle in a review is
    # feedback, not a command: it keeps its ordinary route below.
    surface = mention_surface(comment_kind, review_id)
    if (
        surface is not None
        and not external
        and coder_mention(w).search(body)
        and not (surface != "issue" and login.endswith("[bot]"))
    ):
        coder_mention_job(
            w, d, pr, login, assoc, comment_id, surface=surface, review_id=review_id
        )
        return
    if (
        review_id is None
        and comment_id is not None
        and _state(w, handled_key(w.repo, pr, comment_id, comment_kind))
    ):
        # ae8fb3d / 2b3bc73: a verified no-change reply is the terminal outcome
        # for this exact comment. After coder mentions (their own key), before
        # any queue or label work, so a redelivery cannot buy another run.
        w.note(f"review comment {comment_id} already handled")
        return
    if labels is None:
        try:
            labels = sorted(
                pulls.labels_of(pulls.pull(w.svc.github, w.token, w.repo, pr))
            )
        except GitHubError:
            w.note(f"PR #{pr} labels unreadable")
            return
    if not reactive(labels):
        w.note(f"PR #{pr} not labeled autop/interactive")
        return
    if login == reviewer:
        with w.svc.database().transaction() as conn:
            final_verification = review_rounds.is_verification_feedback(
                conn, w.project.workspace_id, w.project.id, w.repo_id, pr, body
            )
        if final_verification:
            w.note("bounded verification feedback — needs a human")
            return
    if (login == reviewer or external) and _terminal_holds(w, pr):
        # The round cap already handed this head to a human; automated
        # reviewer feedback on it would restart the loop the cap stopped
        # (#430, #336).
        w.note("pr_review needs-human on unchanged head")
        return
    held = [x for x in HOLD_LABELS if x in labels]
    if held:
        w.note(f"PR #{pr} on automation hold ({', '.join(held)})")
        return
    if login != reviewer and not external:
        humans = w.config.feedback_humans
        if humans == "none":
            w.note("human feedback disabled (review.feedback.humans: none)")
            return
        if humans == "write" and (refused := lacks_write(w, login, assoc)):
            # Autop gate (D52): this default preserves the current requirement,
            # now read live: the association alone admits read-only members.
            w.note(f"feedback by {refused} — needs write standing on the repo")
            return
    on_refusal = None
    if login != reviewer:
        on_refusal = _refusal_callback(
            w, d, pr, login, comment_id, comment_kind, review_id
        )
    if review_id is not None:
        if _state(w, consumed_key(w.repo, pr, review_id)) or _state(
            w, handled_key(w.repo, pr, review_id, REVIEW_BODY)
        ):
            # Consumed reviewer feedback, or (spec 301 / D94) a verified
            # no-change reply bound to this exact review.
            w.note(f"review {review_id} already handled")
            return
        if login == reviewer and spec_defect.held(body):
            w.note("spec-defect hold — waiting for a person's decision")
            return
        if external:
            if state.lower() not in ("commented", "changes_requested"):
                w.note("external review without findings — nothing to address")
                return
            _external_review(w, d, pr, review_id, login)
            return
        w.job(
            {
                "kind": "address_review",
                "number": pr,
                "review_id": review_id,
                "priority": "P1",
            },
            on_refusal=on_refusal,
        )
        return
    if comment_id is not None:
        w.job(
            {
                "kind": "address_review",
                "number": pr,
                "comment_id": comment_id,
                "comment_kind": comment_kind or "issue",
                "source": "human",
                "priority": "P1",
            },
            on_refusal=on_refusal,
        )


def _external_key(w: Work, pr: int) -> str:
    return f"extreview-rounds:{w.repo}#{pr}"


def _external_review(w: Work, d: Delivery, pr: int, review_id: int, login: str) -> None:
    try:
        record = followups.build(
            w.svc,
            w.project,
            {
                "repo_id": w.repo_id,
                "kind": "address_review",
                "number": pr,
                "review_id": review_id,
                "source": "external",
                "priority": "P1",
            },
        )
    except Rejected as exc:
        w.note(f"address_review refused: {exc}")
        return

    head = str(record.packet["head_sha"])
    key = _external_key(w, pr)
    workspace_id, project_id = w.project.workspace_id, w.project.id

    def create_under_round_cap(conn) -> None:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"external-review:{workspace_id}:{project_id}:{key}",),
        )
        live = conn.execute(
            "SELECT 1 FROM jobs WHERE workspace_id = %s AND idempotency_key = %s "
            "AND state NOT IN ('succeeded', 'failed', 'exhausted', 'cancelled', "
            "'needs_human', 'skipped')",
            (w.project.workspace_id, record.idempotency_key),
        ).fetchone()
        if live is not None:
            w.note(f"queued {record.kind} {record.target}")
            return

        previous = counters.evidence(conn, workspace_id, project_id, key)
        # Packet builds happen before this lock. Preserve every head's count so
        # a delayed build for an older head cannot erase a newer head's rounds.
        rounds_by_head = {
            saved_head: saved_rounds
            for saved_head, saved_rounds in (
                previous.get("rounds_by_head")
                if isinstance(previous.get("rounds_by_head"), dict)
                else {}
            ).items()
            if isinstance(saved_head, str)
            and type(saved_rounds) is int
            and saved_rounds >= 0
        }
        previous_head = previous.get("head")
        previous_rounds = previous.get("rounds")
        if (
            isinstance(previous_head, str)
            and type(previous_rounds) is int
            and previous_rounds >= 0
        ):
            rounds_by_head.setdefault(previous_head, previous_rounds)
        rounds = rounds_by_head.get(head, 0)
        if rounds >= w.config.feedback_max_rounds:
            _external_cap(w, d, pr, head, rounds, login)
            return

        created = followups.create_in(conn, w.svc, w.project, record)
        if created.id == record.id:
            rounds_by_head[head] = rounds + 1
            counters.set_evidence(
                conn,
                workspace_id,
                project_id,
                key,
                {
                    "head": head,
                    "rounds": rounds + 1,
                    "rounds_by_head": rounds_by_head,
                },
            )
        w.note(f"queued {created.kind} {created.target}")

    w.ops.append(create_under_round_cap)


def _external_cap(
    w: Work, d: Delivery, pr: int, head: str, rounds: int, login: str
) -> None:
    note = f"external review rounds exhausted ({rounds} on this head) — needs a human"
    record = JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=(
            f"address_review:{w.repo_id}#{pr}:external-cap:{head}:{uuid.uuid4()}"
        ),
        project_id=w.project.id,
        kind="address_review",
        target=f"{w.repo}#{pr}",
        priority="P1",
        state="needs_human",
        packet={"pr": pr, "head_sha": head, "source": "external"},
        repo_id=w.repo_id,
        mutating=False,
    )
    stopped = dataclasses.replace(record, note=note)
    reason = (
        f"review.feedback.max_rounds_per_head rounds of external reviewer feedback "
        f"from {login} were addressed on this head. A person should inspect the "
        "remaining findings and decide how to proceed."
    )
    w.stopped(
        stopped,
        [
            planned(
                "escalate",
                f"job:{stopped.id}:escalate",
                w.repo_id,
                pr,
                entity="pr",
                policy_id="external-review-round-cap",
                reason=reason,
                designated_reviewer=True,
            )
        ],
    )


def _terminal_key(w: Work, pr: int) -> str:
    return f"prreview-terminal:{w.repo}#{pr}"


def _rearm_terminal_for_human(w: Work, pr: int) -> None:
    """`_rearm_terminal_review_for_human_activity` (core c6248f2): clear this
    project's tuple; the clear commits with the delivery's dedup row."""
    if _state(w, _terminal_key(w, pr)):
        _clear(w, _terminal_key(w, pr))
        w.note(f"PR #{pr} terminal review re-armed by human activity")


def _terminal_holds(w: Work, pr: int) -> bool:
    """`_live_pr_review_terminal_gate` for automated-reviewer feedback: held
    while the live head equals the tuple's; an unreadable head cannot prove a
    new one, so it holds too; a moved head re-arms and lets it through."""
    terminal = _state(w, _terminal_key(w, pr))
    if not terminal:
        return False
    try:
        pull = pulls.pull(w.svc.github, w.token, w.repo, pr)
    except GitHubError:
        return True
    head = rc.commit_oid((pull.get("head") or {}).get("sha"))
    if not head or head == terminal.get("head"):
        return True
    _clear(w, _terminal_key(w, pr))
    return False


def mention_surface(comment_kind: str, review_id: int | None) -> str | None:
    """The surface a coder mention arrived on (`_dispatch_coder_mention`,
    f10f526): `issue` (conversation), `review` (inline diff comment) or
    `pull_request_review` (a formal review body, which has no comment id)."""
    if comment_kind in ("issue", "review"):
        return comment_kind
    if not comment_kind and review_id is not None:
        return "pull_request_review"
    return None


def _trigger(
    comment_id: int | None, comment_kind: str, review_id: int | None
) -> tuple[str, str, str]:
    if comment_kind == "review":
        return f"inline-{comment_id}", "review comment", f"#discussion_r{comment_id}"
    if review_id is not None:
        return f"review-{review_id}", "review", f"#pullrequestreview-{review_id}"
    return f"comment-{comment_id}", "comment", f"#issuecomment-{comment_id}"


def _refusal_callback(w, d, pr, login, comment_id, comment_kind, review_id):
    trigger = _trigger(comment_id, comment_kind, review_id)
    return partial(_refuse_request, w, d, pr, login, *trigger)


def _silent_refusal(reason: str, pr: int, trigger: str) -> bool:
    if reason.startswith("automation hold ("):
        return True
    if reason == f"PR #{pr} is not open — no verdict":
        return True
    kind, trigger_id = trigger.split("-", 1)
    missing = {
        "comment": {
            f"comment {trigger_id} does not exist",
            f"comment {trigger_id} is not on PR #{pr}",
            f"comment is not on PR #{pr}",
        },
        "inline": {
            f"comment {trigger_id} does not exist",
            f"review comment {trigger_id} is not on PR #{pr}",
            f"comment is not on PR #{pr}",
        },
        "review": {f"review {trigger_id} is not on PR #{pr}"},
    }
    return reason in missing[kind]


def _refuse_request(
    w: Work,
    d: Delivery,
    pr: int,
    login: str,
    trigger: str,
    what: str,
    fragment: str,
    reason: str,
) -> None:
    if _silent_refusal(reason, pr, trigger):
        w.note(f"request {trigger} on PR #{pr} refused silently")
        return
    token = f"<!-- autop-request-refused trigger={trigger} -->"
    safe_reason = re.sub(r"\?[^\s]+", "", redact_text(reason, max_len=REASON_MAX))[
        :REASON_MAX
    ]
    text = REQUEST_REFUSED.format(
        what=what,
        login=login,
        url=f"https://github.com/{w.repo}/pull/{pr}{fragment}",
        reason=safe_reason,
        handle=_handle(w.bots["coder"]),
    )
    w.act(
        f"intake:{d.delivery}",
        [
            planned(
                "comment_once",
                f"request-refused:{w.repo_id}#{pr}:{trigger}",
                w.repo_id,
                pr,
                body=f"{MARKER}\n{token}\n{text}",
                token=token,
            )
        ],
    )
    w.note(f"request {trigger} on PR #{pr} refused — replied")


def coder_mention_job(
    w: Work,
    d: Delivery,
    pr: int,
    login: str,
    assoc: str,
    comment_id: int | None,
    *,
    surface: str = "issue",
    review_id: int | None = None,
) -> None:
    if login.endswith("[bot]"):
        w.note(f"coder mention by bot {login}")
        return
    if refused := lacks_write(w, login, assoc):
        w.note(f"coder mention by {refused} — needs write standing on the repo")
        return
    try:
        pull = pulls.pull(w.svc.github, w.token, w.repo, pr)
    except GitHubError:
        _refuse_mention(w, d, pr, "unreadable")
        return
    if pull.get("state") != "open":
        _refuse_mention(w, d, pr, "closed")
        return
    head_repo = str(((pull.get("head") or {}).get("repo") or {}).get("full_name") or "")
    if head_repo.lower() != w.repo.lower():
        _refuse_mention(w, d, pr, "fork")
        return
    if pulls.default_head(pull):
        # A release PR (`main` → `production`): `/autop review` there reads as
        # a coder command, and the coder's branch would be the default branch.
        _refuse_mention(w, d, pr, "default_head")
        return
    # The builder re-reads the comment or review by id and takes the anchor
    # from GitHub, not from this payload; ids alone cross the spec.
    if surface == "pull_request_review":
        spec = {"review_id": review_id, "source": "mention"}
    elif surface == "review":
        spec = {"comment_id": comment_id, "comment_kind": "review", "source": "mention"}
    else:
        spec = {"comment_id": comment_id}
    w.job(
        {"kind": "address_review", "number": pr, **spec, "priority": "P1"},
        on_refusal=_refusal_callback(w, d, pr, login, comment_id, surface, review_id),
    )


def _refuse_mention(w: Work, d: Delivery, pr: int, reason: str) -> None:
    """One refusal per (PR, reason): the token is the dedup key on GitHub and
    in the outbox."""
    token = f"<!-- autop-mention-refused reason={reason} -->"
    text = MENTION_REFUSALS[reason].format(
        handle=_handle(w.bots["coder"]), reviewer=_handle(w.bots["reviewer"])
    )
    w.act(
        f"intake:{d.delivery}",
        [
            planned(
                "comment_once",
                f"mention-refused:{w.repo_id}#{pr}:{reason}",
                w.repo_id,
                pr,
                body=f"{MARKER}\n{token}\n{text}",
                token=token,
            )
        ],
    )
    w.note(f"coder mention on PR #{pr}: {reason}")


# ── pull_request ─────────────────────────────────────────────────────────────


def pull_request_event(w: Work, d: Delivery) -> None:
    pull = d.payload.get("pull_request") or {}
    number = pull.get("number")
    labels = labels_of(pull)
    action = d.action
    if (
        action == "unlabeled"
        and (d.payload.get("label") or {}).get("name") == "needs-human"
    ):
        if isinstance(number, int):
            from atc.flows.intake import resolve_escalations

            resolve_escalations(w, f"pr:{w.repo}#{number}")
        if (
            isinstance(number, int)
            and pull.get("state") == "open"
            and pull.get("draft")
        ):
            _resume_pre_review(w, d, number)
            return
        if not (
            isinstance(number, int)
            and pull.get("state") == "open"
            and not pull.get("draft")
            and reactive(labels)
        ):
            w.note("needs-human removal on a PR not eligible for review")
            return
        sender = str((d.payload.get("sender") or {}).get("login") or "")
        if sender.lower().endswith("[bot]"):
            w.note(f"needs-human removed by bot {sender}")
            return
        if not reads.has_write_access(w.svc.github, w.token, w.repo, sender):
            w.note("could not verify write standing for needs-human removal")
            return
        # A failing run delivered while the label held was refused once and is
        # never redelivered; a forced review of that red head then approved
        # it with nothing left to fix CI (shop-admin#194, control C86).
        # The builder refuses unless the head's CI is red; a queued fix's own
        # push is re-reviewed through `synchronize`.
        if w.job({"kind": "ci_fix", "number": number, "priority": "P1"}):
            return
        forced_review(w, d, number, note="", forced_by=sender)
        return
    if action == "labeled" and (d.payload.get("label") or {}).get("name") in (
        "autop",
        "interactive",
    ):
        if not isinstance(number, int) or not (pull.get("head") or {}).get("ref"):
            w.note("labeled PR missing number or branch")
            return
        replay_reviewer_feedback(w, d, number)
        return
    if action in {"opened", "reopened", "ready_for_review"}:
        dispatch_pr_review(w, d, pull, action=action)
        return
    if action == "synchronize":
        deploy_gate_head(w, pull)
        findings_gate_head(w, pull)
        dispatch_pr_rereview(w, d, pull)
        return
    if action == "edited" and (d.payload.get("changes") or {}).get("base"):
        correcting_base = review_wait.base_changed(w, d, pull)
        if (
            not correcting_base
            and pull.get("state") == "open"
            and _state(w, f"prreview-terminal:{w.repo}#{number}")
        ):
            dispatch_pr_review(w, d, pull, action=action)
        return
    if action == "closed":
        close_merged_subissues(w, d, pull, labels)
        review_wait.resume(w, d, pull)
        return
    w.note("pull_request ignored")


def _resume_pre_review(w: Work, d: Delivery, number: int) -> None:
    """A person with write access removing `needs-human` from an open draft
    vouches for another bounded pre-review sequence on its current head (a
    decline the reviewer never saw, a transient fault). Without the reset
    the per-head cap handed the unchanged head straight back. The counter
    reset runs before the job's gate, in the delivery's transaction."""
    from atc.flows import gates

    sender = str((d.payload.get("sender") or {}).get("login") or "")
    if sender.lower().endswith("[bot]"):
        w.note(f"needs-human removed by bot {sender}")
        return
    if not reads.has_write_access(w.svc.github, w.token, w.repo, sender):
        w.note("could not verify write standing for needs-human removal")
        return
    ws, pid = w.project.workspace_id, w.project.id
    repo = w.repo
    w.ops.append(lambda conn: gates.reset_pre_review(conn, ws, pid, repo, number))
    w.job({"kind": "pre_review", "number": number, "priority": "P1"})


def deploy_gate_head(w: Work, pull: dict) -> None:
    """Spec 300: a gated final epic PR's new head gets the gate's current
    state at once (the sweep is the backstop). Decided and planned in the
    delivery's transaction; a PR without a gate record is untouched."""
    from atc.flows import deploy_gate

    _gate_head(w, pull, deploy_gate, "deploy-gate")


def findings_gate_head(w: Work, pull: dict) -> None:
    """Spec 060: post an existing findings gate on a synchronized head."""
    from atc.flows import findings_gate

    _gate_head(w, pull, findings_gate, "findings-gate")


def _gate_head(w: Work, pull: dict, gate, group: str) -> None:
    from atc.store import actions as outbox

    number, head = pull.get("number"), (pull.get("head") or {}).get("sha")
    if not isinstance(number, int) or not isinstance(head, str) or not head:
        return
    ws, pid, repo_id, repo = w.project.workspace_id, w.project.id, w.repo_id, w.repo

    def apply(conn) -> None:
        planned = gate.on_head(
            conn, ws, pid, repo_id=repo_id, repo=repo, pr=number, head=head
        )
        if planned:
            outbox.plan(conn, ws, pid, f"{group}:{repo_id}#{number}", planned)

    w.ops.append(apply)


def replay_reviewer_feedback(w: Work, d: Delivery, number: int) -> None:
    """`_replay_missed_reviewer_feedback` (597): a label that arrives after
    the reviewer's REQUEST_CHANGES replays it (the core's retry timer is the
    board sweep's review replay here)."""
    try:
        pull = pulls.pull(w.svc.github, w.token, w.repo, number)
        reviews = pulls.reviews(w.svc.github, w.token, w.repo, number)
    except GitHubError:
        w.note(f"PR #{number} reviewer feedback lookup failed")
        return
    if not reactive(pulls.labels_of(pull)):
        w.note(f"PR #{number} not labeled autop/interactive")
        return
    feedback = reads.latest_reviewer_feedback(reviews, w.bots["reviewer"])
    if feedback is None:
        w.note(f"PR #{number} has no reviewer feedback to replay")
        return
    dispatch_review(
        w,
        d,
        pr=number,
        body=str(feedback.get("body") or ""),
        user=feedback.get("user") or {},
        state=str(feedback.get("state") or ""),
        review_id=int(feedback["id"]),
    )


def close_merged_subissues(w: Work, d: Delivery, pull: dict, labels: list[str]) -> None:
    """A reactive PR merged into a non-default (epic) base closes the issues
    it names — GitHub auto-closes only on default-branch merges."""
    base = str((pull.get("base") or {}).get("ref") or "")
    default = str((d.payload.get("repository") or {}).get("default_branch") or "")
    if not (pull.get("merged") and base and base != default and reactive(labels)):
        w.note("closed PR — not a merged epic sub-PR")
        return
    refs = rc.closing_refs(
        str(pull.get("body") or ""),
        str((pull.get("head") or {}).get("ref") or ""),
        w.repo,
    )
    if not refs:
        w.note("closed PR — not a merged epic sub-PR")
        return
    number = int(pull["number"])
    w.act(
        f"intake:{d.delivery}",
        [
            planned(
                "close_issue",
                f"close-sub:{w.repo_id}#{issue}:{number}",
                w.repo_id,
                issue,
                comment=f"{MARKER}\nMerged into `{base}` via #{number} — closed by "
                "Autop (GitHub only auto-closes on default-branch merges).",
            )
            for issue in refs
        ],
    )
    w.note(f"close_subissues {w.repo} {refs} (merged into {base})")


def target_automerge(w: Work, d: Delivery, number: int) -> None:
    """`_queue_target_automerge` (103): an approval or a green run asks the
    merge policy to look at the PR (`flows.targetmerge`), as a plane action."""
    if not w.config.automerge.get("target") or not number:
        return
    w.act(
        f"merge:{w.repo_id}#{number}",
        [
            planned(
                "merge_consider",
                f"merge:{d.delivery}:{w.repo_id}#{number}",
                w.repo_id,
                number,
            )
        ],
    )
    w.note(f"target_automerge {w.repo}#{number}")
