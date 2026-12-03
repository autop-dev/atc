"""The runner-protocol test world, shared by the runner test modules.

alice owns `acme` with a project over acme/api + acme/control; bob is a
second tenant with his own org and project. The `runner_world` fixture
(conftest) builds alice's side; `_tenant` adds bob when a test needs him. A
plain module, not `test_*`, so nothing here is collected twice.
"""

from __future__ import annotations

from atc.protocol import PROTOCOL_MAX
from tests.harness import RunnerClient

ACME = {"id": 820, "login": "acme", "type": "Organization"}
API_REPO = {"id": 8201, "full_name": "acme/api", "private": True}
CTL_REPO = {"id": 8202, "full_name": "acme/control", "private": True}
BOBCO = {"id": 830, "login": "bobco", "type": "Organization"}
BOB_REPO = {"id": 8301, "full_name": "bobco/app", "private": True}


def _tenant(api, login, user_id, org, repos, board):
    api.fake.add_user(login, user_id)
    api.fake.set_role(org["login"], login, "admin")
    api.fake.add_board(org["login"], 1, board)
    base = 9000 + user_id * 10
    api.install_all(base, org, repos)
    who = api.sign_in(login)
    body = {
        "name": "P",
        "slug": "p",
        "org_id": org["id"],
        "board_number": 1,
        "control_repo_id": repos[-1]["id"],
        "repo_ids": [repos[0]["id"]],
    }
    r = who.post(who.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    return who, r.json()["id"]


def _runner(api, who, name="mini", **policy):
    r = who.post(who.ws("/runners"), json={"name": name, **policy})
    assert r.status_code == 201, r.text
    body = r.json()
    return body, RunnerClient(api, body["enrollment_token"])


def _enrolled(
    api,
    who,
    name="mini",
    repos=("acme/api", "acme/control"),
    *,
    protocol_max: int = PROTOCOL_MAX,
    **policy,
):
    """Create and register a runner at the plane's protocol (the harness
    default; the floor is the ceiling since spec 027). Every project repo is
    reported cloned by default, so registration plans no prepare_repo job
    ahead of a test's own work; prepare tests pass the repos a runner lacks."""
    info, runner = _runner(api, who, name, **policy)
    r = runner.register(protocol_max=protocol_max, repos_ready=list(repos))
    assert r.status_code == 200, r.text
    return info, runner


def _noop(who, project, **extra):
    r = who.post(who.ws(f"/projects/{project}/jobs"), json={"kind": "noop", **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _job_state(who, job_id):
    return who.get(who.ws(f"/jobs/{job_id}")).json()["state"]


def _expire(api, job_id):
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job_id,),
    )
