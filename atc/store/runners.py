"""Runners: tenant-managed records, enrollment, credentials, capability.

Lifecycle (US3, D3):

1. The tenant creates a runner in the console with a *policy* — which repos
   (default: every repo of the workspace's projects) and runtimes it may
   serve, and a concurrency cap. The plane returns a one-time enrollment
   token (24 h), stored only as a SHA-256.
2. The first `register` presents that token; the plane consumes it (single
   DELETE) and issues the runner credential, again stored only hashed. The
   previous credential, if any (re-enrollment), is replaced in the same
   transaction, so a stolen old credential dies the moment the new one exists.
3. Every later call presents the credential. `authenticate` maps its hash to
   exactly one (workspace, runner); the runner never names its workspace, so
   it cannot claim another tenant's work (FR-013 … FR-020).

Capability (FR-009): the runner reports what is *ready* on its machine; the
plane stores `policy ∩ reported` and nothing else. A reported repo or runtime
outside the policy is dropped and returned to the caller for audit.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Iterable, Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from atc.db import Conflict, Database, NotFound, Rejected
from atc.store import runner_auth, runner_control
from atc.store.identity import valid_uuid

RUNTIMES: tuple[str, ...] = ("claude", "codex", "gemini", "kimi")  # D32
TOOLS: tuple[str, ...] = ("mobile-android", "mobile-ios")
ENROLLMENT_TTL_SECONDS = 24 * 3600


def online_window(settings: Any) -> int:
    """The console's "online" window, shared with the claim."""
    return 2 * settings.runner_claim_wait_seconds + 15


@dataclasses.dataclass(frozen=True)
class Runner:
    id: str
    workspace_id: str
    name: str
    policy: dict[str, Any]
    os: str | None
    arch: str | None
    protocol: int | None
    build_tag: str | None
    labels: tuple[str, ...]
    max_concurrent_jobs: int
    drain_requested: bool
    registered_at: dt.datetime | None
    last_seen_at: dt.datetime | None
    revoked_at: dt.datetime | None
    capabilities: dict[str, Any]
    enrollment_pending: bool
    execution: str | None
    helper: bool
    control: dict[str, Any] | None
    source_workspace_id: str | None
    source_runner_id: str | None
    source_owner_login: str | None


def status(runner: Runner, online_window: int) -> str:
    """`revoked`, `pending`, `draining`, `online` (seen within the window,
    seconds) or `offline`: the console's and the setup facts' one word."""
    if runner.revoked_at is not None:
        return "revoked"
    if runner.registered_at is None:
        return "pending"
    if runner.drain_requested:
        return "draining"
    seen = runner.last_seen_at
    if seen and dt.datetime.now(dt.UTC) - seen < dt.timedelta(seconds=online_window):
        return "online"
    return "offline"


@dataclasses.dataclass(frozen=True)
class Capability:
    """What a runner may do right now: policy ∩ reported readiness."""

    repo_ids: tuple[int, ...]
    repos: tuple[str, ...]
    runtimes: tuple[str, ...]
    tools: tuple[str, ...]
    tool_checks: dict[str, str]
    tool_versions: dict[str, str]
    max_concurrent_jobs: int
    ignored_repos: tuple[str, ...]
    ignored_runtimes: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Offer:
    """What the console configured for a runner, resolved for the installer
    (D70): repo *names* instead of ids, and `runtimes=None` still meaning
    "whatever the runner reports". No readiness, no secret."""

    name: str
    max_concurrent_jobs: int
    repos: tuple[str, ...]
    runtimes: tuple[str, ...] | None


def _runner(row: Mapping[str, Any]) -> Runner:
    return Runner(
        id=str(row["id"]),
        workspace_id=str(row["workspace_id"]),
        name=row["name"],
        policy=dict(row["policy"]),
        os=row["os"],
        arch=row["arch"],
        protocol=row["protocol"],
        build_tag=row["build_tag"],
        labels=tuple(row["labels"] or ()),
        max_concurrent_jobs=int(row["max_concurrent_jobs"]),
        drain_requested=bool(row["drain_requested"]),
        registered_at=row["registered_at"],
        last_seen_at=row["last_seen_at"],
        revoked_at=row["revoked_at"],
        capabilities=dict(row["inventory"] or {}),
        enrollment_pending=bool(row["enrollment_pending"]),
        execution=row["execution"],
        helper=bool(row["helper"]),
        control=dict(row["control"]) if row["control"] else None,
        source_workspace_id=str(row["source_workspace_id"])
        if row["source_workspace_id"]
        else None,
        source_runner_id=str(row["source_runner_id"])
        if row["source_runner_id"]
        else None,
        source_owner_login=row.get("source_owner_login"),
    )


