"""`push` intake (C32): Autop Coder heads on `feat/issue-N` enter the
ownership ledger, so a run whose lease was lost after it pushed does not
leave the next run reading Autop's own commits as foreign (atc#30)."""

from __future__ import annotations

import pytest

from atc.flows import implement
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.world import ACME, APP, World

pytestmark = requires_db

REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
CODER = {"login": "autop-coder[bot]", "type": "Bot"}
HEAD = "e" * 40


def push(api, ref="refs/heads/feat/issue-7", after=HEAD, sender=CODER, **extra):
    payload = {"repository": REPO, "sender": sender, "ref": ref, "after": after}
    r = api.webhook("atc", "push", {**payload, "deleted": False, **extra})
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


def recorded(api, workspace_id=None):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT workspace_id::text AS ws, branch, head_sha "
            "FROM pushed_branch_heads ORDER BY pushed_at"
        ).fetchall()
    return [
        (r["branch"], r["head_sha"])
        for r in rows
        if workspace_id is None or r["ws"] == workspace_id
    ]


def owned(api, world, number=7):
    svc = api.app.state.services
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    state = implement.recovery_state(
        svc,
        project,
        APP["id"],
        f"implement:{APP['id']}#{number}",
        f"feat/issue-{number}",
    )
    return state["owned_branch_heads"]


@pytest.fixture
def world(api):
    world = World(api)
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    world.job("implement", issue=7, priority="P1")
    return world


def test_a_coder_push_becomes_an_owned_head_of_the_next_run(world, api):
    assert owned(api, world) == []
    push(api)
    push(api, after="f" * 40)
    assert recorded(api) == [("feat/issue-7", HEAD), ("feat/issue-7", "f" * 40)]
    # Newest first: the branch's current head leads.
    assert owned(api, world) == ["f" * 40, HEAD]


def test_a_redelivered_or_repeated_push_records_the_head_once(world, api):
    payload = {"repository": REPO, "sender": CODER, "ref": "refs/heads/feat/issue-7"}
    payload |= {"after": HEAD, "deleted": False}
    for _ in range(2):
        api.webhook("atc", "push", payload, delivery="same")
    push(api)
    assert recorded(api) == [("feat/issue-7", HEAD)]


@pytest.mark.parametrize(
    "over",
    [
        {"sender": {"login": "bob", "type": "User"}},
        {"sender": {"login": "autop-reviewer[bot]", "type": "Bot"}},
        {"ref": "refs/heads/main"},
        {"ref": "refs/heads/feat/issue-7-wip"},
        {"ref": "refs/tags/feat/issue-7"},
        {"after": "0" * 40, "deleted": True},
        {"after": "not-a-sha"},
    ],
)
def test_only_live_coder_heads_on_issue_branches_are_recorded(world, api, over):
    push(api, **over)
    assert recorded(api) == []
    assert owned(api, world) == []


def test_a_push_for_an_issue_the_project_never_ran_is_not_recorded(world, api):
    push(api, ref="refs/heads/feat/issue-8")
    assert recorded(api) == []
    assert owned(api, world, 8) == []


def test_another_tenant_owning_the_org_learns_nothing_without_its_own_job(world, api):
    api.fake.add_user("carol", 43)
    api.fake.set_role("acme", "carol", "admin")
    carol = api.sign_in("carol")
    carol.post(carol.ws(f"/orgs/{ACME['id']}/verify"))
    body = {
        "name": "C",
        "slug": "c",
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": 8802,
        "repo_ids": [APP["id"]],
        "config": {},
    }
    r = carol.post(carol.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    push(api)
    assert recorded(api, world.workspace_id) == [("feat/issue-7", HEAD)]
    assert recorded(api, carol.workspace_id) == []


def test_retention_prunes_old_pushed_heads(world, api):
    from atc.store import retention

    push(api)
    api.db.execute(
        "UPDATE pushed_branch_heads SET pushed_at = "
        "CURRENT_TIMESTAMP - INTERVAL '100 days'"
    )
    assert retention.prune(api.db, event_days=90)["pushed_branch_heads"] == 1
    assert recorded(api) == []


def test_a_requeued_implement_carries_the_heads_its_lost_attempt_pushed(world, api):
    """Control C49 (runner#36): the requeue after a lost lease kept the
    packet built before the attempt pushed, so the retry read the attempt's
    own commits as foreign. Reconcile now merges the recorded pushes in."""
    from atc.flows import reconcile
    from atc.store.leases import expire_leases

    push(api)
    with api.db.transaction() as conn:
        (job_id,) = (
            conn.execute("SELECT id FROM jobs WHERE kind = 'implement'")
            .fetchone()
            .values()
        )
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job_id,),
    )
    api.fake.pull_list["acme/app"] = []
    assert expire_leases(api.db) == 1
    assert reconcile.resolve(api.app.state.services) == 1
    claimed = world.runner.claim().json()["job"]
    assert str(claimed["job_id"]) == str(job_id)
    assert claimed["packet"]["owned_branch_heads"][0] == HEAD
