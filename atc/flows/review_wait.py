"""Durable state and visible actions for a PR waiting on another PR."""

from __future__ import annotations

from typing import Any

from atc.flows.intake import MARKER, planned
from atc.github.client import GitHubUnavailable
from atc.store import counters


def _key(repo: str, number: int, *, reverse: bool = False) -> str:
    return f"prreview-{'waiters' if reverse else 'wait'}:{repo}#{number}"


def _generation_key(repo: str, number: int) -> str:
    return f"prreview-wait-generation:{repo}#{number}"


def _lock(conn: Any, workspace_id: str, project_id: str, key: str) -> None:
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"review-wait:{workspace_id}:{project_id}:{key}",),
    )


def _remove_reverse(conn: Any, ws: str, pid: str, repo: str, pr: int, dep: int):
    key = _key(repo, dep, reverse=True)
    _lock(conn, ws, pid, key)
    saved = counters.evidence(conn, ws, pid, key).get("prs", [])
    prs = [number for number in saved if type(number) is int and number != pr]
    counters.reset(conn, ws, pid, key)
    if prs:
        counters.set_evidence(conn, ws, pid, key, {"prs": prs})


def _record(conn: Any, ws: str, pid: str, repo: str, pr: int, dep: int):
    _lock(conn, ws, pid, key := _key(repo, pr))
    previous = counters.evidence(conn, ws, pid, key).get("on")
    generation = counters.get(conn, ws, pid, _generation_key(repo, pr))
    if previous != dep or generation < 1:
        counters.bump(conn, ws, pid, _generation_key(repo, pr))
    if type(previous) is int and previous != dep:
        _remove_reverse(conn, ws, pid, repo, pr, previous)
    counters.set_evidence(conn, ws, pid, key, {"on": dep})
    reverse = _key(repo, dep, reverse=True)
    _lock(conn, ws, pid, reverse)
    saved = counters.evidence(conn, ws, pid, reverse).get("prs", [])
    prs = sorted({number for number in saved if type(number) is int} | {pr})
    counters.set_evidence(conn, ws, pid, reverse, {"prs": prs})


def waiting_on(owner: Any, repo: str, pr: int) -> int | None:
    ws, pid = owner.project.workspace_id, owner.project.id
    with owner.svc.database().transaction() as conn:
        value = counters.evidence(conn, ws, pid, _key(repo, pr)).get("on")
    return value if type(value) is int and value > 0 else None


def _waiters(owner: Any, repo: str, dep: int) -> list[int]:
    ws, pid = owner.project.workspace_id, owner.project.id
    with owner.svc.database().transaction() as conn:
        saved = counters.evidence(conn, ws, pid, _key(repo, dep, reverse=True)).get(
            "prs", []
        )
    return sorted({number for number in saved if type(number) is int and number > 0})


def _wait_state(owner: Any, repo: str, pr: int) -> tuple[int, int] | None:
    ws, pid = owner.project.workspace_id, owner.project.id
    with owner.svc.database().transaction() as conn:
        key = _key(repo, pr)
        _lock(conn, ws, pid, key)
        dep = counters.evidence(conn, ws, pid, key).get("on")
        if type(dep) is not int or dep < 1:
            return None
        generation = counters.get(conn, ws, pid, _generation_key(repo, pr))
        if generation < 1:  # Upgrade a wait recorded before generations existed.
            generation = counters.bump(conn, ws, pid, _generation_key(repo, pr))
    return dep, generation


def park(
    owner: Any,
    repo: str,
    pr: int,
    dep: int,
    head_sha: str,
    *,
    workspace_id: str = "",
    project_id: str = "",
    plan: Any = None,
) -> None:
    work = hasattr(owner, "ops")
    ws = owner.project.workspace_id if work else workspace_id
    pid = owner.project.id if work else project_id
    if work:
        owner.ops.append(lambda conn: _record(conn, ws, pid, repo, pr, dep))
    else:
        _record(owner, ws, pid, repo, pr, dep)
    description = f"waiting for #{dep} to merge"
    token = f"<!-- autop-review-wait-comment on={dep} -->"
    body = f"{MARKER}\n{token}\nReview resumes automatically when #{dep} merges."
    if plan is not None:
        plan.status("pr_review", "pending", description, sha=head_sha)
        plan.add(
            "comment_once", f"review-wait:{repo}#{pr}:{dep}", pr, token=token, body=body
        )
        return
    owner.act(
        f"review-wait:{repo}#{pr}:{dep}",
        [
            planned(
                "status",
                f"review-wait-status:{owner.repo_id}#{pr}:{dep}:{head_sha}",
                owner.repo_id,
                pr,
                kind="pr_review",
                state="pending",
                description=description,
                sha=head_sha,
            ),
            planned(
                "comment_once",
                f"review-wait-comment:{owner.repo_id}#{pr}:{dep}",
                owner.repo_id,
                pr,
                token=token,
                body=body,
            ),
        ],
    )