@dataclasses.dataclass(frozen=True)
class _Reported:
    """The runner's own last report, kept beside the capability so a policy
    edit can recompute `policy ∩ reported` without waiting for the runner."""

    repos: tuple[str, ...]
    runtimes: tuple[str, ...]
    tools: tuple[str, ...]
    tool_checks: dict[str, str]
    tool_versions: dict[str, str]
    max_concurrent_jobs: int


def _bounded_tools(
    names: Iterable[Any],
    checks: Mapping[Any, Any] | None,
    versions: Mapping[Any, Any] | None,
) -> tuple[tuple[str, ...], dict[str, str], dict[str, str]]:
    """Keep only the bounded, known parts of an untrusted tool report."""
    reported = {name for name in names if isinstance(name, str)}
    tools = tuple(name for name in TOOLS if name in reported)
    kept_checks: dict[str, str] = {}
    for key, value in (checks or {}).items():
        if len(kept_checks) == 20:
            break
        if (
            isinstance(key, str)
            and len(key) <= 40
            and isinstance(value, str)
            and value in {"ok", "missing"}
        ):
            kept_checks[key] = value
    kept_versions: dict[str, str] = {}
    for key, value in (versions or {}).items():
        if len(kept_versions) == 40:
            break
        if (
            isinstance(key, str)
            and isinstance(value, str)
            and len(key) <= 40
            and len(value) <= 200
        ):
            kept_versions[key] = value
    return tools, kept_checks, kept_versions


def _inventory(
    capability: Capability,
    reported: _Reported,
    runtime_auth: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "repo_ids": list(capability.repo_ids),
        "repos": list(capability.repos),
        "runtimes": list(capability.runtimes),
        "tools": list(capability.tools),
        "tool_checks": dict(capability.tool_checks),
        "tool_versions": dict(capability.tool_versions),
        "max_concurrent_jobs": capability.max_concurrent_jobs,
        "reported": {
            "repos": list(reported.repos),
            "runtimes": list(reported.runtimes),
            "tools": list(reported.tools),
            "tool_checks": dict(reported.tool_checks),
            "tool_versions": dict(reported.tool_versions),
            "max_concurrent_jobs": reported.max_concurrent_jobs,
        },
        # Each runtime's login state (spec 029); `{}` is "not reported".
        "runtime_auth": dict(runtime_auth or {}),
    }


def _last_report(inventory: Mapping[str, Any]) -> _Reported:
    """The stored report; an inventory written before D101 has none, so its
    capability (already `policy ∩ reported`) is the best lower bound — a
    widening then waits for the runner's next registration."""
    rep = inventory.get("reported") or inventory
    return _Reported(
        repos=tuple(str(r) for r in rep.get("repos") or ()),
        runtimes=tuple(str(r) for r in rep.get("runtimes") or ()),
        tools=tuple(str(name) for name in rep.get("tools") or ()),
        tool_checks={str(k): str(v) for k, v in (rep.get("tool_checks") or {}).items()},
        tool_versions={
            str(k): str(v) for k, v in (rep.get("tool_versions") or {}).items()
        },
        max_concurrent_jobs=int(rep.get("max_concurrent_jobs") or 1),
    )


def _settings(runner: Runner) -> dict[str, Any]:
    """What an edit changes, for its audit row (names and ids only)."""
    return {
        "name": runner.name,
        "policy": runner.policy,
        "max_concurrent_jobs": runner.max_concurrent_jobs,
    }


_SELECT = """
    SELECT r.*, c.inventory, source_owner.login AS source_owner_login,
           EXISTS (SELECT 1 FROM runner_enrollments e WHERE e.runner_id = r.id
                   AND e.expires_at > CURRENT_TIMESTAMP) AS enrollment_pending
    FROM runners r LEFT JOIN runner_capabilities c ON c.runner_id = r.id
    LEFT JOIN workspaces source_ws ON source_ws.id = r.source_workspace_id
    LEFT JOIN tenants source_owner ON source_owner.id = source_ws.tenant_id
"""


