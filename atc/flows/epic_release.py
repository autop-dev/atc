"""Spec 012: release a multi-repository epic as a coordinated set (control
C36, C14).

The normal epic changes several repositories (atc, runner, web), its spec
and epic issue in control. Every affected repository integrates on its own
copy of one shared branch name, `epic/<slug>`; the sweep's `epic_release`
effect (and any `epic_finalize` whose branch exists in another repository)
is planned here:

* the release set is every project repository that has the branch or a
  merged child PR into it. With an `Integration repositories:` line the two
  must match — a listed repository with neither, or evidence in an unlisted
  one, escalates once instead of guessing; without the line the evidence is
  the set;
* each member must be a project repository of the project's organisation
  covered by all three Apps (`epic.release_repo`);
* each member's release is read — merged (and whether its merge commit's
  checks, CI and deploy, are all green), open, closed without merging,
  ready (branch present) or missing; anything unreadable defers the epic;
* a closed-unmerged release escalates once per PR (a person who removes
  `needs-human` without reopening it gets a fresh release), a missing branch
  escalates, and a bad `Release order:` escalates; a merged release remains
  current only until its integration branch advances;
* every ready member gets its own `epic_finalize` job at once; `Release
  order:` holds a release PR's merge (`release_order`) until the PRs before
  it merged and deployed;
* one marked status table (`release_set.render`) is kept on the epic and on
  every open release PR, naming the epic and each sibling;
* when every member merged, the plane closes the epic and moves its card to
  Done; dependants unblock through the normal closed-blocker path.

Escalations go through the sweep's once-per-sweep `escalate` action, which
never posts on an epic already labelled `needs-human`; the rule holds such an
epic, so nothing is posted again until a person removes the label.
"""

from __future__ import annotations

import hashlib
from typing import Any

from atc.flows import boardrules as rules
from atc.flows import (
    epic,
    epic_findings,
    epic_release_hold,
    human_followup_jobs,
    release_order,
    release_set,
)
from atc.github.client import GitHubError
from atc.store import actions as outbox
from atc.store import counters

MERGED, OPEN, CLOSED, READY, MISSING = "merged", "open", "closed", "ready", "missing"
WAITING, UNUSED, OMITTED = "waiting", "unused", "omitted"


def elsewhere(sweep: Any, repo: str, branch: str) -> bool:
    """A single-repo `epic_finalize` whose branch also exists in another
    project repository belongs to the coordinated release instead."""
    try:
        found = epic.branch_repos(sweep.svc, sweep.project, sweep.token, branch)
    except GitHubError:
        return False  # the builder's own reads decide, as before
    return any(name.lower() != repo.lower() for name in found)


