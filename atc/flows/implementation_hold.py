"""Live implementation holds at plane publication boundaries (C9)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from atc.db import Rejected
from atc.github import repo_auth
from atc.github.client import GitHubError
from atc.store import intake
from atc.store.leases import OUTCOMES, LeaseStore

UNKNOWN = "could not verify implementation holds"
READY_LABEL = "release-ready"
_LINE = re.compile(r"^\s*blocked[- ]by:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_REF = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")


def _ready(row) -> bool | None:
    labels = row.get("labels") if isinstance(row, dict) else None
    if not isinstance(labels, list) or any(
        not isinstance(label, dict) or not isinstance(label.get("name"), str)
        for label in labels
    ):
        return None
    return READY_LABEL in {label["name"] for label in labels}


def reason(read, repo: str, issue: int, question_label="blocked-on-question") -> str:
    """`read(path, pages=False)` returns parsed JSON or None on a failed read.

    Keep this policy aligned with autop_runner.executor.implementation_hold: labels,
    native dependencies and the board's existing Blocked-by body syntax.
    """
    found = read(f"repos/{repo}/issues/{issue}")
    if not isinstance(found, dict) or found.get("state") not in {"open", "closed"}:
        return UNKNOWN
    labels = found.get("labels") or []
    if not isinstance(labels, list) or any(
        not isinstance(lb, dict) or not isinstance(lb.get("name"), str) for lb in labels
    ):
        return UNKNOWN
    names = {lb.get("name") for lb in labels}
    for label in (question_label, "needs-human", "human-task"):
        if label in names:
            return f"{label} hold on issue #{issue}"
    pages = read(f"repos/{repo}/issues/{issue}/dependencies/blocked_by", pages=True)
    if not isinstance(pages, list) or len(pages) > 10:
        return UNKNOWN
    for page in pages:
        if not isinstance(page, list):
            return UNKNOWN
        for row in page:
            if not isinstance(row, dict) or row.get("state") not in {"open", "closed"}:
                return UNKNOWN
            if row["state"] == "open":
                ready = _ready(row)
                if ready is None:
                    return UNKNOWN
                if ready:
                    continue
                return "open native implementation dependency"
    refs = {
        (owner_repo or repo, int(number))
        for line in _LINE.findall(str(found.get("body") or ""))
        for owner_repo, number in _REF.findall(line)
    }
    if len(refs) > 100:
        return UNKNOWN
    for owner_repo, number in sorted(refs):
        if owner_repo.split("/")[0].lower() != repo.split("/")[0].lower():
            return UNKNOWN
        dependency = read(f"repos/{owner_repo}/issues/{number}")
        if not isinstance(dependency, dict) or dependency.get("state") not in {
            "open",
            "closed",
        }:
            return UNKNOWN
        if dependency["state"] == "open":
            ready = _ready(dependency)
            if ready is None:
                return UNKNOWN
            if ready:
                continue
            return f"open implementation dependency {owner_repo}#{number}"
    return ""


def check(gh, token: str | Callable[[str], str], repo: str, issue: int) -> str:
    def read(path, pages=False):
        try:
            auth = token("/".join(path.split("/")[1:3])) if callable(token) else token
            if not pages:
                return gh.request(
                    "GET",
                    "/" + path,
                    bearer=auth,
                    what="GET implementation issue hold",
                ).json()
            result = []
            for page in range(1, 11):
                rows = gh.request(
                    "GET",
                    "/" + path,
                    bearer=auth,
                    params={"per_page": 100, "page": page},
                    what="GET implementation dependencies",
                ).json()
                result.append(rows)
                if not isinstance(rows, list) or len(rows) < 100:
                    return result
            return None
        except (GitHubError, ValueError):
            return None

    return reason(read, repo, issue)


# Endings the plane's re-check leaves as reported. `spec_unresolvable` is a
# refusal before any worktree, agent or publication (the issue or its pinned
# spec could not be read or validated): its settlement already blocks the card
# with the spec cause, and rewriting it as an unverified hold replaced that
# cause with the runner's generic headline (web#1353, 2026-10-20).
_NOT_REVERIFIED = frozenset(
    {
        "cancelled",
        "credential_invalid",
        "publication_check_auth_failed",
        "paused-on-question",
        "implementation_blocked",
        "spec_unresolvable",
    }
)


def verify_report(
    svc, workspace_id, runner_id, job_id, attempt_id, epoch, outcome, detail
):
    """Read holds outside settlement's transaction, then let finish re-fence.

    Keep the transport outcome for idempotent terminal replays. Settlement
    derives the blocked job state from the corrected run, not the CLI exit.
    """
    run = detail.get("run")
    if isinstance(run, Mapping) and "hold_verification" in run:
        # Plane-owned (spec 026 US1): a runner's own value is dropped.
        run = {k: v for k, v in run.items() if k != "hold_verification"}
        detail = {**detail, "run": run}
    db = svc.database()
    leases = LeaseStore(db, workspace_id)
    with db.transaction() as conn:
        if (
            leases._terminal_replay(
                conn, job_id, attempt_id, epoch, runner_id, OUTCOMES[outcome]
            )
            is not None
        ):
            return detail
        job = leases._current(conn, job_id, attempt_id, epoch, runner_id)
        if (
            job["kind"] != "implement"
            or job.get("cancel_requested")
            or outcome == "abandoned"
        ):
            return detail
        packet = job["packet"]
        issue = int((packet.get("issue") or {}).get("number") or 0)
        project = conn.execute(
            "SELECT account_id FROM projects WHERE workspace_id = %s AND id = %s",
            (workspace_id, job["project_id"]),
        ).fetchone()
        installation = (
            intake.live_installation(conn, "atc", project["account_id"])
            if project
            else None
        )
    run = detail.get("run")
    if (
        not issue
        or not isinstance(run, Mapping)
        or run.get("subtype") in _NOT_REVERIFIED
    ):
        return detail
    try:
        scope = leases.publishing_scope(job_id, attempt_id, epoch, runner_id)
        token = (
            repo_auth.installation_token(svc, "atc", installation.installation_id).token
            if installation and installation.status == "active"
            else None
        )
        held = check(svc.github, token, scope.repo, issue) if token else UNKNOWN
    except Rejected:
        held = UNKNOWN
    if not held:
        return detail
    return {
        **detail,
        "run": {
            **run,
            "ok": False,
            "subtype": "implementation_blocked",
            "result": held,
            # Stored detail only (spec 026 US1): settlement words the cause as
            # the plane's own re-check. The runner never reads it.
            "hold_verification": "plane",
        },
    }
