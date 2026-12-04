"""File an epic-finalize finding as its blocking bug (control spec 060 US2)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from atc.flows import epic_findings
from atc.github import board, issues, reads, refs
from atc.github.board import BoardError
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text
from atc.store import actions as store

ACTION = epic_findings.ACTION
UNSWEEPABLE_POLICY = "epic-finding-unsweepable"
LABELS = {
    "autop": ("1d76db", "Worked by Autop / eligible for CI auto-fix"),
    "bug": ("d73a4a", "Something is not working"),
    "P0": ("b60205", "Priority 0"),
    "P1": ("d93f0b", "Priority 1"),
    "P2": ("fbca04", "Priority 2"),
    "P3": ("c2e0c6", "Priority 3"),
}
CREATE_LEASE_LEFT_SECONDS = 120
BODY_WRITES = 3
BODY_WRITE = "body_write"
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")
_ZWSP = "\u200b"
_DIRECTIVE = re.compile(
    r"^(\s*)(Blocked)(-by:)|^(\s*)(Integration)( branch:)|"
    r"^(\s*)(Spec|Finding|Predecessor)(:)|"
    r"^(\s*)(Closes|Fixes|Resolves)(\b)",
    re.IGNORECASE | re.MULTILINE,
)


class _Lapsed(GitHubUnavailable):
    """The action no longer owns a lease long enough for this write."""

    def __init__(self, near_end: bool = False) -> None:
        text = "is too near its end" if near_end else "lapsed"
        super().__init__(0, f"the action's claim {text} before a write")


class Unsweepable(BoardError):
    """A wired blocking finding whose board repair was not confirmed."""


def marker(fp: str) -> str:
    return f"<!-- autop:epic-finding:{fp} -->"


def _neutralise(match: re.Match[str]) -> str:
    groups = match.groups()
    for start in (0, 3, 6, 9):
        if groups[start + 1] is not None:
            return f"{groups[start] or ''}{groups[start + 1]}{_ZWSP}{groups[start + 2]}"
    return match.group(0)


def _text(value: Any, cap: int) -> str:
    """Redacted, bounded model text unable to forge a directive or ping."""
    text = redact_text(str(value or ""), max_len=cap)
    text = "\n".join(text.splitlines())
    text = text.replace("<!--", f"<!{_ZWSP}--").replace("@", f"@{_ZWSP}")
    return _DIRECTIVE.sub(_neutralise, text)[:cap]


def normal_title(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text)).split()).casefold()


def render(payload: dict[str, Any], predecessor: str | None = None) -> str:
    branch = str(payload["integration_branch"])
    repo = str(payload["repo"])
    tail = f"\nPredecessor: {predecessor}" if predecessor else ""
    return (
        f"{marker(str(payload['fingerprint']))}\n"
        f"Found by Autop while finalizing epic {payload['epic']} in "
        f"`{payload['finalize_repo']}`\n(integration branch `{branch}`).\n\n"
        f"## Problem\n\n{_text(payload['problem'], 2_000)}\n\n"
        f"## Evidence\n\n{_text(payload['evidence'], 2_000)}\n\n"
        f"## Repairs\n\n{_text(payload.get('repairs'), 200) or '—'}\n\n"
        "## Acceptance criteria\n"
        f"- [ ] The reproduction under Evidence no longer fails on `{branch}` "
        f"of `{repo}`.\n"
        "- [ ] A test covers the defect.\n\n"
        f"Integration branch: {branch}\n\n"
        f"Finding: {payload['fingerprint']}{tail}\n"
    )


def _item_repo(item: Any) -> str:
    if not isinstance(item, dict):
        raise GitHubError(200, "an unreadable epic sub-issue listing")
    url = item.get("repository_url")
    tail = url.rsplit("/", 2)[-2:] if isinstance(url, str) else []
    if len(tail) != 2 or not all(tail):
        raise GitHubError(200, "an epic sub-issue without its repository")
    return "/".join(tail)


def _readable(item: Any) -> None:
    if (
        not isinstance(item, dict)
        or type(item.get("number")) is not int
        or item["number"] < 1
        or "body" not in item
        or not isinstance(item.get("body"), str | None)
        or not isinstance(item.get("title"), str)
        or not isinstance(item.get("state"), str)
        or not isinstance(item.get("labels"), list)
        or any(
            not isinstance(label, dict) or not isinstance(label.get("name"), str)
            for label in item["labels"]
        )
    ):
        raise GitHubError(200, "an unreadable epic sub-issue listing")


def find(
    ctx: Any,
    epic_repo: str,
    epic_number: int,
    repo: str,
    fp: str,
    title: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Find the open identity and newest closed marker predecessor."""
    listed = reads.sub_issues(
        ctx.svc.github, ctx.token_for_repo(epic_repo), epic_repo, epic_number
    )
    if listed is None:
        raise GitHubError(200, "the epic's sub-issues are unreadable")
    marked_open, titled_open, closed = [], [], []
    for item in listed:
        _readable(item)
        if _item_repo(item).casefold() != repo.casefold():
            continue
        body = str(item.get("body") or "")
        state = item["state"].casefold()
        has_marker = marker(fp) in body
        if state == "open" and has_marker:
            marked_open.append(item)
        elif state == "open" and normal_title(item["title"]) == normal_title(title):
            names = {str(label["name"]).casefold() for label in item["labels"]}
            if "bug" in names:
                titled_open.append(item)
        elif state == "closed" and has_marker:
            closed.append(item)

    def oldest(values: list[dict[str, Any]]) -> dict[str, Any] | None:
        return min(values, key=lambda item: int(item["number"]), default=None)

    found = oldest(marked_open) or oldest(titled_open)
    predecessor = max(closed, key=lambda item: int(item["number"]), default=None)
    pred_ref = f"{repo}#{predecessor['number']}" if predecessor else None
    return found, pred_ref