def validate_policy(policy: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise a tenant policy: {repo_ids: [int] | None, runtimes: [str] | None}."""
    repo_ids = policy.get("repo_ids")
    runtimes = policy.get("runtimes")
    if repo_ids is not None and (
        not isinstance(repo_ids, list) or not all(isinstance(r, int) for r in repo_ids)
    ):
        raise Rejected("policy.repo_ids must be a list of repository ids or null")
    if runtimes is not None:
        if not isinstance(runtimes, list) or not all(
            isinstance(r, str) for r in runtimes
        ):
            raise Rejected("policy.runtimes must be a list of runtime names or null")
        unknown = sorted(set(runtimes) - set(RUNTIMES))
        if unknown:
            raise Rejected(f"unknown runtimes {unknown}; allowed {list(RUNTIMES)}")
    return {
        "repo_ids": sorted(set(repo_ids)) if repo_ids is not None else None,
        "runtimes": sorted(set(runtimes)) if runtimes is not None else None,
    }


class RunnerStore:
    """Workspace-scoped runner management (console and protocol)."""

    def __init__(self, db: Database, workspace_id: str):
        if not valid_uuid(workspace_id):
            raise NotFound("workspace does not exist")
        self.db = db
        self.workspace_id = str(workspace_id)

    # ── console ──────────────────────────────────────────────────────────────

    def create(
        self,
        name: str,
        *,
        policy: Mapping[str, Any],
        max_concurrent_jobs: int,
        enrollment_hash: str,
    ) -> Runner:
        policy = validate_policy(policy)
        with self.db.transaction() as conn:
            self._check_policy_repos(conn, policy)
            try:
                with conn.transaction():
                    row = conn.execute(
                        "INSERT INTO runners (workspace_id, name, policy, "
                        "max_concurrent_jobs, status) VALUES (%s, %s, %s, %s, "
                        "'pending') RETURNING id",
                        (self.workspace_id, name, Jsonb(policy), max_concurrent_jobs),
                    ).fetchone()
            except psycopg.errors.UniqueViolation as exc:
                raise Conflict("a runner with this name already exists") from exc
            except psycopg.errors.CheckViolation as exc:
                raise Rejected("max_concurrent_jobs must be 1-16") from exc
            self._set_enrollment(conn, str(row["id"]), enrollment_hash)
            return self._get(conn, str(row["id"]))

    def _check_policy_repos(self, conn: Any, policy: Mapping[str, Any]) -> None:
        """A policy may name only repos this workspace's projects use."""
        wanted = set(policy.get("repo_ids") or ())
        if not wanted:
            return
        allowed = self.workspace_repo_ids(conn)
        outside = sorted(wanted - allowed)
        if outside:
            raise Rejected(
                f"policy names repositories outside your projects: {outside}"
            )

    def workspace_repo_ids(self, conn: Any) -> set[int]:
        rows = conn.execute(
            "SELECT repo_id FROM project_repos WHERE workspace_id = %s "
            "UNION SELECT control_repo_id FROM projects WHERE workspace_id = %s",
            (self.workspace_id, self.workspace_id),
        ).fetchall()
        return {int(r["repo_id"]) for r in rows}

    def _set_enrollment(self, conn: Any, runner_id: str, token_hash: str) -> None:
        conn.execute(
            "DELETE FROM runner_enrollments WHERE runner_id = %s", (runner_id,)
        )
        conn.execute(
            "INSERT INTO runner_enrollments (token_hash, workspace_id, runner_id, "
            "expires_at) VALUES (%s, %s, %s, CURRENT_TIMESTAMP + (%s * INTERVAL "
            "'1 second'))",
            (token_hash, self.workspace_id, runner_id, ENROLLMENT_TTL_SECONDS),
        )

    def reissue_enrollment(self, runner_id: str, enrollment_hash: str) -> Runner:
        """A new one-time token; the current credential keeps working until the
        token is used (then it is replaced) — re-enrollment never strands a
        running runner."""
        with self.db.transaction() as conn:
            runner = self._get(conn, runner_id, for_update=True)
            if runner.revoked_at is not None:
                raise Rejected("this runner is revoked; create a new one")
            self._set_enrollment(conn, runner_id, enrollment_hash)
            return self._get(conn, runner_id)

    def runners(self) -> list[Runner]:
        with self.db.transaction() as conn:
            return self.runners_in(conn)

    def runners_in(self, conn: Any) -> list[Runner]:
        """`runners` inside the caller's transaction (the planner reads runners,
        projects and repos on one connection)."""
        rows = conn.execute(
            _SELECT + " WHERE r.workspace_id = %s ORDER BY r.created_at",
            (self.workspace_id,),
        ).fetchall()
        return [_runner(r) for r in rows]

    def runner(self, runner_id: str) -> Runner:
        with self.db.transaction() as conn:
            return self._get(conn, runner_id)

    def runner_in(
        self, conn: Any, runner_id: str, *, for_update: bool = False
    ) -> Runner:
        """`runner` inside the caller's transaction (NotFound for an id that
        is not this workspace's), row-locked on request."""
        return self._get(conn, runner_id, for_update=for_update)

    def _get(self, conn: Any, runner_id: str, *, for_update: bool = False) -> Runner:
        if not valid_uuid(runner_id):
            raise NotFound("runner does not exist")
        if for_update:
            conn.execute(
                "SELECT 1 FROM runners WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (self.workspace_id, runner_id),
            )
        row = conn.execute(
            _SELECT + " WHERE r.workspace_id = %s AND r.id = %s",
            (self.workspace_id, runner_id),
        ).fetchone()
        if row is None:
            raise NotFound("runner does not exist")
        return _runner(row)

    def set_drain(self, runner_id: str, drain: bool) -> Runner:
        """A drain is refused while a control request is open (FR-018, spec
        028 US4); un-draining never is."""
        with self.db.transaction() as conn:
            runner = self._get(conn, runner_id, for_update=True)
            control = runner.control or {}
            if drain and control.get("state") in runner_control.NON_TERMINAL:
                raise Rejected(runner_control.DRAIN_REFUSED)
            conn.execute(
                "UPDATE runners SET drain_requested = %s WHERE workspace_id = %s "
                "AND id = %s",
                (drain, self.workspace_id, runner_id),
            )
            return self._get(conn, runner_id)

    def revoke(self, runner_id: str) -> None:
        """Kill the credential and any pending enrollment now. The row stays for
        audit; its live leases expire and recover by policy.

        A still-*queued* job named for this runner (`packet ->> 'runner_id'`:
        a prepare_repo job, D74, or an exact-SHA credential recovery, D78) is
        cancelled in the same transaction: it can never be claimed by anyone
        else, so leaving it queued would only strand it. A cancelled recovery
        keeps its pending record, so the next sweep hands it to a human
        (`credential_recovery`), never to a fresh agent. A *leased* one is
        left alone — the lease's own fencing/expiry recovers it."""
        with self.db.transaction() as conn:
            self._get(conn, runner_id, for_update=True)
            conn.execute(
                "UPDATE runners SET revoked_at = COALESCE(revoked_at, CURRENT_TIMESTAMP), "
                "status = 'revoked' WHERE workspace_id = %s AND id = %s",
                (self.workspace_id, runner_id),
            )
            # The source row is intentionally retained for audit, so its
            # ON DELETE cascades never run. Remove every cross-workspace
            # attachment and shadow explicitly in this same fenced
            # transaction. Attempts and leases keep string attribution, so a
            # claim that already started can still expire/recover normally.
            conn.execute(
                "DELETE FROM project_runners WHERE runner_workspace_id = %s "
                "AND runner_id = %s",
                (self.workspace_id, runner_id),
            )
            conn.execute(
                "DELETE FROM runners WHERE source_workspace_id = %s "
                "AND source_runner_id = %s",
                (self.workspace_id, runner_id),
            )
            conn.execute(
                "UPDATE runner_credentials SET revoked_at = CURRENT_TIMESTAMP "
                "WHERE runner_id = %s AND revoked_at IS NULL",
                (runner_id,),
            )
            conn.execute(
                "DELETE FROM runner_enrollments WHERE runner_id = %s", (runner_id,)
            )
            conn.execute(
                "UPDATE jobs SET state = 'cancelled', cancel_requested = TRUE, "
                "note = 'runner revoked', finished_at = CURRENT_TIMESTAMP, "
                "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                "AND state = 'queued' AND packet ->> 'runner_id' = %s",
                (self.workspace_id, runner_id),
            )

    def update(
        self,
        runner_id: str,
        *,
        name: str | None = None,
        policy: Mapping[str, Any] | None = None,
        max_concurrent_jobs: int | None = None,
    ) -> Runner:
        """Edit a runner after creation (D101). `policy` holds only the keys
        being changed (`repo_ids`/`runtimes`; None inside means "all").

        The stored capability is recomputed as `new policy ∩ last report` in
        the same transaction, with its audit row: a narrowed repo or runtime
        stops being claimable at once (the claim re-reads the inventory), and
        a widened one is claimable at once when the runner already reported it
        ready. A repo the runner lacks is cloned by the prepare_repo planner,
        which the caller runs after commit. Work already leased on a removed
        repo finishes; nothing is cancelled here."""
        with self.db.transaction() as conn:
            before = self._get(conn, runner_id, for_update=True)
            if before.revoked_at is not None:
                raise Rejected("this runner is revoked; create a new one")
            merged = validate_policy({**before.policy, **(policy or {})})
            self._check_policy_repos(conn, merged)
            cap = before.max_concurrent_jobs
            if max_concurrent_jobs is not None:
                cap = max_concurrent_jobs
            try:
                with conn.transaction():
                    conn.execute(
                        "UPDATE runners SET name = %s, policy = %s, "
                        "max_concurrent_jobs = %s WHERE workspace_id = %s AND id = %s",
                        (
                            name or before.name,
                            Jsonb(merged),
                            cap,
                            self.workspace_id,
                            runner_id,
                        ),
                    )
            except psycopg.errors.UniqueViolation as exc:
                raise Conflict("a runner with this name already exists") from exc
            except psycopg.errors.CheckViolation as exc:
                raise Rejected("max_concurrent_jobs must be 1-16") from exc
            after = self._get(conn, runner_id)
            # A queued clone or reap addressed to this runner for a repo the
            # edit removed can never be right: the clone would fetch a repo
            # the runner may no longer serve, the reap needs a capability it
            # no longer has. Cancelled now, as `revoke` does; leased ones
            # finish and settle under their own fencing.
            conn.execute(
                "UPDATE jobs SET state = 'cancelled', cancel_requested = TRUE, "
                "note = 'runner policy no longer allows this repository', "
                "finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND state = 'queued' "
                "AND kind IN ('prepare_repo', 'reap_worktrees') "
                "AND packet ->> 'runner_id' = %s AND NOT (repo_id = ANY(%s))",
                (
                    self.workspace_id,
                    runner_id,
                    sorted(self.permitted_repo_ids(conn, after)),
                ),
            )
            if before.capabilities:
                reported = _last_report(before.capabilities)
                capability = self._capability(
                    conn,
                    after,
                    reported.repos,
                    reported.runtimes,
                    reported.max_concurrent_jobs,
                    reported.tools,
                    reported.tool_checks,
                    reported.tool_versions,
                )
                conn.execute(
                    "UPDATE runner_capabilities SET inventory = %s, updated_at = "
                    "CURRENT_TIMESTAMP WHERE workspace_id = %s AND runner_id = %s",
                    (
                        Jsonb(
                            _inventory(
                                capability,
                                reported,
                                before.capabilities.get("runtime_auth"),
                            )
                        ),
                        self.workspace_id,
                        runner_id,
                    ),
                )
                after = self._get(conn, runner_id)
            conn.execute(
                "INSERT INTO audit_log (workspace_id, action, detail) "
                "VALUES (%s, 'runner_updated', %s)",
                (
                    self.workspace_id,
                    Jsonb(
                        {
                            "runner_id": runner_id,
                            "before": _settings(before),
                            "after": _settings(after),
                        }
                    ),
                ),
            )
            return after

    # ── protocol ─────────────────────────────────────────────────────────────

    def register(
        self,
        runner_id: str,
        *,
        os: str | None,
        arch: str | None,
        protocol: int,
        build_tag: str | None,
        labels: Iterable[str],
        max_concurrent_jobs: int,
        repos_ready: Iterable[str],
        runtimes_ready: Iterable[str],
        tools_ready: Iterable[Any] = (),
        tool_checks: Mapping[Any, Any] | None = None,
        tool_versions: Mapping[Any, Any] | None = None,
        runtime_auth: Mapping[str, Any] | None = None,
        execution: str | None = None,
        helper: bool = False,
    ) -> Capability:
        """Record the runner's report and store `policy ∩ reported`, with
        each runtime's login state and its escalation (spec 029)."""
        with self.db.transaction() as conn:
            runner = self._get(conn, runner_id, for_update=True)
            states = runner_auth.normalise(
                runtime_auth,
                runner_auth.previous(
                    conn,
                    self.workspace_id,
                    runner_id,
                    runner.capabilities.get("runtime_auth") or {},
                ),
                dt.datetime.now(dt.UTC).isoformat(),
            )
            # A report narrows only: a runtime whose login failed is never
            # ready, whatever the list says.
            runtimes_ready = [
                r
                for r in {str(r) for r in runtimes_ready}
                if states.get(r, {}).get("state") != "failed"
            ]
            tools, checks, versions = _bounded_tools(
                tools_ready, tool_checks, tool_versions
            )
            capability = self._capability(
                conn,
                runner,
                repos_ready,
                runtimes_ready,
                max_concurrent_jobs,
                tools,
                checks,
                versions,
            )
            conn.execute(
                """
                UPDATE runners SET os = %s, arch = %s, protocol = %s, build_tag = %s,
                    labels = %s, execution = %s, helper = %s, status = 'online',
                    registered_at = COALESCE(registered_at, CURRENT_TIMESTAMP),
                    last_seen_at = CURRENT_TIMESTAMP
                WHERE workspace_id = %s AND id = %s
                """,
                (
                    (os or "")[:32] or None,
                    (arch or "")[:32] or None,
                    protocol,
                    (build_tag or "")[:100] or None,
                    Jsonb(sorted({str(x)[:50] for x in labels})[:20]),
                    execution,
                    bool(helper),
                    self.workspace_id,
                    runner_id,
                ),
            )
            if runner.control:  # an upgrade at its target, a restart done
                runner_control.complete_on_register(
                    conn, self.workspace_id, runner_id, build_tag
                )
            conn.execute(
                """
                INSERT INTO runner_capabilities (runner_id, workspace_id, inventory)
                VALUES (%s, %s, %s)
                ON CONFLICT (runner_id) DO UPDATE
                SET inventory = EXCLUDED.inventory, updated_at = CURRENT_TIMESTAMP
                """,
                (
                    runner_id,
                    self.workspace_id,
                    Jsonb(
                        _inventory(
                            capability,
                            _Reported(
                                repos=tuple(sorted({str(r) for r in repos_ready})),
                                runtimes=tuple(
                                    sorted({str(r) for r in runtimes_ready})
                                ),
                                tools=tools,
                                tool_checks=checks,
                                tool_versions=versions,
                                max_concurrent_jobs=int(max_concurrent_jobs),
                            ),
                            states,
                        )
                    ),
                ),
            )
            runner_auth.apply(
                conn,
                self.workspace_id,
                runner_id,
                runner.name,
                states,
                audit=lambda action, detail: conn.execute(
                    "INSERT INTO audit_log (workspace_id, action, detail) "
                    "VALUES (%s, %s, %s)",
                    (self.workspace_id, action, Jsonb(detail)),
                ),
            )
            matched_by_shadows = self.sync_shadows(
                conn,
                self._get(conn, runner_id),
                repos_ready,
                runtimes_ready,
                max_concurrent_jobs,
                tools,
                checks,
                versions,
            )
            capability = dataclasses.replace(
                capability,
                ignored_repos=tuple(
                    name
                    for name in capability.ignored_repos
                    if name.lower() not in matched_by_shadows
                ),
            )
        return capability

    @staticmethod
    def shadows_of(
        conn: Any, source_workspace_id: str, source_runner_id: str
    ) -> list[tuple[str, str]]:
        rows = conn.execute(
            "SELECT workspace_id, id FROM runners WHERE source_workspace_id = %s "
            "AND source_runner_id = %s AND revoked_at IS NULL ORDER BY workspace_id, id",
            (source_workspace_id, source_runner_id),
        ).fetchall()
        return [(str(row["workspace_id"]), str(row["id"])) for row in rows]

    def sync_shadows(
        self,
        conn: Any,
        source: Runner,
        reported_repos: Iterable[str],
        reported_runtimes: Iterable[str],
        reported_max: int,
        reported_tools: Iterable[str] = (),
        reported_checks: Mapping[str, str] | None = None,
        reported_versions: Mapping[str, str] | None = None,
    ) -> set[str]:
        """Mirror a source registration into every workspace shadow."""
        repos = tuple(sorted({str(repo) for repo in reported_repos}))
        runtimes = tuple(sorted({str(runtime) for runtime in reported_runtimes}))
        matched: set[str] = set()
        for workspace_id, runner_id in self.shadows_of(
            conn, source.workspace_id, source.id
        ):
            store = RunnerStore(self.db, workspace_id)
            store.runner_in(conn, runner_id, for_update=True)
            conn.execute(
                """UPDATE runners SET os = %s, arch = %s, protocol = %s,
                          build_tag = %s, labels = %s, execution = %s, helper = %s,
                          max_concurrent_jobs = %s, status = 'online',
                          registered_at = COALESCE(registered_at, CURRENT_TIMESTAMP),
                          last_seen_at = CURRENT_TIMESTAMP
                     WHERE workspace_id = %s AND id = %s""",
                (
                    source.os,
                    source.arch,
                    source.protocol,
                    source.build_tag,
                    Jsonb(list(source.labels)),
                    source.execution,
                    source.helper,
                    source.max_concurrent_jobs,
                    workspace_id,
                    runner_id,
                ),
            )
            shadow = store.runner_in(conn, runner_id)
            capability = store._capability(
                conn,
                shadow,
                repos,
                runtimes,
                reported_max,
                reported_tools,
                reported_checks,
                reported_versions,
            )
            matched.update(name.lower() for name in capability.repos)
            conn.execute(
                """INSERT INTO runner_capabilities
                           (runner_id, workspace_id, inventory)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (runner_id) DO UPDATE
                    SET inventory = EXCLUDED.inventory,
                        updated_at = CURRENT_TIMESTAMP""",
                (
                    runner_id,
                    workspace_id,
                    Jsonb(
                        _inventory(
                            capability,
                            _Reported(
                                repos,
                                runtimes,
                                tuple(reported_tools),
                                dict(reported_checks or {}),
                                dict(reported_versions or {}),
                                int(reported_max),
                            ),
                        )
                    ),
                ),
            )
        return matched

    def permitted_repo_ids(
        self, conn: Any, runner: Runner, workspace_ids: set[int] | None = None
    ) -> set[int]:
        """The repo ids a runner's policy allows: the explicit list, or every
        project repo and control repo in the workspace when it names none.
        `workspace_ids` is that workspace set when the caller already read it
        (the planner, once for all runners); None reads it here."""
        policy_ids = runner.policy.get("repo_ids")
        if policy_ids is not None:
            return {int(i) for i in policy_ids}
        if workspace_ids is not None:
            return set(workspace_ids)
        return self.workspace_repo_ids(conn)

    def add_ready_repo(self, conn: Any, runner_id: str, repo_id: int) -> bool:
        """A clone of `repo_id` landed on `runner_id` outside a `register`
        report (the `prepare_repo` settler, spec prepare-repo.md §Settling):
        merge it into the runner's inventory now, in the caller's own
        transaction, so a claim can offer the runner work for it without
        waiting on the next registration. This must not weaken "policy ∩
        reported" (FR-009): a repo outside the runner's current policy is
        refused, and names are always recomputed from `github_repos` for the
        merged ids so the inventory never carries a stale or empty name.
        Returns False (nothing written) when the runner has no capabilities
        row yet, or the repo is not permitted. A `register` racing this write
        can still overwrite the merge with its own snapshot; that is fine —
        the runner re-reports the clone at its next registration (repos_dir
        discovery, runner side), or the planner sees the pair still missing
        and re-prepares it, so no stronger lock across the two paths is
        needed."""
        row = conn.execute(
            "SELECT inventory FROM runner_capabilities WHERE workspace_id = %s "
            "AND runner_id = %s FOR UPDATE",
            (self.workspace_id, runner_id),
        ).fetchone()
        if row is None:
            return False  # never registered: registration will report the clone
        runner = self._get(conn, runner_id)
        if int(repo_id) not in self.permitted_repo_ids(conn, runner):
            return False
        inventory = dict(row["inventory"] or {})
        repo_ids = sorted(
            {int(i) for i in inventory.get("repo_ids") or ()} | {int(repo_id)}
        )
        rows = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = ANY(%s)", (repo_ids,)
        ).fetchall()
        inventory.update(
            repo_ids=repo_ids, repos=sorted({str(r["full_name"]) for r in rows})
        )
        # The clone is on the runner now, so it is part of what the runner
        # reports: a later policy edit (`update`) recomputes from this.
        reported = dict(inventory.get("reported") or {})
        if "repos" in reported:
            named = {n.lower() for n in reported["repos"]}
            reported["repos"] = sorted(
                set(reported["repos"])
                | {n for n in inventory["repos"] if n.lower() not in named}
            )
            inventory["reported"] = reported
        conn.execute(
            "UPDATE runner_capabilities SET inventory = %s, updated_at = "
            "CURRENT_TIMESTAMP WHERE workspace_id = %s AND runner_id = %s",
            (Jsonb(inventory), self.workspace_id, runner_id),
        )
        return True

    def offer(self, runner_id: str) -> Offer:
        """Read-only: the installer turns this into `runner.json` (D70)."""
        with self.db.transaction() as conn:
            runner = self._get(conn, runner_id)
            permitted = self.permitted_repo_ids(conn, runner)
            rows = conn.execute(
                "SELECT full_name FROM github_repos WHERE id = ANY(%s) "
                "ORDER BY full_name",
                (sorted(permitted),),
            ).fetchall()
        policy_runtimes = runner.policy.get("runtimes")
        return Offer(
            name=runner.name,
            max_concurrent_jobs=runner.max_concurrent_jobs,
            repos=tuple(str(r["full_name"]) for r in rows),
            runtimes=tuple(policy_runtimes) if policy_runtimes is not None else None,
        )

    def _capability(
        self,
        conn: Any,
        runner: Runner,
        repos_ready: Iterable[str],
        runtimes_ready: Iterable[str],
        reported_max: int,
        tools: Iterable[str] = (),
        tool_checks: Mapping[str, str] | None = None,
        tool_versions: Mapping[str, str] | None = None,
    ) -> Capability:
        permitted = self.permitted_repo_ids(conn, runner)
        reported = sorted({str(r) for r in repos_ready})
        rows = conn.execute(
            "SELECT id, full_name FROM github_repos WHERE id = ANY(%s)",
            (sorted(permitted),),
        ).fetchall()
        by_name = {r["full_name"].lower(): (int(r["id"]), r["full_name"]) for r in rows}
        matched = [by_name[n.lower()] for n in reported if n.lower() in by_name]
        ignored_repos = [n for n in reported if n.lower() not in by_name]
        policy_runtimes = runner.policy.get("runtimes")
        allowed = set(policy_runtimes) if policy_runtimes is not None else set(RUNTIMES)
        ready = sorted({str(r) for r in runtimes_ready})
        return Capability(
            repo_ids=tuple(sorted(i for i, _ in matched)),
            repos=tuple(sorted(n for _, n in matched)),
            runtimes=tuple(r for r in ready if r in allowed),
            tools=tuple(tools),
            tool_checks=dict(tool_checks or {}),
            tool_versions=dict(tool_versions or {}),
            max_concurrent_jobs=max(
                1, min(runner.max_concurrent_jobs, int(reported_max))
            ),
            ignored_repos=tuple(ignored_repos),
            ignored_runtimes=tuple(r for r in ready if r not in allowed),
        )

    def touch(self, runner_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP "
                "WHERE (workspace_id = %s AND id = %s) OR "
                "(source_workspace_id = %s AND source_runner_id = %s)",
                (self.workspace_id, runner_id, self.workspace_id, runner_id),
            )


