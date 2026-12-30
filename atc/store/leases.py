"""Runner protocol transitions: claim-next, heartbeat, events, terminal, expiry.

Built on `JobStore` (same workspace scoping, same claim transaction) and the
fencing rules of D4/FR-011:

* Every call after claim names (job, attempt, epoch). `_current` locks the job
  row and accepts only the attempt that owns the live lease with that epoch;
  anything else is `StaleLease(superseded | expired | terminal)` — a
  deterministic answer, never a partial effect. Lease liveness is decided by
  database time.
* A claim is one transaction: a per-runner advisory lock (so a runner's
  concurrency cap and its claim-request replay cannot race), then the next
  eligible job `FOR UPDATE SKIP LOCKED` (so concurrent runners never block on
  or double-claim the same row), then attempt + lease + `claimed` event.
* Change-making jobs on one branch run one at a time (C43): the claim skips
  a mutating job while another one on the same repository branch is leased
  or reconciling, and a per-branch advisory lock closes the race between two
  runners claiming two such jobs at once. The rest wait queued, in claim
  order: a branch is a queue, never a contended worktree.
* Terminal transitions happen once. A replay of the *same* outcome by the same
  attempt returns the recorded result; a different one is `terminal`.
* Recovery of expired leases follows `_recovery_state`: read-only work
  requeues, mutating work goes to `reconciling` (never blindly retried).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Database, NotFound, Rejected, SequenceGap, StaleLease
from atc.db.errors import StoreUnavailable
from atc.projectconfig import identity as commit_identity
from atc.protocol import (
    AUTHORING,
    FALLBACK_CLAIM,
    PROJECT_AUDIT,
    READ_REPOS,
    SETUP_TURN,
    SOLO_RUNNER,
)
from atc.store import circuits, intake, service_info
from atc.store.jobs import JobStore, _as_utc, _job
from atc.store.records import Claim, JobRecord, SoloOffer

RUNNER_EVENT_KINDS = frozenset({"progress", "log", "detail", "summary", "audit"})
_ATTEMPT_TERMINAL = {"succeeded", "failed", "abandoned", "lost", "cancelled"}
OUTCOMES = {"succeeded": "succeeded", "failed": "failed", "abandoned": "abandoned"}
# Kinds whose settle decides every abandon, a requeue too: a turn's session
# hears of it and the person retries (control spec 042 S3.6).
_SETTLE_EVERY_ABANDON = frozenset({"authoring_turn", "setup_turn"})
MAX_EVENTS_PER_BATCH = 200
# The kinds a filtered claim may name (protocol 20): the runner's one
# interactive slot, outside its concurrency cap (spec 042 FR-060).
INTERACTIVE_KINDS = ("authoring_turn", "setup_turn")
# Maintenance preserves the runner's checkout and must remain claimable even
# while model work fills every configured slot.
MAINTENANCE_KINDS = ("prepare_repo", "reap_worktrees")
UNLIMITED_KINDS = INTERACTIVE_KINDS + MAINTENANCE_KINDS
REQUIREMENT_EXEMPT_KINDS = MAINTENANCE_KINDS + INTERACTIVE_KINDS
_JOB_TERMINAL = frozenset(
    {"succeeded", "failed", "exhausted", "cancelled", "needs_human", "skipped"}
)


@dataclasses.dataclass(frozen=True)
class PublishingScope:
    installation_id: int
    repo_id: int
    repo: str
    project_id: str
    kind: str
    packet: Mapping[str, Any] = dataclasses.field(repr=False)
    mutating: bool


@dataclasses.dataclass(frozen=True)
class LeaseStatus:
    cancel_requested: bool
    drain_requested: bool
    lease_expires_at: dt.datetime
    server_time: dt.datetime


def branch_of(packet: Mapping[str, Any]) -> str | None:
    """The repository branch a job works on: `packet.branch` (implement,
    issue_mention, the PR repairs, epic_finalize) or `packet.pr.branch`
    (pre_review). Mirrors the claim query's COALESCE."""
    pr = packet.get("pr")
    for value in (
        packet.get("branch"),
        pr.get("branch") if isinstance(pr, Mapping) else None,
    ):
        if isinstance(value, str) and value:
            return value
    return None


def _min_protocol(job: JobRecord, runtimes: Sequence[str]) -> int:
    """The lowest protocol the claim query offers this job at for `runtimes`:
    its packet/kind minimum and the fallback-claim gate when the primary is not
    offered but a configured fallback is."""
    need = {
        "authoring_turn": AUTHORING,
        "setup_turn": SETUP_TURN,
    }.get(job.kind, 0)
    route = job.packet.get("route")
    fallbacks = route.get("fallbacks") if isinstance(route, Mapping) else None
    if (
        job.runtime is not None
        and job.runtime not in runtimes
        and isinstance(fallbacks, list)
        and any(
            isinstance(fallback, Mapping) and fallback.get("provider") in runtimes
            for fallback in fallbacks
        )
    ):
        need = max(need, FALLBACK_CLAIM)
    if "min_protocol" not in job.packet:
        return need
    value = str(job.packet["min_protocol"])
    if not (value.isascii() and value.isdigit() and len(value) <= 4):
        return 2**31 - 1
    return max(need, int(value))


