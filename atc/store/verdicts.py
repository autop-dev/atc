"""Review-post bookkeeping under the lease: the fence around verdict posting.

`begin` is the mutation-boundary check for a runner-computed verdict (the
counterpart of `LeaseStore.publishing_scope` for per-job tokens). In one
transaction it confirms the reporting attempt owns the live lease at its epoch,
that the project is active and still owned, that the job's repo is in the
project and covered by the ATC and Reviewer installations, and it claims the
job's `review_posts` row. Only then may the plane post, and only once:

* no row → inserted `posting` for this attempt; post.
* `posted` / `withheld` / `failed` → already decided; never post again.
* `posting` by this attempt, or by an older attempt that went quiet more than
  `STALE_POSTING_SECONDS` ago → reconcile against GitHub (the job marker), then
  post only if nothing is there (D4: never a blind retry).
* `posting` by another attempt, recently → `in_flight`; do nothing.

A resent terminal report (lost response) is recognised first and answered from
the recorded state without touching GitHub.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Rejected
from atc.store import intake
from atc.store.jobs import _job
from atc.store.leases import OUTCOMES, LeaseStore
from atc.store.records import JobRecord

REVIEW_KINDS = frozenset({"pr_review", "pre_review", "review_arbitration"})
STALE_POSTING_SECONDS = 120


@dataclasses.dataclass(frozen=True)
class VerdictScope:
    job: JobRecord
    repo: str
    project_name: str
    project_config: dict[str, Any]
    org_login: str
    atc_installation_id: int
    reviewer_installation_id: int
    # none | posting | in_flight | posted | withheld | failed
    row_state: str
    reconcile: bool
    # The row's recorded detail (a ruling's kept rulings, spec 045 FR-010).
    row_detail: dict[str, Any] = dataclasses.field(default_factory=dict)


class VerdictStore(LeaseStore):
    def begin(
        self,
        job_id: str,
        attempt_id: str,
        epoch: int,
        runner_id: str,
        outcome: str,
        wants_post: Callable[[JobRecord], bool] = lambda _job: True,
    ) -> VerdictScope | None:
        """None for a replayed terminal report or a non-review job. When the
        report carries nothing to post (`wants_post` is false: an abandon, a
        failed computation) the row is neither created nor claimed — a later
        attempt of the same job must still be able to post."""
        ws = self.workspace_id
        with self.db.transaction() as conn:
            if (
                self._terminal_replay(
                    conn, job_id, attempt_id, epoch, runner_id, OUTCOMES[outcome]
                )
                is not None
            ):
                return None
            row = self._current(conn, job_id, attempt_id, epoch, runner_id)
            job = _job(row)
            if job.kind not in REVIEW_KINDS or job.repo_id is None:
                return None
            project = conn.execute(
                """
                SELECT p.status, p.control_repo_id, p.account_id, p.config, p.slug,
                       o.role, a.login AS org_login
                FROM projects p JOIN workspace_orgs o
                  ON o.workspace_id = p.workspace_id AND o.account_id = p.account_id
                JOIN github_accounts a ON a.id = p.account_id
                WHERE p.workspace_id = %s AND p.id = %s
                """,
                (ws, job.project_id),
            ).fetchone()
            if project is None or project["status"] != "active":
                raise Rejected("the project is paused; no verdict is posted")
            if project["role"] != "admin":
                raise Rejected("organisation ownership is not verified")
            listed = conn.execute(
                "SELECT 1 FROM project_repos WHERE workspace_id = %s "
                "AND project_id = %s AND repo_id = %s",
                (ws, job.project_id, job.repo_id),
            ).fetchone()
            if listed is None and int(project["control_repo_id"]) != job.repo_id:
                raise Rejected("the job's repository is not part of its project")
            atc = intake.live_installation(conn, "atc", int(project["account_id"]))
            reviewer = intake.covering_installation(conn, "reviewer", job.repo_id)
            if atc is None or atc.status != "active" or reviewer is None:
                raise Rejected(
                    "Autop ATC and Autop Reviewer must cover this repository"
                )
            repo = conn.execute(
                "SELECT full_name FROM github_repos WHERE id = %s", (job.repo_id,)
            ).fetchone()["full_name"]
            existing = conn.execute(
                "SELECT state, attempt_id, detail, updated_at < CURRENT_TIMESTAMP - "
                "(%s * INTERVAL '1 second') AS stale FROM review_posts "
                "WHERE workspace_id = %s AND job_id = %s FOR UPDATE",
                (STALE_POSTING_SECONDS, ws, job_id),
            ).fetchone()
            reconcile = False
            if not wants_post(job):
                state = existing["state"] if existing is not None else "none"
            elif existing is None:
                pr = job.packet.get("pr") or {}
                conn.execute(
                    "INSERT INTO review_posts (workspace_id, job_id, kind, repo_id, "
                    "pr_number, head_sha, attempt_id, epoch) VALUES "
                    "(%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        ws,
                        job_id,
                        job.kind,
                        job.repo_id,
                        int(pr.get("number") or 0),
                        str(pr.get("head_sha") or ""),
                        attempt_id,
                        epoch,
                    ),
                )
                state = "posting"
            elif existing["state"] != "posting":
                state = existing["state"]
            elif str(existing["attempt_id"]) == str(attempt_id) or existing["stale"]:
                # A crash between a post and its record: look before posting.
                conn.execute(
                    "UPDATE review_posts SET attempt_id = %s, epoch = %s, "
                    "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                    "AND job_id = %s",
                    (attempt_id, epoch, ws, job_id),
                )
                state, reconcile = "posting", True
            else:
                state = "in_flight"
        return VerdictScope(
            job=job,
            repo=repo,
            project_name=str(project["slug"]),
            project_config=dict(project["config"] or {}),
            org_login=str(project["org_login"]),
            atc_installation_id=int(atc.installation_id),
            reviewer_installation_id=int(reviewer),
            row_state=state,
            reconcile=reconcile,
            row_detail=dict(existing["detail"] or {}) if existing is not None else {},
        )

    def stage(self, job_id: str, attempt_id: str, detail: Mapping[str, Any]) -> bool:
        """Keep `detail` on the row this attempt claimed, before its post:
        a reconcile or a replay answers with it (spec 045 FR-010)."""
        with self.db.transaction() as conn:
            return (
                conn.execute(
                    "UPDATE review_posts SET detail = %s, "
                    "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                    "AND job_id = %s AND attempt_id = %s AND state = 'posting'",
                    (Jsonb(dict(detail)), self.workspace_id, job_id, attempt_id),
                ).rowcount
                == 1
            )

    def record(
        self,
        job_id: str,
        attempt_id: str,
        *,
        state: str,
        verdict: str | None = None,
        github_ids: Sequence[Any] = (),
        detail: Mapping[str, Any] | None = None,
        policy_hold: bool = False,
    ) -> None:
        """Settle the row this attempt claimed (never another attempt's)."""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE review_posts SET state = %s, verdict = %s, github_ids = %s, "
                "detail = %s, policy_hold = %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND job_id = %s AND attempt_id = %s "
                "AND state = 'posting'",
                (
                    state,
                    verdict,
                    Jsonb(list(github_ids)),
                    Jsonb(dict(detail or {})),
                    policy_hold,
                    self.workspace_id,
                    job_id,
                    attempt_id,
                ),
            )

    def posts_for_pr(self, repo_id: int, pr_number: int) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM review_posts WHERE workspace_id = %s AND repo_id = %s "
                    "AND pr_number = %s ORDER BY created_at",
                    (self.workspace_id, repo_id, pr_number),
                ).fetchall()
            ]
