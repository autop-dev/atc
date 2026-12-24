"""Confirm or discard an authoring proposal (control spec 042 S4.2, S4.3).

Neither exit writes to GitHub: both plan outbox actions (D44) in the
transaction that moves the session, and the action handlers (US13) run them
as Autop ATC. `confirm` re-reads the pinned spec at its sha and re-validates
the proposal (the plane never files what it has not checked), assembles each
issue body here so a handler only writes, and plans, for every item still
without an issue (and every item's link, so an unfinished one runs again),
in S4.2 order: each epic's issue, its integration branch in
every repository a non-human story of it changes, its stories (P1 first,
then the rest in proposal order), their links; standalone items (issue, then
blocked-by links), stories without a parent filed alike; last the authoring
branch's merge. That order is kept whatever the blockers (FR-022): an
issue's `Blocked-by:` line for a proposal-index blocker filed before it is
written at create, one for a blocker filed after it by its link step, once
both issues exist (FR-023, FR-024). Keys are
`authoring:<session>:<index>:<step>` in group `authoring:<session>`. Until
an item's issue and link steps are done the sweep never picks its issue
(`unsettled`, `PICK_HOLD`; constitution IV): it can be a `Todo` card before
a later blocker's line and native link exist.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from atc import projectconfig
from atc.db import Conflict, Rejected
from atc.flows import authoring_assignees, authoring_validate
from atc.github import queries, refs, repo_auth
from atc.github.client import GitHubError, GitHubUnavailable
from atc.services import Services
from atc.store import actions as outbox
from atc.store import intake
from atc.store.authoring import AuthoringStore, Session
from atc.store.records import Project

DISCARDED = "proposal discarded"
PICK_HOLD = "authoring filing: its links are not written yet"


def _repos(conn: Any, project: Project) -> dict[str, dict[str, Any]]:
    """The project's repositories and its control repository by lowercase
    name; the control repository is also under `""`."""
    ids = [*(int(i) for i in project.repo_ids), int(project.control_repo_id)]
    rows = conn.execute(
        "SELECT id, full_name, default_branch FROM github_repos "
        "WHERE id = ANY(%s) AND account_id = %s",
        (ids, int(project.account_id)),
    ).fetchall()
    out = {str(r["full_name"]).lower(): dict(r) for r in rows}
    for r in rows:
        if int(r["id"]) == ids[-1]:
            out[""] = dict(r)
    return out


def _spec_text(svc: Services, inst: Any, spec: Any, control: str) -> str | None:
    """The pinned spec at its sha; only a well-formed pin of the project's
    control repository is read (anything else fails validation unread)."""
    if not isinstance(spec, Mapping) or authoring_validate.pin_errors(spec, control):
        return None
    if inst is None or inst.status != "active":
        raise Rejected("install the Autop ATC App on this organisation first")
    try:
        return queries.repo_file(
            svc.apps,
            svc.github,
            inst.installation_id,
            spec["repo"],
            spec["path"],
            spec["sha"],
        )
    except (GitHubUnavailable, GitHubError) as exc:
        raise Rejected("GitHub unavailable; try again") from exc


# Line breaks other than `\n` that `str.splitlines()` readers honour: a
# line hidden behind one would escape the checks below.
_ODD_BREAK = re.compile(r"\r(?!\n)|[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
# The keys the board and routing read, wherever a line names them (quoted,
# listed or indented, any case), with an optionally backticked value.
_KEYS = {
    "Integration branch": r"integration[ \t]+branch",
    "Direct repositories": r"direct[ \t]+repositories",
    "Spec": r"spec",
    "Blocked-by": r"blocked[- ]by",
    "Autop-authoring": r"autop-authoring",
}


def _values(body: str, key: str) -> list[str]:
    pattern = rf"^[ \t>*+-]*{_KEYS[key]}:[ \t]*`?(.*?)`?[ \t\r]*$"
    return re.findall(pattern, body, re.MULTILINE | re.IGNORECASE)


def markers(body: str) -> list[str]:
    """The `Autop-authoring:` markers `body` states, in every form `assemble`
    accepts instead of appending its own (quoted, listed, any case)."""
    return _values(body, "Autop-authoring")


def _line(body: str, key: str, value: str | None, index: int) -> str:
    """`key: value` appended unless the body already has it once; a body
    that states another value, repeats it, or states one where the item has
    none is refused, never filed or rewritten."""
    found = _values(body, key)
    if any(v != value for v in found) or len(found) > 1:
        # Name what the item expects (F042-20): a bare refusal left the chat
        # agent guessing the value turn after turn. The values are branch
        # names, pins and repository names, never secrets.
        if value is None:
            want = "the item has none; remove the line"
        elif len(found) > 1:
            want = f"stated {len(found)} times; keep one {key}: {value}"
        else:
            want = f"expected {key}: {value}"
        raise Rejected(
            f"items[{index}]: body line {key!r} disagrees with the item "
            f"({want}, or omit it and Autop appends it)"
        )
    if found or value is None:
        return body
    return f"{body.rstrip()}\n\n{key}: {value}"


def direct_repos(items: list[dict], e: int) -> list[str]:
    children = [
        i
        for i, item in enumerate(items)
        if item.get("parent") == e and item.get("kind") == "story"
    ]
    grouped: dict[str, list[int]] = {}
    for i in (j for j in children if not items[j].get("human")):
        grouped.setdefault(str(items[i]["repo"]).casefold(), []).append(i)
    return [
        str(items[members[0]]["repo"])
        for members in grouped.values()
        if len(members) == 1
    ]


def assemble(session: Session, items: list[dict], index: int) -> str:
    """The issue body as filed: the agent's body plus the lines S4.2 names
    when absent, and the marker reconciliation finds it by (FR-023)."""
    item = items[index]
    body = str(item["body"])
    if _ODD_BREAK.search(body):
        raise Rejected(f"items[{index}]: body has a line break other than newline")
    parent = item.get("parent")
    epic = items[parent] if parent is not None else item
    direct = direct_repos(items, parent if parent is not None else index)
    direct_story = parent is not None and item["repo"] in direct
    branch = None
    if epic["kind"] == "epic" and not item.get("human") and not direct_story:
        branch = epic["integration_branch"]
    body = _line(body, "Integration branch", branch, index)
    if item["kind"] == "epic":
        body = _line(body, "Direct repositories", ", ".join(direct) or None, index)
    pin = None
    if session.spec_pin and item.get("spec_anchor"):
        pin = f"{session.spec_pin}#{item['spec_anchor']}"
    if pin and session.spec:
        # The author may use GitHub's equivalent immutable URL. Canonicalize
        # only that exact pin; differing commits/anchors and duplicates still
        # fail _line, and downstream readers always receive repo@sha:path.
        spec = session.spec
        url = (
            f"https://github.com/{spec['repo']}/blob/{spec['sha']}/"
            f"{spec['path']}#{item['spec_anchor']}"
        )
        pattern = rf"(^[ \t>*+-]*(?i:spec):[ \t]*`?){re.escape(url)}(`?[ \t\r]*$)"
        body = re.sub(
            pattern,
            lambda m: f"{m[1]}{pin}{m[2]}",
            body,
            flags=re.MULTILINE,
        )
    body = _line(body, "Spec", pin, index)
    # A proposal index has no number yet: its issue or link step writes it.
    body = _without_proposal_blockers(body, item, items)
    refs = [r for r in item.get("blocked_by") or () if isinstance(r, str)]
    stated = _values(body, "Blocked-by")
    if any(v not in refs for v in stated):  # a hold the proposal never declared
        raise Rejected(f"items[{index}]: body line 'Blocked-by' is not in blocked_by")
    body += "".join(
        f"\nBlocked-by: {r}" for r in dict.fromkeys(refs) if r not in stated
    )
    marker = f"{session.id}/{index}"
    marks = markers(body)
    if any(m != marker for m in marks):  # reconciliation trusts it
        raise Rejected(f"items[{index}]: body carries another item's marker")
    if not marks:
        body = f"{body.rstrip()}\n\nAutop-authoring: {marker}"
    later = sum(  # those lines, with a number of up to ten digits
        len(f"\nBlocked-by: {items[r]['repo']}#{'9' * 10}".encode())
        for r in dict.fromkeys(_blockers(item))
    )
    if len(body.encode()) + later > authoring_validate.body_max(item.get("kind")):
        raise Rejected(f"items[{index}]: body_too_large")
    return body


def _without_proposal_blockers(body: str, item: dict, items: list[dict]) -> str:
    """Remove only redundant, verified references to not-yet-filed items.

    Never infer a dependency from prose or drop an unknown hold. A placeholder
    must agree with a structured index and its exact title, and a summary line
    with the exact set of structured indices; the issue/link action supplies
    the actual GitHub reference after creation, including when resuming an old
    proposal.
    """
    patterns = [
        rf"proposal item {ref}(?: / US[0-9]+)? — {re.escape(items[ref]['title'])}"
        r"(?:; resolve to its native issue reference when filing\.)?"
        for ref in _blockers(item)
    ]
    out = []
    for line in body.splitlines(keepends=True):
        values = _values(line, "Blocked-by")
        if values and any(re.fullmatch(pattern, values[0]) for pattern in patterns):
            continue
        rest = _declared_summary(values[0], item) if values else None
        if rest is None:
            out.append(line)
        elif rest:  # the line's own explanation stays, without the key
            out.append(rest + ("\n" if line.endswith("\n") else ""))
    return "".join(out)


# `none` or a list of proposal indices (`proposal item 1, proposal item 2`,
# `items 1 and 2`), then optional prose after `.`, `;` or a dash (F042-19).
_SUMMARY = re.compile(
    r"(none|(?:proposal[ \t]+)?items?[ \t]+[0-9]+"
    r"(?:[ \t]*(?:,|and|&)[ \t]*(?:,[ \t]*)?(?:and[ \t]+)?"
    r"(?:(?:proposal[ \t]+)?items?[ \t]+)?[0-9]+)*)"
    r"[ \t]*(?:[.;:\u2014-][ \t]*(.*))?",
    re.IGNORECASE,
)
# Prose that names any other hold keeps the whole line, and so its refusal.
_OTHER_HOLD = re.compile(r"#[0-9]|\bitems?[ \t]+[0-9]", re.IGNORECASE)


def _declared_summary(value: str, item: Mapping[str, Any]) -> str | None:
    """The prose left after a `Blocked-by:` value that restates exactly the
    item's structured proposal-index blockers (or `none` for an item with no
    blockers at all), else None. The structured field stays authoritative;
    the issue/link actions write the real references."""
    m = _SUMMARY.fullmatch(value.strip())
    if not m:
        return None
    head, rest = m[1], (m[2] or "").strip()
    if _OTHER_HOLD.search(rest):
        return None
    if head.lower() == "none":
        return rest if not item.get("blocked_by") else None
    stated = {int(n) for n in re.findall(r"[0-9]+", head)}
    return rest if stated == set(_blockers(item)) else None


def _blockers(item: Mapping[str, Any]) -> list[int]:
    """The item's proposal-index blockers."""
    refs = item.get("blocked_by") or ()
    return [r for r in refs if isinstance(r, int) and not isinstance(r, bool)]