def _fence(ctx: Any, a: store.Action, left_seconds: int = 0) -> None:
    if not store.claim_current(ctx.svc.database(), a, left_seconds=left_seconds):
        raise _Lapsed(bool(left_seconds))


@contextmanager
def _filing_lock(ctx: Any, a: store.Action, fp: str):
    key = f"epic-finding:{a.workspace_id}:{a.project_id}:{a.repo_id}:{fp}"
    with ctx.svc.database().transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
        yield


def _scope(ctx: Any, a: store.Action) -> tuple[str, int]:
    from atc.actions import _Skip

    p = a.payload
    fp, repo = str(p.get("fingerprint") or ""), str(p.get("repo") or "")
    number = p.get("epic_number")
    if _FINGERPRINT.fullmatch(fp) is None:
        raise _Skip("not a finding fingerprint")
    if not ctx.repo or repo.casefold() != ctx.repo.casefold():
        raise _Skip("the target repository is not the action's")
    if type(number) is not int or number < 1 or type(p.get("epic_repo_id")) is not int:
        raise _Skip("not an epic reference")
    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT r.full_name FROM projects p "
            "JOIN github_repos r ON r.id = %s AND r.account_id = p.account_id "
            "WHERE p.workspace_id = %s AND p.id = %s AND p.account_id = %s "
            "AND (r.id = p.control_repo_id OR EXISTS (SELECT 1 FROM project_repos pr "
            "WHERE pr.workspace_id = p.workspace_id AND pr.project_id = p.id "
            "AND pr.repo_id = r.id))",
            (p["epic_repo_id"], a.workspace_id, a.project_id, ctx.account_id),
        ).fetchone()
    if row is None:
        raise _Skip("the epic repository is not in the project")
    epic_repo = str(row["full_name"])
    if str(p.get("epic") or "").casefold() != f"{epic_repo}#{number}".casefold():
        raise _Skip("the epic reference does not match its repository")
    return epic_repo, number


def _recovery(ctx: Any, repo: str, fp: str) -> tuple[dict[str, Any] | None, str | None]:
    """Recover an open create or a closed predecessor after a lost save."""
    what = "GET /repos/{repo}/issues?state=all&creator={bot}"
    opened, closed = [], []
    for item in ctx.svc.github.paginate_list(
        f"/repos/{repo}/issues",
        bearer=ctx.token,
        what=what,
        params={"state": "all", "creator": ctx.bot},
    ):
        if (
            not isinstance(item, dict)
            or "body" not in item
            or type(item.get("number")) is not int
            or item["number"] < 1
            or not isinstance(item.get("state"), str)
        ):
            raise GitHubError(200, f"{what} (without body, number, or state)")
        state = item["state"].casefold()
        if marker(fp) not in str(item.get("body") or ""):
            continue
        if state == "open":
            opened.append(item)
        elif state == "closed":
            closed.append(item)
    found = min(opened, key=lambda item: int(item["number"]), default=None)
    predecessor = max(closed, key=lambda item: int(item["number"]), default=None)
    pred_ref = f"{repo}#{predecessor['number']}" if predecessor else None
    return found, pred_ref


