"""Durable grace and self-clearing for missing declared CI gates."""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from atc.flows import gatedecl
from atc.github.client import GitHubError
from atc.store import actions as outbox

POLICY = "declared-ci-gate-missing"
GRACE_SECONDS = 15 * 60


def label_event(client, token: str, repo: str, number: int, bot: str) -> int | None:
    """Identify the current ATC label application, or fail closed.

    An actor alone is insufficient: a later application, even by ATC, can
    belong to another hold. Recovery must match the handoff's event ID.
    """
    try:
        events = client.paginate_list(
            f"/repos/{repo}/issues/{int(number)}/timeline",
            bearer=token,
            what="GET /repos/{repo}/issues/{number}/timeline",
            limit=1000,
        )
    except GitHubError:
        return None
    if len(events) > 1000:
        return None
    for event in reversed(events):
        if (event.get("label") or {}).get("name") != "needs-human":
            continue
        if event.get("event") not in {"labeled", "unlabeled"}:
            continue
        if (
            event["event"] == "labeled"
            and (event.get("actor") or {}).get("login") == bot
            and type(event.get("id")) is int
        ):
            return event["id"]
        return None
    return None


def state_key(repo: str, number: int) -> str:
    return f"declared-gate-ready:{repo}#{int(number)}"


def grace_elapsed(
    conn: Any,
    workspace_id: str,
    project_id: str,
    repo: str,
    number: int,
    head: str,
) -> bool:
    """Start one grace period per ready head and report when it has elapsed.

    The upsert serialises concurrent observations. Re-observing the same head
    preserves its original deadline; changing heads atomically starts over.
    """
    row = conn.execute(
        """
        INSERT INTO retry_state (
            workspace_id, scope, state_key, attempts, evidence, cooldown_until
        ) VALUES (
            %s, %s, %s, 0, %s,
            CURRENT_TIMESTAMP + (%s::int * INTERVAL '1 second')
        )
        ON CONFLICT (workspace_id, scope, state_key) DO UPDATE SET
            evidence = CASE
                WHEN retry_state.evidence->>'head' IS DISTINCT FROM %s
                THEN EXCLUDED.evidence ELSE retry_state.evidence END,
            cooldown_until = CASE
                WHEN retry_state.evidence->>'head' IS DISTINCT FROM %s
                THEN EXCLUDED.cooldown_until ELSE retry_state.cooldown_until END,
            updated_at = CASE
                WHEN retry_state.evidence->>'head' IS DISTINCT FROM %s
                THEN CURRENT_TIMESTAMP ELSE retry_state.updated_at END
        RETURNING cooldown_until <= CURRENT_TIMESTAMP AS elapsed
        """,
        (
            workspace_id,
            str(project_id),
            state_key(repo, number),
            Jsonb({"head": head}),
            GRACE_SECONDS,
            head,
            head,
            head,
        ),
    ).fetchone()
    return bool(row and row["elapsed"])


def _check_passed(rollup: Any, name: str) -> bool:
    matching = [
        check or {}
        for check in rollup or []
        if (check or {}).get("name") == name or (check or {}).get("context") == name
    ]
    ran = [
        check
        for check in matching
        if (check.get("conclusion") or check.get("state") or "").upper() != "SKIPPED"
    ]
    return bool(ran) and all(
        (check.get("conclusion") or check.get("state") or "").upper() == "SUCCESS"
        for check in ran
    )


def clear_passed_hold(
    ctx: Any,
    repo_id: int,
    repo: str,
    pr: dict[str, Any],
    declared: gatedecl.Declaration | None,
) -> bool:
    """Plan removal of this policy's same-head hold after its check passes.

    Returns true while the owned ``needs-human`` label still has to be
    removed, so this merge evaluation waits for the ordered outbox group.
    Other open escalations keep the shared label and are never resolved here.
    """
    if declared is None:
        return False
    head = str(pr.get("headRefOid") or "")
    if not head:
        return False
    scope = f"pr:{repo}#{int(pr['number'])}"
    ws, pid = ctx.action.workspace_id, ctx.action.project_id
    with ctx.svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT reason, evidence FROM escalations WHERE workspace_id = %s "
            "AND project_id = %s AND scope = %s AND status = 'open' FOR UPDATE",
            (ws, pid, scope),
        ).fetchall()
        own = next(
            (
                row
                for row in rows
                if row["reason"] == POLICY
                and str((row["evidence"] or {}).get("head") or "") == head
            ),
            None,
        )
        if own is None:
            return False
        check = str((own["evidence"] or {}).get("ci_check") or "")
        if not check or check not in {gate.ci_check for gate in declared.ci()}:
            return False
        if not _check_passed(pr.get("statusCheckRollup"), check):
            return False

        identity = f"{repo}#{int(pr['number'])}:{head}:{check}"
        token = f"<!-- declared-gate-cleared:{identity} -->"
        comment = outbox.Planned(
            "comment_once",
            f"declared-gate-cleared-comment:{repo_id}:{identity}",
            repo_id,
            int(pr["number"]),
            {
                "token": token,
                "expected_head": head,
                "gate_group": True,
                "body": (
                    "<!-- autop -->\n"
                    f"Declared CI check `{check}` passed on `{head[:12]}`; "
                    "Autop is clearing its missing-gate hold.\n\n"
                    f"{token}"
                ),
            },
        )
        labels = {(label or {}).get("name") for label in pr.get("labels") or []}
        other_open = any(row["reason"] != POLICY for row in rows)
        action_id = (own["evidence"] or {}).get("action_id")
        action = (
            conn.execute(
                "SELECT result->>'note' AS note, "
                "result->'label_event_id' AS label_event_id FROM plane_actions "
                "WHERE workspace_id = %s AND id = %s",
                (ws, action_id),
            ).fetchone()
            if action_id is not None
            else None
        )
        human_held = bool(action and action["note"] == "already needs-human")
        event_id = action["label_event_id"] if action else None
        actions = [comment]
        waiting = (
            "needs-human" in labels
            and not other_open
            and not human_held
            and event_id is not None
            and event_id
            == label_event(
                ctx.svc.github,
                ctx.token,
                repo,
                int(pr["number"]),
                f"{ctx.svc.apps['atc'].slug}[bot]",
            )
        )
        if waiting:
            actions.append(
                outbox.Planned(
                    "unlabel",
                    f"declared-gate-cleared-unlabel:{repo_id}#{int(pr['number'])}:{head}",
                    repo_id,
                    int(pr["number"]),
                    {
                        "label": "needs-human",
                        "owned_escalation": {
                            "policy_id": POLICY,
                            "head": head,
                            "label_event_id": event_id,
                        },
                    },
                )
            )
        else:
            conn.execute(
                "UPDATE escalations SET status = 'resolved', "
                "resolved_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                "AND project_id = %s AND scope = %s AND reason = %s "
                "AND status = 'open'",
                (ws, pid, scope, POLICY),
            )
        outbox.plan(conn, ws, pid, f"merge:{repo_id}#{int(pr['number'])}", actions)
        return waiting


def forget(
    conn: Any,
    workspace_id: str,
    project_id: str,
    repo: str,
    number: int,
) -> None:
    conn.execute(
        "DELETE FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key = %s",
        (workspace_id, str(project_id), state_key(repo, number)),
    )
