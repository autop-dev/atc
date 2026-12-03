"""Hold an epic's release PRs while their reported findings are open.

The findings record is the durable source of the bugs reproduced by
``epic_finalize`` (spec 060 US1).  This module projects the subset for one
release repository as a plane record, commit status and one marker-backed
comment.  The plane record, rather than the best-effort status, is what the
merge pass trusts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from atc.store import actions as outbox
from atc.store import counters

MARKER = "<!-- autop:epic-findings -->"
# ``issues.status_context`` maps it to ``Autop / epic-findings``.
STATUS_KIND = "epic-findings"
PENDING, SUCCESS = "pending", "success"
_LISTED = 20


def key(repo: str, pr: int) -> str:
    return f"findings-gate:{repo.lower()}#{int(pr)}"


def pending(conn: Any, workspace_id: str, project_id: str, repo: str, pr: int) -> bool:
    """Whether the plane's merge pass must hold this release PR."""
    record = counters.evidence(conn, workspace_id, project_id, key(repo, pr))
    return record.get("state") == PENDING


def description(refs: list[str], unfiled: int = 0) -> str:
    if not refs and not unfiled:
        return "Findings closed"
    if not refs:
        return f"Waiting on {unfiled} finding(s) being filed"
    detail = ", ".join(refs)
    if unfiled:
        detail += f", {unfiled} being filed"
    return f"Waiting on {len(refs) + unfiled} open finding(s): {detail}"


def comment_body(refs: list[str], unfiled: int = 0) -> str:
    """Receiver-authored text only: normalized refs and fixed wording."""
    if not refs and not unfiled:
        return (
            f"{MARKER}\n**Findings closed.** Every finding bug of this epic in "
            "this repository is closed, so `Autop / epic-findings` is now "
            "success. The usual review and merge rules still apply."
        )
    items = [f"- [ ] {ref}" for ref in refs[:_LISTED]]
    if len(refs) > _LISTED:
        items.append(f"- … and {len(refs) - _LISTED} more filed bug(s)")
    if unfiled:
        items.append(f"- [ ] {unfiled} finding(s) being filed")
    return (
        f"{MARKER}\n**Findings open.** Finalize of this epic reproduced defects "
        "in this repository that are filed as bugs under the epic. This release "
        "PR must not merge until they are closed:\n\n"
        + "\n".join(items)
        + "\n\nUntil then `Autop / epic-findings` stays pending and Autop "
        "will not merge this PR."
    )


def refs_for(
    record: Mapping[str, Any], repo: str, states: Mapping[str, str]
) -> tuple[list[str], int] | None:
    """Return this repository's open filed refs and unfiled count.

    A filed finding whose live issue state is absent makes the whole result
    unknown.  The caller then leaves an existing gate byte-for-byte alone;
    an unfiled finding is known to be open and needs no GitHub read.
    """
    refs: list[str] = []
    unfiled = 0
    entries = record.get("findings")
    if entries is None and not record:
        return refs, unfiled
    if not isinstance(entries, Mapping):
        return None
    for finding in entries.values():
        if not isinstance(finding, Mapping):
            return None
        target = str(finding.get("repo") or "")
        if not target:
            return None
        if target.lower() != repo.lower():
            continue
        issue = finding.get("issue")
        if issue is None:
            unfiled += 1
            continue
        if type(issue) is not int:
            return None
        ref = f"{target}#{issue}"
        if ref not in states:
            return None
        if states[ref] == "OPEN":
            refs.append(ref)
    return sorted(set(refs)), unfiled


def reconcile(
    conn: Any,
    workspace_id: str,
    project_id: str,
    *,
    repo_id: int,
    repo: str,
    pr: int,
    epic: int,
    refs: Iterable[str],
    unfiled: int = 0,
    head: str = "",
    dedup: str = "",
) -> list[outbox.Planned]:
    """Persist and project one gate transition; an unchanged gate writes nothing."""
    refs = sorted(set(refs))
    unfiled = max(0, int(unfiled))
    record_key = key(repo, pr)
    record = counters.evidence(conn, workspace_id, project_id, record_key)
    if not refs and not unfiled and not record:
        return []
    state = PENDING if refs or unfiled else SUCCESS
    new_state = record.get("state") != state
    new_refs = list(record.get("refs") or []) != refs
    new_unfiled = int(record.get("unfiled") or 0) != unfiled
    new_head = bool(head) and record.get("sha") != head
    if not (new_state or new_refs or new_unfiled or new_head):
        return []

    version = int(record.get("version") or 0) + 1
    stem = dedup or f"findings-gate:{repo_id}#{int(pr)}:v{version}"
    planned = [
        outbox.Planned(
            kind="status",
            dedup=f"{stem}:status",
            repo_id=repo_id,
            number=int(pr),
            payload={
                "kind": STATUS_KIND,
                "state": state,
                "description": description(refs, unfiled)[:140],
                "sha": head,
            },
        )
    ]
    if new_state or new_refs or new_unfiled:
        planned.append(
            outbox.Planned(
                kind="release_status",
                dedup=f"{stem}:comment",
                repo_id=repo_id,
                number=int(pr),
                payload={
                    "marker": MARKER,
                    "body": comment_body(refs, unfiled),
                },
            )
        )
    counters.set_evidence(
        conn,
        workspace_id,
        project_id,
        record_key,
        {
            "epic": int(epic),
            "refs": refs,
            "unfiled": unfiled,
            "state": state,
            "sha": head or str(record.get("sha") or ""),
            "version": version,
        },
    )
    return planned


def on_head(
    conn: Any,
    workspace_id: str,
    project_id: str,
    *,
    repo_id: int,
    repo: str,
    pr: int,
    head: str,
) -> list[outbox.Planned]:
    """Project an existing gate's current state onto a synchronized head."""
    record = counters.evidence(conn, workspace_id, project_id, key(repo, pr))
    if not record or not head:
        return []
    is_pending = record.get("state") == PENDING
    return reconcile(
        conn,
        workspace_id,
        project_id,
        repo_id=repo_id,
        repo=repo,
        pr=pr,
        epic=int(record.get("epic") or 0),
        refs=(record.get("refs") or []) if is_pending else [],
        unfiled=int(record.get("unfiled") or 0) if is_pending else 0,
        head=head,
    )