class LeaseStore(JobStore):
    # ── claim ────────────────────────────────────────────────────────────────

    def claim_next(
        self,
        runner_id: str,
        *,
        lease_seconds: int,
        repo_ids: Sequence[int],
        runtimes: Sequence[str],
        online_window: int,
        max_concurrent_jobs: int,
        protocol: int,
        runner_tag: str | None,
        plane_tag: str,
        request_id: str | None,
        on_claim: Callable[[Any, str, Mapping[str, Any], str], Mapping[str, Any]]
        | None = None,
        kinds: Sequence[str] | None = None,
        peer_runner_ids: Sequence[str] = (),
        project_ids: Sequence[str] | None = None,
        solo: bool = False,
    ) -> tuple[Claim, JobRecord] | None:
        ws = self.workspace_id
        # The interactive slot: a claim may name either or both interactive
        # kinds and passes the regular concurrency cap. Any other is refused.
        filter_ = None if kinds is None else list(kinds)
        if filter_ is not None and (
            not filter_
            or len(filter_) != len(set(filter_))
            or not set(filter_).issubset(INTERACTIVE_KINDS)
        ):
            raise ValueError(f"unsupported claim kinds {filter_!r}")
        if solo and protocol < SOLO_RUNNER:
            return None
        with self.db.transaction() as conn:
            # Every source/shadow claim serializes on the source identity. The
            # caller's peer list can be stale across a long poll, so resolve
            # the current group only after acquiring this shared lock.
            scope = conn.execute(
                "SELECT source_workspace_id, source_runner_id FROM runners "
                "WHERE workspace_id = %s AND id = %s",
                (ws, runner_id),
            ).fetchone()
            if scope is None:
                return None
            source_workspace_id = str(scope["source_workspace_id"] or ws)
            source_runner_id = str(scope["source_runner_id"] or runner_id)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"runner-group:{source_workspace_id}:{source_runner_id}",),
            )

            # Drain belongs to the source, not its shadows. Lock it before
            # attachments and shadows, in the same order as source revocation,
            # so a long poll cannot claim after a drain/revoke has committed.
            source = conn.execute(
                "SELECT revoked_at IS NULL AS live, drain_requested FROM runners "
                "WHERE workspace_id = %s AND id = %s FOR SHARE",
                (source_workspace_id, source_runner_id),
            ).fetchone()
            if source is None or not source["live"] or source["drain_requested"]:
                return None

            # A shadow's attachment allowlist is transaction authority, not
            # the pre-transaction snapshot used to choose which shadow to
            # poll. Lock the attachment rows before the runner row, matching
            # detach's delete-then-shadow-lock order and making either the
            # detach or this claim happen first without a stale claim.
            if scope["source_runner_id"] is not None:
                attached = conn.execute(
                    "SELECT project_id FROM project_runners "
                    "WHERE workspace_id = %s AND runner_workspace_id = %s "
                    "AND runner_id = %s ORDER BY project_id FOR SHARE",
                    (ws, source_workspace_id, source_runner_id),
                ).fetchall()
                project_ids = [str(row["project_id"]) for row in attached]
            # Re-read the runner inside the claim: a revoke or drain that lands
            # while this request long-polls must stop it from taking work.
            runner = conn.execute(
                "SELECT revoked_at IS NULL AS live, drain_requested FROM runners "
                "WHERE workspace_id = %s AND id = %s FOR SHARE",
                (ws, runner_id),
            ).fetchone()
            if runner is None or not runner["live"] or runner["drain_requested"]:
                return None
            current_group = conn.execute(
                "SELECT id FROM runners WHERE "
                "(workspace_id = %s AND id = %s) OR "
                "(source_workspace_id = %s AND source_runner_id = %s)",
                (
                    source_workspace_id,
                    source_runner_id,
                    source_workspace_id,
                    source_runner_id,
                ),
            ).fetchall()
            # Include legacy leases without persisted source attribution too.
            runner_ids = sorted(
                {
                    runner_id,
                    *peer_runner_ids,
                    *(str(row["id"]) for row in current_group),
                }
            )
            # The caller read the capability before a long poll; a console
            # edit (D101) may have narrowed it since. The row lock above
            # orders this read after any committed edit, so the claim offers
            # only what the stored inventory still allows.
            inv = conn.execute(
                "SELECT inventory FROM runner_capabilities WHERE workspace_id = %s "
                "AND runner_id = %s",
                (ws, runner_id),
            ).fetchone()
            inventory = dict((inv or {}).get("inventory") or {})
            current_ids = {int(i) for i in inventory.get("repo_ids") or ()}
            current_runtimes = set(inventory.get("runtimes") or ())
            runner_tools = [str(name) for name in inventory.get("tools") or ()]
            repo_ids = [i for i in repo_ids if int(i) in current_ids]
            runtimes = [r for r in runtimes if r in current_runtimes]
            max_concurrent_jobs = min(
                max_concurrent_jobs, int(inventory.get("max_concurrent_jobs") or 1)
            )
            if request_id:
                replay = self._replay(conn, runner_id, request_id)
                # A filtered claim never replays a lease of another kind: the
                # request id names a different request (spec 042 FR-060).
                if replay and filter_ is not None and replay[1].kind not in filter_:
                    raise Rejected("request_id was used by a claim of another kind")
                # Nor does a downgraded claim replay a lease its protocol could
                # not have claimed: the gates of the claim query hold here too.
                if replay and protocol < _min_protocol(replay[1], runtimes):
                    raise Rejected("request_id was used by a claim at a newer protocol")
                if replay is not None:
                    if replay is False:
                        return None
                    replay_claim, replay_job = replay
                    try:
                        offer = self._solo_offer(conn, replay_job) if solo else None
                    except Rejected:
                        return None  # An earlier response may already own this lease.
                    return (
                        dataclasses.replace(
                            replay_claim,
                            runner_runtimes=tuple(runtimes),
                            solo_offer=offer,
                        ),
                        replay_job,
                    )
            # A runner left with no claimable runtime because its logins
            # failed takes no job at all, not even a runtime-less one such as
            # prepare_repo (spec 029 US1 scenario 6).
            if not runtimes and any(
                (entry or {}).get("state") == "failed"
                for entry in (inventory.get("runtime_auth") or {}).values()
            ):
                return None
            # Turns and maintenance are outside the regular cap. A runner still
            # holds at most one turn at a time (spec 042 FR-060).
            held = conn.execute(
                "SELECT count(*) FILTER (WHERE o.kind = ANY(%s)) AS turns, "
                "count(*) FILTER (WHERE o.kind <> ALL(%s)) AS regular "
                "FROM leases l JOIN jobs o "
                "ON o.workspace_id = l.workspace_id AND o.id = l.job_id "
                "WHERE (l.runner_id = ANY(%s) OR "
                "(l.source_workspace_id = %s AND l.source_runner_id = %s)) "
                "AND l.expires_at > CURRENT_TIMESTAMP",
                (
                    list(INTERACTIVE_KINDS),
                    list(UNLIMITED_KINDS),
                    runner_ids,
                    source_workspace_id,
                    source_runner_id,
                ),
            ).fetchone()
            if filter_ is not None and held["turns"]:
                return None
            cap_allows_regular = (
                filter_ is not None or held["regular"] < max_concurrent_jobs
            )
            # The job kind itself gates both turns, even if a malformed legacy
            # packet omitted `min_protocol`.
            interactive_ok = []
            if not held["turns"] and protocol >= AUTHORING:
                interactive_ok.append("authoring_turn")
            if not held["turns"] and protocol >= SETUP_TURN:
                interactive_ok.append("setup_turn")
            job = conn.execute(
                """
                SELECT j.* FROM jobs j
                JOIN projects p ON p.workspace_id = j.workspace_id AND p.id = j.project_id
                WHERE j.workspace_id = %s AND j.state = 'queued'
                  AND NOT j.cancel_requested AND p.status = 'active'
                  AND (%s::uuid[] IS NULL OR j.kind = 'prepare_repo'
                       OR j.project_id = ANY(%s::uuid[]))
                  -- The interactive slot's filter; NULL (no filter) is every kind.
                  AND (%s::text[] IS NULL OR j.kind = ANY(%s::text[]))
                  -- An unfiltered claim with a free regular slot may take a
                  -- turn too, never a second one.
                  AND (j.kind <> ALL(%s::text[]) OR j.kind = ANY(%s::text[]))
                  -- At the regular cap an unfiltered poll may still take
                  -- maintenance, but retains the existing filtered-only turn slot.
                  AND (%s OR j.kind = ANY(%s::text[]))
                  -- A job naming a runner (`packet.runner_id`: prepare_repo,
                  -- D74; an exact-SHA credential recovery, D78, which only
                  -- the runner holding the kept checkout can perform) is
                  -- claimable by that runner only. A prepare_repo job must
                  -- name one: a missing or null runner_id matches no runner
                  -- because NULL never equals a value.
                  AND ((j.kind <> 'prepare_repo' AND NOT (j.packet ? 'runner_id'))
                       OR j.packet->>'runner_id' = %s)
                  -- prepare_repo is the one kind claimable without the repo
                  -- capability (it creates that capability).
                  AND (j.kind = 'prepare_repo' OR j.repo_id IS NULL OR j.repo_id = ANY(%s))
                  -- Repository jobs route only to runners reporting every
                  -- capability required by this project's configuration.
                  AND (j.repo_id IS NULL OR j.kind = ANY(%s::text[])
                       OR jsonb_typeof(p.config->'runner_requires')
                            IS DISTINCT FROM 'object'
                       OR NOT EXISTS (
                         SELECT 1 FROM jsonb_each(p.config->'runner_requires') e
                         JOIN github_repos g ON g.id = j.repo_id
                         WHERE lower(e.key) = lower(g.full_name)
                           AND jsonb_typeof(e.value) = 'array'
                           AND NOT (e.value <@ %s::jsonb)))
                  -- A job needing a protocol feature (`packet.min_protocol`,
                  -- `atc.protocol`) waits for a claim negotiated at that
                  -- version: an older runner would ignore the field and do
                  -- something else (a recovery would become an agent run).
                  -- A malformed value matches no claim.
                  AND (NOT (j.packet ? 'min_protocol') OR COALESCE(
                        CASE WHEN (j.packet->>'min_protocol') ~ '^[0-9]{1,4}$'
                             THEN (j.packet->>'min_protocol')::int END,
                        2147483647) <= %s)
                  AND (j.runtime IS NULL OR j.runtime = ANY(%s) OR (
                       %s >= %s
                       AND jsonb_typeof(j.packet->'route'->'fallbacks') = 'array'
                       AND EXISTS (
                         SELECT 1
                         FROM jsonb_array_elements(j.packet->'route'->'fallbacks')
                              WITH ORDINALITY AS f(entry, idx)
                         WHERE f.entry->>'provider' = ANY(%s)
                           -- Preserve configured fallback order: this runner
                           -- may take entry f only when no online capable
                           -- runner offers the primary or an earlier entry.
                           AND NOT EXISTS (
                             SELECT 1 FROM runners r
                             JOIN runner_capabilities c
                               ON c.workspace_id = r.workspace_id
                              AND c.runner_id = r.id
                             WHERE r.workspace_id = j.workspace_id
                               AND r.revoked_at IS NULL
                               AND r.registered_at IS NOT NULL
                               AND NOT r.drain_requested
                               AND (NOT %s OR r.protocol >= %s)
                               AND r.last_seen_at > CURRENT_TIMESTAMP
                                   - make_interval(secs => %s)
                               AND (j.repo_id IS NULL OR
                                    c.inventory->'repo_ids' @> to_jsonb(j.repo_id))
                               AND (j.repo_id IS NULL
                                    OR j.kind = ANY(%s::text[])
                                    OR jsonb_typeof(p.config->'runner_requires')
                                         IS DISTINCT FROM 'object'
                                    OR NOT EXISTS (
                                      SELECT 1 FROM jsonb_each(
                                        p.config->'runner_requires'
                                      ) e
                                      JOIN github_repos g ON g.id = j.repo_id
                                      WHERE lower(e.key) = lower(g.full_name)
                                        AND jsonb_typeof(e.value) = 'array'
                                        AND NOT (e.value <@ COALESCE(
                                          c.inventory->'tools', '[]'::jsonb))))
                               AND (c.inventory->'runtimes' ? j.runtime OR EXISTS (
                                 SELECT 1 FROM jsonb_array_elements(
                                   j.packet->'route'->'fallbacks'
                                 ) WITH ORDINALITY AS g(entry, gidx)
                                 WHERE g.gidx < f.idx
                                   -- An earlier fallback blocks only if its
                                   -- runner can claim through a fallback.
                                   AND r.protocol >= %s
                                   AND c.inventory->'runtimes'
                                       ? (g.entry->>'provider')
                               ))
                           )
                       )
                  ))
                  -- Legacy local pre-review shares the implementation lease, so the
                  -- runner must also offer its independently configured runtime.
                  AND (NOT (j.packet ? 'pre_review') OR
                       j.packet #>> '{pre_review,route,full,provider}' = ANY(%s))
                  -- Draft pre-review can repair through the coder route in
                  -- the same lease; the reviewer runtime alone is insufficient.
                  AND (j.kind <> 'pre_review' OR
                       j.packet #>> '{fix_route,full,provider}' = ANY(%s))
                  -- A worktree reap (spec 306) and any other job of the same
                  -- repo never hold live leases on one runner at once: the
                  -- reap cannot remove a worktree a job is taking over, and
                  -- a job never meets a half-reaped clone.
                  AND (j.repo_id IS NULL OR NOT EXISTS (
                        SELECT 1 FROM leases l
                        JOIN jobs o ON o.workspace_id = l.workspace_id
                                   AND o.id = l.job_id
                        WHERE l.workspace_id = j.workspace_id
                          AND l.runner_id = %s
                          AND l.expires_at > CURRENT_TIMESTAMP
                          AND o.repo_id = j.repo_id
                          AND (j.kind = 'reap_worktrees'
                               OR o.kind = 'reap_worktrees')))
                  -- An issue_mention and an implement of one issue share its
                  -- `feat/issue-N` branch: one at a time per issue, as the
                  -- core's target claim (`_claim_target_job`, f10f526 D86).
                  -- Two implements never meet here (one idempotency key).
                  AND (j.kind NOT IN ('implement', 'issue_mention') OR NOT EXISTS (
                        SELECT 1 FROM jobs o
                        WHERE o.workspace_id = j.workspace_id
                          AND o.project_id = j.project_id
                          AND o.target = j.target AND o.id <> j.id
                          AND o.kind IN ('implement', 'issue_mention')
                          AND o.state IN ('leased', 'reconciling')))
                  -- A branch is a queue (C43, landing#20): a change-making
                  -- job waits while another one on the same repository
                  -- branch holds it, on any runner. Its worktree, pushes and
                  -- merges belong to one job at a time; claiming the second
                  -- only found a busy checkout, abandoned three times in
                  -- seconds and ended in a false needs-human.
                  AND (NOT j.mutating OR j.repo_id IS NULL OR COALESCE(
                        NULLIF(j.packet->>'branch', ''),
                        NULLIF(j.packet #>> ARRAY['pr', 'branch'], '')) IS NULL
                       OR NOT EXISTS (
                        SELECT 1 FROM jobs o
                        WHERE o.workspace_id = j.workspace_id
                          AND o.repo_id = j.repo_id AND o.id <> j.id
                          AND o.mutating AND o.state IN ('leased', 'reconciling')
                          AND COALESCE(
                                NULLIF(o.packet->>'branch', ''),
                                NULLIF(o.packet #>> ARRAY['pr', 'branch'], ''))
                              = COALESCE(
                                NULLIF(j.packet->>'branch', ''),
                                NULLIF(j.packet #>> ARRAY['pr', 'branch'], ''))))
                  -- The project's implement cap (the core's scheduler
                  -- `max_agents`, default 1); like the core's
                  -- check-then-acquire it can overshoot by a concurrent claim.
                  AND (j.kind <> 'implement' OR (
                        SELECT count(*) FROM jobs r
                        WHERE r.workspace_id = j.workspace_id
                          AND r.project_id = j.project_id
                          AND r.kind = 'implement' AND r.state = 'leased'
                      ) < CASE
                        WHEN (p.config->'scheduler'->>'max_agents') ~ '^[1-9][0-9]{0,3}$'
                        THEN (p.config->'scheduler'->>'max_agents')::int
                        ELSE 1 END)
                  -- A source runner and all of its shadows share this exact
                  -- count under the runner-group lock acquired above.
                  AND (j.kind = ANY(%s::text[]) OR j.project_id IS NULL
                       OR NOT EXISTS (
                        SELECT 1 FROM project_runner_limits pl
                         WHERE pl.workspace_id = j.workspace_id
                           AND pl.project_id = j.project_id
                           AND pl.runner_workspace_id = %s
                           AND pl.runner_id = %s
                           AND pl.max_jobs <= (
                            SELECT count(*) FROM leases l JOIN jobs o
                              ON o.workspace_id = l.workspace_id
                             AND o.id = l.job_id
                             WHERE (l.runner_id = ANY(%s) OR
                                    (l.source_workspace_id = %s
                                     AND l.source_runner_id = %s))
                               AND l.expires_at > CURRENT_TIMESTAMP
                               AND o.workspace_id = j.workspace_id
                               AND o.project_id = j.project_id
                               AND o.kind <> ALL(%s::text[]))))
                -- Interactive conversations outrank even P0 backlog work.
                ORDER BY CASE WHEN j.kind = ANY(%s::text[]) THEN 0 ELSE 1 END,
                         j.priority, j.created_at
                LIMIT 1
                FOR UPDATE OF j SKIP LOCKED
                """,
                (
                    ws,
                    list(project_ids) if project_ids is not None else None,
                    list(project_ids) if project_ids is not None else None,
                    filter_,
                    filter_,
                    list(INTERACTIVE_KINDS),
                    interactive_ok,
                    cap_allows_regular,
                    list(MAINTENANCE_KINDS),
                    runner_id,
                    list(repo_ids),
                    list(REQUIREMENT_EXEMPT_KINDS),
                    Jsonb(runner_tools),
                    protocol,
                    list(runtimes),
                    protocol,
                    FALLBACK_CLAIM,
                    list(runtimes),
                    solo,
                    SOLO_RUNNER,
                    online_window,
                    list(REQUIREMENT_EXEMPT_KINDS),
                    FALLBACK_CLAIM,
                    list(runtimes),
                    list(runtimes),
                    runner_id,
                    list(UNLIMITED_KINDS),
                    source_workspace_id,
                    source_runner_id,
                    runner_ids,
                    source_workspace_id,
                    source_runner_id,
                    list(UNLIMITED_KINDS),
                    list(INTERACTIVE_KINDS),
                ),
            ).fetchone()
            if job is None:
                return None
            if not self._branch_free(conn, job):
                return None
            try:
                offer = self._solo_offer(conn, _job(job)) if solo else None
            except Rejected as exc:
                conn.execute(
                    "UPDATE jobs SET state = 'failed', note = %s, "
                    "updated_at = CURRENT_TIMESTAMP, finished_at = CURRENT_TIMESTAMP "
                    "WHERE workspace_id = %s AND id = %s",
                    (str(exc), ws, job["id"]),
                )
                return None
            claim = self._insert_claim(
                conn,
                str(job["id"]),
                runner_id,
                lease_seconds,
                protocol=protocol,
                runner_tag=runner_tag,
                plane_tag=plane_tag,
                request_id=request_id,
            )
            # FR-017 deletes the last detached shadow while its leases live
            # on. Keep their physical runner identity until release/expiry so
            # fresh polls still count them against the group's shared cap.
            conn.execute(
                "UPDATE leases SET source_workspace_id = %s, source_runner_id = %s "
                "WHERE workspace_id = %s AND job_id = %s",
                (source_workspace_id, source_runner_id, ws, job["id"]),
            )
            claim = dataclasses.replace(
                claim, runner_runtimes=tuple(runtimes), solo_offer=offer
            )
            if on_claim is not None:
                # Counters the core bumped "before the run" and the start-of-run
                # projections commit with the claim (D7).
                remember = on_claim(conn, ws, job, claim.attempt_id)
                if remember:
                    conn.execute(
                        "UPDATE job_events SET detail = detail || %s "
                        "WHERE workspace_id = %s AND attempt_id = %s AND sequence = 0",
                        (Jsonb(dict(remember)), ws, claim.attempt_id),
                    )
            job = conn.execute(
                "SELECT * FROM jobs WHERE workspace_id = %s AND id = %s",
                (ws, job["id"]),
            ).fetchone()
            return claim, _job(job)

    def _solo_offer(self, conn: Any, job: JobRecord) -> SoloOffer:
        row = conn.execute(
            "SELECT p.config->'git_identity' AS identity, f.git_dir FROM projects p "
            "LEFT JOIN forge_repos f ON f.repo_id = %s AND (f.repo_id = p.control_repo_id "
            "OR EXISTS (SELECT 1 FROM project_repos pr WHERE pr.workspace_id = p.workspace_id "
            "AND pr.project_id = p.id AND pr.repo_id = f.repo_id)) "
            "WHERE p.workspace_id = %s AND p.id = %s",
            (job.repo_id, self.workspace_id, job.project_id),
        ).fetchone()
        identity = commit_identity.validate("", row["identity"] if row else None, [])
        if identity is None:
            raise Rejected("solo: commit identity is not configured")
        if job.repo_id is not None and not row["git_dir"]:
            raise Rejected("solo: repository unavailable")
        return SoloOffer(row["git_dir"], identity)

    def _branch_free(self, conn: Any, job: Mapping[str, Any]) -> bool:
        """Close the claim query's branch race (C43). Two runners can each
        read "no holder" for two jobs on one branch before either commits;
        the advisory lock orders them, and this READ COMMITTED re-check then
        sees the first one's lease. The loser takes nothing this poll; its
        runner asks again, and the job stays queued for after the holder."""
        branch = branch_of(job["packet"] or {})
        if not job["mutating"] or job["repo_id"] is None or branch is None:
            return True
        ws, repo_id = self.workspace_id, int(job["repo_id"])
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"branch:{ws}:{repo_id}:{branch}",),
        )
        return (
            conn.execute(
                "SELECT 1 FROM jobs WHERE workspace_id = %s AND repo_id = %s "
                "AND id <> %s AND mutating AND state IN ('leased', 'reconciling') "
                "AND COALESCE(NULLIF(packet->>'branch', ''), "
                "NULLIF(packet #>> ARRAY['pr', 'branch'], '')) = %s LIMIT 1",
                (ws, repo_id, job["id"], branch),
            ).fetchone()
            is None
        )

    def _replay(self, conn: Any, runner_id: str, request_id: str):
        """The same claim request from the same runner: the original lease if it
        is still live (the response was lost in transit), False if that claim
        has ended, None if this request id was never seen."""
        row = conn.execute(
            """
            SELECT a.id AS attempt_id, a.job_id, a.ordinal, a.state,
                   l.epoch, l.expires_at, l.expires_at > CURRENT_TIMESTAMP AS live,
                   l.attempt_id AS lease_attempt
            FROM attempts a LEFT JOIN leases l ON l.job_id = a.job_id
            WHERE a.workspace_id = %s AND a.runner_id = %s AND a.claim_request_id = %s
            """,
            (self.workspace_id, runner_id, request_id),
        ).fetchone()
        if row is None:
            return None
        if (
            row["state"] != "active"
            or not row["live"]
            or (str(row["lease_attempt"]) != str(row["attempt_id"]))
        ):
            return False
        job = conn.execute(
            "SELECT * FROM jobs WHERE workspace_id = %s AND id = %s",
            (self.workspace_id, row["job_id"]),
        ).fetchone()
        claim = Claim(
            attempt_id=str(row["attempt_id"]),
            job_id=str(row["job_id"]),
            runner_id=runner_id,
            ordinal=int(row["ordinal"]),
            epoch=int(row["epoch"]),
            expires_at=_as_utc(row["expires_at"]),
        )
        return claim, _job(job)

    # ── fencing ──────────────────────────────────────────────────────────────

    def _current(
        self, conn: Any, job_id: str, attempt_id: str, epoch: int, runner_id: str
    ) -> dict[str, Any]:
        """Lock the job; return its row iff (attempt, epoch, runner) owns the
        live lease. Otherwise raise NotFound (not this runner's attempt) or
        StaleLease with a deterministic reason."""
        self._require_uuid(job_id, "job")
        self._require_uuid(attempt_id, "attempt")
        ws = self.workspace_id
        job = conn.execute(
            "SELECT * FROM jobs WHERE workspace_id = %s AND id = %s FOR UPDATE",
            (ws, job_id),
        ).fetchone()
        # Not `*`: every heartbeat passes here and `service_info` (up to 32 KiB)
        # is never needed on this path.
        attempt = conn.execute(
            "SELECT state, runner_id, protocol FROM attempts "
            "WHERE workspace_id = %s AND id = %s AND job_id = %s",
            (ws, attempt_id, job_id),
        ).fetchone()
        if job is None or attempt is None or attempt["runner_id"] != runner_id:
            raise NotFound("attempt does not exist")
        if attempt["state"] in _ATTEMPT_TERMINAL:
            raise StaleLease("superseded" if attempt["state"] == "lost" else "terminal")
        lease = conn.execute(
            "SELECT *, expires_at > CURRENT_TIMESTAMP AS live FROM leases "
            "WHERE workspace_id = %s AND job_id = %s",
            (ws, job_id),
        ).fetchone()
        if (
            lease is None
            or str(lease["attempt_id"]) != str(attempt_id)
            or int(lease["epoch"]) != int(epoch)
        ):
            raise StaleLease("superseded")
        if not lease["live"]:
            raise StaleLease("expired")
        return {**job, "lease": lease, "attempt": attempt}

    def publishing_scope(
        self,
        job_id: str,
        attempt_id: str,
        epoch: int,
        runner_id: str,
        *,
        audit_repo: str | None = None,
        read_repo: str | None = None,
        denied_kinds: frozenset[str] = frozenset(),
        job_repository_only: bool = False,
    ) -> PublishingScope:
        """The mutation-boundary check behind per-job Coder tokens (D-A).

        In one transaction: the caller owns the live lease at this epoch; the
        project is active (a paused project — including one paused because the
        tenant lost ownership of its org — gets no tokens); the org is still
        linked with role `admin`; the job's repo belongs to the project; and a
        live Coder installation covers it. Anything else refuses before a
        token exists. Solo forge operations require a registered local repository
        and use the job's own repository even for audits.
        """
        ws = self.workspace_id
        with self.db.transaction() as conn:
            job = self._current(conn, job_id, attempt_id, epoch, runner_id)
            if job["kind"] in denied_kinds:
                raise Rejected("this job cannot request publishing credentials")
            selected_repo: str | None = None
            if job_repository_only:
                if audit_repo is not None or read_repo is not None:
                    raise Rejected("repository selection is not allowed")
            elif audit_repo is not None and read_repo is not None:
                raise Rejected("choose one repository selector")
            elif read_repo is not None:
                if job["attempt"]["protocol"] < READ_REPOS:
                    raise Rejected(f"read fetch requires protocol {READ_REPOS}")
                match = next(
                    (
                        repo
                        for repo in job["packet"].get("read_repos", [])
                        if repo.get("repo", "").casefold() == read_repo.casefold()
                    ),
                    None,
                )
                if match is None:
                    raise Rejected("repository is not in this job's read set")
                selected_repo = match["repo"]
                job["repo_id"] = match["id"]
            elif job["kind"] == "project_audit":
                if not audit_repo or job["attempt"]["protocol"] < PROJECT_AUDIT:
                    raise Rejected("audit fetch requires a repository and protocol 24")
                # The caller selects only within the frozen audit; current
                # membership and ownership below must still authorize the repo.
                packet = job["packet"]
                allowed = [*packet.get("repos", []), packet.get("control_repo", {})]
                match = next(
                    (r for r in allowed if r.get("full_name") == audit_repo), None
                )
                if match is None:
                    raise Rejected("repository is not in this audit")
                job["repo_id"] = match["id"]
            elif audit_repo is not None:
                raise Rejected("repository selection is only allowed for audits")
            if job["repo_id"] is None:
                raise Rejected("this job has no repository to publish to")
            project = conn.execute(
                """
                SELECT p.status, p.control_repo_id, p.account_id, o.role FROM projects p
                JOIN workspace_orgs o ON o.workspace_id = p.workspace_id
                 AND o.account_id = p.account_id
                WHERE p.workspace_id = %s AND p.id = %s
                """,
                (ws, job["project_id"]),
            ).fetchone()
            if project is None or project["status"] != "active":
                raise Rejected("the project is paused; no publishing tokens")
            if project["role"] != "admin":
                raise Rejected("organisation ownership is not verified")
            listed = conn.execute(
                "SELECT 1 FROM project_repos WHERE workspace_id = %s "
                "AND project_id = %s AND repo_id = %s",
                (ws, job["project_id"], job["repo_id"]),
            ).fetchone()
            if listed is None and int(project["control_repo_id"]) != int(
                job["repo_id"]
            ):
                raise Rejected("the job's repository is not part of its project")
            installation_id = intake.covering_installation(
                conn, "coder", job["repo_id"]
            )
            if installation_id is None:
                raise Rejected("Autop Coder is not installed on this repository")
            repo = conn.execute(
                "SELECT full_name, account_id FROM github_repos WHERE id = %s",
                (job["repo_id"],),
            ).fetchone()
            if repo is None or repo["account_id"] != project["account_id"]:
                raise Rejected("repository is outside the project's organisation")
            if audit_repo is not None and repo["full_name"] != audit_repo:
                raise Rejected("audit repository binding changed")
            if selected_repo is not None and (
                repo["full_name"].casefold() != selected_repo.casefold()
            ):
                raise Rejected("read repository binding changed")
            if (
                job_repository_only
                and not conn.execute(
                    "SELECT 1 FROM forge_repos WHERE repo_id = %s", (job["repo_id"],)
                ).fetchone()
            ):
                raise StoreUnavailable("local forge unavailable")
        return PublishingScope(
            installation_id=installation_id,
            repo_id=int(job["repo_id"]),
            repo=repo["full_name"],
            project_id=str(job["project_id"]),
            kind=str(job["kind"]),
            packet=job["packet"],
            mutating=job["mutating"],
        )

    # ── heartbeat ────────────────────────────────────────────────────────────

    def heartbeat(
        self,
        job_id: str,
        attempt_id: str,
        epoch: int,
        runner_id: str,
        lease_seconds: int,
    ) -> LeaseStatus:
        ws = self.workspace_id
        with self.db.transaction() as conn:
            job = self._current(conn, job_id, attempt_id, epoch, runner_id)
            lease = conn.execute(
                "UPDATE leases SET expires_at = CURRENT_TIMESTAMP + (%s * INTERVAL "
                "'1 second'), heartbeat_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                "AND job_id = %s RETURNING expires_at, CURRENT_TIMESTAMP AS now",
                (lease_seconds, ws, job_id),
            ).fetchone()
            runner = conn.execute(
                "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP WHERE "
                "workspace_id = %s AND id = %s RETURNING drain_requested",
                (ws, runner_id),
            ).fetchone()
        return LeaseStatus(
            cancel_requested=bool(job["cancel_requested"]),
            drain_requested=bool(runner and runner["drain_requested"]),
            lease_expires_at=_as_utc(lease["expires_at"]),
            server_time=_as_utc(lease["now"]),
        )

    # ── events ───────────────────────────────────────────────────────────────

    def append_events(
        self,
        job_id: str,
        attempt_id: str,
        epoch: int,
        runner_id: str,
        events: Iterable[Mapping[str, Any]],
        *,
        circuit_cooldown_seconds: int = 900,
    ) -> int:
        """Store a batch; return the next expected sequence.

        Sequences already stored are skipped (a resent batch is idempotent);
        a gap stores the contiguous prefix and raises `SequenceGap` with the
        sequence the runner must resend from. A newly stored event loses its
        `service_info` member (`service_info.strip`); the batch's last accepted
        snapshot replaces the attempt's in this transaction (spec 004 US4).
        """
        batch = sorted(events, key=lambda e: int(e["sequence"]))
        if len(batch) > MAX_EVENTS_PER_BATCH:
            raise Rejected(f"at most {MAX_EVENTS_PER_BATCH} events per batch")
        for event in batch:
            if event["kind"] not in RUNNER_EVENT_KINDS:
                raise Rejected(f"event kind {event['kind']!r} is not allowed")
        ws = self.workspace_id
        gap: int | None = None
        with self.db.transaction() as conn:
            job = self._current(conn, job_id, attempt_id, epoch, runner_id)
            protocol = job["attempt"]["protocol"]
            snapshot = None
            expected = int(
                conn.execute(
                    "SELECT COALESCE(MAX(sequence), -1) + 1 AS n FROM job_events "
                    "WHERE workspace_id = %s AND attempt_id = %s",
                    (ws, attempt_id),
                ).fetchone()["n"]
            )
            for event in batch:
                sequence = int(event["sequence"])
                if sequence < expected:
                    continue
                if sequence > expected:
                    gap = expected
                    break
                stored, accepted = service_info.strip(event, protocol)
                if accepted is not None:
                    snapshot = accepted
                conn.execute(
                    "INSERT INTO job_events (workspace_id, attempt_id, sequence, kind, "
                    "detail, detail_retained, occurred_at) VALUES (%s, %s, %s, %s, %s, "
                    "%s, COALESCE(%s, CURRENT_TIMESTAMP))",
                    (
                        ws,
                        attempt_id,
                        sequence,
                        event["kind"],
                        Jsonb(dict(stored.get("detail") or {})),
                        event["kind"] in {"log", "progress", "detail"},
                        event.get("occurred_at"),
                    ),
                )
                if event["kind"] == "detail":
                    # A provider the runner found exhausted cools down for the
                    # whole project (the core's circuit), committed with the
                    # event that reported it.
                    circuits.open_from_detail(
                        conn,
                        ws,
                        str(job["project_id"]),
                        stored.get("detail") or {},
                        cooldown_seconds=circuit_cooldown_seconds,
                    )
                expected += 1
            if snapshot is not None:
                conn.execute(
                    "UPDATE attempts SET service_info = %s WHERE workspace_id = %s "
                    "AND id = %s AND service_info IS DISTINCT FROM %s",
                    (Jsonb(snapshot), ws, attempt_id, Jsonb(snapshot)),
                )
        if gap is not None:
            raise SequenceGap(gap)
        return expected

    # ── terminal ─────────────────────────────────────────────────────────────

    def finish(
        self,
        job_id: str,
        attempt_id: str,
        epoch: int,
        runner_id: str,
        *,
        outcome: str,
        detail: Mapping[str, Any],
        retryable: bool = False,
        effect_free: bool = False,
        settle: Callable[..., tuple[str, str | None]] | None = None,
    ) -> str:
        """Complete, fail or abandon the attempt once; return the job's state.

        * `succeeded` → job succeeded (even if a cancel raced it: the work is done).
        * `failed` → cancelled if cancel was requested; requeued only when the
          runner says it is retryable *and* the work cannot have mutated GitHub
          (read-only job, or `effect_free`: failed before any mutation
          boundary); otherwise failed.
        * `abandoned` → the runner relinquishes before any effect (that is the
          contract of abandon): requeued, or cancelled if cancel was requested.
        A requeue past `max_attempts` becomes `exhausted`.
        """
        attempt_state = OUTCOMES[outcome]
        ws = self.workspace_id
        with self.db.transaction() as conn:
            replay = self._terminal_replay(
                conn, job_id, attempt_id, epoch, runner_id, attempt_state
            )
            if replay is not None:
                return replay
            job = self._current(conn, job_id, attempt_id, epoch, runner_id)
            if attempt_state == "succeeded":
                job_state = "succeeded"
            elif job["cancel_requested"]:
                job_state = "cancelled"
            elif attempt_state == "abandoned" or (
                retryable and (not job["mutating"] or effect_free)
            ):
                used = conn.execute(
                    "SELECT count(*) AS n FROM attempts WHERE workspace_id = %s "
                    "AND job_id = %s",
                    (ws, job_id),
                ).fetchone()["n"]
                job_state = "queued" if used < job["max_attempts"] else "exhausted"
            else:
                job_state = "failed"
            note = None
            if settle is not None and (
                attempt_state != "abandoned"
                or job_state in {"exhausted", "cancelled"}
                or job["kind"] in _SETTLE_EVERY_ABANDON
            ):
                # The plane half of the flow (D44): terminal state per the
                # core's `_finish_run`, counters, and the planned GitHub
                # actions — all in this transaction, under the checked epoch.
                job_state, note = settle(
                    conn, ws, job, attempt_id, attempt_state, detail, job_state
                )
            if job_state == "cancelled":
                self._end_auth_faults(conn, job)
            conn.execute(
                "UPDATE attempts SET state = %s, outcome = %s, updated_at = "
                "CURRENT_TIMESTAMP, execution_ended_at = "
                "COALESCE(execution_ended_at, CURRENT_TIMESTAMP) "
                "WHERE workspace_id = %s AND id = %s",
                (attempt_state, Jsonb(dict(detail)), ws, attempt_id),
            )
            conn.execute(
                "UPDATE jobs SET state = %s, note = COALESCE(%s, note), "
                "finished_at = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END, "
                "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s AND id = %s",
                (job_state, note, job_state in _JOB_TERMINAL, ws, job_id),
            )
            conn.execute(
                "DELETE FROM leases WHERE workspace_id = %s AND job_id = %s",
                (ws, job_id),
            )
            conn.execute(
                "DELETE FROM locks WHERE workspace_id = %s AND attempt_id = %s",
                (ws, attempt_id),
            )
            self._append_next(
                conn,
                attempt_id,
                "terminal",
                {"state": attempt_state, "job_state": job_state},
            )
            return job_state

    def _terminal_replay(
        self,
        conn: Any,
        job_id: str,
        attempt_id: str,
        epoch: int,
        runner_id: str,
        attempt_state: str,
    ) -> str | None:
        """A resent terminal report (the response was lost): same attempt, same
        epoch, same outcome → the recorded job state. None when not a replay."""
        self._require_uuid(attempt_id, "attempt")
        self._require_uuid(job_id, "job")
        row = conn.execute(
            "SELECT a.state, a.ordinal, a.runner_id, j.state AS job_state "
            "FROM attempts a JOIN jobs j ON j.id = a.job_id "
            "WHERE a.workspace_id = %s AND a.id = %s AND a.job_id = %s",
            (self.workspace_id, attempt_id, job_id),
        ).fetchone()
        if row is None or row["runner_id"] != runner_id:
            return None
        if row["state"] == attempt_state and int(row["ordinal"]) == int(epoch):
            return row["job_state"]
        return None

    # ── console actions ──────────────────────────────────────────────────────

    def request_cancel(
        self,
        job_id: str,
        *,
        on_cancel: Callable[[Any, str, Mapping[str, Any]], None] | None = None,
    ) -> JobRecord:
        """Queued work is cancelled at once; leased work sees the flag on its
        next heartbeat and ends itself (abandon/fail → cancelled). `on_cancel`
        is the plane half of a queued job's cancel, in this transaction."""
        self._require_uuid(job_id, "job")
        ws = self.workspace_id
        with self.db.transaction() as conn:
            before = conn.execute(
                "SELECT state FROM jobs WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (ws, job_id),
            ).fetchone()
            row = conn.execute(
                "UPDATE jobs SET cancel_requested = TRUE, state = CASE WHEN state = "
                "'queued' THEN 'cancelled' ELSE state END, finished_at = CASE WHEN "
                "state = 'queued' THEN CURRENT_TIMESTAMP ELSE finished_at END, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND id = %s RETURNING *",
                (ws, job_id),
            ).fetchone()
            if row is not None and before["state"] == "queued":
                if on_cancel:
                    on_cancel(conn, ws, row)
                self._end_auth_faults(conn, row)
        if row is None:
            raise NotFound("job does not exist")
        return _job(row)

    def jobs(
        self,
        project_id: str | None = None,
        limit: int = 100,
        *,
        project_ids: Sequence[str] | None = None,
        states: Sequence[str] = (),
        kind: str | None = None,
        exclude_kinds: Sequence[str] = (),
    ) -> list[JobRecord]:
        """Newest first; every filter is optional and the workspace is not.
        `exclude_kinds` lets the console list agent work without the plane's
        deterministic housekeeping (`reap_worktrees`), which it shows on the
        project instead, so housekeeping never pushes work out of the limit."""
        if project_id is not None:
            self._require_uuid(project_id, "project")
        if project_ids is not None:
            for allowed_project_id in project_ids:
                self._require_uuid(allowed_project_id, "project")
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE workspace_id = %s "
                "AND (%s::uuid IS NULL OR project_id = %s::uuid) "
                "AND (%s::uuid[] IS NULL OR project_id = ANY(%s::uuid[])) "
                "AND (cardinality(%s::text[]) = 0 OR state = ANY(%s::text[])) "
                "AND (%s::text IS NULL OR kind = %s::text) "
                "AND NOT (kind = ANY(%s::text[])) "
                "ORDER BY created_at DESC LIMIT %s",
                (
                    self.workspace_id,
                    project_id,
                    project_id,
                    None if project_ids is None else list(project_ids),
                    None if project_ids is None else list(project_ids),
                    list(states),
                    list(states),
                    kind,
                    kind,
                    list(exclude_kinds),
                    limit,
                ),
            ).fetchall()
        return [_job(r) for r in rows]


