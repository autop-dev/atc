"""`POST /webhooks/github/{app}` — App webhook intake (FR-003, FR-004).

Order of operations, each step a gate for the next:

1. The App named in the path is configured; its webhook secret verifies
   `X-Hub-Signature-256` over the raw body. Nothing is parsed before this.
2. `X-GitHub-Delivery` is present; a delivery already recorded answers 200
   `duplicate` without side effects.
3. Network reads the delivery needs (the installation's repo list, the
   sender's org role) run *outside* any transaction.
4. One transaction: claim the delivery id (first write, so a concurrent
   duplicate blocks and then loses) and apply the state change. A crash before
   commit leaves neither, so GitHub's redelivery is processed normally.

Intake events (`installation`, `installation_repositories`, `organization`
membership changes) keep the tenancy model true; the ATC App's work-producing
events map to jobs per project (`atc.flows.intake`, phase 4); `repository` and
`installation_target` keep names true. Nothing here logs a payload.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from atc import actions
from atc.db import Conflict, Rejected, StateStoreError
from atc.flows import intake as intake_flow
from atc.flows import prepare
from atc.github import queries, webhooks
from atc.github.apps import AppNotConfigured
from atc.github.client import GitHubError
from atc.services import Services
from atc.store import IdentityStore, WorkspaceStore, coverage, intake, webhook_recovery
from atc.tenancy import refresh_linked_org

log = logging.getLogger("atc.webhooks")
router = APIRouter()

_INSTALL_ACTIVE = {"created", "unsuspend", "new_permissions_accepted"}
_ORG_MEMBERSHIP = {"member_added", "member_removed", "member_invited"}


def _reply(outcome: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"outcome": outcome}, status_code=status)


@router.post("/webhooks/github/{app}")
async def receive(app: str, request: Request) -> JSONResponse:
    svc: Services = request.app.state.services
    try:
        github_app = svc.apps[app]
    except AppNotConfigured:
        return _reply("unknown app", 404)
    # Refuse an oversized body before reading it (Caddy caps it too).
    declared = request.headers.get("content-length", "0")
    if not declared.isdigit() or int(declared) > webhooks.MAX_BODY_BYTES:
        return _reply("payload too large", 413)
    body = await request.body()
    if len(body) > webhooks.MAX_BODY_BYTES:
        return _reply("payload too large", 413)
    if not webhooks.signature_valid(
        github_app.webhook_secret, body, request.headers.get("x-hub-signature-256")
    ):
        return _reply("invalid signature", 401)
    delivery = request.headers.get("x-github-delivery", "")
    event = request.headers.get("x-github-event", "")
    if not delivery or not event or len(delivery) > 100:
        return _reply("missing delivery headers", 400)
    try:
        payload = json.loads(body)
    except ValueError:
        return _reply("malformed payload", 400)
    if not isinstance(payload, dict):
        return _reply("malformed payload", 400)
    try:
        # The store is synchronous; keep the event loop free for other requests.
        reply = await run_in_threadpool(_handle, svc, app, delivery, event, payload)
        # Plane actions the delivery planned run after the response.
        reply.background = BackgroundTask(actions.run_due, svc)
        return reply
    except StateStoreError:
        # 503 makes GitHub mark the delivery failed; the operator redelivers.
        return _reply("state store unavailable", 503)
    except GitHubError:
        return _reply("GitHub unavailable", 502)
    except (KeyError, TypeError, ValueError):
        # Signed, so from GitHub, but not the shape this event must have.
        return _reply("malformed payload", 400)


def _handle(
    svc: Services, app: str, delivery: str, event: str, payload: dict[str, Any]
) -> JSONResponse:
    db = svc.database()
    action = payload.get("action")
    with db.transaction() as conn:
        if intake.delivery_seen(conn, app, delivery):
            return _reply("duplicate")
        recovered_at = webhook_recovery.recovered_at(conn, app, delivery)

    if recovered_at is not None and event in {
        "installation",
        "installation_repositories",
    }:
        # A delayed installation payload can undo a newer suspend, selection,
        # or repository grant. Reconcile the installation as GitHub holds it
        # now instead of applying the old payload's action or repository delta.
        outcome = _reconcile_installation_current(svc, app, delivery, payload)
    elif event == "installation":
        outcome = _installation(svc, app, delivery, action, payload)
    elif event == "installation_repositories":
        outcome = _installation_repositories(svc, app, delivery, action, payload)
    elif event == "organization" and app == "atc" and action in _ORG_MEMBERSHIP:
        outcome = _organization(svc, app, delivery, action, payload)
    elif app == "atc" and event in intake_flow.WORK_EVENTS:
        # Work-producing events (phase 4): the core's event → job mapping,
        # per tenant and project, deduplicated in the transaction of its jobs.
        outcome = intake_flow.handle(
            svc, delivery, event, action, payload, recovered_at=recovered_at
        )
    elif app == "atc" and event == "repository":
        outcome = intake_flow.repository_event(
            svc, delivery, action, payload, recovered_at=recovered_at
        )
    elif app == "atc" and event == "installation_target":
        outcome = intake_flow.installation_target_event(
            svc, delivery, action, payload, recovered_at=recovered_at
        )
    else:
        # The core had no handler for the rest (check runs and suites,
        # Projects items, sub-issue and dependency changes): the board sweep
        # reads that state on its cadence.
        outcome = _record_only(svc, app, delivery, event, action, "ignored")
    return _reply(outcome)


def _reconcile_installation_current(
    svc: Services, app: str, delivery: str, payload: dict[str, Any]
) -> str:
    """Apply current GitHub state for a recovered installation delivery."""
    return _installation(svc, app, delivery, None, payload, reconcile_current=True)


def _record_only(
    svc: Services, app: str, delivery: str, event: str, action: str | None, outcome: str
) -> str:
    with svc.database().transaction() as conn:
        if not intake.record_delivery(conn, app, delivery, event, action, outcome):
            return "duplicate"
    return outcome


class _Superseded(Exception):
    """The installation changed between its repository read and the write."""


# An `installation` delivery re-reads the grant this many times when another
# delivery changes the installation meanwhile; then GitHub redelivers it.
_READ_ATTEMPTS = 3


def _installation(
    svc: Services,
    app: str,
    delivery: str,
    action: str | None,
    payload: dict[str, Any],
    *,
    reconcile_current: bool = False,
) -> str:
    inst = payload.get("installation") or {}
    account = inst.get("account") or {}
    installation_id = int(inst["id"])
    is_org = account.get("type") == "Organization"
    for _ in range(_READ_ATTEMPTS):
        repos: list[dict[str, Any]] | None = None
        seen: dict[str, Any] | None = None
        selection: str | None = None
        if reconcile_current:
            # Fence the status read too, including suspended/deleted results.
            # A conflict must repeat this read, not just the repository list.
            seen = _installation_seen(svc, installation_id)
            current = queries.app_installation(
                svc.apps, svc.github, app, installation_id
            )
            inst = current if current is not None else payload["installation"]
            account = inst.get("account") or {}
            is_org = account.get("type") == "Organization"
            action = (
                "deleted"
                if current is None
                else "suspend"
                if current.get("suspended_at")
                else "created"
            )
        if action in _INSTALL_ACTIVE and is_org:
            # The payload lists repos only for some actions and selections,
            # and its selection may predate a newer delivery; the API is the
            # authority for both. Read before the transaction opens, after
            # noting the installation's version and the instant the read
            # began (the fence the write compares with).
            if seen is None:
                seen = _installation_seen(svc, installation_id)
            selection = _selection(svc, app, installation_id)
            repos = queries.installation_repositories(
                svc.apps, svc.github, app, installation_id
            )
        try:
            outcome, changes = _write_installation(
                svc, app, delivery, action, inst, repos, seen, selection
            )
            break
        except _Superseded:
            continue  # a newer delivery's facts landed: read the grant again
    else:
        raise Conflict("the installation changed during every repository read")
    if outcome != "applied":
        return outcome
    prepare.plan_resumed(svc, changes)
    if action in {"deleted", "suspend"}:
        svc.apps[app].forget(installation_id)
        return "applied"
    return "applied"


def _installation_seen(svc: Services, installation_id: int) -> dict[str, Any]:
    with svc.database().transaction() as conn:
        return conn.execute(
            "SELECT clock_timestamp() AS fence, (SELECT updated_at "
            "FROM app_installations WHERE installation_id = %s) AS updated_at",
            (installation_id,),
        ).fetchone()


def _selection(svc: Services, app: str, installation_id: int) -> str:
    """The installation's repository selection as GitHub holds it now."""
    record = queries.app_installation(svc.apps, svc.github, app, installation_id)
    if record is None:
        raise GitHubError(404, "GET /app/installations/{id}")
    selection = record.get("repository_selection")
    if selection not in ("all", "selected"):
        raise GitHubError(502, "GET /app/installations/{id} (no repository_selection)")
    return selection