def clear(owner: Any, repo: str, pr: int) -> None:
    ws, pid = owner.project.workspace_id, owner.project.id

    owner.ops.append(lambda conn: _clear(conn, ws, pid, repo, pr))


def _clear(conn: Any, ws: str, pid: str, repo: str, pr: int) -> None:
    key = _key(repo, pr)
    _lock(conn, ws, pid, key)
    _clear_locked(conn, ws, pid, repo, pr, key)


def _clear_locked(conn: Any, ws: str, pid: str, repo: str, pr: int, key: str) -> None:
    dep = counters.evidence(conn, ws, pid, key).get("on")
    counters.reset(conn, ws, pid, key)
    if type(dep) is int:
        _remove_reverse(conn, ws, pid, repo, pr, dep)


def matches_in(
    conn: Any,
    ws: str,
    pid: str,
    repo: str,
    pr: int,
    dependency: int,
    generation: int,
) -> bool:
    key = _key(repo, pr)
    _lock(conn, ws, pid, key)
    current = counters.evidence(conn, ws, pid, key).get("on")
    current_generation = counters.get(conn, ws, pid, _generation_key(repo, pr))
    return current == dependency and current_generation == generation


def matches_now(
    database: Any,
    ws: str,
    pid: str,
    repo: str,
    pr: int,
    dependency: int,
    generation: int,
) -> bool:
    with database.transaction() as conn:
        return matches_in(conn, ws, pid, repo, pr, dependency, generation)


def clear_if_matches_in(
    conn: Any,
    ws: str,
    pid: str,
    repo: str,
    pr: int,
    dependency: int,
    generation: int,
) -> bool:
    key = _key(repo, pr)
    if not matches_in(conn, ws, pid, repo, pr, dependency, generation):
        return False
    _clear_locked(conn, ws, pid, repo, pr, key)
    return True


def _queue_review_if_matches(
    owner: Any, repo: str, pr: int, dependency: int, generation: int
) -> None:
    from atc.db import Rejected
    from atc.flows import followups

    try:
        record = followups.build(
            owner.svc,
            owner.project,
            {
                "kind": "pr_review",
                "repo_id": owner.repo_id,
                "number": pr,
                "priority": "P1",
            },
        )
    except Rejected as exc:
        owner.note(f"pr_review refused: {exc}")
        if str(exc).startswith("could not enumerate changed files"):
            raise GitHubUnavailable(
                502, "GET dependency-wait review changed files"
            ) from exc
        return

    ws, pid = owner.project.workspace_id, owner.project.id

    def create_and_clear(conn: Any) -> None:
        key = _key(repo, pr)
        _lock(conn, ws, pid, key)
        current = counters.evidence(conn, ws, pid, key).get("on")
        current_generation = counters.get(conn, ws, pid, _generation_key(repo, pr))
        if current != dependency or current_generation != generation:
            return
        followups.create_in(conn, owner.svc, owner.project, record)
        _clear_locked(conn, ws, pid, repo, pr, key)

    owner.ops.append(create_and_clear)


def _escalate_if_matches(
    owner: Any, delivery: Any, pr: int, dependency: int, generation: int
) -> None:
    from atc.store import actions as outbox

    ws, pid = owner.project.workspace_id, owner.project.id
    repo, repo_id = owner.repo, owner.repo_id
    reason = f"dependency #{dependency} was closed unmerged"

    def clear_and_escalate(conn: Any) -> None:
        if not clear_if_matches_in(conn, ws, pid, repo, pr, dependency, generation):
            return
        counters.reset(conn, ws, pid, f"prreview-terminal:{repo}#{pr}")
        outbox.plan(
            conn,
            ws,
            pid,
            f"review-wait-resume:{delivery.delivery}:{repo_id}#{pr}",
            [
                planned(
                    "escalate",
                    f"review-wait-closed:{repo_id}#{pr}:{dependency}",
                    repo_id,
                    pr,
                    entity="pr",
                    policy_id="pr-review-dependency-closed",
                    reason=reason,
                )
            ],
        )
        owner.note(f"PR #{pr} needs-human: {reason}")

    owner.ops.append(clear_and_escalate)