def unsettled(
    conn: Any, workspace_id: str, project_id: str, since: Any = None
) -> frozenset[str]:
    """`<session>/<index>` of each item of a `filing` session of the project
    whose issue or link step is not done (pending, failed or skipped), or
    was done at or after `since`, when the sweep began reading the board:
    the cards and blockers it read may predate that step's links."""
    rows = conn.execute(
        "SELECT DISTINCT a.payload->>'session_id' AS sid, "
        "a.payload->>'index' AS idx FROM authoring_sessions s "
        "JOIN plane_actions a ON a.workspace_id = s.workspace_id "
        "AND a.project_id = s.project_id AND a.group_key = 'authoring:' || s.id "
        "WHERE s.workspace_id = %s AND s.project_id = %s "
        "AND a.kind IN ('authoring_issue', 'authoring_link') "
        "AND ((s.state = 'filing' AND a.state <> 'done') "
        "OR (a.state = 'done' AND a.updated_at >= %s))",
        (workspace_id, project_id, since),
    ).fetchall()
    return frozenset(f"{r['sid']}/{r['idx']}" for r in rows)


def held(cards: list[dict], markers: frozenset[str]) -> set[str]:
    """The refs of `cards` whose body carries one of `markers`."""
    return {
        c["ref"]
        for c in cards
        if markers
        and any(m in markers for m in _values(c.get("body") or "", "Autop-authoring"))
    }