def release(sweep: Any, effect: tuple) -> None:
    """Plan one release: (op, epic repo, number, branch, card id, ...)."""
    epic_repo, number, branch = effect[1], effect[2], effect[3]
    ref = f"{epic_repo}#{number}"
    epic_repo_id = sweep._repo_id(epic_repo)
    card = (sweep.cards or {}).get(ref)
    if epic_repo_id is None or card is None:
        sweep.notes.append(f"{ref}: epic outside the project — release skipped")
        return
    if "needs-human" in card["labels"]:
        sweep.notes.append(f"{ref}: needs-human — epic release held")
        return
    try:
        targets, direct, problem = _members(sweep, card, branch)
    except GitHubError as exc:
        sweep.notes.append(f"{ref}: release set unreadable ({exc}) — deferred")
        return
    if problem:
        sweep.escalate_epic(epic_repo, number, *problem)
        return
    try:
        repo_ids = {t: epic.release_repo(sweep.svc, sweep.project, t) for t in targets}
    except epic.Escalate as exc:
        sweep.escalate_epic(epic_repo, number, exc.policy_id, str(exc))
        return
    order, why = release_set.parse_order(card.get("body") or "", targets)
    if why:
        sweep.escalate_epic(
            epic_repo, number, "epic-release-order", f"Epic release refused: {why}."
        )
        return
    states: dict[str, dict] = {}
    for name in targets:
        try:
            states[name] = (
                _direct_state(sweep, card, name, repo_ids[name])
                if name.lower() in direct
                else _state(sweep, name, branch)
            )
        except GitHubError as exc:
            sweep.notes.append(
                f"{ref}: release state in {name} unreadable ({exc}) — deferred"
            )
            return
        if not states[name]:
            sweep.notes.append(f"{ref}: open PRs of {name} unknown — release deferred")
            return
    omitted = {name for name in targets if states[name]["state"] == OMITTED}
    if omitted:
        targets = [name for name in targets if name not in omitted]
        order = [name for name in order if name not in omitted]
    unused = [name for name in targets if states[name]["state"] == UNUSED]
    if unused:
        name = unused[0]
        sweep.escalate_epic(
            epic_repo,
            number,
            "epic-release-direct-unused",
            "Epic release refused: `Direct repositories:` names "
            f"{name}, which has no story of this epic.",
        )
        return
    released = [t for t in targets if states[t]["state"] == MERGED]
    pending = [t for t in targets if t not in released]
    sweep.report.setdefault("epic_releases", []).append(
        {"epic": ref, "branch": branch, "released": released, "pending": pending}
    )
    # Spec 023: before any escalation or close, never holding either. An empty
    # release set has no source bundle to analyse and must not remain pending.
    if targets:
        try:
            human_followup_jobs.observe(
                sweep, epic_repo, number, branch, targets, states
            )
        except Exception as exc:  # noqa: BLE001 - the analysis never stops a release
            sweep.notes.append(
                f"{ref}: follow-up analysis failed ({type(exc).__name__})"
            )
    for name in pending:
        s = states[name]
        if s["state"] == CLOSED and _closed_once(sweep, ref, name, s):
            sweep.escalate_epic(
                epic_repo,
                number,
                "epic-release-closed",
                f"Epic release stopped: the release PR {name}#{s['pr']} was closed "
                f"without merging. Repositories already released stay released "
                f"({', '.join(released) or 'none'}). Reopen it, or remove "
                "`needs-human` to have Autop open a new release PR.",
            )
            return
    missing = [t for t in pending if states[t]["state"] == MISSING]
    if missing:
        sweep.escalate_epic(
            epic_repo,
            number,
            "epic-release-branch-missing",
            f"Epic release refused: integration branch `{branch}` does not exist "
            f"in {', '.join(missing)} and nothing was released from it there. "
            "Restore the branch or correct the epic's `Integration repositories:` "
            "line, then remove `needs-human`.",
        )
        return
    _publish(sweep, epic_repo_id, number, ref, branch, targets, order, states, repo_ids)
    if not pending:
        _close(sweep, epic_repo_id, number, branch, released)
        if released:
            sweep.notes.append(
                f"{ref}: released in {', '.join(released)} — closing epic"
            )
        else:
            sweep.notes.append(f"{ref}: no release repositories remain — closing epic")
        return
    sweep.notes.append(
        f"{ref}: release pending in {', '.join(pending)}"
        + (f"; released in {', '.join(released)}" if released else "")
    )
    for name in pending:
        if states[name]["state"] != READY:
            continue
        with sweep.svc.database().transaction() as conn:
            waiting = epic_findings.unfiled(
                conn,
                sweep.project.workspace_id,
                sweep.project.id,
                ref,
                name,
            )
        if waiting is None:
            sweep.notes.append(
                f"{ref}: finalize of `{name}` waits — findings record unreadable"
            )
            continue
        if waiting:
            sweep.notes.append(
                f"{ref}: finalize of `{name}` waits on {waiting} finding(s) being filed"
            )
            continue
        sweep._job(
            {
                "kind": "epic_finalize",
                "repo_id": repo_ids[name],
                "number": number,
                "branch": branch,
                "epic_repo_id": epic_repo_id,
                "releases": len(targets),
                "release_repos": targets,
                "release_order": order,
            },
            escalate_on=(epic_repo, number),
        )