def resume(owner: Any, delivery: Any, dependency: dict) -> None:
    """Resume open PRs waiting on a dependency that just closed."""
    from atc.flows import epic_routing
    from atc.flows.intake_review import clear as clear_review_state
    from atc.github import pulls

    dep = dependency.get("number")
    if not isinstance(dep, int):
        owner.note("closed dependency missing PR number")
        return
    merged = dependency.get("merged")
    if type(merged) is not bool:
        raise GitHubUnavailable(502, "GET dependency merge state")
    dependency_head_data = dependency.get("head")
    dependency_head = (
        dependency_head_data.get("ref")
        if isinstance(dependency_head_data, dict)
        else None
    )
    for pr in _waiters(owner, owner.repo, dep):
        wait_state = _wait_state(owner, owner.repo, pr)
        if wait_state is None or wait_state[0] != dep:
            owner.note(f"dependency #{dep} waiter #{pr} was replaced")
            continue
        _, generation = wait_state
        waiter = pulls.pull(owner.svc.github, owner.token, owner.repo, pr)
        waiter_state = waiter.get("state")
        if waiter_state == "closed":
            clear(owner, owner.repo, pr)
            owner.note(f"dependency #{dep} waiter #{pr} is closed")
            continue
        if waiter_state != "open":
            raise GitHubUnavailable(502, "GET dependency waiter state")
        if merged and (not isinstance(dependency_head, str) or not dependency_head):
            raise GitHubUnavailable(502, "GET dependency head ref")
        waiter_base_data = waiter.get("base")
        waiter_base = (
            waiter_base_data.get("ref") if isinstance(waiter_base_data, dict) else None
        )
        if merged and (not isinstance(waiter_base, str) or not waiter_base):
            raise GitHubUnavailable(502, "GET dependency waiter base ref")
        if not merged:
            _escalate_if_matches(owner, delivery, pr, dep, generation)
            continue
        clear_review_state(owner, f"prreview-terminal:{owner.repo}#{pr}")
        actions = []
        if waiter_base == dependency_head:
            base = epic_routing.expected_base(owner, owner.repo, waiter)
            actions.append(
                planned(
                    "retarget",
                    f"review-wait-retarget:{owner.repo_id}#{pr}:"
                    f"{dep}:{generation}:{base}",
                    owner.repo_id,
                    pr,
                    base=base,
                    review_wait_dependency=dep,
                    review_wait_generation=generation,
                )
            )
            actions.append(
                planned(
                    "enqueue",
                    f"review-wait-review:{owner.repo_id}#{pr}:{dep}:{generation}",
                    owner.repo_id,
                    pr,
                    kind="pr_review",
                    repo_id=owner.repo_id,
                    number=pr,
                    priority="P1",
                    clear_review_wait=True,
                    review_wait_dependency=dep,
                    review_wait_generation=generation,
                )
            )
        if actions:
            owner.act(
                f"review-wait-resume:{delivery.delivery}:{owner.repo_id}#{pr}",
                actions,
            )
        else:
            _queue_review_if_matches(owner, owner.repo, pr, dep, generation)


def base_changed(owner: Any, delivery: Any, pull: dict) -> bool:
    """Return whether an edited epic child needs its parent-declared base restored."""
    from atc.flows import epic_routing
    from atc.github import pulls

    number = pull.get("number")
    labels = {
        label.get("name")
        for label in pull.get("labels") or []
        if isinstance(label, dict)
    }
    if type(number) is not int or pull.get("state") != "open" or "autop" not in labels:
        return False
    if str((pull.get("head") or {}).get("ref") or "").startswith("epic/"):
        return False
    parents = [parent for _, parent in epic_routing._parents(owner, owner.repo, pull)]
    if not any(parent is not None for parent in parents):
        return False
    expected = epic_routing.expected_base(owner, owner.repo, pull)
    actual = str((pull.get("base") or {}).get("ref") or "")
    if not actual:
        raise GitHubUnavailable(502, "GET edited pull request base ref")
    if actual == expected:
        return False

    retarget = planned(
        "retarget",
        f"base-guard-retarget:{delivery.delivery}:{owner.repo_id}#{number}",
        owner.repo_id,
        number,
        base=expected,
    )
    dependency = pulls.open_by_head(owner.svc.github, owner.token, owner.repo, actual)
    dep_number = dependency.get("number") if dependency is not None else None
    if type(dep_number) is int and dep_number != number:
        owner.act(
            f"base-guard:{delivery.delivery}:{owner.repo_id}#{number}", [retarget]
        )
        head_sha = str((pull.get("head") or {}).get("sha") or "")
        if not head_sha:
            raise GitHubUnavailable(502, "GET edited pull request head SHA")
        park(owner, owner.repo, number, dep_number, head_sha)
        return True

    token = "<!-- autop-epic-base-corrected -->"
    body = (
        f"{MARKER}\n{token}\n"
        f"Epic child PRs must target their expected base `{expected}`; "
        f"retargeting from `{actual}`."
    )
    owner.act(
        f"base-guard:{delivery.delivery}:{owner.repo_id}#{number}",
        [
            retarget,
            planned(
                "comment_once",
                f"base-guard-comment:{owner.repo_id}#{number}:{expected}:{actual}",
                owner.repo_id,
                number,
                token=token,
                body=body,
            ),
        ],
    )
    return True
