"""Normalize unified ``@autop`` comments without dispatching role jobs."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import re
from typing import Any

from atc.db import Conflict
from atc.flows import comment_activation, comment_commands, comment_guard
from atc.flows.outcomes import MARKER
from atc.store import actions as outbox
from atc.store.comment_requests import CommentRequestStore

_LEADING_HANDLE = re.compile(r"@autop(?=\s|$)", re.IGNORECASE)
_ROLE_HANDLE = re.compile(r"@autop-(?:coder|reviewer|atc)\b", re.IGNORECASE)
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
MIXED_HANDLES = "mixed_handles"
EMPTY_REQUEST = "empty_request"


@dataclasses.dataclass(frozen=True)
class Invocation:
    surface: str
    source_id: int
    author: str
    digest: str
    updated_at: dt.datetime | None
    permalink: str
    number: int
    target_kind: str
    instruction: str
    template: str | None
    mixed_handles: bool

    @property
    def source_identity(self) -> comment_guard.SourceIdentity:
        """The bounded identity later guard passes may trust, but not authorize."""
        return comment_guard.SourceIdentity(
            surface=self.surface,
            id=self.source_id,
            author=self.author,
            digest=self.digest,
            updated_at=self.updated_at,
            permalink=self.permalink,
            number=self.number,
            target_kind=self.target_kind,
        )


@dataclasses.dataclass(frozen=True)
class ValidatedInvocation:
    invocation: Invocation
    validation: comment_guard.GuardResult


@dataclasses.dataclass(frozen=True)
class Activation:
    state: str
    revision: int
    job_id: str | None = None


def _fenced(planned: outbox.Planned, request: Any) -> outbox.Planned:
    return dataclasses.replace(
        planned,
        payload={
            **planned.payload,
            "request_id": str(request["id"]),
        },
    )


def attach_validation(
    invocation: Invocation, validation: comment_guard.GuardResult
) -> ValidatedInvocation:
    """Bind a result only to the exact normalized source it revalidated."""
    if validation.source != invocation.source_identity:
        raise ValueError("validation belongs to a different comment source")
    return ValidatedInvocation(invocation, validation)


def activate(
    svc: Any,
    project: Any,
    repo_id: int,
    request: dict[str, Any],
    validated: ValidatedInvocation,
) -> Activation:
    """Durably connect a received request to stages or interpretation."""
    from atc.flows import (
        comment_coordinator,
        comment_facts,
        comment_interpret,
        comment_replies,
        followups,
    )
    from atc.flows.review import Reads
    from atc.github import issues

    store = CommentRequestStore(svc.database(), project.workspace_id)
    template = (
        request.get("template")
        if request["state"] == "ready"
        else validated.invocation.template
    )
    expected = int(request["revision"])
    if request["state"] == "ready" and request.get("steps"):
        return Activation("ready", expected)
    if request["state"] not in {"received", "ready"}:
        return Activation(str(request["state"]), expected)
    if template is not None:
        if template == "explain":
            reads = Reads(svc, project, repo_id)
            target = issues.issue(
                svc.github, reads.token, reads.repo, request["number"]
            )
            projection = comment_facts.project(reads.repo, target)
            with svc.database().transaction() as conn:
                row = store._row(conn, str(request["id"]), lock=True)
                if row["revision"] != expected or row["state"] not in {
                    "received",
                    "ready",
                }:
                    raise Conflict("comment request revision or state changed")
                updated = store.transition(
                    conn,
                    str(request["id"]),
                    expected,
                    (("received", "ready"), "succeeded"),
                )
                reply = _fenced(
                    comment_replies.explanation(updated, projection), updated
                )
                outbox.plan(
                    conn,
                    project.workspace_id,
                    project.id,
                    f"comment-request:{request['id']}",
                    [reply],
                )
            return Activation("succeeded", expected + 1)
        number = (
            validated.validation.review_target
            if template == "review" and validated.validation.review_target
            else validated.invocation.number
        )
        specs = comment_coordinator.stage_specs(
            template,
            validated.invocation.target_kind,
            number,
            validated.validation.target_head,
        )
        with svc.database().transaction() as conn:
            row = store._row(conn, str(request["id"]), lock=True)
            if row["revision"] != expected or row["state"] not in {
                "received",
                "ready",
            }:
                raise Conflict("comment request revision or state changed")
            for spec in specs:
                conn.execute(
                    "INSERT INTO comment_request_steps "
                    "(workspace_id, request_id, ordinal, action, condition, "
                    "target_number, target_head, source_revision) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        project.workspace_id,
                        request["id"],
                        spec["ordinal"],
                        spec["action"],
                        spec.get("condition"),
                        spec.get("target_number"),
                        spec.get("target_head"),
                        expected + 1,
                    ),
                )
            updated = store.transition(
                conn,
                str(request["id"]),
                expected,
                (("received", "ready"), "ready"),
            )
            conn.execute(
                "UPDATE comment_requests SET target_head = %s WHERE workspace_id = %s "
                "AND id = %s",
                (
                    specs[0].get("target_head"),
                    project.workspace_id,
                    request["id"],
                ),
            )
            selected = _fenced(comment_replies.selected(updated), updated)
            outbox.plan(
                conn,
                project.workspace_id,
                project.id,
                f"comment-request:{request['id']}",
                [selected],
            )
        return Activation("ready", expected + 1)

    if request["state"] != "received":
        return Activation(str(request["state"]), expected)
    pending = {
        **request,
        "revision": expected + 1,
        "target_head": validated.validation.target_head,
    }
    job = comment_interpret.build_job(
        svc,
        project,
        repo_id,
        request=pending,
        instruction=validated.invocation.instruction,
    )
    with svc.database().transaction() as conn:
        store.transition(
            conn,
            str(request["id"]),
            expected,
            (("received",), "waiting"),
        )
        conn.execute(
            "UPDATE comment_requests SET target_head = %s WHERE workspace_id = %s "
            "AND id = %s",
            (
                validated.validation.target_head,
                project.workspace_id,
                request["id"],
            ),
        )
        created = followups.create_in(conn, svc, project, job)
        waiting = _fenced(
            comment_replies.clarification(pending, interpreter="waiting"), pending
        )
        outbox.plan(
            conn,
            project.workspace_id,
            project.id,
            f"comment-request:{request['id']}",
            [waiting],
        )
    return Activation("waiting", expected + 1, created.id)


def _visible_text(text: str) -> str:
    """Text outside the contract's quote and valid code boundaries."""
    visible, fence = [], None
    for line in text.splitlines():
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        opening = re.match(r"(`{3,}|~{3,})(.*)$", stripped) if indent <= 3 else None
        if opening and opening.group(1).startswith("`") and "`" in opening.group(2):
            opening = None
        if fence:
            if indent <= 3 and re.fullmatch(
                rf"{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", stripped
            ):
                fence = None
            visible.append("")
        elif opening:
            fence = opening.group(1)
            visible.append("")
        elif line.startswith("\t") or indent >= 4 or stripped.startswith(">"):
            visible.append("")
        else:
            visible.append(_CODE_SPAN.sub(" ", line))
    return "\n".join(visible)