def grant_restart_grace(db: Database, lease_seconds: int) -> int:
    """At plane startup, before any request or sweep: give every live lease
    one full window from now. While the plane is down (every deploy) a
    runner's heartbeats get 503 and cannot renew; fencing those leases on
    the first sweep threw away live agent work that was only waiting for
    the plane (control C26). Only `expires_at` moves: the epoch, attempt and
    holder stay, so a runner that really died is fenced one window later.
    Returns the number of leases extended."""
    with db.transaction() as conn:
        rows = conn.execute(
            "UPDATE leases SET expires_at = CURRENT_TIMESTAMP + make_interval(secs => %s) "
            "WHERE expires_at < CURRENT_TIMESTAMP + make_interval(secs => %s) "
            "RETURNING job_id",
            (lease_seconds, lease_seconds),
        ).fetchall()
    return len(rows)


def expire_leases(
    db: Database,
    batch_size: int = 100,
    *,
    on_cancel: Callable[[Any, str, Mapping[str, Any]], None] | None = None,
) -> int:
    """Maintenance sweep: fence every expired lease and route its job by the
    recovery policy. One transaction per lease, `SKIP LOCKED` so it never waits
    on (or double-handles) a job a claim or heartbeat holds. Returns the number
    fenced. `on_cancel` is the plane half of a job a cancel request ends here
    (`request_cancel`'s), in the fencing transaction."""
    with db.transaction() as conn:
        due = conn.execute(
            "SELECT workspace_id, job_id FROM leases WHERE expires_at <= CURRENT_TIMESTAMP "
            "ORDER BY expires_at LIMIT %s",
            (batch_size,),
        ).fetchall()
    fenced = 0
    for row in due:
        store = JobStore(db, str(row["workspace_id"]))
        with db.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM jobs WHERE workspace_id = %s AND id = %s "
                "FOR UPDATE SKIP LOCKED",
                (row["workspace_id"], row["job_id"]),
            ).fetchone()
            if job is None:
                continue
            lease = conn.execute(
                "SELECT attempt_id FROM leases WHERE job_id = %s "
                "AND expires_at <= CURRENT_TIMESTAMP",
                (row["job_id"],),
            ).fetchone()
            if lease is None:  # renewed or finished since the scan
                continue
            state = store._expire_lease(conn, job, lease["attempt_id"])
            if state == "cancelled" and on_cancel:
                on_cancel(conn, str(row["workspace_id"]), job)
            fenced += 1
    return fenced