def _members(
    sweep: Any, card: dict, branch: str
) -> tuple[list[str], set[str], tuple | None]:
    """(release repositories, direct keys, refusal), integration first."""
    owner = rules._owner(card.get("repo") or "")
    direct_names = rules.direct_repos(card.get("body") or "", owner) or []
    direct = {name.lower() for name in direct_names}
    canon: dict[str, str] = {}
    for c in (sweep.cards or {}).values():
        if c.get("parent") != card["ref"]:
            continue
        for p in c["prs"]:
            if p["state"] == "MERGED" and p["base"] == branch and p.get("repo"):
                canon.setdefault(p["repo"].lower(), p["repo"])
    for name in epic.branch_repos(sweep.svc, sweep.project, sweep.token, branch):
        canon.setdefault(name.lower(), name)
    canon = {key: name for key, name in canon.items() if key not in direct}
    listed = rules.integration_repos(card.get("body") or "", owner)
    if listed is None:
        if not canon and not direct_names:
            problem = (
                "epic-release-branch-missing",
                f"Epic release refused: integration branch `{branch}` exists in no "
                "project repository and no child PR merged into it.",
            )
            return [], direct, problem
        listed = sorted(canon.values())
    elif not listed:
        problem = (
            "epic-release-targets",
            "Epic release refused: its `Integration repositories:` line names no "
            "repository.",
        )
        return [], direct, problem
    else:
        keys = {x.lower() for x in listed}
        unlisted = sorted(v for k, v in canon.items() if k not in keys)
        if unlisted:
            problem = (
                "epic-release-unlisted",
                f"Epic release refused: `{branch}` or child work merged into it exists "
                f"in {', '.join(unlisted)}, which its `Integration repositories:` line "
                "does not list. Add the repository to the line (or remove the stray "
                "branch), then remove `needs-human`.",
            )
            return [], direct, problem
    targets = list(listed)
    seen = {name.lower() for name in targets}
    targets.extend(name for name in direct_names if name.lower() not in seen)
    return targets, direct, None


def _direct_state(sweep: Any, card: dict, repo: str, repo_id: int) -> dict:
    """The direct story PR is this repository's release state."""
    stories = [
        c
        for c in (sweep.cards or {}).values()
        if c.get("parent") == card["ref"]
        and str(c.get("repo") or "").lower() == repo.lower()
        and "human-task" not in c.get("labels", set())
    ]
    direct = {"direct": True}
    if not stories:
        return direct | {"state": UNUSED}
    if all(
        str(story.get("state") or "").upper() == "CLOSED" and not story.get("prs")
        for story in stories
    ):
        return direct | {"state": OMITTED}
    default_branch = _default_branch(sweep, repo, repo_id)
    if default_branch is None:
        return {}
    prs = [
        p
        for story in stories
        for p in story.get("prs", [])
        if str(p.get("repo") or "").lower() == repo.lower()
        and p.get("base") == default_branch
    ]
    by_state = {p.get("state"): p for p in reversed(prs)}
    # A reopened story can retain an older merge beside its active release PR.
    if found := by_state.get("OPEN"):
        rows = next(
            (v for k, v in (sweep.rows or {}).items() if k.lower() == repo.lower()),
            None,
        )
        if sweep.pr_list_complete is not True or not isinstance(rows, list):
            return {}
        row = next(
            (
                r
                for r in rows
                if isinstance(r, dict) and r.get("number") == found.get("number")
            ),
            None,
        )
        if row is None:
            return {}
        return direct | {
            "state": OPEN,
            "pr": found.get("number"),
            "head": row.get("headRefOid"),
            "base": row.get("baseRefName") or found.get("base"),
        }
    if found := by_state.get("MERGED"):
        number = int(found["number"])
        pull = sweep.svc.github.request(
            "GET",
            f"/repos/{repo}/pulls/{number}",
            what=f"GET /repos/{repo}/pulls/{number}",
            bearer=sweep.token,
        ).json()
        sha = str(pull.get("merge_commit_sha") or "")
        return direct | {
            "state": MERGED,
            "pr": number,
            "merge_sha": sha,
            "deployed": bool(sha) and _deployed(sweep, repo, sha),
        }
    if found := by_state.get("CLOSED"):
        return direct | {"state": CLOSED, "pr": found.get("number")}
    return direct | {"state": WAITING}


