"""The plane settle of a post-release follow-up analysis (control spec 023,
US4).

The runner's `epic_human_followups` report is re-validated here against the
job's own frozen packet, never trusted: the whole list, or nothing.

* A valid report is a list of at most ten `{title, steps, repo, source_id,
  quote}` objects within the runner's caps (title 120, steps 1,200, source id
  160, quote 400 characters; 20 KiB serialized) whose `source_id` names a
  source of the frozen bundle that contains `quote` verbatim, and whose
  `repo` is a repository of the bundle (a release repository or the epic's
  own) still covered by the project. The report's digest must be the
  bundle's. Any foreign, uncited or malformed entry rejects the report.
* Each proposal's identity hashes the epic ref, its target and its
  normalized action (title and steps), never a run or job id; exact canonical
  duplicates collapse to one `file_epic_human_followup` action, whose
  workspace-scoped dedup key (and group) is that identity, planned in the
  terminal transaction (`outcomes.settle`), so they land with the job's state.
* An explicit `[]` (`empty`) is a completed analysis: recorded, nothing
  planned. An absent, failed or rejected report is never zero tasks: the
  lease store requeues a retryable failure up to the job's `max_attempts`;
  the terminal one fails the job and plans one bounded comment on the epic
  per release set (`comment_once`). No `needs-human`, no release hold: the
  key is not replaceable, so no later sweep queues the analysis again.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping
from typing import Any

from atc.redact import redact_text
from atc.store import actions as outbox
from atc.store import counters

ACTION = "file_epic_human_followup"
MAX_ITEMS = 10
LIMITS = {"title": 120, "steps": 1_200, "source_id": 160, "quote": 400}
FIELDS = frozenset({*LIMITS, "repo"})
MAX_JSON_BYTES = 20 * 1024
NOTE_MAX = 300
RESULT = "human-followup-result:"
SIGNAL = "<!-- autop-human-followups-failed:"


class Invalid(Exception):
    """The report is rejected as a whole."""


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def identity(epic_ref: str, repo: str, title: str, steps: str) -> str:
    """The stable epic/action identity: the same action on the same target
    from any run of any analysis of this epic."""
    canon = [epic_ref.lower(), repo.lower(), _norm(title).casefold(), _norm(steps)]
    return hashlib.sha256(json.dumps(canon).encode()).hexdigest()[:32]


def covered(conn: Any, workspace_id: str, project_id: str) -> dict[str, tuple]:
    """Lowercase name → (id, full name) of the project's repositories and its
    control repository, in the project's own organisation."""
    rows = conn.execute(
        """
        SELECT r.id, r.full_name FROM projects p
        JOIN github_repos r ON r.account_id = p.account_id
        WHERE p.workspace_id = %s AND p.id = %s AND (
            r.id = p.control_repo_id OR EXISTS (
              SELECT 1 FROM project_repos pr
              WHERE pr.workspace_id = p.workspace_id AND pr.project_id = p.id
                AND pr.repo_id = r.id))
        """,
        (workspace_id, project_id),
    ).fetchall()
    return {
        str(r["full_name"]).lower(): (int(r["id"]), str(r["full_name"])) for r in rows
    }


def validate(
    bundle: Mapping[str, Any],
    detail: Mapping[str, Any],
    repos: Mapping[str, tuple],
) -> list[dict[str, Any]]:
    """The proposals as planned (collapsed, with identity and target repo id),
    `[]` for an explicit empty analysis; raises `Invalid` otherwise."""
    epic = str(bundle.get("epic") or "")
    if not bundle.get("digest") or detail.get("digest") != bundle.get("digest"):
        raise Invalid("the report does not answer the frozen source bundle")
    value = detail.get("proposals")
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise Invalid(f"the proposals are not a list of at most {MAX_ITEMS}")
    if detail.get("empty") is not (not value):
        raise Invalid("the report's empty flag contradicts its proposals")
    try:
        serial = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        size = len(serial.encode())  # measured as the runner measures it
    except (TypeError, ValueError, UnicodeEncodeError):
        raise Invalid("the proposals are not serializable") from None
    if size > MAX_JSON_BYTES:
        raise Invalid(f"the proposals exceed {MAX_JSON_BYTES} bytes")
    texts = {
        str(s.get("id")): str(s.get("text") or "")
        for s in bundle.get("sources") or []
        if isinstance(s, Mapping)
    }
    names = {str(r.get("repo") or "").lower() for r in bundle.get("releases") or []}
    names.add(epic.partition("#")[0].lower())
    allowed = {n: repos[n] for n in names if n in repos}
    out: dict[str, dict[str, Any]] = {}
    for n, item in enumerate(value, 1):
        if not isinstance(item, Mapping) or set(item) != FIELDS:
            raise Invalid(f"proposal {n} does not have exactly {sorted(FIELDS)}")
        if not all(
            isinstance(item[k], str) and item[k].strip() and "\x00" not in item[k]
            for k in FIELDS
        ):
            raise Invalid(f"proposal {n} has an empty or non-text field")
        if any(len(item[k]) > cap for k, cap in LIMITS.items()):
            raise Invalid(f"proposal {n} exceeds a field cap")
        target = allowed.get(item["repo"].strip().lower())
        if target is None:
            raise Invalid(f"proposal {n} targets a repository outside the release")
        source = texts.get(item["source_id"])
        if source is None:
            raise Invalid(f"proposal {n} cites an unknown source")
        if item["quote"] not in source:
            raise Invalid(f"proposal {n} quotes text absent from its source")
        ident = identity(epic, target[1], item["title"], item["steps"])
        out.setdefault(
            ident,
            {k: item[k] for k in LIMITS}
            | {"repo": target[1], "repo_id": target[0], "identity": ident},
        )
    return list(out.values())