def _number_node(item: Any, what: str) -> tuple[int, str]:
    number = item.get("number") if isinstance(item, dict) else None
    node = item.get("node_id") if isinstance(item, dict) else None
    if type(number) is not int or number < 1 or not isinstance(node, str) or not node:
        raise GitHubError(200, f"{what} (without number or node_id)")
    return number, node


def _body(found: Any) -> str:
    if (
        not isinstance(found, dict)
        or "body" not in found
        or not isinstance(found.get("body"), str | None)
    ):
        raise GitHubError(200, "GET /repos/{repo}/issues/{number} (without body)")
    return found.get("body") or ""


def _digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").strip().encode()).hexdigest()


def _overwritten(edits: list[dict[str, Any]], before: str, written: str) -> str | None:
    texts = [edit.get("diff") for edit in edits]
    ours = [
        i
        for i, text in enumerate(texts)
        if isinstance(text, str) and _digest(text) == written
    ]
    if not ours:
        raise GitHubError(200, "query IssueBodyEdits (without the body written)")
    previous = texts[ours[-1] - 1] if ours[-1] else None
    if not isinstance(previous, str):
        raise GitHubError(200, "query IssueBodyEdits (without the replaced body)")
    return None if _digest(previous) in (before, written) else previous


def _save_body(ctx: Any, a: store.Action, step: dict[str, Any] | None) -> None:
    if not store.save_progress(
        ctx.svc.database(),
        a,
        {BODY_WRITE: step} if step is not None else {},
        drop=() if step is not None else (BODY_WRITE,),
    ):
        raise _Lapsed()


def _with_line(body: str, line: str) -> str:
    if re.search(rf"^{re.escape(line)}\s*$", body, re.MULTILINE):
        return body
    return f"{body.rstrip()}\n\n{line}\n" if body else f"{line}\n"


def _blocked_line(ctx: Any, a: store.Action, epic_repo: str, number: int) -> None:
    line = f"Blocked-by: {ctx.repo}#{number}"
    epic_number = a.payload["epic_number"]
    token = ctx.token_for_repo(epic_repo)
    current = _body(issues.issue(ctx.svc.github, token, epic_repo, epic_number))
    pending = a.result.get(BODY_WRITE)
    lost = None
    if isinstance(pending, dict):
        edits, whole = issues.body_edits(ctx.svc.github, token, epic_repo, epic_number)
        try:
            lost = _overwritten(
                edits, str(pending.get("before")), str(pending.get("written"))
            )
        except GitHubError:
            if _digest(current) == pending.get("written") or not whole:
                raise
            lost = pending.get("restore")
            if lost is not None and _digest(current) != pending.get("before"):
                raise GitHubError(
                    200, "query IssueBodyEdits (body changed before restoration)"
                ) from None
        else:
            if lost is not None and _digest(current) != pending.get("written"):
                raise GitHubError(
                    200, "query IssueBodyEdits (body changed after write)"
                )
        if lost is None:
            _save_body(ctx, a, None)
        before = current
        wanted = (
            _with_line(lost, line) if lost is not None else _with_line(before, line)
        )
    else:
        before, wanted = current, _with_line(current, line)
    if wanted == before:
        return
    for _ in range(BODY_WRITES):
        _fence(ctx, a)
        step = {"before": _digest(before), "written": _digest(wanted)}
        if lost is not None:
            # A failed PATCH must not discard the human body we are restoring.
            step["restore"] = wanted
        _save_body(ctx, a, step)
        issues.edit_body(
            ctx.svc.github,
            token,
            epic_repo,
            epic_number,
            wanted,
        )
        edits, _whole = issues.body_edits(ctx.svc.github, token, epic_repo, epic_number)
        lost = _overwritten(edits, step["before"], step["written"])
        checked = _body(issues.issue(ctx.svc.github, token, epic_repo, epic_number))
        if lost is not None:
            if _digest(checked) != step["written"]:
                raise GitHubError(
                    200, "query IssueBodyEdits (body changed after write)"
                )
            before, wanted = wanted, _with_line(lost, line)
            continue
        before, wanted = checked, _with_line(checked, line)
        if wanted == checked:
            _save_body(ctx, a, None)
            return
    raise GitHubError(200, "PATCH /repos/{repo}/issues/{number} (body kept changing)")


