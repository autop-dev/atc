"""Park mutating work that a runner reports an Autop guard refused."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from contextlib import suppress
from typing import Any

from atc.db import Rejected
from atc.store import counters

KINDS = (
    "implement",
    "ci_fix",
    "conflict_fix",
    "address_review",
    "address_issue_comment",
    "apply_suggestion",
    "epic_finalize",
)
GUARDS = ("codex-git", "codex-gh", "credential-git", "credential-gh")
NOTE = "parked: waiting on Autop blocker"


def _blockers(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    run = detail.get("run")
    raw = run.get("autop_blockers") if isinstance(run, Mapping) else None
    candidates = raw[:10] if isinstance(raw, list) else ()
    return [
        dict(item)
        for item in candidates
        if isinstance(item, Mapping)
        and item.get("guard") in GUARDS
        and isinstance(item.get("operation"), str)
        and item["operation"]
    ]


def classify(job: Any, detail: Mapping[str, Any]) -> bool:
    """Whether this unpublished failed run must bypass its ordinary settler."""
    run = detail.get("run")
    if job.kind not in KINDS or not isinstance(run, Mapping) or run.get("ok") is True:
        return False
    published = detail.get("pr") or run.get("pr")
    published = (type(published) is int and published > 0) or (
        isinstance(published, str) and published.isdigit() and int(published) > 0
    )
    return not published and bool(_blockers(detail))


def fingerprint(blocker: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        f"{blocker['guard']}\0{blocker['operation']}".encode()
    ).hexdigest()[:12]


def key(repo: str, number: int, kind: str) -> str:
    return f"autopblocker-park:{repo}#{number}:{kind}"


def reverse_key(repo: str, blocker_fingerprint: str) -> str:
    return f"autopblocker-waiters:{repo}:{blocker_fingerprint}"


def _lock(conn: Any, ws: str, pid: str, state_key: str) -> None:
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"autop-blocker:{ws}:{pid}:{state_key}",),
    )


def _lock_many(conn: Any, ws: str, pid: str, state_keys: Iterable[str]) -> None:
    for state_key in sorted(set(state_keys)):
        _lock(conn, ws, pid, state_key)


def parked(conn: Any, ws: str, pid: str, repo: str, number: int, kind: str) -> bool:
    state_key = key(repo, number, kind)
    _lock(conn, ws, pid, state_key)
    return bool(counters.evidence(conn, ws, pid, state_key))


def park(conn: Any, plan: Any, job: Any, detail: Mapping[str, Any], charged: Any):
    """Refund, persist both indexes, and plan one filing action per defect."""
    from atc.flows.outcomes import charged_key

    ws, pid = job.workspace_id, job.project_id
    if (attempt_key := charged_key(job)) is not None:
        counters.refund(conn, ws, pid, attempt_key, charged)
    blockers = _blockers(detail)
    repo, number = str(job.repo), int(job.number)
    park_key = key(repo, number, job.kind)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in blockers:
        grouped.setdefault(fingerprint(item), []).append(item)
    _lock(conn, ws, pid, park_key)
    previous = counters.evidence(conn, ws, pid, park_key).get("fingerprints", [])
    fingerprints = sorted(
        set(grouped) | {value for value in previous if isinstance(value, str)}
    )
    for reverse in (reverse_key(job.repo, value) for value in fingerprints):
        _lock(conn, ws, pid, reverse)
        record = counters.evidence(conn, ws, pid, reverse)
        saved = record.get("targets", [])
        counters.set_evidence(
            conn,
            ws,
            pid,
            reverse,
            {**record, "targets": sorted(set(saved) | {park_key})},
        )
    counters.set_evidence(
        conn,
        ws,
        pid,
        park_key,
        {"fingerprints": fingerprints, "blocker_repo": job.repo, "job_id": job.id},
    )
    blocked_repo = str(job.packet.get("epic_repo") or repo)
    for value, items in grouped.items():
        plan.add(
            "file_autop_blocker",
            f"autop-blocker:{value}",
            blockers=items,
            fingerprint=value,
            target={"repo": blocked_repo, "number": number, "kind": job.kind},
        )
    return "failed", NOTE


def bind(
    conn: Any,
    ws: str,
    pid: str,
    repo: str,
    value: str,
    job_id: str,
    issue: int,
) -> None:
    """Bind this job's park to the concrete issue created for its defect."""
    state_key = reverse_key(repo, value)
    initial = counters.evidence(conn, ws, pid, state_key)
    _lock_many(conn, ws, pid, (*initial.get("targets", []), state_key))
    record = counters.evidence(conn, ws, pid, state_key)
    bindings = dict(record.get("issues", {}))
    for target_key in record.get("targets", []):
        parked = counters.evidence(conn, ws, pid, target_key)
        if parked.get("job_id") == job_id and value in parked.get("fingerprints", []):
            bindings.setdefault(target_key, issue)
    if bindings != record.get("issues", {}):
        counters.set_evidence(conn, ws, pid, state_key, {**record, "issues": bindings})