def plan_filing(
    session: Session,
    repos: Mapping[str, Mapping[str, Any]],
    filed: set[int],
    assignees: Mapping[int, list[str]] | None = None,
) -> list[outbox.Planned]:
    """The S4.2 actions for every item without an issue in `filed`, and
    every item's link whether filed or not: an issue filed before its link
    failed or was skipped must still be linked (FR-024, FR-026), and the
    outbox never repeats a link already done."""
    items = list((session.proposal or {})["items"])
    sid = session.id

    def step(kind: str, index: int, name: str, repo: str, **payload: Any):
        repo = str(repos.get(repo.lower(), {}).get("full_name") or repo)
        payload = {"session_id": sid, "index": index, "repo": repo, **payload}
        if authoring_validate.redacts(payload):  # as assembled, never filed
            raise Rejected(f"items[{index}]: redaction_would_alter")
        rid = repos.get(repo.lower(), {}).get("id")
        key = f"authoring:{sid}:{index}:{name}"
        return outbox.Planned(kind, key, repo_id=rid, payload=payload)

    def issue(i: int) -> outbox.Planned:
        item = items[i]
        labels = ["autop", "epic" if item["kind"] == "epic" else None]
        labels += [item["priority"], "human-task" if item.get("human") else None]
        assignment = (
            {"assignees": list(assignees.get(i, []))} if assignees is not None else {}
        )
        return step(
            "authoring_issue",
            i,
            "issue",
            item["repo"],
            title=item["title"],
            body=assemble(session, items, i),
            labels=[x for x in labels if x],
            board={"status": "Todo", "priority": item["priority"]},
            blockers=list(dict.fromkeys(_blockers(item))),
            **assignment,
        )

    def link(i: int) -> outbox.Planned:
        refs = list(items[i].get("blocked_by") or ())
        parent = items[i].get("parent")
        return step(
            "authoring_link",
            i,
            "link",
            items[i]["repo"],
            parent=parent,
            blocked_by=refs,
        )

    planned: list[outbox.Planned] = []
    branches: set[tuple[str, str]] = set()  # two epics of one spec share one
    links: list[outbox.Planned] = []  # after every issue: both ends exist
    for e, epic in enumerate(items):
        if epic["kind"] != "epic":
            continue
        stories = [
            i
            for i, s in enumerate(items)
            if s.get("parent") == e and s["kind"] == "story"
        ]
        todo = [i for i in stories if i not in filed]
        direct = set(direct_repos(items, e))
        todo = [i for i in todo if items[i]["repo"] not in direct]
        if e not in filed:
            planned.append(issue(e))
        if epic.get("blocked_by"):
            links.append(link(e))
        branch = epic["integration_branch"]
        changed = (items[i]["repo"].lower() for i in todo if not items[i].get("human"))
        for repo in dict.fromkeys(changed):
            if (repo, branch) in branches:
                continue
            branches.add((repo, branch))
            base = repos.get(repo.lower(), {}).get("default_branch") or "main"
            planned.append(
                step(
                    "authoring_branch",
                    e,
                    f"branch:{repo}",
                    repo,
                    branch=branch,
                    base=base,
                )
            )
        stories.sort(key=lambda i: items[i]["priority"] != "P1")  # S4.2: P1 first
        planned += [issue(i) for i in stories if i not in filed]
        links += [link(i) for i in stories]
    for i, item in enumerate(items):  # standalone items and parentless stories
        if item["kind"] != "epic" and item.get("parent") is None:
            if i not in filed:
                planned.append(issue(i))
            if item.get("blocked_by"):
                links.append(link(i))
    planned += links
    if session.spec:
        control = session.spec["repo"]
        base = repos.get("", {}).get("default_branch") or "main"
        rid = repos.get("", {}).get("id")
        payload = {"session_id": sid, "repo": control, "branch": session.branch}
        planned.append(
            outbox.Planned(
                "authoring_merge",
                f"authoring:{sid}:merge",
                repo_id=rid,
                payload={**payload, "base": base},
            )
        )
    return planned