def _card(ctx: Any, a: store.Action, number: int, priority: str) -> None:
    done = dict(a.result)

    def save(step: dict[str, Any]) -> None:
        if not store.save_progress(ctx.svc.database(), a, step):
            raise _Lapsed()
        done.update(step)

    meta = board.meta(ctx.svc.github, ctx.token, ctx.org, ctx.board_number)
    field = meta.get("priority_field")
    option = meta["priority_options"].get(priority)
    if not field:
        raise BoardError(f"board {ctx.org}#{ctx.board_number} has no Priority field")
    if not option:
        raise BoardError(f"the board's Priority field has no option {priority}")
    node, issue_card = board.issue_board_item(
        ctx.svc.github, ctx.token, ctx.repo, number, ctx.board_node_id
    )
    cards, _telemetry = board.items(
        ctx.svc.github, ctx.token, ctx.org, ctx.board_number
    )
    card = board.card_for(cards, ctx.repo, number)
    # A no-Status board item is not sweepable. An issue-side item absent from
    # the complete board listing is the incident's orphan shape. Recreate both.
    suspect = (
        card if card and not card["status"] else issue_card if card is None else None
    )
    if suspect:
        _fence(ctx, a)
        board.delete_item(
            ctx.svc.github, ctx.token, meta["project_id"], suspect["card_id"]
        )
        card = None
    if card is None:
        _fence(ctx, a)
        item, status = board.add_item(
            ctx.svc.github, ctx.token, meta["project_id"], node
        )
        if not item or item == "None":
            raise BoardError("addProjectV2ItemById returned no item")
        if status:
            raise BoardError("re-added finding still has an existing Status")
    else:
        item, status = card["card_id"], card["status"]
    save({"card": item, "todo": status == "Todo"})
    if not done.get("todo"):
        _fence(ctx, a)
        board.set_status(ctx.svc.github, ctx.token, meta, done["card"], "Todo")
        save({"todo": True})
    _fence(ctx, a)
    board.set_single_select(
        ctx.svc.github,
        ctx.token,
        meta["project_id"],
        done["card"],
        field,
        option,
    )
    save({"board": done["card"]})


def hand_off(a: store.Action, *, exhausted: bool = True) -> Callable[[Any], Any] | None:
    """Expose a finding whose board repair failed or exhausted its attempts."""
    if a.kind != ACTION:
        return None

    def planned(conn: Any) -> tuple[str, list[store.Planned]] | None:
        p = a.payload
        epic_repo_id = p.get("epic_repo_id")
        epic_number = p.get("epic_number")
        fingerprint = str(p.get("fingerprint") or "")
        if (
            type(epic_repo_id) is not int
            or type(epic_number) is not int
            or epic_number < 1
            or _FINGERPRINT.fullmatch(fingerprint) is None
        ):
            return None
        row = conn.execute(
            "SELECT r.full_name, pa.result->>'issue' AS issue "
            "FROM projects p JOIN github_repos r ON r.id = %s "
            "AND r.account_id = p.account_id "
            "JOIN plane_actions pa ON pa.id = %s AND pa.workspace_id = %s "
            "AND pa.project_id = %s "
            "WHERE p.workspace_id = %s AND p.id = %s "
            "AND (r.id = p.control_repo_id OR EXISTS (SELECT 1 FROM project_repos pr "
            "WHERE pr.workspace_id = p.workspace_id AND pr.project_id = p.id "
            "AND pr.repo_id = r.id))",
            (
                epic_repo_id,
                a.id,
                a.workspace_id,
                a.project_id,
                a.workspace_id,
                a.project_id,
            ),
        ).fetchone()
        if row is None:
            return None
        epic_repo = str(row["full_name"])
        if str(p.get("epic") or "").casefold() != (
            f"{epic_repo}#{epic_number}".casefold()
        ):
            return None
        issue = str(row.get("issue") or "")
        timing = (
            f"after {store.MAX_ATTEMPTS} attempts"
            if exhausted
            else "during this sweep; automatic retries remain pending"
        )
        if issue.isdigit():
            finding = f"{p.get('repo')}#{issue}"
            reason = (
                f"Epic-finalize finding `{finding}` could not be made sweepable "
                f"{timing}. The finding may block this epic without appearing as "
                "a Todo board card with its Priority. Inspect and repair the "
                "finding's project item, then remove `needs-human` to resume finalize."
            )
        else:
            reason = (
                f"Epic-finalize finding `{p.get('repo')}` — "
                f"{_text(p.get('title'), 120)} was not filed ({timing}). File it by "
                "hand or fix the cause, then remove `needs-human` to resume finalize."
            )
        key = f"epic-finding-unsweepable:{a.project_id}:{fingerprint}"
        return key, [
            store.Planned(
                kind="escalate",
                dedup=key,
                repo_id=epic_repo_id,
                number=epic_number,
                payload={
                    "entity": "issue",
                    "policy_id": UNSWEEPABLE_POLICY,
                    "reason": reason,
                },
            )
        ]

    return planned