def _bound_issue(record: Mapping[str, Any], state_key: str) -> int | None:
    bindings = record.get("issues")
    if isinstance(bindings, Mapping) and type(bindings.get(state_key)) is int:
        return bindings[state_key]
    issue = record.get("issue")
    return issue if type(issue) is int else None


def _waiters(conn: Any, ws: str, pid: str) -> list[tuple[str, str, dict[str, Any]]]:
    prefix = "autopblocker-waiters:"
    rows = conn.execute(
        "SELECT state_key, evidence FROM retry_state WHERE workspace_id = %s "
        "AND scope = %s AND state_key LIKE %s",
        (ws, str(pid), f"{prefix}%"),
    ).fetchall()
    found = []
    for row in rows:
        repo, separator, value = str(row["state_key"])[len(prefix) :].rpartition(":")
        if separator:
            found.append((repo, value, dict(row["evidence"] or {})))
    return found


def _reconcile_legacy(
    conn: Any, ws: str, pid: str
) -> list[tuple[str, str, dict[str, Any]]]:
    """Expand pre-resume parks from their durable filing actions."""
    found = _waiters(conn, ws, pid)
    state_keys_by_reverse = {
        reverse_key(repo, value): sorted(set(record.get("targets", [])))
        for repo, value, record in found
    }
    lock_keys = set(state_keys_by_reverse)
    for state_keys in state_keys_by_reverse.values():
        lock_keys.update(state_keys)
    _lock_many(conn, ws, pid, lock_keys)
    for repo, value, _record in found:
        reverse = reverse_key(repo, value)
        state_keys = state_keys_by_reverse[reverse]
        current = counters.evidence(conn, ws, pid, reverse)
        parked_by_key = {
            state_key: counters.evidence(conn, ws, pid, state_key)
            for state_key in state_keys
            if state_key in current.get("targets", [])
        }
        legacy = {
            state_key
            for state_key, parked in parked_by_key.items()
            if not parked.get("job_id")
        }
        bindings = dict(current.get("issues", {}))
        unbound = {
            state_key
            for state_key in parked_by_key
            if type(bindings.get(state_key)) is not int
        }
        needed = legacy | unbound
        if not needed:
            continue
        actions = conn.execute(
            "SELECT a.job_id, a.result, j.target, j.kind FROM plane_actions a "
            "JOIN jobs j ON j.workspace_id = a.workspace_id AND j.id = a.job_id "
            "JOIN github_repos r ON r.id = a.repo_id "
            "WHERE a.workspace_id = %s AND a.project_id = %s "
            "AND a.kind = 'file_autop_blocker' "
            "AND a.payload->>'fingerprint' = %s AND lower(r.full_name) = lower(%s) "
            "ORDER BY a.created_at",
            (ws, pid, value, repo),
        ).fetchall()
        by_target: dict[str, Any] = {}
        for action in actions:
            target_repo, separator, number = str(action["target"]).rpartition("#")
            if not separator or not number.isdigit():
                continue
            state_key = key(target_repo, int(number), action["kind"])
            parked_job_id = parked_by_key.get(state_key, {}).get("job_id")
            if state_key in needed and (
                not parked_job_id or str(action["job_id"]) == parked_job_id
            ):
                by_target.setdefault(state_key, action)
        for state_key, action in by_target.items():
            issue = (action["result"] or {}).get("issue")
            if type(issue) is int:
                bindings.setdefault(state_key, issue)
        updated = {**current, **({"issues": bindings} if bindings else {})}
        if updated != current:
            counters.set_evidence(conn, ws, pid, reverse, updated)
        for state_key in legacy:
            if state_key not in current.get("targets", []):
                continue
            action = by_target.get(state_key)
            parked = counters.evidence(conn, ws, pid, state_key)
            if action is not None and not parked.get("job_id"):
                counters.set_evidence(
                    conn,
                    ws,
                    pid,
                    state_key,
                    {**parked, "job_id": str(action["job_id"])},
                )
    return _waiters(conn, ws, pid)


