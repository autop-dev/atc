"""The authoring filing's outbox actions (control spec 042 US13, S13.1 to
S13.3), planned by `flows.authoring_filing` and run by `atc.actions` as
Autop ATC with the ATC installation token only:

* `authoring_issue` — reconcile by the body marker `Autop-authoring:
  <session>/<index>` over every issue this bot created (any state, any
  labels: closing or relabelling never hides it; an entry read without its
  body or creator fails the step), else ensure the labels and create the
  issue with a `Blocked-by:` line per proposal-index blocker filed before
  it (S4.2 order is kept, FR-022); an answer without its number or node id
  records the item's error and retries (the marker finds a created issue);
  the number is saved on the row, then requested assignees are added in one
  fenced best-effort write whose accepted logins or error are saved before
  the card (Todo
  and Priority, each stage saved on the row: a failed board write, or a
  Priority field without the item's option, records the item's error and
  retries with the saved issue), and the item's result goes to
  `filing.items` (an error too, so the console shows it);
* `authoring_branch` — an integration branch from the default branch's
  head; an existing branch (read back after a 422) is kept untouched;
* `authoring_link` — the `Blocked-by:` line of each proposal-index blocker
  filed after the issue, appended to the body as just read (only missing
  lines, the rest kept as is; a body read without its text fails the step,
  and a version someone saved between that read and the write, found in
  the edit history, is written again with the lines; each write's digests
  are saved on the row before it, so a retry after a crash or a failed
  history read reconciles it first, and a person is told, once, of a
  version it cannot restore safely), the native sub-issue
  to the parent (a 422 is done only when the parent's sub-issues hold the
  child) and blocked-by per reference (read first, written only when
  missing; an issue read without its id fails the step); a failed link
  records the item's error beside its issue in `filing.items`;
* `authoring_merge` — the pinned commit into the control repository's
  default branch (fast-forward when possible, else a merge commit), also
  when the branch is already gone, then the branch's deletion at that
  commit; a refusal is a `plane` message and `filing.merge`, never a
  failure of the filing;
* `authoring_branch_delete` — a discarded proposal's branch, only while its
  head is the commit recorded at discard (none recorded: kept).

Every write is fenced on the row's live claim (an item's error is recorded
in one transaction holding it), and a branch is deleted
only at the head it was read at (`refs.delete_branch_at`). Each action's
audit event, filing record and message commit with its completion under
that claim. After an issue or link step the session becomes `filed` once
every item has its issue and every issue and link step is done.
"""

from __future__ import annotations

import functools
import hashlib
import re
from typing import Any

from psycopg.types.json import Jsonb

from atc.flows.authoring_filing import markers
from atc.github import board, issues, refs
from atc.github.board import BoardError
from atc.github.client import GitHubError, GitHubUnavailable
from atc.store import actions as store
from atc.store.authoring import AuthoringStore, Session

# A create needs more lease left than its POST can take (as the follow-up
# task's): a reclaiming executor never searches before the issue exists.
CREATE_LEASE_LEFT_SECONDS = 120
LABELS = {
    "autop": ("1d76db", "Worked by Autop / eligible for CI auto-fix"),
    "epic": ("5319e7", "An epic: its stories are sub-issues"),
    "human-task": ("d93f0b", "Work only a human can do"),
    "P0": ("b60205", "Priority 0"),
    "P1": ("d93f0b", "Priority 1"),
    "P2": ("fbca04", "Priority 2"),
    "P3": ("c2e0c6", "Priority 3"),
}
_REF = re.compile(r"([A-Za-z0-9-]+/[A-Za-z0-9._-]+)#([1-9][0-9]*)")
STEPS = ("authoring_issue", "authoring_link")


class _Lapsed(GitHubUnavailable):
    """The claim lapsed before a write: back to the outbox's retry."""

    def __init__(self) -> None:
        super().__init__(0, "a write (the action's claim lapsed)")


def _fence(ctx, a: store.Action, left_seconds: int = 0) -> None:
    if not store.claim_current(ctx.svc.database(), a, left_seconds=left_seconds):
        raise _Lapsed()


def _record_error(
    ctx, a: store.Action, ws: AuthoringStore, index: int, entry: dict[str, str]
) -> None:
    """The item's last error, recorded in one transaction with the check of
    the live claim (a reclaimed attempt never overwrites a newer result)."""
    with ctx.svc.database().transaction() as conn:
        if store.hold_claim(conn, a):
            ws.record_filing(a.payload["session_id"], {index: entry}, conn=conn)