def file(ctx: Any, a: store.Action) -> dict[str, Any]:
    epic_repo, epic_number = _scope(ctx, a)
    p, gh, token, db = a.payload, ctx.svc.github, ctx.token, ctx.svc.database()
    epic_token = ctx.token_for_repo(epic_repo)
    epic = issues.issue(gh, epic_token, epic_repo, epic_number)
    names = issues.label_names(epic)
    priority = next((name for name in ("P0", "P1", "P2", "P3") if name in names), "P1")

    def fence() -> None:
        _fence(ctx, a)

    number, node = a.result.get("issue"), a.result.get("node_id")
    predecessor = None
    if number is not None and isinstance(node, str) and node:
        saved = issues.issue(gh, token, ctx.repo, int(number))
        state = saved.get("state")
        if not isinstance(state, str):
            raise GitHubError(200, "GET finding issue (without state)")
        if state.casefold() == "closed":
            predecessor = f"{ctx.repo}#{int(number)}"
            issue_steps = ("issue", "node_id", "card", "todo", "board")
            if not store.save_progress(db, a, {}, drop=issue_steps):
                raise _Lapsed()
            for key in issue_steps:
                a.result.pop(key, None)
            number = node = None
        elif state.casefold() != "open":
            raise GitHubError(200, "GET finding issue (with unreadable state)")
    note = "reused"
    if number is None or not isinstance(node, str) or not node:
        with _filing_lock(ctx, a, str(p["fingerprint"])):
            found, found_predecessor = find(
                ctx,
                epic_repo,
                epic_number,
                ctx.repo,
                str(p["fingerprint"]),
                _text(p["title"], 120),
            )
            predecessor = predecessor or found_predecessor
            if found is None:
                found, recovery_predecessor = _recovery(
                    ctx, ctx.repo, str(p["fingerprint"])
                )
                candidates = [
                    ref
                    for ref in (predecessor, recovery_predecessor)
                    if ref is not None
                ]
                predecessor = max(
                    candidates,
                    key=lambda ref: int(ref.rsplit("#", 1)[1]),
                    default=None,
                )
            what = "GET finding issue"
            if found is None:
                _fence(ctx, a, CREATE_LEASE_LEFT_SECONDS)
                for name in ("autop", "bug", priority):
                    issues.ensure_label(gh, token, ctx.repo, name, *LABELS[name], fence)
                _fence(ctx, a, CREATE_LEASE_LEFT_SECONDS)
                found = issues.create_issue(
                    gh,
                    token,
                    ctx.repo,
                    title=_text(p["title"], 120),
                    body=render(p, predecessor),
                    labels=["autop", "bug", priority],
                )
                what, note = "POST /repos/{repo}/issues", "filed"
            number, node = _number_node(found, what)
            if not store.save_progress(db, a, {"issue": number, "node_id": node}):
                raise _Lapsed()
    current = issues.issue(gh, token, ctx.repo, int(number))
    child_id = current.get("id")
    if type(child_id) is not int or child_id < 1:
        raise GitHubError(200, "GET /repos/{repo}/issues/{number} (without id)")
    missing = [
        name
        for name in ("autop", "bug", priority)
        if name not in issues.label_names(current)
    ]
    for name in missing:
        issues.ensure_label(gh, token, ctx.repo, name, *LABELS[name], fence)
    if missing:
        _fence(ctx, a)
        issues.add_labels(gh, token, ctx.repo, int(number), missing)

    link_token = ctx.token_for_repos(epic_repo, ctx.repo)
    _fence(ctx, a)
    refs.add_sub_issue(gh, link_token, epic_repo, epic_number, child_id)
    blockers = issues.blocked_by(gh, epic_token, epic_repo, epic_number)
    if not any(int(item.get("id") or 0) == child_id for item in blockers):
        _fence(ctx, a)
        issues.add_blocked_by(gh, link_token, epic_repo, epic_number, child_id)
    try:
        _blocked_line(ctx, a, epic_repo, int(number))
        _card(ctx, a, int(number), priority)
    except (GitHubError, BoardError) as exc:
        raise Unsweepable(str(exc)) from exc

    result = {"issue": int(number), "node_id": str(node), "note": note}
    with db.transaction() as conn:
        if not store.hold_claim(conn, a):
            raise _Lapsed()
        epic_findings.record_filed(
            conn,
            a.workspace_id,
            a.project_id,
            str(p["epic"]),
            str(p["fingerprint"]),
            int(number),
        )
        if not store.complete(conn, a, result):
            raise _Lapsed()
    return result