def settle(conn: Any, plan: Any, job: Any, outcome: str, detail: Mapping, charged):
    """`outcomes.SETTLERS[KIND]`: plan the filing actions, record a complete
    analysis, or fail visibly. Runs in the terminal transaction."""
    bundle = job.packet.get("bundle") or {}
    run = detail.get("run") if isinstance(detail.get("run"), Mapping) else {}
    if outcome != "succeeded" or not run.get("ok"):
        why = detail.get("note") or detail.get("error") or detail.get("reason")
        why = str(why or "no report")
        return _failed(
            conn, plan, job, why, covered(conn, job.workspace_id, job.project_id)
        )
    ws, pid = job.workspace_id, job.project_id
    repos = covered(conn, ws, pid)
    try:
        found = validate(bundle, detail, repos)
    except Invalid as exc:
        return _failed(conn, plan, job, f"report rejected: {exc}", repos)
    releases = [
        {"repo": r.get("repo"), "number": r.get("number"), "base": r.get("base")}
        for r in bundle.get("releases") or []
    ]
    for p in found:
        # One group per identity: a filing that fails for good never skips
        # another proposal's.
        outbox.plan(
            conn,
            ws,
            pid,
            f"human-followup:{pid}:{p['identity']}",
            [
                outbox.Planned(
                    kind=ACTION,
                    dedup=f"human-followup:{pid}:{p['identity']}",
                    repo_id=p["repo_id"],
                    number=None,
                    payload={k: v for k, v in p.items() if k != "repo_id"}
                    | {
                        "epic": bundle.get("epic"),
                        "releases": releases,
                        "digest": bundle.get("digest"),
                        "job": job.id,
                    },
                )
            ],
            job_id=job.id,
        )
    counters.set_evidence(
        conn,
        ws,
        pid,
        f"{RESULT}{str(bundle.get('epic')).lower()}:{bundle.get('digest')}",
        {"job": job.id, "complete": True, "identities": [p["identity"] for p in found]},
    )
    return "succeeded", f"{len(found)} post-release follow-up(s)"


def _failed(conn: Any, plan: Any, job: Any, why: str, repos: Mapping) -> tuple:
    """One nonblocking comment on the epic per release set: no label, no
    hold, nothing filed."""
    bundle = job.packet.get("bundle") or {}
    note = redact_text(" ".join(why.split()), max_len=NOTE_MAX) or "no diagnostic"
    epic = str(bundle.get("epic") or job.packet.get("epic") or "")
    repo, _, number = epic.partition("#")
    target = repos.get(repo.lower())
    if target is not None and number.isdigit():
        token = f"{SIGNAL}{str(bundle.get('digest') or job.id)[:40]} -->"
        prs = ", ".join(
            f"{r.get('repo')}#{r.get('number')}" for r in bundle.get("releases") or []
        )
        plan.add(
            "comment_once",
            "human-followups-failed",
            int(number),
            at_repo=target[0],
            token=token,
            body=(
                "<!-- autop -->\nAutop could not finish the post-release "
                f"follow-up analysis of this epic's release ({prs or 'no PR'}): "
                f"{note}\n\nNo follow-up task was filed from it and the release "
                "is not held; check the release notes for post-release human "
                f"work yourself.\n\n{token}"
            ),
        )
    return "failed", f"follow-up analysis failed: {note}"[:120]