def _session(ctx, a: store.Action) -> tuple[AuthoringStore, Session]:
    from atc.actions import _Skip

    ws = AuthoringStore(ctx.svc.database(), a.workspace_id)
    session = ws.get(str(a.payload["session_id"]))
    if session.project_id != a.project_id:
        raise _Skip("the session belongs to another project")
    if str(a.payload.get("repo") or "").lower() != ctx.repo.lower():
        raise _Skip("the target repository is not the action's")
    return ws, session


def _audit(conn: Any, a: store.Action, result: dict[str, Any]) -> None:
    detail = {"action_id": a.id, "project_id": a.project_id, "result": result}
    for key in ("session_id", "index", "repo", "branch"):
        if key in a.payload:
            detail[key] = a.payload[key]
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (a.workspace_id, a.kind, Jsonb(detail)),
    )


def _settle(
    ctx,
    a: store.Action,
    ws: AuthoringStore,
    result: dict,
    *,
    message: str | None = None,
    **filing,
):
    """Complete the row with the step's outcome, its audit event, its
    filing record and `message` in one transaction under the live claim (a
    lapsed one records nothing), then `filed` when every item has an issue
    and no other issue or link step is left."""
    with ctx.svc.database().transaction() as conn:
        if not store.complete(conn, a, result):
            raise _Lapsed()
        if message:
            ws.add_message(a.payload["session_id"], "plane", message, conn=conn)
        if filing:
            ws.record_filing(a.payload["session_id"], conn=conn, **filing)
        _audit(conn, a, result)
        if a.kind not in STEPS:
            return result
        session = ws.get(a.payload["session_id"], conn=conn)
        items = (session.filing or {}).get("items") or {}
        count = len((session.proposal or {}).get("items") or ())
        left = conn.execute(
            "SELECT 1 FROM plane_actions WHERE workspace_id = %s AND group_key = %s "
            "AND kind = ANY(%s) AND id <> %s AND state <> 'done' LIMIT 1",
            (a.workspace_id, f"authoring:{session.id}", list(STEPS), a.id),
        ).fetchone()
        complete = all((items.get(str(i)) or {}).get("issue") for i in range(count))
        if session.state == "filing" and complete and left is None:
            ws.transition(conn, session.id, ("filing",), "filed")
    return result


def _find(ctx, marker: str) -> dict[str, Any] | None:
    # Creator and existence never change: a create closed or relabelled
    # before its number was saved is still found.
    for item in ctx.svc.github.paginate_list(
        f"/repos/{ctx.repo}/issues",
        params={"state": "all", "creator": ctx.bot},
        bearer=ctx.token,
        what="GET /repos/{repo}/issues?creator={bot}",
    ):
        if "pull_request" in item:
            continue
        user = item.get("user")
        author = user.get("login") if isinstance(user, dict) else None
        if "body" not in item or not isinstance(author, str) or not author:
            # Read as a nonmatch, an issue created before a crash would be
            # created again (FR-026): unreadable, the step retries.
            raise GitHubError(
                200, "GET /repos/{repo}/issues?creator={bot} (without body or user)"
            )
        # Read as `assemble` accepted it (FR-026): a body that stated its
        # marker quoted or in another case got no canonical one appended.
        if author.lower() == ctx.bot.lower() and marker in markers(
            str(item["body"] or "")
        ):
            return item
    return None


def _card(ctx, a: store.Action, number: int, priority: str) -> str:
    """The issue's card with Status `Todo` and its Priority (FR-023), each
    stage saved on the row: a retry finishes the card an earlier attempt
    added, and a failed board write raises for the outbox's retry."""
    gh, token, db = ctx.svc.github, ctx.token, ctx.svc.database()
    done = dict(a.result)

    def save(step: dict[str, Any]) -> None:
        if not store.save_progress(db, a, step):
            raise _Lapsed()
        done.update(step)

    meta = board.meta(gh, token, ctx.org, ctx.board_number)
    if not done.get("card"):
        node, card = board.issue_board_item(
            gh, token, ctx.repo, number, ctx.board_node_id
        )
        if card is None:
            _fence(ctx, a)
            item, status = board.add_item(gh, token, meta["project_id"], node)
            if not item or item == "None":
                raise BoardError("addProjectV2ItemById returned no item")
        else:
            item, status = card["card_id"], card["status"]
        save({"card": item, "todo": status == "Todo"})
    if not done.get("todo"):
        _fence(ctx, a)
        board.set_status(gh, token, meta, done["card"], "Todo")
        save({"todo": True})
    option = meta["priority_options"].get(priority)
    if meta.get("priority_field"):
        if not option:  # FR-023: the field exists, so the card needs it
            raise BoardError(f"the board's Priority field has no option {priority}")
        _fence(ctx, a)
        board.set_single_select(
            gh, token, meta["project_id"], done["card"], meta["priority_field"], option
        )
    save({"board": done["card"]})
    return done["card"]


