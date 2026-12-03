"""Read-repository tokens are authorized by the frozen job packet."""

import json

import pytest
from psycopg.types.json import Jsonb

from atc.api.runner_v1 import READ_ONLY_PERMISSIONS
from atc.protocol import READ_REPOS
from tests.conftest import requires_db
from tests.runnerworld import API_REPO, CTL_REPO, _expire
from tests.test_runner_protocol import _leased

pytestmark = requires_db


def leased(world, *, read_repos=None):
    api, alice, project = world
    runner, packet = _leased(api, alice, project, repo_id=CTL_REPO["id"])
    if read_repos is None:
        read_repos = [{"repo": API_REPO["full_name"], "id": API_REPO["id"]}]
    if read_repos:
        api.db.execute(
            "UPDATE jobs SET packet = packet || %s WHERE id = %s",
            (Jsonb({"read_repos": read_repos}), packet["job_id"]),
        )
    api.fake.minted.clear()
    return api, alice, project, runner, packet


def test_read_token_is_fresh_read_only_single_repo_and_audited(runner_world):
    api, _, _, runner, packet = leased(runner_world)

    first = runner.lease(packet, "token", read_repo=API_REPO["full_name"].upper())
    second = runner.lease(packet, "token", read_repo=API_REPO["full_name"])

    assert first.status_code == 200, first.text
    assert first.json()["repo"] == API_REPO["full_name"]
    assert first.json()["permissions"] == READ_ONLY_PERMISSIONS
    assert first.json()["token"] != second.json()["token"]
    assert (
        api.fake.minted
        == [
            {
                "installation_id": api.fake.minted[0]["installation_id"],
                "repository_ids": [API_REPO["id"]],
                "permissions": READ_ONLY_PERMISSIONS,
            }
        ]
        * 2
    )
    with api.db.transaction() as conn:
        audits = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'publishing_token' ORDER BY id"
        ).fetchall()
    assert len(audits) == 2
    audit_text = json.dumps([row["detail"] for row in audits])
    assert first.json()["token"] not in audit_text
    assert second.json()["token"] not in audit_text
    for row in audits:
        detail = row["detail"]
        assert detail["job_id"] == packet["job_id"]
        assert detail["repo"] == API_REPO["full_name"]
        assert detail["read_repo"] is True
        assert detail["permissions"] == READ_ONLY_PERMISSIONS


@pytest.mark.parametrize(
    ("request_repo", "stored_repos", "extra"),
    [
        (CTL_REPO["full_name"], None, {}),
        ("acme/other", None, {}),
        ("bobco/app", None, {}),
        (
            API_REPO["full_name"],
            [],
            {"read_repos": [{"repo": API_REPO["full_name"], "id": API_REPO["id"]}]},
        ),
    ],
    ids=["undeclared-project", "non-project", "cross-org", "body-only"],
)
def test_undeclared_read_repo_is_refused_without_minting(
    runner_world, request_repo, stored_repos, extra
):
    api, _, _, runner, packet = leased(runner_world, read_repos=stored_repos)

    result = runner.lease(packet, "token", read_repo=request_repo, **extra)

    assert result.status_code == 422, result.text
    assert api.fake.minted == []


@pytest.mark.parametrize(
    "change",
    [
        "expired",
        "superseded",
        "stale_epoch",
        "paused",
        "ownership",
        "removed",
        "uninstalled",
        "transferred",
        "binding",
        "old_protocol",
    ],
)
def test_current_authorization_refusals_apply_to_read_repo(runner_world, change):
    api, alice, project, runner, packet = leased(runner_world)
    request_packet = packet
    if change == "expired":
        _expire(api, packet["job_id"])
    elif change == "superseded":
        api.db.execute(
            "UPDATE attempts SET state = 'lost' WHERE id = %s",
            (packet["attempt_id"],),
        )
    elif change == "stale_epoch":
        request_packet = {**packet, "epoch": packet["epoch"] + 1}
    elif change == "paused":
        api.db.execute(
            "UPDATE projects SET status = 'paused' WHERE id = %s", (project,)
        )
    elif change == "ownership":
        api.db.execute(
            "UPDATE workspace_orgs SET role = 'member' WHERE workspace_id = %s",
            (alice.workspace_id,),
        )
    elif change == "removed":
        api.db.execute(
            "DELETE FROM project_repos WHERE project_id = %s AND repo_id = %s",
            (project, API_REPO["id"]),
        )
    elif change == "uninstalled":
        api.db.execute(
            "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
        )
    elif change == "transferred":
        api.db.execute(
            "INSERT INTO github_accounts (id, login, type) "
            "VALUES (999999, 'other', 'Organization')"
        )
        api.db.execute(
            "UPDATE github_repos SET account_id = 999999 WHERE id = %s",
            (API_REPO["id"],),
        )
    elif change == "binding":
        api.db.execute(
            "UPDATE jobs SET packet = jsonb_set(packet, '{read_repos,0,id}', %s) "
            "WHERE id = %s",
            (Jsonb(CTL_REPO["id"]), packet["job_id"]),
        )
    elif change == "old_protocol":
        api.db.execute(
            "UPDATE attempts SET protocol = %s WHERE id = %s",
            (READ_REPOS - 1, packet["attempt_id"]),
        )

    result = runner.lease(request_packet, "token", read_repo=API_REPO["full_name"])

    assert result.status_code in (409, 422), result.text
    assert api.fake.minted == []
