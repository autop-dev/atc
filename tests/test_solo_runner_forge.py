"""Runner reads through the database-backed Solo forge."""

from contextlib import closing

import pytest

from atc.github import issues, pulls
from atc.solo.client import ForgeUnsupported
from atc.store.leases import expire_leases
from tests.runnerworld import API_REPO, _enrolled, _expire, _noop, _runner
from tests.solo_world import CONTROL, REPO
from tests.test_solo_loop import solo_world as solo_world


@pytest.fixture
def forge_job(solo_world):
    world = solo_world
    _noop(world.who, world.project.id, repo_id=world.repo_id)
    return world.claim("noop")


def _read(runner, job, op, **args):
    return runner.lease(job, "forge", op=op, args=args)


@pytest.mark.parametrize("op", ["issue", "issue_comments", "pull", "pulls_by_head"])
def test_reads_return_the_package_fields(solo_world, forge_job, op):
    world = solo_world
    task = world.create_task()
    token = world.services.apps["coder"].token
    if op == "issue":
        args = {"number": task}
        expected = issues.issue(world.forge, token, REPO, task)
    elif op == "issue_comments":
        for body in ("First comment", "Second comment"):
            issues.comment(world.forge, token, REPO, task, body)
        args = {"number": task}
        expected = [
            {key: row[key] for key in ("id", "body", "user", "created_at")}
            for row in pulls.issue_comments(world.forge, token, REPO, task)
        ]
        assert [row["body"] for row in expected] == ["First comment", "Second comment"]
    else:
        branch = "greeting/topic"
        stored_head = world.push(branch, "First head")
        change = world.open_draft(task, branch)
        world.push(branch, "Moved head")
        found = world.pull(change)
        assert found["head"]["sha"] == stored_head
        if op == "pull":
            args = {"number": change}
            expected = found
        else:
            closed = world.open_draft(task, branch)
            world.db.execute(
                "UPDATE forge_items SET state = 'closed' WHERE repo_id = %s AND number = %s",
                (world.repo_id, closed),
            )
            world.open_draft(task, "main")
            args = {"branch": branch, "state": "open"}
            expected = [
                {
                    **{key: found[key] for key in ("number", "state", "draft")},
                    "head": {"ref": branch, "sha": stored_head},
                }
            ]
            all_result = _read(world.runner, forge_job, op, **(args | {"state": "all"}))
            assert all_result.status_code == 200, all_result.text
            assert all_result.json() == {
                "result": [
                    *expected,
                    {
                        "number": closed,
                        "state": "closed",
                        "draft": True,
                        "head": {
                            "ref": branch,
                            "sha": world.pull(closed)["head"]["sha"],
                        },
                    },
                ]
            }
    response = _read(world.runner, forge_job, op, **args)
    assert response.status_code == 200, response.text
    assert response.json() == {"result": expected}


@pytest.mark.parametrize("op", ["issue", "issue_comments", "pull"])
def test_unknown_number_is_404(solo_world, forge_job, op):
    response = _read(solo_world.runner, forge_job, op, number=9876)
    assert response.status_code == 404
    assert response.json() == {"detail": "not found"}


def test_stale_attempt_epoch_and_foreign_job_are_refused(
    solo_world, forge_job, monkeypatch
):
    world = solo_world
    task = world.create_task()

    def unexpected_read(*args, **kwargs):
        pytest.fail("forge read attempted without a live lease owned by the runner")

    monkeypatch.setattr(world.forge, "call", unexpected_read)
    args = {"op": "issue", "args": {"number": task}}
    stale = world.runner.lease(forge_job, "forge", **args, epoch=forge_job["epoch"] + 1)
    assert stale.status_code == 409
    assert stale.json() == {"detail": "stale_lease", "reason": "superseded"}

    _, other = _runner(world, world.who, name="other")
    with closing(other.http):
        registered = other.register(repos_ready=[REPO, CONTROL])
        assert registered.status_code == 200, registered.text
        refused = other.lease(forge_job, "forge", **args)
        assert refused.status_code == 404
        assert refused.json() == {"detail": "not found"}

    _expire(world, forge_job["job_id"])
    expired = world.runner.lease(forge_job, "forge", **args)
    assert expired.status_code == 409
    assert expired.json() == {"detail": "stale_lease", "reason": "expired"}
    assert expire_leases(world.db) == 1
    old_attempt = world.runner.lease(forge_job, "forge", **args)
    assert old_attempt.status_code == 409
    assert old_attempt.json() == {"detail": "stale_lease", "reason": "superseded"}