def resume(
    svc: Any, project: Any, token: str, repo: str, issue: int, _body: str, *, ops=None
) -> int:
    """Remove this issue's bindings and resume work after its last blocker."""
    from atc.flows import followups
    from atc.github import issues
    from atc.github.client import GitHubError

    ws, pid = project.workspace_id, project.id
    found: list[tuple[str, str, dict[str, Any], Any]] = []
    with svc.database().transaction() as conn:
        waiters = [
            (value, reverse)
            for waiter_repo, value, reverse in _waiters(conn, ws, pid)
            if waiter_repo.casefold() == repo.casefold()
        ]
        if not any(
            _bound_issue(reverse, state_key) == issue
            for _value, reverse in waiters
            for state_key in reverse.get("targets", [])
        ):
            # Old parks may only be bound by the completed filing action.
            legacy = {
                value
                for value, reverse in waiters
                if any(
                    _bound_issue(reverse, state_key) is None
                    for state_key in reverse.get("targets", [])
                )
            }
            if (
                not legacy
                or not conn.execute(
                    "SELECT 1 FROM plane_actions a "
                    "JOIN github_repos r ON r.id = a.repo_id "
                    "WHERE a.workspace_id = %s AND a.project_id = %s "
                    "AND a.kind = 'file_autop_blocker' "
                    "AND lower(r.full_name) = lower(%s) "
                    "AND a.payload->>'fingerprint' = ANY(%s) "
                    "AND a.result->'issue' = %s::jsonb LIMIT 1",
                    (ws, pid, repo, sorted(legacy), str(issue)),
                ).fetchone()
            ):
                return 0
        for waiter_repo, value, reverse in _reconcile_legacy(conn, ws, pid):
            if waiter_repo.casefold() != repo.casefold():
                continue
            for state_key in reverse.get("targets", []):
                if _bound_issue(reverse, state_key) != issue:
                    continue
                parked = counters.evidence(conn, ws, pid, state_key)
                row = (
                    conn.execute(
                        "SELECT kind, target, priority, packet, repo_id FROM jobs "
                        "WHERE workspace_id = %s AND project_id = %s AND id = %s",
                        (ws, pid, parked["job_id"]),
                    ).fetchone()
                    if parked.get("job_id")
                    else None
                )
                found.append((state_key, value, parked, row))
    records: list[tuple[str, str, str | None, Any]] = []
    for state_key, value, parked, row in found:
        built = None
        if row is not None:
            target_repo, separator, number = str(row["target"]).rpartition("#")
            if separator and number.isdigit():
                packet = dict(row["packet"])
                target_repo = str(packet.get("epic_repo") or target_repo)
                spec = {
                    **packet,
                    "kind": row["kind"],
                    "repo_id": row["repo_id"],
                    "number": int(number),
                    "priority": row["priority"],
                }
                try:
                    target = issues.issue(svc.github, token, target_repo, int(number))
                except GitHubError:
                    # A 404 can mean lost App access; keep the park for retry.
                    continue
                target_state = target.get("state")
                if not isinstance(target_state, str) or target_state not in {
                    "open",
                    "closed",
                }:
                    continue
                if target_state == "open" and not (
                    issues.label_names(target) & {"needs-human"}
                ):
                    with suppress(Rejected):
                        built = followups.build(svc, project, spec)
        records.append((state_key, value, parked.get("job_id"), built))

    def apply(conn: Any) -> int:
        created = 0
        _lock_many(conn, ws, pid, (state_key for state_key, *_rest in records))
        reverse_keys = {
            reverse_key(str(parked.get("blocker_repo") or repo), prior)
            for state_key, _value, job_id, _built in records
            for parked in [counters.evidence(conn, ws, pid, state_key)]
            if parked.get("job_id") == job_id
            for prior in parked.get("fingerprints", [])
        }
        _lock_many(conn, ws, pid, reverse_keys)
        for state_key, value, job_id, built in records:
            parked = counters.evidence(conn, ws, pid, state_key)
            if parked.get("job_id") != job_id or value not in parked.get(
                "fingerprints", []
            ):
                continue
            reverse = reverse_key(str(parked.get("blocker_repo") or repo), value)
            saved = counters.evidence(conn, ws, pid, reverse)
            targets = [item for item in saved.get("targets", []) if item != state_key]
            if targets:
                bindings = dict(saved.get("issues", {}))
                bindings.pop(state_key, None)
                updated = {**saved, "targets": targets}
                if bindings:
                    updated["issues"] = bindings
                else:
                    updated.pop("issues", None)
                counters.set_evidence(conn, ws, pid, reverse, updated)
            else:
                counters.reset(conn, ws, pid, reverse)
            remaining = [prior for prior in parked["fingerprints"] if prior != value]
            if remaining:
                counters.set_evidence(
                    conn, ws, pid, state_key, {**parked, "fingerprints": remaining}
                )
                continue
            counters.reset(conn, ws, pid, state_key)
            if built is not None:
                followups.create_in(conn, svc, project, built)
                created += 1
        return created

    if ops is not None:
        ops.append(apply)
        return len(records)
    with svc.database().transaction() as conn:
        return apply(conn)


def resume_closed(svc: Any, project: Any, token: str) -> int:
    """Sweep fallback for blocker issues closed without a delivery."""
    from atc.github import issues
    from atc.github.client import GitHubError

    with svc.database().transaction() as conn:
        rows = _reconcile_legacy(conn, project.workspace_id, project.id)
    resumed = 0
    bound = {
        (repo, number)
        for repo, _value, record in rows
        for state_key in record.get("targets", [])
        if (number := _bound_issue(record, state_key)) is not None
    }
    for repo, number in sorted(bound):
        try:
            blocker = issues.issue(svc.github, token, repo, number)
        except GitHubError:
            continue
        if blocker.get("state") == "closed":
            resumed += resume(svc, project, token, repo, number, str(blocker["body"]))
    return resumed