# ── conn-only entry point (settle handlers hold a transaction, not a Database) ─


def add_ready_repo(conn: Any, workspace_id: str, runner_id: str, repo_id: int) -> bool:
    """`RunnerStore.add_ready_repo` for a caller that only has `conn` — the
    `prepare_repo` settler (atc.flows.outcomes) runs inside the lease's own
    transaction, not a `Database` (contrast `_job`, which is `conn`-only for
    the same reason). Every method `add_ready_repo` needs — `_get`,
    `permitted_repo_ids`, `workspace_repo_ids` — takes `conn` explicitly and
    never touches `self.db`, so a `RunnerStore` built without one is safe for
    this single call."""
    return RunnerStore(None, workspace_id).add_ready_repo(conn, runner_id, repo_id)  # type: ignore[arg-type]


# ── platform-scope lookups (the credential *is* the scope) ───────────────────


@dataclasses.dataclass(frozen=True)
class RunnerIdentity:
    workspace_id: str
    runner_id: str
    drain_requested: bool


def lookup_enrollment(db: Database, token_hash: str) -> RunnerIdentity | None:
    """Look up a live enrollment without consuming it (protocol checks come
    first; `issue_credential` consumes)."""
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT e.workspace_id, e.runner_id, r.drain_requested FROM "
            "runner_enrollments e JOIN runners r ON r.id = e.runner_id "
            "WHERE e.token_hash = %s AND e.expires_at > CURRENT_TIMESTAMP "
            "AND r.revoked_at IS NULL",
            (token_hash,),
        ).fetchone()
    if row is None:
        return None
    return RunnerIdentity(
        str(row["workspace_id"]), str(row["runner_id"]), bool(row["drain_requested"])
    )