def _write_installation(
    svc: Services,
    app: str,
    delivery: str,
    action: str | None,
    inst: dict[str, Any],
    repos: list[dict[str, Any]] | None,
    seen: dict[str, Any] | None,
    selection: str | None,
) -> tuple[str, list[dict]]:
    """Apply the delivery in one transaction; `(outcome, coverage changes)`.
    Raises `_Superseded`, writing nothing, when a delivery changed the
    installation after `seen` (its facts are newer than `repos` and
    `selection`, read after it)."""
    account = inst.get("account") or {}
    installation_id = int(inst["id"])
    changes: list[dict] = []
    with svc.database().transaction() as conn:
        if not intake.record_delivery(
            conn, app, delivery, "installation", action, "applied"
        ):
            return "duplicate", changes
        # The organisation's coverage lock before any installation row lock,
        # the order the sweep's coverage refresh takes them in too.
        coverage.serialize(conn, int(account["id"]))
        if seen is not None:
            now = conn.execute(
                "SELECT updated_at FROM app_installations "
                "WHERE installation_id = %s FOR UPDATE",
                (installation_id,),
            ).fetchone()
            if (now["updated_at"] if now else None) != seen["updated_at"]:
                raise _Superseded
        if action == "deleted":
            # A recovered 404 has only the original payload's account facts;
            # they must not undo an organisation rename since that delivery.
            if seen is None:
                intake.upsert_account(conn, account)
            intake.set_installation_status(conn, installation_id, "deleted")
        elif action == "suspend":
            intake.set_installation_status(conn, installation_id, "suspended")
        else:
            recorded = intake.upsert_installation(
                conn,
                installation_id=installation_id,
                app=app,
                account=account,
                repository_selection=selection
                or inst.get("repository_selection")
                or "selected",
                permissions=inst.get("permissions") or {},
                events=inst.get("events") or [],
                status="active" if not inst.get("suspended_at") else "suspended",
            )
            if recorded.status == "rejected":
                intake.set_delivery_outcome(conn, app, delivery, "rejected_personal")
                return "rejected_personal", changes
            if repos is not None and seen is not None:
                # A repository row a delivery wrote after the read began
                # (a transfer) keeps its newer facts (`intake.upsert_repo`).
                intake.replace_installation_repos(
                    conn, installation_id, account["id"], repos, seen["fence"]
                )
        if account.get("type") == "Organization":
            # Projects waiting on (or losing) their control repo's coverage
            # follow it in this delivery's transaction (spec 032 US2).
            changes = coverage.reconcile_account(conn, int(account["id"]))
    return "applied", changes


