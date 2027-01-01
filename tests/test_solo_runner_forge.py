"""Runner operations through the database-backed Solo forge."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from atc.db import StoreUnavailable
from atc.github import issues, pulls
from atc.solo.client import ForgeUnsupported
from atc.store import IdentityStore
from atc.store.leases import expire_leases
from tests.runnerworld import API_REPO, _enrolled, _expire, _noop, _runner
from tests.solo_world import CONTROL, REPO
from tests.test_solo_loop import FINDING, _pre_review, _review
from tests.test_solo_loop import solo_world as solo_world
from tests.world import run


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
        ("label", {}, "unknown forge operation"),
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


CODER = "autop-coder[bot]"


@pytest.fixture
def implement_job(solo_world):
    world = solo_world
    task = world.create_task()
    world.settle_plane()
    job = world.claim("implement")
    branch = job["packet"]["branch"]
    return job, task, branch, world.push(branch, "Hello")


def _open(world, job, **args):
    defaults = {"title": "Greeting", "body": "Changes the greeting\n", "base": "main"}
    return world.runner.lease(job, "forge", op="open_pull", args=defaults | args)


def _comment(world, job, number, body="Runner reply"):
    return world.runner.lease(
        job, "forge", op="comment", args={"number": number, "body": body}
    )


def _write_audits(world):
    with world.db.transaction() as conn:
        return [
            row["detail"]
            for row in conn.execute(
                "SELECT detail FROM audit_log WHERE workspace_id = %s "
                "AND action = 'runner_forge_write' ORDER BY id",
                (world.project.workspace_id,),
            ).fetchall()
        ]


def test_implement_opens_a_draft_for_its_branch(solo_world, implement_job):
    world = solo_world
    job, _, branch, head = implement_job
    response = _open(world, job, labels=["autop", "feature"])
    assert response.status_code == 200, response.text
    number = response.json()["result"]["number"]
    change = world.pull(number)
    assert (change["state"], change["draft"], change["user"]["login"]) == (
        "open",
        True,
        CODER,
    )
    assert (change["head"]["ref"], change["head"]["sha"]) == (branch, head)
    assert change["base"]["ref"] == "main"
    assert pulls.labels_of(change) == {"autop", "feature"}
    (runner,) = world.who.get(world.who.ws("/runners")).json()
    assert _write_audits(world) == [
        {
            "runner_id": runner["id"],
            "job_id": job["job_id"],
            "attempt_id": job["attempt_id"],
            "epoch": job["epoch"],
            "repo": REPO,
            "op": "open_pull",
            "number": number,
        }
    ]


@pytest.mark.parametrize("concurrent", [False, True])
def test_second_open_is_409_with_the_number(solo_world, implement_job, concurrent):
    world = solo_world
    job, _, branch, _ = implement_job
    if concurrent:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: _open(world, job), range(2)))
        first, second = sorted(responses, key=lambda response: response.status_code)
    else:
        first, second = _open(world, job), _open(world, job)
    assert first.status_code == 200, first.text
    number = first.json()["result"]["number"]
    assert second.status_code == 409
    assert second.json() == {"number": number}
    matches = _read(world.runner, job, "pulls_by_head", branch=branch, state="all")
    assert [row["number"] for row in matches.json()["result"]] == [number]
    assert len(_write_audits(world)) == 1


def _finish_implement(world, job, number, head):
    world.report(
        job, {"run": run(pr=str(number), pushed=True), "pr": number, "head_sha": head}
    )
    world.settle_plane()


def test_comment_on_own_task_and_change_request(solo_world, implement_job):
    world = solo_world
    job, task, branch, head = implement_job
    change = world.open_draft(task, branch)
    token = world.services.apps["coder"].token
    written = []

    def check_comment(job, number):
        body = f"Reply from {job['kind']}"
        response = _comment(world, job, number, body)
        assert response.status_code == 200, response.text
        comment_id = response.json()["result"]["id"]
        stored = pulls.issue_comment(world.forge, token, REPO, comment_id)
        assert stored["issue_url"] == f"/repos/{REPO}/issues/{number}"
        assert (stored["body"], stored["user"]["login"]) == (body, CODER)
        written.append(comment_id)

    check_comment(job, task)
    check_comment(job, change)
    _finish_implement(world, job, change, head)
    pre_review = world.claim("pre_review")
    check_comment(pre_review, task)
    check_comment(pre_review, change)
    _pre_review(world, pre_review)
    _review(world, world.claim("pr_review"), findings=FINDING)
    check_comment(world.claim("address_review"), change)
    assert [(event["op"], event["id"]) for event in _write_audits(world)] == [
        ("comment", comment_id) for comment_id in written
    ]


def test_other_branch_and_foreign_number_are_refused(solo_world, implement_job):
    world = solo_world
    job, task, branch, _ = implement_job
    token = world.services.apps["coder"].token
    assert _open(world, job, branch="main").status_code == 422
    assert _open(world, job, base="main\0").status_code == 422
    assert _open(world, job, labels=["ghp_" + "x" * 30]).status_code == 422
    matches = _read(world.runner, job, "pulls_by_head", branch=branch, state="all")
    assert matches.json() == {"result": []}
    foreign_pull = world.open_draft(task, "main")
    closed = world.open_draft(task, branch)
    world.db.execute(
        "UPDATE forge_items SET state = 'closed' WHERE repo_id = %s AND number = %s",
        (world.repo_id, closed),
    )
    foreign_task = world.create_task()
    for _ in range(5):
        other_repo_item = issues.create_issue(
            world.forge, token, CONTROL, title="Control task", body="", labels=[]
        )["number"]
    for number in (foreign_pull, foreign_task, closed):
        assert _comment(world, job, number).status_code == 403
    for number in (other_repo_item, 999):
        missing = _comment(world, job, number)
        assert missing.status_code == 404
        assert missing.json() == {"detail": "not found"}
    for number in (foreign_pull, foreign_task, closed):
        assert pulls.issue_comments(world.forge, token, REPO, number) == []
    assert pulls.issue_comments(world.forge, token, CONTROL, other_repo_item) == []
    assert _write_audits(world) == []


def test_non_mutating_kind_and_stale_epoch_cannot_write(solo_world, implement_job):
    world = solo_world
    job, task, branch, head = implement_job
    stale = job | {"epoch": job["epoch"] + 1}
    for response in (_open(world, stale), _comment(world, stale, task)):
        assert response.status_code == 409
        assert response.json() == {"detail": "stale_lease", "reason": "superseded"}
    change = world.open_draft(task, branch)
    _finish_implement(world, job, change, head)
    _pre_review(world, world.claim("pre_review"))
    review = world.claim("pr_review")
    assert _open(world, review).status_code == 403
    assert _comment(world, review, change).status_code == 403
    token = world.services.apps["coder"].token
    for number in (task, change):
        assert "Runner reply" not in {
            row["body"]
            for row in pulls.issue_comments(world.forge, token, REPO, number)
        }
    assert _write_audits(world) == []


def _opened_events(world):
    with world.db.transaction() as conn:
        return conn.execute(
            "SELECT payload FROM forge_events WHERE repo_id = %s AND "
            "event = 'pull_request' AND action = 'opened' ORDER BY id",
            (world.repo_id,),
        ).fetchall()


def test_invalid_base_leaves_no_draft_and_allows_retry(solo_world, implement_job):
    world = solo_world
    job, _, branch, head = implement_job
    for base in ("mian", branch, head, "--all"):
        refused = _open(world, job, base=base, labels=["autop"])
        assert refused.status_code == 422, refused.text
    matches = _read(world.runner, job, "pulls_by_head", branch=branch, state="all")
    assert matches.status_code == 200, matches.text
    assert matches.json() == {"result": []}
    assert _opened_events(world) == _write_audits(world) == []

    opened = _open(world, job)
    assert opened.status_code == 200, opened.text
    number = opened.json()["result"]["number"]
    token = world.services.apps["coder"].token
    assert pulls.changed_files(world.forge, token, REPO, number) == ["greeting.txt"]


def test_opened_change_request_emits_the_opened_event(solo_world, implement_job):
    world = solo_world
    job, _, _, _ = implement_job
    opened = _open(world, job)
    assert opened.status_code == 200, opened.text
    number = opened.json()["result"]["number"]
    (event,) = _opened_events(world)
    payload = event["payload"]
    assert payload["pull_request"] == world.pull(number)
    assert payload["sender"] == {"login": CODER}
    assert payload["repository"]["full_name"] == REPO
    assert payload["number"] == number


def test_audit_failure_rolls_back_the_forge_write(
    solo_world, implement_job, monkeypatch
):
    world = solo_world
    job, _, branch, _ = implement_job
    audit = IdentityStore.audit

    def fail_audit(self, action, **kwargs):
        audit(self, action, **kwargs)
        raise StoreUnavailable("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(IdentityStore, "audit", fail_audit)
        assert _open(world, job, labels=["autop"]).status_code == 503
    matches = _read(world.runner, job, "pulls_by_head", branch=branch, state="all")
    assert matches.json() == {"result": []}
    assert _opened_events(world) == _write_audits(world) == []
    assert _open(world, job, labels=["autop"]).status_code == 200