def _with_blockers(session: Session, body: str, blockers: Any) -> str:
    """`body` plus a `Blocked-by:` line per proposal-index blocker already
    filed and not stated (FR-023); one filed later is its link step's."""
    from atc.flows.authoring_filing import _values

    stated = set(_values(body, "Blocked-by"))
    items = (session.filing or {}).get("items") or {}
    filed = (_issue_of(session, i) for i in blockers or () if _filed(items, i))
    refs = (f"{r}#{n}" for r, n in filed)
    lines = [f"Blocked-by: {ref}" for ref in dict.fromkeys(refs) if ref not in stated]
    return "\n".join([body.rstrip(), *lines]) if lines else body


def _filed(items: dict[str, Any], index: int) -> bool:
    return bool((items.get(str(index)) or {}).get("issue"))


def _number_and_node(found: Any, what: str) -> tuple[int, str]:
    """The issue's number and node id; an answer without them is GitHub's
    failure, never a `KeyError` that skips the item's error."""
    number = found.get("number") if isinstance(found, dict) else None
    node = found.get("node_id") if isinstance(found, dict) else None
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise GitHubError(200, f"{what} (without a number)")
    if not isinstance(node, str) or not node:
        raise GitHubError(200, f"{what} (without a node_id)")
    return number, node


def issue(ctx, a: store.Action) -> dict[str, Any]:
    ws, session = _session(ctx, a)
    p, gh, token, db = a.payload, ctx.svc.github, ctx.token, ctx.svc.database()
    index = int(p["index"])

    def fence() -> None:
        _fence(ctx, a)

    number, node = a.result.get("issue"), a.result.get("node_id")
    try:
        if number is None:
            found = _find(ctx, f"{session.id}/{index}")
            what = "GET /repos/{repo}/issues?creator={bot}"
            if found is None:
                body = _with_blockers(session, str(p["body"]), p.get("blockers"))
                for name in p["labels"]:
                    color, description = LABELS[name]
                    issues.ensure_label(
                        gh, token, ctx.repo, name, color, description, fence
                    )
                _fence(ctx, a, CREATE_LEASE_LEFT_SECONDS)
                found = issues.create_issue(
                    gh,
                    token,
                    ctx.repo,
                    title=str(p["title"]),
                    body=body,
                    labels=list(p["labels"]),
                )
                what = "POST /repos/{repo}/issues"
            number, node = _number_and_node(found, what)
            if not store.save_progress(db, a, {"issue": number, "node_id": node}):
                raise _Lapsed()  # the marker finds this issue again
    except GitHubError as exc:
        _record_error(ctx, a, ws, index, {"error": str(exc)})
        raise
    ref = f"{ctx.repo}#{number}"
    wanted = list(p.get("assignees") or [])
    assignment = dict(a.result)
    if wanted and "assigned" not in assignment:
        _fence(ctx, a)
        try:
            got: list[str] | None = issues.add_assignees(
                gh, token, ctx.repo, number, wanted
            )
            progress: dict[str, Any] = {"assigned": got}
        except (GitHubUnavailable, GitHubError) as exc:
            got = None
            progress = {"assigned": [], "assign_error": str(exc)}
        if not store.save_progress(db, a, progress):
            raise _Lapsed()
        assignment.update(progress)
    if not a.result.get("board"):
        try:
            _card(ctx, a, number, str(p["board"]["priority"]))
        except (GitHubError, BoardError) as exc:  # retried, the issue kept
            text = f"{ref} is not on the board yet ({exc})"
            _record_error(ctx, a, ws, index, {"error": text})
            raise
    result = {"issue": number, "ref": ref, "note": "filed"}
    filing = {"issue": ref}
    if "assigned" in assignment:
        assigned = list(assignment["assigned"])
        filing["assignees"] = assigned
        if "assign_error" in assignment:
            filing["assign_error"] = assignment["assign_error"]
        else:
            got = {login.casefold() for login in assigned}
            not_assigned = [login for login in wanted if login.casefold() not in got]
            if not_assigned:
                filing["not_assigned"] = not_assigned
    return _settle(ctx, a, ws, result, items={index: filing})