def _default_branch(sweep: Any, repo: str, repo_id: int) -> str | None:
    with sweep.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT default_branch FROM github_repos WHERE id = %s",
            (repo_id,),
        ).fetchone()
    branch = row and row["default_branch"]
    if branch:
        return str(branch)
    found = sweep.svc.github.request(
        "GET",
        f"/repos/{repo}",
        what=f"GET /repos/{repo}",
        bearer=sweep.token,
    ).json()
    branch = found.get("default_branch") if isinstance(found, dict) else None
    return branch if isinstance(branch, str) and branch else None


def _state(sweep: Any, repo: str, branch: str) -> dict:
    """{state, pr, head | merge_sha, deployed}; {} when the repository's
    open-PR rows are unknown or incomplete. A failed GitHub read raises."""
    gh, token = sweep.svc.github, sweep.token
    owner = repo.split("/")[0]
    closed = [
        p
        for p in gh.request(
            "GET",
            f"/repos/{repo}/pulls",
            what="GET /repos/{repo}/pulls",
            bearer=token,
            params={"state": "closed", "head": f"{owner}:{branch}"},
        ).json()
        or []
        if not str((p.get("base") or {}).get("ref") or "").startswith("epic/")
    ]
    merged_releases = [p for p in closed if p.get("merged_at")]
    merged = merged_releases[0] if merged_releases else None
    present: bool | None = None
    if merged is not None:
        try:
            current = gh.request(
                "GET",
                f"/repos/{repo}/branches/{branch}",
                what="GET /repos/{repo}/branches/{branch}",
                bearer=token,
            ).json()
            present = True
        except GitHubError as exc:
            if exc.status != 404:
                raise
            present = False
        commit = (
            current.get("commit") if present and isinstance(current, dict) else None
        )
        branch_head = str(commit.get("sha") or "") if isinstance(commit, dict) else ""
        if present:
            if not branch_head:
                return {}
            merged = next(
                (
                    p
                    for p in merged_releases
                    if str((p.get("head") or {}).get("sha") or "") == branch_head
                ),
                None,
            )
            if merged is None and any(
                not str((p.get("head") or {}).get("sha") or "") for p in merged_releases
            ):
                return {}
        if merged is not None:
            sha = str(merged.get("merge_commit_sha") or "")
            return {
                "state": MERGED,
                "pr": merged.get("number"),
                "base": (merged.get("base") or {}).get("ref"),
                "merge_sha": sha,
                "deployed": bool(sha) and _deployed(sweep, repo, sha),
            }
    rows = next(
        (v for k, v in (sweep.rows or {}).items() if k.lower() == repo.lower()), None
    )
    if sweep.pr_list_complete is not True or not isinstance(rows, list):
        return {}
    for r in rows:
        if (
            isinstance(r, dict)
            and str(r.get("state") or "").upper() == "OPEN"
            and r.get("headRefName") == branch
            and not str(r.get("baseRefName") or "").startswith("epic/")
        ):
            return {
                "state": OPEN,
                "pr": r.get("number"),
                "head": r.get("headRefOid"),
                "base": r.get("baseRefName"),
            }
    if present is None:
        try:
            gh.request(
                "GET",
                f"/repos/{repo}/branches/{branch}",
                what="GET /repos/{repo}/branches/{branch}",
                bearer=token,
            )
            present = True
        except GitHubError as exc:
            if exc.status != 404:
                raise
            present = False
    if unmerged := next((p for p in closed if not p.get("merged_at")), None):
        return {"state": CLOSED, "pr": unmerged.get("number"), "branch": present}
    return {"state": READY if present else MISSING}


def _deployed(sweep: Any, repo: str, sha: str) -> bool:
    """The merge commit's check runs (CI, and its deploy job where the repo
    deploys on main) all completed green. No checks at all: nothing deploys
    from that repository, so it is done. Unreadable or paged: not yet."""
    try:
        body = sweep.svc.github.request(
            "GET",
            f"/repos/{repo}/commits/{sha}/check-runs",
            what="GET /repos/{repo}/commits/{sha}/check-runs",
            bearer=sweep.token,
            params={"per_page": 100},
        ).json()
    except GitHubError:
        return False
    runs = body.get("check_runs") if isinstance(body, dict) else None
    if not isinstance(runs, list) or int(body.get("total_count") or 0) != len(runs):
        return False
    return all(
        r.get("status") == "completed"
        and r.get("conclusion") in {"success", "neutral", "skipped"}
        for r in runs
    )