def confirm(
    svc: Services, ws: AuthoringStore, session: Session, project: Project, account: str
) -> Session:
    """`proposed | filing → filing`: re-validate, then plan the filing of
    every item still without an issue (S4.2, FR-022 to FR-026)."""
    if session.state not in ("proposed", "filing") or not session.proposal:
        raise Conflict(f"session is {session.state}, not confirmable")
    if session.project_id != project.id:
        raise Conflict("session belongs to another project")
    db = svc.database()
    with db.transaction() as conn:
        repos = _repos(conn, project)
        inst = intake.live_installation(conn, "atc", int(project.account_id))
    control = str(repos.get("", {}).get("full_name") or "")
    if not control:
        raise Rejected("the control repository is not the organisation's")
    text = _spec_text(svc, inst, session.spec, control)
    errors = authoring_validate.validate(
        session.proposal,
        project_repos=[str(r["full_name"]) for k, r in repos.items() if k],
        control=control,
        org=project.org_login,
        spec=session.spec,
        spec_text=text,
    )
    if session.proposal.get("discarded"):
        raise Conflict("the proposal was discarded")
    if errors:
        raise Rejected("the proposal is no longer valid: " + ", ".join(errors[:20]))
    with db.transaction() as conn:
        # The member who first confirmed stays on record; a retry is audited.
        # Read under the lock: a concurrent first confirm may have won.
        first = conn.execute(
            "SELECT confirmed_by FROM authoring_sessions WHERE workspace_id = %s "
            "AND id = %s FOR UPDATE",
            (ws.workspace_id, session.id),
        ).fetchone()
        who = {} if first and first["confirmed_by"] else {"confirmed_by": account}
        current = ws.transition(
            conn, session.id, ("proposed", "filing"), "filing", **who
        )
        if (current.proposal, current.spec) != (session.proposal, session.spec):
            raise Conflict("the proposal changed; read the session again")
        who = authoring_assignees.filer(conn, current)
        cfg = projectconfig.for_project(project)
        assignees = {
            i: authoring_assignees.for_item(item, cfg.issue_assignees, who)
            for i, item in enumerate(current.proposal["items"])
        }
        entries = (current.filing or {}).get("items") or {}
        filed = {int(k) for k, v in entries.items() if v.get("issue")}
        actions = plan_filing(current, repos, filed, assignees)
        # An item's step that failed, or was skipped after one, runs again
        # (FR-026); a done step is never repeated.
        outbox.plan(
            conn,
            ws.workspace_id,
            project.id,
            f"authoring:{session.id}",
            actions,
            rearm=("failed", "skipped"),
        )
    return current


