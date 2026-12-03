"""A tenant with one project, a runner and a board, for flow tests.

`World` signs `alice` in, installs the three Apps on `acme` covering
`acme/app` and `acme/control`, creates the project (with the given config)
and enrolls a runner with the given runtimes. Helpers create jobs through the
console API, claim them, report outcomes, and inspect the plane-actions
outbox and what the fake GitHub saw.
"""

from __future__ import annotations

from typing import Any

from atc import actions
from tests.harness import RunnerClient

ACME = {"id": 880, "login": "acme", "type": "Organization"}
APP = {"id": 8801, "full_name": "acme/app", "private": True, "node_id": "R_app"}
CONTROL = {"id": 8802, "full_name": "acme/control", "private": True}
SHA = "a" * 40
MOVED = "d" * 40
REVIEW_ON = {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}}


class World:
    def __init__(
        self,
        api,
        config: dict | None = None,
        *,
        runtimes: tuple[str, ...] = ("claude", "codex"),
        statuses: bool = True,
        base_installation: int = 8810,
        extra_repos: tuple[dict, ...] = (),
    ):
        self.api = api
        fake = api.fake
        fake.add_user("alice", 42)
        fake.set_role("acme", "alice", "admin")
        fake.add_board("acme", 1, "PVT_1")
        api.install_all(base_installation, ACME, [APP, CONTROL, *extra_repos])
        # The tests' commenting humans can push, so comment intake's live
        # write check admits them; a test of a refusal overrides the grant.
        for login in ("alice", "bob", "example-user"):
            fake.permissions.setdefault((APP["full_name"], login), "write")
        if statuses:
            # Autop ATC with Commit statuses: write (an operator grant, D45).
            # The link flow re-reads the live grant, so the fake GitHub grant
            # must agree with the previously seeded platform row.
            fake.installations[base_installation].permissions["statuses"] = "write"
            api.db.execute(
                "UPDATE app_installations SET permissions = "
                "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
            )
        self.who = api.sign_in("alice")
        body = {
            "name": "P",
            "slug": "p",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CONTROL["id"],
            "repo_ids": [APP["id"], *(r["id"] for r in extra_repos)],
            "config": REVIEW_ON if config is None else config,
        }
        r = self.who.post(self.who.ws("/projects"), json=body)
        assert r.status_code == 201, r.text
        self.project = r.json()["id"]
        info = self.who.post(self.who.ws("/runners"), json={"name": "mini"}).json()
        self.runner = RunnerClient(api, info["enrollment_token"])
        # Every project repo is reported cloned, so no prepare_repo job is
        # planned ahead of the work a test queues (protocol 3 and up).
        ready = [APP["full_name"], CONTROL["full_name"]]
        ready += [r["full_name"] for r in extra_repos]
        self.runner.register(repos_ready=ready, runtimes_ready=list(runtimes))

    @property
    def workspace_id(self) -> str:
        return self.who.workspace_id

    def create(self, kind: str, **body: Any):
        if kind == "ci_fix" and body.get("pr"):
            # A ci_fix answers a red head (C51 refuses one on a green or
            # running rollup): give the PR a failing check unless set.
            self.api.fake.rollups.setdefault(
                ("acme/app", int(body["pr"])),
                [
                    {
                        "__typename": "CheckRun",
                        "name": "ci",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                    }
                ],
            )
        r = self.who.post(
            self.who.ws(f"/projects/{self.project}/jobs"),
            json={"kind": kind, "repo_id": APP["id"], **body},
        )
        assert r.status_code == 201, r.text
        return r.json()

    def job(self, kind: str, **body: Any) -> dict[str, Any]:
        created = self.create(kind, **body)
        claimed = self.runner.claim().json()["job"]
        assert claimed and claimed["job_id"] == created["id"], claimed
        return claimed

    def report(self, job, outcome: dict, action: str = "complete", **extra):
        return self.runner.lease(job, action, outcome=outcome, **extra)

    def state(self, job_id: str) -> dict[str, Any]:
        with self.api.db.transaction() as conn:
            return dict(
                conn.execute(
                    "SELECT state, note FROM jobs WHERE id = %s", (job_id,)
                ).fetchone()
            )

    def actions(self, job_id: str | None = None) -> list[dict[str, Any]]:
        with self.api.db.transaction() as conn:
            if job_id is None:
                rows = conn.execute(
                    "SELECT * FROM plane_actions ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM plane_actions WHERE job_id = %s ORDER BY id",
                    (job_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def run_actions(self) -> int:
        return actions.run_due(self.api.app.state.services)

    def counter(self, key: str) -> int:
        with self.api.db.transaction() as conn:
            row = conn.execute(
                "SELECT attempts FROM retry_state WHERE scope = %s AND state_key = %s",
                (self.project, key),
            ).fetchone()
        return int(row["attempts"]) if row else 0

    def writes(self, what: str | None = None) -> list[dict[str, Any]]:
        return [w for w in self.api.fake.writes if what is None or w["what"] == what]

    def statuses(self, sha: str = SHA) -> list[dict[str, Any]]:
        return self.api.fake.statuses.get(("acme/app", sha), [])


def run(ok: bool = True, **over: Any) -> dict[str, Any]:
    """A runner's wire `RunOutcome` (`to_wire`)."""
    base = {
        "ok": ok,
        "result": "done" if ok else "it broke",
        "subtype": "" if ok else "error_during_execution",
        "turns": 3,
        "pushed": False,
        "pr": "",
        "headline": "The agent reported error_during_execution.",
        "exhausted": False,
        "unresolved_review_threads": [],
    }
    return base | over