def scan(body: str) -> tuple[str, bool] | None:
    """Return the complete instruction and whether legacy roles are mixed."""
    offset = 0
    for raw in body.splitlines(keepends=True):
        if raw.strip():
            first = raw.rstrip("\r\n")
            break
        offset += len(raw)
    else:
        return None
    stripped = first.lstrip(" ")
    indent = len(first) - len(stripped)
    if first.startswith("\t") or indent > 3 or stripped.startswith((">", "`", "~~~")):
        return None
    match = _LEADING_HANDLE.match(stripped)
    if match is None:
        return None
    end = offset + indent + match.end()
    instruction = body[end:].strip()
    return instruction, bool(_ROLE_HANDLE.search(_visible_text(body)))


def _time(value: Any) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def normalize(
    event: str, action: str | None, payload: dict[str, Any]
) -> Invocation | None:
    """Normalize one supported created/submitted human comment surface."""
    if event == "issue_comment" and action == "created":
        item, target = payload.get("comment") or {}, payload.get("issue") or {}
        surface = "issue_comment"
        target_kind = "pr" if "pull_request" in target else "issue"
    elif event == "pull_request_review" and action == "submitted":
        item, target = payload.get("review") or {}, payload.get("pull_request") or {}
        surface, target_kind = "review_body", "pr"
    elif event == "pull_request_review_comment" and action == "created":
        item, target = payload.get("comment") or {}, payload.get("pull_request") or {}
        surface, target_kind = "review_comment", "pr"
    else:
        return None
    body, user = str(item.get("body") or ""), item.get("user") or {}
    author = str(user.get("login") or "")
    if (
        not author
        or author.lower().endswith("[bot]")
        or str(user.get("type") or "").lower() == "bot"
        or MARKER in body
    ):
        return None
    parsed = scan(body)
    if parsed is None:
        return None
    instruction, mixed = parsed
    return Invocation(
        surface=surface,
        source_id=int(item.get("id") or 0),
        author=author,
        digest=hashlib.sha256(body.encode()).hexdigest(),
        updated_at=_time(
            item.get("updated_at") or item.get("submitted_at") or item.get("created_at")
        ),
        permalink=str(item.get("html_url") or ""),
        number=int(target.get("number") or 0),
        target_kind=target_kind,
        instruction=instruction,
        template=None if mixed else comment_commands.match(instruction),
        mixed_handles=mixed,
    )


def active_invocation(d: Any) -> Invocation | None:
    return (
        normalize(d.event, d.action, d.payload)
        if comment_activation.enabled()
        else None
    )


