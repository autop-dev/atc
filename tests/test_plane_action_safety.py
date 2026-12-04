"""Security backstops at the plane-action execution boundary."""

import pytest

from atc import actions
from atc.github.client import GitHubRefused
from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.world import APP, World

pytestmark = requires_db


def _action(world: World, *, repo_id: int | None) -> outbox.Action:
    return outbox.Action(
        id=1,
        workspace_id=world.workspace_id,
        project_id=world.project,
        job_id=None,
        kind="label",
        repo_id=repo_id,
        number=0,
        payload={},
        attempts=1,
        result={},
        reconcile=False,
    )


def test_status_action_with_non_oid_sha_is_skipped_without_request(api):
    world = World(api)
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            "unsafe-status",
            [
                outbox.Planned(
                    "status",
                    "unsafe-status",
                    APP["id"],
                    0,
                    {
                        "kind": "implement",
                        "state": "success",
                        "description": "done",
                        "sha": "refs/heads/main",
                        "hold_issue": 7,
                    },
                )
            ],
        )
    before = list(api.fake.requests)
    minted = list(api.fake.minted)
    (action,) = outbox.claim_due(api.db)
    assert actions.execute(api.app.state.services, action) == "skipped"
    assert api.fake.requests == before
    assert api.fake.minted == minted
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT last_error FROM plane_actions WHERE id = %s", (action.id,)
        ).fetchone()
    assert row["last_error"] == "status sha is not a commit id"


def test_repo_bound_action_token_names_only_its_repo(api):
    world = World(api)
    app = api.app.state.services.apps["atc"]
    app.forget(8810)
    before = len(api.fake.minted)
    assert actions._Context(
        api.app.state.services, _action(world, repo_id=APP["id"])
    ).token
    assert api.fake.minted[before:] == [
        {"installation_id": 8810, "repository_ids": [APP["id"]]}
    ]


def test_unbound_action_keeps_installation_token(api):
    world = World(api)
    app = api.app.state.services.apps["atc"]
    app.forget(8810)
    before = len(api.fake.minted)
    assert actions._Context(api.app.state.services, _action(world, repo_id=None)).token
    assert api.fake.minted[before:] == [{"installation_id": 8810}]


def test_cross_repository_token_uses_org_repository_identity(api):
    from tests.world import CONTROL

    world = World(api)
    ctx = actions._Context(api.app.state.services, _action(world, repo_id=APP["id"]))
    api.app.state.services.apps["atc"].forget(8810)
    before = len(api.fake.minted)
    assert ctx.token_for_repo("ACME/CONTROL")
    assert api.fake.minted[before:] == [
        {"installation_id": 8810, "repository_ids": [CONTROL["id"]]}
    ]
    with pytest.raises(GitHubRefused):
        ctx.token_for_repo("other/control")
    assert len(api.fake.minted) == before + 1