def branch(ctx, a: store.Action) -> dict[str, Any]:
    ws, _ = _session(ctx, a)
    gh, token, p = ctx.svc.github, ctx.token, a.payload
    name, base = str(p["branch"]), str(p["base"])
    if refs.branch_sha(gh, token, ctx.repo, name) is not None:
        return _settle(ctx, a, ws, {"note": "kept: the branch exists"})
    sha = refs.branch_sha(gh, token, ctx.repo, base)
    if sha is None:
        raise GitHubError(404, "GET /repos/{repo}/git/ref/heads/{base}")
    _fence(ctx, a)
    made = refs.create_ref(gh, token, ctx.repo, f"refs/heads/{name}", sha)
    note = f"created from {base}" if made else "kept: the branch exists"
    return _settle(ctx, a, ws, {"note": note, "sha": sha})


def _issue_of(session: Session, ref: Any) -> tuple[str, int]:
    """`owner/repo#N` → (repo, N); a proposal index → its filed issue."""
    from atc.actions import _Skip

    if isinstance(ref, int) and not isinstance(ref, bool):
        items = (session.filing or {}).get("items") or {}
        ref = (items.get(str(ref)) or {}).get("issue")
        if not ref:
            raise _Skip("an item of this link has no issue yet")
    m = _REF.fullmatch(str(ref))
    if m is None:
        raise _Skip(f"not an issue reference: {ref!r}")
    return m.group(1), int(m.group(2))


def link(ctx, a: store.Action) -> dict[str, Any]:
    ws, session = _session(ctx, a)
    index = int(a.payload["index"])
    repo, number = _issue_of(session, index)
    ref = f"{repo}#{number}"
    try:
        done = _links(ctx, a, session, repo, number)
    except GitHubError as exc:  # retried: the item keeps its issue
        text = f"{ref} is not linked yet ({exc})"
        _record_error(ctx, a, ws, index, {"issue": ref, "error": text})
        raise
    result = {"issue": ref, "links": done}
    return _settle(ctx, a, ws, result, items={index: {"issue": ref}})


def _links(ctx, a: store.Action, session: Session, repo: str, number: int) -> list:
    from atc.flows.authoring_filing import _blockers

    gh, token, p = ctx.svc.github, ctx.token, a.payload
    child = issues.issue(gh, token, repo, number)
    done: list[str] = []
    # S4.2 order filed a blocker after this issue
    if _blocked_by_lines(ctx, a, session, repo, number, child, _blockers(p)):
        done.append("Blocked-by lines")
    if p.get("parent") is not None:
        parent_repo, parent = _issue_of(session, int(p["parent"]))
        child_id = _id(child, _ISSUE)
        link_token = ctx.token_for_repos(parent_repo, repo)
        _fence(ctx, a)
        refs.add_sub_issue(gh, link_token, parent_repo, parent, child_id)
        done.append(f"sub-issue of {parent_repo}#{parent}")
    blockers = [_issue_of(session, r) for r in p.get("blocked_by") or ()]
    listed = issues.blocked_by(gh, token, repo, number)
    have = {_id(b, f"{_ISSUE}/dependencies/blocked_by") for b in listed}
    for blocker_repo, blocker in blockers:
        blocker_id = _id(
            issues.issue(gh, ctx.token_for_repo(blocker_repo), blocker_repo, blocker),
            _ISSUE,
        )
        if blocker_id not in have:
            link_token = ctx.token_for_repos(repo, blocker_repo)
            _fence(ctx, a)
            issues.add_blocked_by(gh, link_token, repo, number, blocker_id)
            done.append(f"blocked by {blocker_repo}#{blocker}")
    return done


_ISSUE = "GET /repos/{repo}/issues/{number}"
# Body writes per link step when people keep editing between them.
BODY_WRITES = 3
# The row's record of a body write in flight: digests of the body read and
# the body written, saved before the PATCH (constitution III).
BODY_WRITE = "body_write"


