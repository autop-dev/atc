"""Audit fetch authorization uses the saved packet AND current tenancy."""

import pytest

from tests.conftest import requires_db
from tests.runnerworld import API_REPO, CTL_REPO, _enrolled, _expire
from tests.test_audit_job import _trigger

pytestmark = requires_db


def leased(world):
    api, alice, project = world
    _, runner = _enrolled(api, alice)
    assert _trigger(alice, project).status_code == 201
    packet = runner.claim().json()["job"]
    api.fake.minted.clear()
    return api, alice, project, runner, packet


def test_audit_fetch_tokens_are_fresh_read_only_and_single_repository(runner_world):
    api, _, _, runner, packet = leased(runner_world)
    tokens = []
    for repo in (API_REPO, CTL_REPO, API_REPO):
        result = runner.lease(packet, "token", audit_repo=repo["full_name"])
        assert result.status_code == 200, result.text
        tokens.append(result.json()["token"])
        mint = api.fake.minted[-1]
        assert mint["repository_ids"] == [repo["id"]]
        assert set(mint["permissions"].values()) == {"read"}
    assert len(set(tokens)) == 3


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "outside",
        "expired",
        "paused",
        "removed",
        "transferred",
        "ownership",
        "uninstalled",
        "old_protocol",
    ],
)
def test_audit_refuses_without_minting(runner_world, change):
    api, alice, project, runner, packet = leased(runner_world)
    extra = {"audit_repo": "acme/api"}
    if change == "missing":
        extra = {}
    elif change == "outside":
        extra = {"audit_repo": "bobco/app"}
    elif change == "expired":
        _expire(api, packet["job_id"])
    elif change == "paused":
        api.db.execute(
            "UPDATE projects SET status = 'paused' WHERE id = %s", (project,)
        )
    elif change == "removed":
        api.db.execute(
            "DELETE FROM project_repos WHERE project_id = %s AND repo_id = %s",
            (project, API_REPO["id"]),
        )
    elif change == "transferred":
        api.db.execute(
            "INSERT INTO github_accounts (id, login, type) VALUES (999999, 'other', 'Organization')"
        )
        api.db.execute(
            "UPDATE github_repos SET account_id = 999999 WHERE id = %s",
            (API_REPO["id"],),
        )
    elif change == "ownership":
        api.db.execute(
            "UPDATE workspace_orgs SET role = 'member' WHERE workspace_id = %s",
            (alice.workspace_id,),
        )
    elif change == "uninstalled":
        api.db.execute(
            "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
        )
    elif change == "old_protocol":
        api.db.execute(
            "UPDATE attempts SET protocol = 23 WHERE id = %s", (packet["attempt_id"],)
        )
    result = runner.lease(packet, "token", **extra)
    assert result.status_code in (409, 422), result.text
    assert api.fake.minted == []


def test_non_audit_cannot_select_a_repository(runner_world):
    from tests.test_runner_protocol import _leased

    api, alice, project = runner_world
    runner, packet = _leased(api, alice, project, repo_id=API_REPO["id"])
    api.fake.minted.clear()
    assert runner.lease(packet, "token", audit_repo="acme/control").status_code == 422
    assert api.fake.minted == []
