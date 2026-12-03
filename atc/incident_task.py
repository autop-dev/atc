"""One operator task per credential incident (core 5885ecf, #464).

Ported from dispatcher.py @5885ecf `file_credential_human_task`,
`_find_credential_human_task`, `_credential_task_marker`. The core kept a
pointer file under a lock and searched the project's repositories for a
marker before creating anything, so restarts and concurrent failures could
not duplicate the task, and an unreadable lookup was never permission to
create one. Autop keeps the marker search and its fail-closed rule, and
drops the pointer file: the task lives only in the project's control repo
(D41 — the one repository Autop files into), the incident row is the
durable record, and the outbox dedups the planning (`atc.flows.credentials`
plans it only on the report that opened the incident).

The marker is a hash of (project, org, cause) — one task per incident
identity, found again while it is open; once a human closes it, the next
opening files a fresh one. The body names the cause and the plane's
bounded, already-redacted evidence, never a credential.
"""

from __future__ import annotations

import hashlib
from typing import Any

from atc.github import issues
from atc.store import actions as store
from atc.store import incidents

_EVIDENCE_MAX = 300
_WHAT = {
    incidents.CREDENTIAL_INVALID: (
        "restore the Git credential for",
        "Autop refused the job credential (the Autop Coder installation token "
        "for a repository of this project)",
        "The scheduler is holding this project's sweeps and retrospectives until "
        "the plane issues the project a token again, or you resume the project.",
    ),
    incidents.PUBLICATION_AUTH: (
        "publication proof cannot authenticate for",
        "the runner could not authenticate its publication proof although the "
        "plane issued a token",
        "Implement cards that hit it are Blocked with their checkout kept; the "
        "incident clears on the next proven publication.",
    ),
}


def marker(project_id: str, org: str, cause: str) -> str:
    identity = f"{project_id}:{org.lower()}:{cause}".encode()
    return f"<!-- autop:credential-incident:{hashlib.sha256(identity).hexdigest()} -->"


def _evidence(text: Any) -> str:
    """One line inside a code span: no markdown, no @mention pings."""
    flat = " ".join(str(text or "").split()).replace("`", "'")
    return flat[:_EVIDENCE_MAX] or "none recorded"


def _find(ctx, repo: str, mark: str) -> int | None:
    """An open task of this plane's bot carrying the marker. A failed
    listing raises (the action fails and nothing is created): never a
    duplicate on an unreadable lookup, as the core."""
    for item in ctx.svc.github.paginate_list(
        f"/repos/{repo}/issues?state=open&labels=human-task",
        bearer=ctx.token,
        what="GET /repos/{repo}/issues?labels=human-task",
    ):
        if "pull_request" in item or mark not in str(item.get("body") or ""):
            continue
        author = str((item.get("user") or {}).get("login") or "").lower()
        if author == ctx.bot.lower():
            return int(item["number"])
    return None


def file(ctx, a: store.Action) -> dict[str, Any]:
    from atc.actions import _Skip

    if a.repo_id != ctx.control_repo_id:
        raise _Skip("incident tasks are filed into the project's control repo only")
    p = a.payload
    cause, org = str(p.get("cause") or ""), str(p.get("org") or "")
    if cause not in _WHAT or not org:
        raise _Skip(f"not a credential incident: {cause!r}")
    mark = marker(a.project_id, org, cause)
    found = _find(ctx, ctx.repo, mark)
    if found is not None:
        return {"issue": found, "note": "already filed"}
    title, what, effect = _WHAT[cause]
    body = (
        f"{mark}\n\n"
        f"Git authentication failed for project `{ctx.project_slug}` in "
        f"organisation `{org}` (repository `{p.get('repo') or ''}`): {what}.\n\n"
        f"{effect}\n\n"
        f"Evidence: `{_evidence(p.get('detail'))}`\n\n"
        "Options:\n"
        "1. Check that the Autop Coder App is installed on the organisation and "
        "covers every repository of the project, and that the project is active "
        "and its organisation verified in the Autop console.\n"
        "2. Check the runner's job events for the refusal reason.\n\n"
        "Recommendation: repair the installation or project, then press "
        "*Sweep now* (or resume the project) in the console. Every job still runs "
        "its read-only credential check before an agent starts."
    )
    created = issues.create_issue(
        ctx.svc.github,
        ctx.token,
        ctx.repo,
        title=f"Human task: {title} {ctx.project_slug} ({org})",
        body=body,
        labels=["human-task"],
    )
    return {"issue": created.get("number"), "note": "filed"}