def _head(svc: Services, ws: AuthoringStore, session: Session) -> str | None:
    """The authoring branch's head as read now, None when it is gone: a
    no-spec proposal pins no commit, and no turn pushes while it is
    `proposed`, so this is the head its discard may delete (US13)."""
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT r.full_name, p.account_id FROM projects p JOIN github_repos r "
            "ON r.id = p.control_repo_id AND r.account_id = p.account_id "
            "WHERE p.workspace_id = %s AND p.id = %s",
            (ws.workspace_id, session.project_id),
        ).fetchone()
        account = int(row["account_id"]) if row else 0
        inst = intake.live_installation(conn, "atc", account) if row else None
    if row is None:
        return None  # refused by `discard` below
    if inst is None or inst.status != "active":
        raise Rejected("install the Autop ATC App on this organisation first")
    try:
        token = repo_auth.installation_token(svc, "atc", inst.installation_id).token
        return refs.branch_sha(svc.github, token, row["full_name"], session.branch)
    except (GitHubUnavailable, GitHubError) as exc:
        raise Rejected("GitHub unavailable; try again") from exc


def discard(
    svc: Services, ws: AuthoringStore, session: Session, account: str
) -> Session:
    """`proposed → open`: the proposal kept but marked discarded, a `plane`
    message, and the authoring branch's deletion planned (S4.3, FR-028).
    `account` is the member the route authorised; nothing records it."""
    del account
    if session.state != "proposed" or not session.proposal:
        raise Conflict(f"session is {session.state}, not discardable")
    # The head the deletion is fenced on: a later turn's push is kept.
    head = session.spec["sha"] if session.spec else _head(svc, ws, session)
    with svc.database().transaction() as conn:
        # Constitution I: the branch is deleted only in a control repository
        # still the organisation's; a transferred one is refused.
        control = conn.execute(
            "SELECT r.id, r.full_name FROM projects p JOIN github_repos r "
            "ON r.id = p.control_repo_id AND r.account_id = p.account_id "
            "WHERE p.workspace_id = %s AND p.id = %s",
            (ws.workspace_id, session.project_id),
        ).fetchone()
        if control is None:
            raise Rejected("the control repository is not the organisation's")
        locked = conn.execute(
            "SELECT proposal, spec FROM authoring_sessions WHERE workspace_id = %s "
            "AND id = %s FOR UPDATE",
            (ws.workspace_id, session.id),
        ).fetchone()
        mine = (session.proposal, session.spec)
        if locked is None or (locked["proposal"], locked["spec"]) != mine:
            raise Conflict("the proposal changed; read the session again")
        proposal = {**session.proposal, "discarded": True}
        # The pin names a commit of the branch deleted below: a later
        # proposal (even a no-spec one) must not inherit it.
        current = ws.transition(
            conn, session.id, ("proposed",), "open", proposal=proposal, spec=None
        )
        ws.add_message(session.id, "plane", DISCARDED, conn=conn)
        repo = str(control["full_name"])
        # One deletion per discarded proposal: each came from its own turn.
        turn = current.turn_job_id or current.updated_at.isoformat()
        key = f"authoring:{session.id}:delete:{turn}"
        payload = {"session_id": session.id, "repo": repo, "branch": current.branch}
        delete = outbox.Planned(
            "authoring_branch_delete",
            key,
            repo_id=int(control["id"]),
            payload={**payload, "sha": head},
        )
        if head is not None:  # a branch already gone needs no deletion
            outbox.plan(
                conn,
                ws.workspace_id,
                current.project_id,
                f"authoring:{session.id}",
                [delete],
            )
    return ws.get(session.id)