def acknowledgement(
    invocation: Invocation, request_id: str, repo_id: int
) -> outbox.Planned | None:
    """The immediate `eyes` on an accepted comment, before any slow guard read.

    None for a review body: GitHub's REST API has no reactions on those.
    """
    kind = {"issue_comment": "issue", "review_comment": "review"}.get(
        invocation.surface
    )
    if kind is None:
        return None
    return outbox.Planned(
        outbox.COMMENT_ACK,
        f"comment-ack:{request_id}",
        repo_id=repo_id,
        number=invocation.number,
        payload={
            "comment_id": invocation.source_id,
            "comment_kind": kind,
            "content": "eyes",
            "author": invocation.author,
        },
    )


def consume(w: Any, d: Any, invocation: Invocation | None = None) -> bool:
    """Consume a match and stage request plus advancement in one transaction."""
    invocation = invocation or active_invocation(d)
    if invocation is None:
        return False
    if not all(
        (
            invocation.source_id,
            invocation.number,
            invocation.updated_at,
            invocation.permalink,
        )
    ):
        w.note("unified comment malformed — consumed without work")
        return True

    def persist(conn: Any) -> None:
        clarification = invocation.mixed_handles or not invocation.instruction
        request = CommentRequestStore(w.svc.database(), w.project.workspace_id).create(
            conn,
            w.project.id,
            w.repo_id,
            {
                "source_surface": invocation.surface,
                "source_id": invocation.source_id,
                "source_author": invocation.author,
                "source_digest": invocation.digest,
                "source_updated_at": invocation.updated_at,
                "source_permalink": invocation.permalink,
                "number": invocation.number,
                "target_kind": invocation.target_kind,
                "template": invocation.template,
                "state": ("needs_clarification" if clarification else "received"),
                "reason": (
                    MIXED_HANDLES
                    if invocation.mixed_handles
                    else EMPTY_REQUEST
                    if not invocation.instruction
                    else None
                ),
            },
            steps=(),
        )
        request_id, revision = str(request["id"]), int(request["revision"])
        # Creation and its first intent are atomic. A later replay can find an
        # already-advanced request, but must never purchase its next action.
        if revision != 1:
            return
        if clarification:
            token = (
                "<!-- autop-comment-clarification "
                f"request={request_id} revision={revision} -->"
            )
            problem = (
                "multiple explicit role handles"
                if invocation.mixed_handles
                else "no instruction after the handle"
            )
            body = (
                f"{MARKER}\n{token}\nAutop found {problem} in "
                f"[this request]({invocation.permalink}), so no work was started. "
                "Post a new self-contained `@autop` comment with one clear request."
            )
            planned = outbox.Planned(
                "comment_once",
                f"comment-clarification:{request_id}:{revision}",
                repo_id=w.repo_id,
                number=invocation.number,
                payload={"body": body, "token": token},
            )
            planned = _fenced(planned, request)
        else:
            planned = outbox.Planned(
                "comment_advance",
                f"comment-advance:{request_id}:{revision}",
                repo_id=w.repo_id,
                number=invocation.number,
                payload={"request_id": request_id, "revision": revision},
            )
            ack = acknowledgement(invocation, request_id, w.repo_id)
            if ack is not None:
                # Its own group: a failed or retried reaction must never hold
                # or skip the request's work.
                outbox.plan(
                    conn, w.project.workspace_id, w.project.id, ack.dedup, [ack]
                )
        outbox.plan(
            conn,
            w.project.workspace_id,
            w.project.id,
            f"comment-request:{request_id}",
            [planned],
        )

    w.ops.append(persist)
    suffix = " (mixed handles)" if invocation.mixed_handles else ""
    w.note(f"unified {invocation.surface} consumed{suffix}")
    return True


def refuse_ambiguous_project(w: Any, d: Any, invocation: Invocation) -> None:
    """Plan one safe response when no unique project owns intake."""
    from atc.github import reads

    if not invocation.number or not invocation.source_id:
        w.note("ambiguous unified comment malformed — consumed without work")
        return
    if not reads.has_write_access(w.svc.github, w.token, w.repo, invocation.author):
        w.note("ambiguous unified comment author is not authorized")
        return
    token = (
        "<!-- autop-comment-project-ambiguous "
        f"source={invocation.surface}:{invocation.source_id} -->"
    )
    body = (
        f"{MARKER}\n{token}\nAutop could not safely select one eligible project "
        "for this request, so no work was started. Check the repository's Autop "
        "project coverage, then post a new self-contained `@autop` comment."
    )
    w.act(
        f"intake:{d.delivery}",
        [
            outbox.Planned(
                "comment_once",
                f"comment-project-ambiguous:{w.repo_id}:{invocation.surface}:{invocation.source_id}",
                repo_id=w.repo_id,
                number=invocation.number,
                payload={"body": body, "token": token},
            )
        ],
    )
    w.note("unified comment consumed: project resolution ambiguous")
