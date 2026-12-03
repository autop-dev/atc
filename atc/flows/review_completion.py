"""The plane half of the address-review completion contract (core 829afa7).

The runner observes the completion effect (2b3bc73 #508: an exact pushed PR
head, or a fresh trusted coder reply with both completion markers, the
trigger-comment marker and a `NO_CHANGE:` reason) and reports it as
`completion: {effect, reply_id}`. What stays here:

* **The handled-trigger record** (ae8fb3d #431, kept by 2b3bc73): a verified
  no-change reply id is recorded against the human comment — or, for a
  formal review body, the review (spec 301 / D94, core 7e4261d
  `review:<id>`) — that triggered the round, so a redelivery of that
  trigger cannot buy another run. The
  core wrote `address-review-replies.json`; Autop writes one evidence row in
  `retry_state` (workspace- and project-scoped, `counters`) inside the
  settle transaction, after the lease/epoch check — never on a stale report.
  Intake reads it before any queue or label work (`intake_pr`). Only a
  `reply` effect is recorded: a pushed head moved the PR, and the legacy
  all-DECLINED table carried no id (as the core).
* **Start failures** (2e83b2d #438 renamed the @48839d0 `agent_fast_exit`):
  two start failures consumed no review attempt; the plane refunds the
  claim's charge. Runners from before this change still report the old name.
* **The completion hand-off** (66ffb7a #501): after the one resumed turn, or
  when the route cannot resume, the runner reports `completion_handoff`; the
  plane posts one marker reply as Autop ATC (D31) next to the `needs-human`
  escalation, and the feedback stays unconsumed. The reply is deliberately
  not a NO_CHANGE declaration and carries no completion marker, so it can
  never satisfy a later completion check.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from atc.store import counters

MARKER = "<!-- autop -->"
START_FAILED_SUBTYPES = frozenset({"agent_start_failed", "agent_fast_exit"})
START_FAILED_POLICY = "review-response-agent-start-failed"
HANDOFF_POLICY = "review-response-completion-continuation-failed"
HANDOFF_BODY = (
    f"{MARKER}\n"
    "Autop could not complete the required review response after one bounded "
    "continuation. The feedback remains unresolved and this PR now needs human "
    "attention; inspect the run log before replying or pushing a resolution."
)
# The core's `_address_review_comment_id` alphabet: REST ids are integers,
# GraphQL ids opaque. Anything else is runner-supplied noise and not recorded.
_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")


# The trigger kinds: a conversation comment (`issue`), an inline review
# comment (`review`, D79's name — kept so existing records stay readable) and
# a formal review body (`pull_request_review`, the packet's own name for that
# surface). Each is a separate GitHub id sequence; the core's 7e4261d
# `comment:<id>` / `review:<id>` split is this same idea one level coarser.
REVIEW_BODY = "pull_request_review"


def handled_key(repo: str, pr: int, comment_id: Any, kind: str = "issue") -> str:
    """Keyed by trigger kind as well: conversation comments, inline review
    comments and formal reviews are separate GitHub id sequences (the core
    keyed on the id alone until 7e4261d)."""
    kind = kind if kind in {"review", REVIEW_BODY} else "issue"
    return f"review-comment-handled:{repo}#{pr}:{kind}:{comment_id}"


def trigger_of(packet: Mapping[str, Any]) -> tuple[str, str] | None:
    """The round's (id, kind), or None. A comment is the authority when both
    ids are present (7e4261d): it is what actually invoked the coder."""
    comment = _safe_id(packet.get("trigger_comment_id"))
    if packet.get("trigger_comment_id") is not None:
        kind = str(packet.get("comment_kind") or "")
        return (comment, "review" if kind == "review" else "issue") if comment else None
    review = _safe_id(packet.get("review_id"))
    return (review, REVIEW_BODY) if review else None


def _safe_id(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    text = str(value)
    return text if _ID.fullmatch(text) else ""


def record_handled(conn: Any, job, detail: Mapping[str, Any]) -> bool:
    """Bind the round's trigger (comment or review) to its verified
    no-change reply. Called only for a successful report, in the settle
    transaction."""
    trigger = trigger_of(job.packet)
    completion = detail.get("completion")
    if trigger is None or not isinstance(completion, Mapping):
        return False
    reply = _safe_id(completion.get("reply_id"))
    if completion.get("effect") != "reply" or not reply:
        return False
    counters.set_evidence(
        conn,
        job.workspace_id,
        job.project_id,
        handled_key(job.repo, job.number, *trigger),
        {"reply_id": reply, "job_id": job.id},
    )
    return True