def _closed_once(sweep: Any, ref: str, repo: str, s: dict) -> bool:
    """True the first time this closed release PR is seen (escalate it);
    afterwards a person has dealt with it, and the repository is released
    anew when its branch still exists. The record is workspace-scoped."""
    key = f"epic-release-closed:{ref}:{repo.lower()}#{int(s['pr'])}"
    ws, pid = sweep.project.workspace_id, sweep.project.id
    with sweep.svc.database().transaction() as conn:
        first = not counters.evidence(conn, ws, pid, key)
        if first:
            counters.set_evidence(conn, ws, pid, key, {"escalated": True})
    if not first:
        s["state"] = (
            WAITING if s.get("direct") else READY if s.get("branch") else MISSING
        )
    return first


def _publish(
    sweep: Any,
    epic_repo_id: int,
    number: int,
    ref: str,
    branch: str,
    targets: list[str],
    order: list[str],
    states: dict[str, dict],
    repo_ids: dict[str, int],
) -> None:
    """The status table on the epic and every open release PR, and each open
    PR's order gate. A table is planned only when its content differs from
    the last one planned for that issue or PR (a workspace-scoped record with
    a version in the dedup key), so an unchanged release writes nothing."""
    body = release_set.render(ref, branch, targets, order, states)
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    ws, pid = sweep.project.workspace_id, sweep.project.id
    planned: list[outbox.Planned] = []
    with sweep.svc.database().transaction() as conn:

        def table(repo_id: int, num: int) -> None:
            key = f"epic-release-table:{ref}:{repo_id}#{num}"
            record = counters.evidence(conn, ws, pid, key)
            if record.get("digest") == digest:
                return
            version = int(record.get("version") or 0) + 1
            counters.set_evidence(
                conn, ws, pid, key, {"digest": digest, "version": version}
            )
            planned.append(
                outbox.Planned(
                    kind="release_status",
                    dedup=f"{key}:v{version}",
                    repo_id=repo_id,
                    number=num,
                    payload={"marker": release_set.marker(ref), "body": body},
                )
            )

        table(epic_repo_id, number)
        for name in targets:
            s = states[name]
            if s["state"] != OPEN or not s.get("pr"):
                continue
            rid, pr = repo_ids[name], int(s["pr"])
            table(rid, pr)
            planned.extend(
                release_order.reconcile(
                    conn,
                    ws,
                    pid,
                    repo_id=rid,
                    repo=name,
                    pr=pr,
                    head=str(s.get("head") or ""),
                    waits=release_set.waits(order, name, states),
                )
            )
            if s.get("direct"):
                planned.extend(
                    epic_release_hold.reconcile(
                        conn,
                        ws,
                        pid,
                        repo_id=rid,
                        repo=name,
                        pr=pr,
                        head=str(s.get("head") or ""),
                        release=True,
                    )
                )
        if planned:
            outbox.plan(conn, ws, pid, f"epic-release:{epic_repo_id}#{number}", planned)


def _close(
    sweep: Any, epic_repo_id: int, number: int, branch: str, released: list[str]
) -> None:
    """Every release merged: close the epic, then its card to Done — plane
    actions, deduplicated per epic and branch (a replayed sweep plans
    nothing new; `close_issue` is a no-op on a closed issue)."""
    stem = f"epic-release:{epic_repo_id}#{number}:{branch}"
    comment = (
        f"Released: `{branch}` merged to the default branch in "
        f"{', '.join(released)}. Closing the epic."
        if released
        else "No release repositories remain; closing the epic."
    )
    with sweep.svc.database().transaction() as conn:
        outbox.plan(
            conn,
            sweep.project.workspace_id,
            sweep.project.id,
            f"epic-release:{epic_repo_id}#{number}",
            [
                outbox.Planned(
                    kind="close_issue",
                    dedup=f"{stem}:close",
                    repo_id=epic_repo_id,
                    number=number,
                    payload={
                        "comment": comment,
                        "reason": "completed",
                    },
                ),
                outbox.Planned(
                    kind="card",
                    dedup=f"{stem}:done",
                    repo_id=epic_repo_id,
                    number=number,
                    payload={"to": "Done", "from": []},
                ),
            ],
        )