def _id(found: Any, what: str) -> int:
    """An issue's database id; an answer without it is GitHub's failure,
    never a `KeyError` that skips the item's error (FR-006)."""
    value = found.get("id") if isinstance(found, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise GitHubError(200, f"{what} (without an id)")
    return value


def _body(found: Any) -> str:
    """The issue's body as read; one without it is GitHub's failure, never
    an empty body whose rewrite would drop the issue's text."""
    if (
        not isinstance(found, dict)
        or "body" not in found
        or not isinstance(found["body"], str | None)
    ):
        raise GitHubError(200, f"{_ISSUE} (without body)")
    return found["body"] or ""


def _digest(text: str) -> str:
    norm = text.replace("\r\n", "\n").strip()
    return hashlib.sha256(norm.encode()).hexdigest()


def _save(ctx, a: store.Action, step: dict[str, Any], drop=()) -> None:
    if not store.save_progress(ctx.svc.database(), a, step, drop=drop):
        raise _Lapsed()


class _Unshown(Exception):
    """The edit history shows the body written but not the version it
    replaced (out of the bounded read, or its text deleted): whether a
    person's version was overwritten is unknown, never "nothing lost"."""


def _unshown(repo: str, number: int) -> str:
    return (
        f"{repo}#{number}: Autop ATC's `Blocked-by:` write may have replaced "
        "a body version a person had just saved, and the issue's edit "
        "history no longer shows whether it did; check that history and "
        "restore a lost version if needed."
    )


def _overwritten(edits: list[dict[str, Any]], before: str, written: str) -> str | None:
    """The version someone saved between reading the body of digest `before`
    and writing the one of digest `written`: the edit just before ours in
    the history, None when it is one of the two. Raises `_Unshown` when the
    history has no text for it."""
    texts = [e.get("diff") for e in edits]
    ours = [
        i for i, t in enumerate(texts) if isinstance(t, str) and _digest(t) == written
    ]
    if not ours:
        raise GitHubError(200, "query IssueBodyEdits (without the body written)")
    prev = texts[ours[-1] - 1] if ours[-1] else None
    if not isinstance(prev, str):
        raise _Unshown()
    if _digest(prev) in (before, written):
        return None
    return prev


def _recover(ctx, a: store.Action, repo: str, number: int, current: str) -> str | None:
    """The version an earlier attempt's write overwrote (its digests saved
    before the PATCH: the attempt crashed or failed its history read), to
    write again; None when nothing was lost or the PATCH never landed (the
    whole history, every text kept, is without it). A body edited again
    since is never overwritten, nor one whose history no longer tells
    whether the write landed or what it replaced: a person gets a `plane`
    message instead (constitution III)."""
    pending = a.result[BODY_WRITE]
    edits, whole = issues.body_edits(ctx.svc.github, ctx.token, repo, number)
    landed = _digest(current) == pending.get("written")
    try:
        lost = _overwritten(
            edits, str(pending.get("before")), str(pending.get("written"))
        )
    except _Unshown:
        _escalate(ctx, a, _unshown(repo, number))
        return None
    except GitHubError:
        if landed:
            raise  # in the body, not in its history yet: read it again
        if whole:
            return None  # the write never reached GitHub
        _escalate(ctx, a, _unshown(repo, number))
        return None
    if lost is not None and not landed:
        _escalate(
            ctx,
            a,
            f"{repo}#{number}: Autop ATC's `Blocked-by:` write replaced a body "
            "version a person had just saved, and the body was edited again "
            "since; restore that version from the issue's edit history if needed.",
        )
        return None
    return lost


def _escalate(ctx, a: store.Action, text: str) -> None:
    """`text` as a `plane` message, committed with the end of the row's
    body-write record under the live claim: a retry after a crash never
    posts it again."""
    with ctx.svc.database().transaction() as conn:
        if not store.hold_claim(conn, a):
            raise _Lapsed()
        ws = AuthoringStore(ctx.svc.database(), a.workspace_id)
        ws.add_message(a.payload["session_id"], "plane", text, conn=conn)
        store.progress(conn, a, {}, drop=[BODY_WRITE])


def _blocked_by_lines(
    ctx, a: store.Action, session: Session, repo: str, number: int, child, blockers
) -> bool:
    """The missing `Blocked-by:` lines appended to the body as read. GitHub
    has no conditional body write, so the edit history is read back: a
    version someone saved between the read and the write is written again
    with the lines, so their edit is kept. Each write's digests are saved on
    the row before it: a retry reconciles an interrupted one first. A write
    whose replaced version the history no longer shows is reported once."""
    gh, token = ctx.svc.github, ctx.token
    before = _body(child)
    want = _with_blockers(session, before, blockers)
    pending = isinstance(a.result.get(BODY_WRITE), dict)
    if pending and (lost := _recover(ctx, a, repo, number, before)) is not None:
        want = _with_blockers(session, lost, blockers)
    if _digest(want) == _digest(before):
        if pending:
            _save(ctx, a, {}, drop=[BODY_WRITE])
        return False
    for _ in range(BODY_WRITES):
        _fence(ctx, a)
        step = {"before": _digest(before), "written": _digest(want)}
        _save(ctx, a, {BODY_WRITE: step})
        issues.edit_body(gh, token, repo, number, want)
        edits, _ = issues.body_edits(gh, token, repo, number)
        try:
            lost = _overwritten(edits, step["before"], step["written"])
        except _Unshown:
            _escalate(ctx, a, _unshown(repo, number))
            return True
        if lost is not None:
            before, want = want, _with_blockers(session, lost, blockers)
        if lost is None or _digest(want) == _digest(before):
            # nothing lost, or the lost version adds nothing to ours
            _save(ctx, a, {}, drop=[BODY_WRITE])
            return True
    raise GitHubError(200, "PATCH /repos/{repo}/issues/{number} (body kept changing)")


def merge(ctx, a: store.Action) -> dict[str, Any]:
    ws, session = _session(ctx, a)
    gh, token, p = ctx.svc.github, ctx.token, a.payload
    name, base = str(p["branch"]), str(p["base"])
    at = refs.branch_sha(gh, token, ctx.repo, name)
    # Only the commit confirm validated is merged, also when the branch is
    # gone: GitHub answers 204 when the default branch already has it.
    head = str(session.spec["sha"]) if session.spec else at
    if head is None:
        result = {"branch": name, "outcome": "branch already gone"}
        return _settle(ctx, a, ws, result, items={}, merge=result)
    try:
        _fence(ctx, a)
        if refs.fast_forward(gh, token, ctx.repo, base, head):
            outcome = "fast-forward"
        else:
            _fence(ctx, a)
            message = f"Merge {name} (authoring session {session.id})"
            made = refs.merge(
                gh, token, ctx.repo, base=base, head=head, message=message
            )
            outcome = "merged" if made else "already merged"
    except GitHubUnavailable:
        raise
    except GitHubError as exc:
        refused = {"branch": name, "outcome": f"refused: {exc}"}
        kept = (
            "it is kept for a person to merge"
            if at
            else f"it is gone: a person must merge its commit {head}"
        )
        text = (
            f"The authoring branch `{name}` was not merged into `{base}` "
            f"({exc}); {kept}."
        )
        return _settle(ctx, a, ws, refused, message=text, items={}, merge=refused)
    result = {"branch": name, "outcome": outcome, "sha": head}
    # A push after the pinned commit is kept: only that head is deleted.
    fence = functools.partial(_fence, ctx, a)
    if at is not None and (
        at != head or not refs.delete_branch_at(gh, token, ctx.repo, name, head, fence)
    ):
        result["note"] = "branch kept: it has a newer push"
    return _settle(ctx, a, ws, result, items={}, merge=result)


def branch_delete(ctx, a: store.Action) -> dict[str, Any]:
    ws, _ = _session(ctx, a)
    gh, token, p = ctx.svc.github, ctx.token, a.payload
    name = str(p["branch"])
    head = refs.branch_sha(gh, token, ctx.repo, name)
    if head is None:
        return _settle(ctx, a, ws, {"note": "already gone"})
    if head != p.get("sha"):  # without one, the head may be a later turn's
        return _settle(ctx, a, ws, {"note": "kept: a newer push", "sha": head})
    fence = functools.partial(_fence, ctx, a)
    if not refs.delete_branch_at(gh, token, ctx.repo, name, head, fence):
        return _settle(ctx, a, ws, {"note": "kept: a newer push"})
    return _settle(ctx, a, ws, {"note": "deleted", "sha": head})
