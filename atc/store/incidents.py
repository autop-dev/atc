"""Credential incidents: one open row per (workspace, project, org, cause).

Ported from dispatcher.py @f597b8d (#469, on 0471f06 #432)
`_record_credential_incident` / `_clear_credential_incident` /
`credential_incidents`, and @fb0ed26 (#439) `_raise_publication_check_auth_alert`.
The core kept a JSON file per machine keyed by org and credential source;
Autop has one credential source (the Coder App), so an incident keys on the
project's organisation, and lives in the `escalations` table the console
already lists (`GET /workspaces/{ws}/escalations`): `scope` names the
project and org, `reason` is the cause, `evidence` carries the bounded
plane-side detail and a repeat count. No migration.

Two causes:

* `credential-invalid` — the plane refused the job's credential (paused
  project, unverified org, repo outside the project, Coder App not covering
  the repo). Cleared by the next token the plane issues for the project
  (`api.runner_v1.publishing_token`), the core's "a successful preflight
  clears it".
* `publication-check-auth-failed` — the runner's publication proof could not
  authenticate although tokens were issued. One incident instead of a
  per-issue needs-human; cleared by a later proven publication.

The open `credential-invalid` row is also the project's *credential hold*
(core 5885ecf, #464, `scheduler.pause_for_credential_failure`): while it is
open the scheduler neither sweeps nor starts retros for the project
(`HOLD_CLAUSE`). The core kept a second state file beside the operator's
pause so a healthy probe could clear only its own hold; here the incident
row already is that separate state — the tenant's manual pause is the
project's `status`, which nothing below touches — so no migration and no
second source of truth. It lifts with the incident (a token issued for the
project) or on the operator's resume (`clear_project`, the core's Start →
`resume_credential_pauses`). `unavailable` and `fenced` never open an
incident, so they never hold anything.

Every function takes the caller's connection: the incident moves in the same
transaction as the terminal report that caused it, with its audit event.
Detail text is the runner's already-redacted evidence, redacted again by the
plane (`atc.redact`) before it gets here, and bounded; never a token.
"""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

CREDENTIAL_INVALID = "credential-invalid"
PUBLICATION_AUTH = "publication-check-auth-failed"
CAUSES = frozenset({CREDENTIAL_INVALID, PUBLICATION_AUTH})
DETAIL_MAX = 500


def scope(project_id: str, org: str) -> str:
    return f"project:{project_id}/org:{org.lower()}"


# A projects row `p` joined to its organisation `a` is held while its
# (workspace, project, org) `credential-invalid` incident is open. A project
# is bound to exactly one organisation, so the org part matches `scope()`.
HOLD_CLAUSE = """
    NOT EXISTS (
        SELECT 1 FROM escalations e
        WHERE e.workspace_id = p.workspace_id AND e.project_id = p.id
          AND e.reason = 'credential-invalid' AND e.status = 'open'
          AND e.scope = 'project:' || p.id::text || '/org:' || lower(a.login))
"""


def _audit(conn: Any, workspace_id: str, action: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (workspace_id, action, Jsonb(detail)),
    )


def record(
    conn: Any,
    workspace_id: str,
    project_id: str,
    org: str,
    cause: str,
    *,
    detail: str,
    repo: str,
    job_id: str,
) -> bool:
    """Open (or re-open) the incident, or count a repeat of an open one.
    True when this report opened it — the one audited, operator-visible
    event; a repeat only updates the evidence (the core's deduplication)."""
    if cause not in CAUSES or not org:
        return False
    evidence = {
        "reason": str(detail or "")[:DETAIL_MAX],
        "org": org,
        "repo": repo,
        "job_id": job_id,
        "count": 1,
    }
    row = conn.execute(
        """
        INSERT INTO escalations (workspace_id, scope, reason, status, evidence,
                                 project_id)
        VALUES (%s, %s, %s, 'open', %s, %s)
        ON CONFLICT (workspace_id, scope, reason) DO UPDATE
        SET evidence = EXCLUDED.evidence || jsonb_build_object(
                'count',
                CASE WHEN escalations.status = 'open'
                     THEN COALESCE((escalations.evidence->>'count')::int, 1) + 1
                     ELSE 1 END),
            status = 'open',
            resolved_at = NULL,
            created_at = CASE WHEN escalations.status = 'open'
                              THEN escalations.created_at
                              ELSE CURRENT_TIMESTAMP END
        RETURNING (evidence->>'count')::int AS count
        """,
        (workspace_id, scope(project_id, org), cause, Jsonb(evidence), project_id),
    ).fetchone()
    opened = int(row["count"]) == 1
    if opened:
        _audit(
            conn,
            workspace_id,
            "credential_incident_opened",
            {
                "project_id": str(project_id),
                "org": org,
                "cause": cause,
                "repo": repo,
                "job_id": job_id,
            },
        )
    return opened


def clear(
    conn: Any,
    workspace_id: str,
    project_id: str,
    org: str,
    cause: str,
    *,
    by: str = "proof",
) -> bool:
    """Resolve an open incident; True when one was open (and audited).
    `by` names what cleared it: `proof` (a token issued, a proven push) or
    `operator` (an explicit resume)."""
    row = conn.execute(
        "UPDATE escalations SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP "
        "WHERE workspace_id = %s AND project_id = %s AND scope = %s AND reason = %s "
        "AND status = 'open' RETURNING scope",
        (workspace_id, project_id, scope(project_id, org), cause),
    ).fetchone()
    if row is None:
        return False
    _audit(
        conn,
        workspace_id,
        "credential_incident_cleared",
        {"project_id": str(project_id), "org": org, "cause": cause, "by": by},
    )
    return True


def held(conn: Any, workspace_id: str, project_id: str) -> bool:
    """Whether the project's credential hold is on (see `HOLD_CLAUSE`)."""
    row = conn.execute(
        "SELECT 1 FROM projects p JOIN github_accounts a ON a.id = p.account_id "
        "WHERE p.workspace_id = %s AND p.id = %s AND NOT " + HOLD_CLAUSE,
        (workspace_id, project_id),
    ).fetchone()
    return row is not None


def clear_project(conn: Any, workspace_id: str, project_id: str) -> int:
    """The operator's resume: lift every credential hold of the project
    (core 5885ecf `resume_credential_pauses`). The next dispatch still runs
    the runner's read-only preflight, so a credential that is still broken
    re-opens the incident before any agent starts. Returns how many lifted."""
    rows = conn.execute(
        "SELECT scope, evidence FROM escalations WHERE workspace_id = %s "
        "AND project_id = %s AND reason = %s AND status = 'open'",
        (workspace_id, project_id, CREDENTIAL_INVALID),
    ).fetchall()
    lifted = 0
    for row in rows:
        org = str((row["evidence"] or {}).get("org") or "")
        if not org:
            org = str(row["scope"]).rpartition("/org:")[2]
        lifted += clear(
            conn, workspace_id, project_id, org, CREDENTIAL_INVALID, by="operator"
        )
    return lifted


def open_incidents(conn: Any, workspace_id: str, project_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT reason, evidence FROM escalations WHERE workspace_id = %s "
        "AND project_id = %s AND reason = ANY(%s) AND status = 'open'",
        (workspace_id, project_id, sorted(CAUSES)),
    ).fetchall()
    return [{"cause": r["reason"], **dict(r["evidence"] or {})} for r in rows]
