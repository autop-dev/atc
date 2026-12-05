"""Bounded marker-backed replies for unified comment requests (US12)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from atc.flows.comment_facts import Projection
from atc.flows.outcomes import MARKER
from atc.redact import redact_text
from atc.store.actions import Planned
from atc.store.identity import valid_uuid

MAX_BODY = 2000
MAX_QUESTION = 400
_TRUNCATED = "…[truncated]"
_URL_HOST = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
)
_URL_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_STAGE_LABELS = {"code": "coding", "review": "review", "explain": "explanation"}
_PUBLIC_STATES = {
    "succeeded": "completed",
    "blocked": "blocked",
    "skipped": "skipped",
    "failed": "failed",
    "running": "running",
    "pending": "waiting",
}
_REQUEST_STATES = {
    "received": "waiting",
    "interpreting": "waiting for interpretation",
    "ready": "selected",
    "running": "running",
    "waiting": "waiting",
    "needs_clarification": "needs clarification",
    "succeeded": "completed",
    "refused": "refused",
    "failed": "failed",
    "blocked": "blocked",
    "superseded": "superseded",
}
# What happened and what the author can change, per refusal reason. Every code
# that can reach `refusal` needs an entry: the interpreter's `REASONS`
# (comment_contract) and the live guard's codes (comment_guard,
# comment_recovery). 2026-12-03: the interpreter's `unsupported` had no entry
# (the table said `unsupported_request`), so `@autop run integration_gate` on
# a customer pull request got the bare generic sentence and nobody could tell why.
_SUPPORTED = (
    "`@autop` can code, review, explain the target's current state, code and "
    "then review, or review, fix and review again. It does not run arbitrary "
    "commands or scripts and report their output; ask for coding work that "
    "runs them instead"
)
_POLICY_HOLD = (
    "The target is held by its current project policy: a hold label such as "
    "`needs-human`, an open blocker, a held parent, or an open project "
    "incident. Clear the hold first."
)
_ROLE_ROUTE_HINT = (
    " A write user can still request a review with `@autop-reviewer <note>` "
    "or changes with `@autop-coder <request>`."
)
_REFUSALS = {
    "unsupported": (
        "Autop's interpreter read this request as an operation `@autop` does not "
        f"support. {_SUPPORTED}."
    ),
    "unsupported_request": (
        f"That operation is not supported by `@autop` on this target. {_SUPPORTED}."
    ),
    "insufficient_context": (
        "Autop's interpreter could not tell from the comment and the target's "
        "current facts what work to do. Name the change, review or question "
        "directly in one comment."
    ),
    "access_denied": (
        "Current repository write access could not be verified for the comment "
        "author. Only people with write access can start `@autop` work."
    ),
    "policy_hold": _POLICY_HOLD,
    "policy_hold_needs_human_pr": _POLICY_HOLD,
    "policy_refused": (
        "The requested work is not allowed by the target's current project policy."
    ),
    "policy_unavailable": (
        "Current target policy could not be verified (GitHub or project settings "
        "were unreadable), so Autop did not risk starting work. Try again shortly."
    ),
    "target_changed": (
        "The target changed (it moved, closed or its linked pull request changed) "
        "before the request could run."
    ),
    "target_head_changed": (
        "The pull request's head commit changed before the request could run."
    ),
    "source_changed": "The original comment changed; this request was superseded.",
    "source_unavailable": (
        "The original comment is no longer readable; this request was superseded."
    ),
}
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}")


def _field(request: Mapping[str, Any], name: str) -> Any:
    value = request.get(name)
    if value is None:
        raise ValueError(f"comment request has no {name}")
    return value


def marker(request: Mapping[str, Any], outcome: str) -> str:
    request_id = str(_field(request, "id"))
    revision = int(_field(request, "revision"))
    safe_outcome = "-".join(
        part for part in outcome.casefold().split("-") if part.isalnum()
    )
    if not valid_uuid(request_id) or revision < 1 or not safe_outcome:
        raise ValueError("invalid comment reply identity")
    return (
        "<!-- autop-comment-reply "
        f"request={request_id} revision={revision} outcome={safe_outcome} -->"
    )


def _permalink(request: Mapping[str, Any]) -> str:
    value = str(_field(request, "source_permalink"))
    parsed = urlsplit(value)
    surface = str(_field(request, "source_surface"))
    source_id = int(_field(request, "source_id"))
    number = int(_field(request, "number"))
    shapes = {
        "issue_comment": ({"issues", "pull"}, f"issuecomment-{source_id}"),
        "review_body": ({"pull"}, f"pullrequestreview-{source_id}"),
        "review_comment": ({"pull"}, f"discussion_r{source_id}"),
    }
    shape = shapes.get(surface)
    path = parsed.path.split("/")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not _URL_HOST.fullmatch(parsed.hostname)
        or parsed.netloc.casefold() != parsed.hostname.casefold()
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or source_id < 1
        or number < 1
        or shape is None
        or len(path) != 5
        or path[0]
        or not _URL_NAME.fullmatch(path[1])
        or not _URL_NAME.fullmatch(path[2])
        or path[3] not in shape[0]
        or path[4] != str(number)
        or parsed.fragment != shape[1]
    ):
        raise ValueError("comment request has invalid source permalink")
    return value


def _body(request: Mapping[str, Any], outcome: str, text: str) -> tuple[str, str]:
    token = marker(request, outcome)
    permalink = _permalink(request)
    prefix = f"{MARKER}\n{token}\n"
    suffix = f"\n\n[Original request]({permalink})"
    clean = redact_text("\n".join(line.rstrip() for line in text.splitlines()).strip())
    available = MAX_BODY - len(prefix) - len(suffix)
    if available < 1:
        raise ValueError("comment reply identity exceeds body bound")
    if len(clean) > available:
        if available <= len(_TRUNCATED):
            clean = _TRUNCATED[:available]
        else:
            clean = clean[: available - len(_TRUNCATED)].rstrip() + _TRUNCATED
    return token, f"{prefix}{clean}{suffix}"


def intent(request: Mapping[str, Any], outcome: str, text: str) -> Planned:
    """Return the existing reconciled ``comment_once`` publication intent."""
    token, body = _body(request, outcome, text)
    return Planned(
        "comment_once",
        f"comment-reply:{_field(request, 'id')}:{_field(request, 'revision')}:{outcome}",
        repo_id=int(_field(request, "repo_id")),
        number=int(_field(request, "number")),
        payload={"body": body, "token": token},
    )


def explanation(
    request: Mapping[str, Any],
    projection: Projection,
    fact_ids: Sequence[str] | None = None,
) -> Planned:
    selected = (
        set(fact_ids)
        if fact_ids is not None
        else {fact.id for fact in projection.facts}
    )
    fact_lines = [f"- {fact.text}" for fact in projection.facts if fact.id in selected]
    if not fact_lines:
        fact_lines = ["- No requested target facts were available."]
    lines = []
    if projection.unavailable:
        lines.append(f"- Unavailable: {', '.join(projection.unavailable)}.")
    lines.extend(fact_lines)
    return intent(request, "explanation", "Observed target facts:\n" + "\n".join(lines))


def clarification(
    request: Mapping[str, Any],
    *,
    question: str | None = None,
    interpreter: str | None = None,
) -> Planned:
    if question:
        focused = redact_text(" ".join(question.split()), max_len=MAX_QUESTION)[
            :MAX_QUESTION
        ]
        focused = (
            focused.replace("<!--", "<\u200b!--")
            .replace("@", "@\u200b")
            .replace("](", "]\u200b(")[:MAX_QUESTION]
        )
        if not focused:
            raise ValueError("clarification question is empty")
        text = f"Autop needs one clarification before starting work: {focused}"
        outcome = "clarification"
    elif interpreter == "waiting":
        text = "Autop is waiting for a compatible interpreter; no work has started."
        outcome = "waiting"
    else:
        text = "Autop could not interpret this request, so no work was started."
        outcome = "interpretation-failed"
    text += " Post a new self-contained `@autop` comment with the resolved request."
    return intent(request, outcome, text)


def selected(request: Mapping[str, Any]) -> Planned:
    template = str(request.get("template") or "")
    roles = {
        "code": "Coder",
        "review": "Reviewer",
        "explain": "ATC explanation",
        "code_review": "Coder, then Reviewer",
        "review_fix_review": "Reviewer, conditional Coder repair, then Reviewer",
    }.get(template)
    if roles is None:
        raise ValueError("comment request has invalid template")
    target = f"{request.get('target_kind', 'target')} #{int(_field(request, 'number'))}"
    return intent(request, "selected", f"Selected: {roles} for {target}.")


def refusal(request: Mapping[str, Any], reason_code: str) -> Planned:
    text = _REFUSALS.get(reason_code)
    if text is None:
        # An unmapped code still names itself when it is a bare identifier, so a
        # gap in the table above is visible in the thread, never free text.
        code = (
            f" (reason `{reason_code}`)" if _REASON_CODE.fullmatch(reason_code) else ""
        )
        text = f"Autop could not safely perform this request{code}."
    if (
        reason_code == "policy_hold_needs_human_pr"
        and request.get("target_kind") == "pr"
    ):
        text += _ROLE_ROUTE_HINT
    text += " No work was started. Post a new self-contained `@autop` comment after resolving it."
    return intent(request, "refused", text)


def summary(request: Mapping[str, Any]) -> Planned:
    steps = request.get("steps")
    if (
        not isinstance(steps, Sequence)
        or isinstance(steps, (str, bytes))
        or len(steps) > 3
    ):
        raise ValueError("comment request has invalid stages")
    lines = []
    for ordinal, step in enumerate(steps, 1):
        if not isinstance(step, Mapping):
            raise ValueError("comment request has invalid stages")
        action = _STAGE_LABELS.get(str(step.get("action")))
        state = _PUBLIC_STATES.get(str(step.get("state")))
        if action is None or state is None:
            raise ValueError("comment request has invalid stages")
        lines.append(f"{ordinal}. {action}: **{state}**")
    state = str(request.get("state") or "")
    text = f"Request outcome: **{_REQUEST_STATES.get(state, 'unknown')}**."
    if lines:
        text += "\n\n" + "\n".join(lines)
    return intent(request, "terminal", text)