def _installation_repositories(
    svc: Services, app: str, delivery: str, action: str | None, payload: dict[str, Any]
) -> str:
    inst = payload.get("installation") or {}
    account = inst.get("account") or {}
    installation_id = int(inst["id"])
    with svc.database().transaction() as conn:
        if not intake.record_delivery(
            conn, app, delivery, "installation_repositories", action, "applied"
        ):
            return "duplicate"
        known = intake.installation(conn, installation_id)
        if known is None or known.status in {"rejected", "deleted"}:
            # Unknown installation (its `installation` delivery was lost) or a
            # rejected one: record nothing about its repos.
            intake.set_delivery_outcome(conn, app, delivery, "ignored")
            return "ignored"
        coverage.serialize(conn, known.account_id)  # before the row lock
        selection = inst.get("repository_selection") or known.repository_selection
        intake.set_installation_selection(conn, installation_id, selection)
        intake.add_installation_repos(
            conn,
            installation_id,
            int(account["id"]),
            payload.get("repositories_added") or [],
        )
        removed = [r["id"] for r in payload.get("repositories_removed") or []]
        intake.remove_installation_repos(conn, installation_id, removed)
        if selection == "all":
            # No membership row decides an all-repositories grant: a
            # repository it lost is absent, so the coverage rule below sees
            # the loss in this transaction (FR-005).
            intake.mark_removed_absent(conn, known.account_id, removed)
        changes = coverage.reconcile_account(conn, known.account_id)
    prepare.plan_resumed(svc, changes)
    return "applied"


def _organization(
    svc: Services, app: str, delivery: str, action: str | None, payload: dict[str, Any]
) -> str:
    """A membership change in an org: re-verify every tenant it concerns."""
    org = payload.get("organization") or {}
    user = (payload.get("membership") or {}).get("user") or {}
    if _record_only(svc, app, delivery, "organization", action, "applied") != "applied":
        return "duplicate"
    identity = IdentityStore(svc.database())
    tenant = identity.tenant_by_github_user(int(user.get("id") or 0))
    if tenant is None or not org.get("id"):
        return "applied"
    for workspace in identity.workspaces(tenant.id):
        ws = WorkspaceStore(svc.database(), workspace.id)
        if any(o.account_id == int(org["id"]) for o in ws.orgs()):
            try:
                refresh_linked_org(svc, ws, int(org["id"]), tenant.login)
            except Rejected:
                ws.set_org_role(int(org["id"]), "none")
    return "applied"