@pytest.mark.parametrize(
    ("op", "args", "detail"),
    [
        ("open_pull", {}, "unknown forge operation"),
        ("comment", {}, "unknown forge operation"),
        ("issue", {}, "invalid forge arguments"),
        ("issue", {"number": True}, "invalid forge arguments"),
        ("issue", {"number": "123"}, "invalid forge arguments"),
        ("pull", {"number": 0}, "invalid forge arguments"),
        ("pull", {"number": 2**31}, "invalid forge arguments"),
        ("issue_comments", {"number": 1, "repo": CONTROL}, "invalid forge arguments"),
        (
            "pulls_by_head",
            {"branch": "main", "state": "closed"},
            "invalid forge arguments",
        ),
        ("pulls_by_head", {"branch": "", "state": "open"}, "invalid forge arguments"),
        (
            "pulls_by_head",
            {"branch": "x\0y", "state": "all"},
            "invalid forge arguments",
        ),
        ("issue", "/private/path autop_runner_example", "invalid forge request"),
        (["/private/path autop_runner_example"], {}, "invalid forge request"),
    ],
)
def test_unknown_op_and_bad_args_are_422(solo_world, forge_job, op, args, detail):
    response = solo_world.runner.lease(forge_job, "forge", op=op, args=args)
    assert response.status_code == 422
    assert response.json() == {"detail": detail}


def test_route_is_404_in_cloud(runner_world):
    api, who, project = runner_world
    _, runner = _enrolled(api, who)
    with closing(runner.http):
        _noop(who, project, repo_id=API_REPO["id"])
        claimed = runner.claim()
        assert claimed.status_code == 200, claimed.text
        job = claimed.json()["job"]
        assert job is not None
        response = _read(runner, job, "issue", number=1)
        assert response.status_code == 404


def test_reads_are_scoped_to_the_job_repository(solo_world, forge_job):
    world = solo_world
    task = world.create_task()
    own_pull = world.open_draft(task, "main")
    token = world.services.apps["coder"].token
    foreign_issues = [
        issues.create_issue(
            world.forge, token, CONTROL, title="Foreign", body="", labels=[]
        )
        for _ in range(3)
    ]
    foreign_pull = pulls.create_pull(
        world.forge, token, CONTROL, title="Foreign", body="", head="main", base="main"
    )
    assert foreign_issues[0]["number"] == task
    issue = _read(world.runner, forge_job, "issue", number=task)
    assert issue.status_code == 200, issue.text
    assert issue.json()["result"]["title"] == "Greet the operator"
    for op in ("issue", "issue_comments"):
        assert (
            _read(
                world.runner, forge_job, op, number=foreign_issues[-1]["number"]
            ).status_code
            == 404
        )
    assert (
        _read(
            world.runner, forge_job, "pull", number=foreign_pull["number"]
        ).status_code
        == 404
    )
    matches = _read(
        world.runner, forge_job, "pulls_by_head", branch="main", state="all"
    )
    assert matches.status_code == 200, matches.text
    assert [item["number"] for item in matches.json()["result"]] == [own_pull]
    empty = _read(
        world.runner, forge_job, "pulls_by_head", branch="missing", state="all"
    )
    assert empty.status_code == 200, empty.text
    assert empty.json() == {"result": []}


def test_job_without_a_repository_is_refused(solo_world):
    world = solo_world
    _noop(world.who, world.project.id)
    claimed = world.runner.claim()
    assert claimed.status_code == 200, claimed.text
    job = claimed.json()["job"]
    assert job is not None and job["repo"] is None
    response = _read(world.runner, job, "issue", number=1)
    assert response.status_code == 403
    assert response.json() == {"detail": "forge repository scope refused"}


def test_unavailable_forge_is_503_without_sensitive_details(
    solo_world, forge_job, monkeypatch
):
    world = solo_world

    def unavailable(*args, **kwargs):
        raise ForgeUnsupported(f"{world.product_git} {world.runner.token}")

    monkeypatch.setattr(world.forge, "call", unavailable)
    response = _read(world.runner, forge_job, "issue", number=1)
    assert response.status_code == 503
    assert response.json() == {"detail": "local forge unavailable"}

    world.db.execute("DELETE FROM forge_repos WHERE repo_id = %s", (world.repo_id,))
    missing_repo = _read(world.runner, forge_job, "issue", number=1)
    assert missing_repo.status_code == 503
    assert missing_repo.json() == {"detail": "state store unavailable"}