def issue_credential(db: Database, enrollment_hash: str, credential_hash: str) -> bool:
    """Consume the enrollment and install the new credential, atomically. False
    if the token was used (or expired) in the meantime."""
    with db.transaction() as conn:
        row = conn.execute(
            "DELETE FROM runner_enrollments WHERE token_hash = %s "
            "AND expires_at > CURRENT_TIMESTAMP RETURNING workspace_id, runner_id",
            (enrollment_hash,),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            """
            INSERT INTO runner_credentials (runner_id, workspace_id, credential_hash)
            VALUES (%s, %s, %s)
            ON CONFLICT (runner_id) DO UPDATE
            SET credential_hash = EXCLUDED.credential_hash, revoked_at = NULL,
                created_at = CURRENT_TIMESTAMP
            """,
            (row["runner_id"], row["workspace_id"], credential_hash),
        )
    return True


def authenticate(db: Database, credential_hash: str) -> RunnerIdentity | None:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT c.workspace_id, c.runner_id, r.drain_requested "
            "FROM runner_credentials c JOIN runners r ON r.id = c.runner_id "
            "JOIN workspaces w ON w.id = c.workspace_id "
            "JOIN tenants t ON t.id = w.tenant_id "
            "WHERE c.credential_hash = %s AND c.revoked_at IS NULL "
            "AND r.revoked_at IS NULL AND t.access_level <> 'pending'",
            (credential_hash,),
        ).fetchone()
    if row is None:
        return None
    return RunnerIdentity(
        str(row["workspace_id"]), str(row["runner_id"]), bool(row["drain_requested"])
    )
