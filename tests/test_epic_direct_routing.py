"""A direct epic story routes and merge-guards against its default branch."""

import types

import pytest

from atc import protocol
from atc.db import Rejected
from atc.flows import epic, epic_routing, implement
from atc.github.client import GitHubError
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.test_sweep import SCHEDULED, issue, jobs, run_sweep
from tests.world import SHA, World

pytestmark = requires_db
BRANCH = "epic/074-x"
DOCS = {
    "id": 8811,
    "full_name": "acme/docs",
    "private": True,
    "node_id": "R_docs",
    "default_branch": "main",
}
API = {
    "id": 8812,
    "full_name": "acme/api",
    "private": True,
    "node_id": "R_api",
    "default_branch": "main",
}
EPIC_BODY = "\n".join(
    [
        f"Integration branch: {BRANCH}",
        "Integration repositories: acme/api",
        "Direct repositories: acme/docs",
    ]
)


def _sub(repo, number, *, body="", state="open", labels=()):
    return {
        "id": 1000 + number,
        "number": number,
        "state": state,
        "body": body,
        "labels": [{"name": label} for label in labels],
        "repository_url": f"https://api.github.com/repos/{repo}",
    }


@pytest.fixture
def family(api):
    config = {
        **SCHEDULED,
        "agents": {
            "flows": {
                **SCHEDULED["agents"]["flows"],
                "pre_review": {"runtime": "codex", "model": "gpt-5.6-sol"},
            }
        },
    }
    world = World(api, config, extra_repos=(DOCS, API))
    parent = issue(1, "epic", body=EPIC_BODY)
    parent["repository_url"] = "https://api.github.com/repos/acme/control"
    docs = issue(5, "P1", body="A direct story")
    api_story = issue(6, "P1", body=f"Integration branch: {BRANCH}")
    api.fake.issues[("acme/control", 1)] = parent
    api.fake.issues[("acme/docs", 5)] = docs
    api.fake.issues[("acme/api", 6)] = api_story
    api.fake.parents[("acme/docs", 5)] = parent
    api.fake.parents[("acme/api", 6)] = parent
    api.fake.subs[("acme/control", 1)] = [
        _sub("acme/docs", 5),
        _sub("acme/api", 6, body=f"Integration branch: {BRANCH}"),
    ]
    return world, docs, api_story, parent


def _build(family, repo=DOCS, number=5, **kwargs):
    world = family[0]
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    return implement.build_job(
        world.api.app.state.services, project, repo["id"], number, "P1", **kwargs
    )


def test_a_direct_story_builds_with_the_default_base(family):
    packet = _build(family).packet
    assert packet["base"] is None
    assert packet["epic"] == "acme/control#1"
    assert packet["epic_direct"] is True
    assert packet["min_protocol"] >= protocol.EPIC_DIRECT == 31
    assert ("acme/docs", BRANCH) not in family[0].api.fake.branches


def test_an_integration_story_of_the_same_epic_keeps_its_branch_and_refusal(family):
    with pytest.raises(
        Rejected, match="integration branch unavailable in implementation repository"
    ):
        _build(family, API, 6)
    family[0].api.fake.branches.add(("acme/api", BRANCH))
    packet = _build(family, API, 6).packet
    assert packet["base"] == BRANCH
    assert "epic_direct" not in packet
    assert packet["min_protocol"] == protocol.DRAFT_FIRST


@pytest.mark.parametrize(
    "case,message",
    [
        ("mirror", "epic-base: direct story mirrors the integration branch"),
        ("both", "epic-base: repository is both direct and integration"),
        ("branch", "epic-base: direct repository has the integration branch"),
        ("base", "epic-base: requested base disagrees with parent"),
    ],
)
def test_direct_refusals(family, case, message):
    kwargs = {}
    if case == "mirror":
        family[1]["body"] = f"Integration branch: {BRANCH}"
    elif case == "both":
        family[3]["body"] = EPIC_BODY.replace(
            "Integration repositories: acme/api",
            "Integration repositories: acme/api, acme/docs",
        )
    elif case == "branch":
        family[0].api.fake.branches.add(("acme/docs", BRANCH))
    else:
        kwargs["base"] = "main"
    with pytest.raises(Rejected, match=message):
        _build(family, **kwargs)


def test_a_second_story_in_a_direct_repo_escalates_on_the_epic(family):
    world, _, _, parent = family
    second = issue(8, "P1", body="Another direct story")
    world.api.fake.issues[("acme/docs", 8)] = second
    world.api.fake.parents[("acme/docs", 8)] = parent
    world.api.fake.subs[("acme/control", 1)].append(_sub("acme/docs", 8))

    for number in (5, 8):
        with pytest.raises(
            epic.Escalate, match="direct repository has more than one story"
        ) as raised:
            _build(family, DOCS, number)
        assert raised.value.policy_id == "epic-direct-second-story"

    fake = world.api.fake
    for repo, number in (("acme/control", 1), ("acme/docs", 5), ("acme/docs", 8)):
        fake.add_card("acme", 1, repo, number)
    run_sweep(world)
    actions = [a for a in world.actions() if a["kind"] == "escalate"]
    assert len(actions) == 1
    assert actions[0]["number"] == 1
    assert actions[0]["payload"]["policy_id"] == "epic-direct-second-story"
    assert (
        "epic-base: direct repository has more than one story"
        in actions[0]["payload"]["reason"]
    )
    assert (
        "Combine that repository's direct work into one story"
        in actions[0]["payload"]["reason"]
    )
    comments = len(fake.comments.get(("acme/control", 1), []))
    assert any(label["name"] == "needs-human" for label in parent["labels"])
    run_sweep(world)
    assert len(fake.comments.get(("acme/control", 1), [])) == comments
    assert not jobs(world.api, "implement")


@pytest.mark.parametrize("kind", ["body", "native", "unreadable"])
def test_a_direct_story_blocking_a_sibling_is_refused(family, monkeypatch, kind):
    fake = family[0].api.fake
    sibling = fake.subs[("acme/control", 1)][1]
    if kind == "body":
        sibling["body"] += "\nBlocked-by: acme/docs#5"
    elif kind == "native":
        fake.dependencies[("acme/api", 6)] = [
            {
                "number": 5,
                "repository_url": "https://api.github.com/repos/acme/docs",
            }
        ]
    else:
        github = family[0].api.app.state.services.github
        request = github.request

        def fail(method, path, **kwargs):
            if path.endswith("/dependencies/blocked_by"):
                raise GitHubError(503, "unavailable")
            return request(method, path, **kwargs)

        monkeypatch.setattr(github, "request", fail)
    message = (
        "epic-base: sibling blockers unreadable"
        if kind == "unreadable"
        else "epic-base: direct story blocks a sibling in another repository"
    )
    with pytest.raises(Rejected, match=message):
        _build(family)


def test_sweep_refusal_for_cross_repo_blocker_stays_todo_and_escalates_once(family):
    world, _story, _api_story, parent = family
    fake = world.api.fake
    fake.subs[("acme/control", 1)][1]["body"] += "\nBlocked-by: acme/docs#5"
    fake.add_card("acme", 1, "acme/control", 1, status="Todo")
    fake.add_card("acme", 1, "acme/docs", 5, status="Todo")

    report = run_sweep(world)

    assert fake.card("acme", 1, "acme/docs", 5)["status"] == "Todo"
    assert jobs(world.api, "implement") == []
    trace = next(row for row in report["trace"] if row["ref"] == "acme/docs#5")
    refusal = "epic-base: direct story blocks a sibling in another repository"
    assert (trace["decision"], trace["reason"]) == ("refused", refusal)
    escalations = [
        action
        for action in world.actions()
        if action["kind"] == "escalate"
        and action["payload"]["policy_id"] == "implement-epic-base-refused"
    ]
    assert len(escalations) == 1
    assert escalations[0]["number"] == 5
    with world.api.db.transaction() as conn:
        console = conn.execute(
            "SELECT scope, status, evidence FROM escalations "
            "WHERE workspace_id = %s AND reason = %s",
            (world.workspace_id, "implement-epic-base-refused"),
        ).fetchall()
    assert len(console) == 1
    assert console[0]["scope"] == "issue:acme/docs#5"
    assert console[0]["status"] == "open"
    assert refusal in console[0]["evidence"]["reason"]
    comments = fake.comments[("acme/docs", 5)]
    assert len(comments) == 1
    assert refusal in comments[0]["body"]
    assert "Remove the cross-repository blocker" in comments[0]["body"]
    assert "integration epic with `Release order:`" in comments[0]["body"]
    assert {label["name"] for label in fake.issues[("acme/docs", 5)]["labels"]} >= {
        "needs-human"
    }

    run_sweep(world)

    assert len(fake.comments[("acme/docs", 5)]) == 1
    assert (
        len(
            [
                action
                for action in world.actions()
                if action["kind"] == "escalate"
                and action["payload"]["policy_id"] == "implement-epic-base-refused"
            ]
        )
        == 1
    )
    assert fake.card("acme", 1, "acme/docs", 5)["status"] == "Todo"
    assert {label["name"] for label in parent["labels"]} == {"epic", "autop"}


def _context(family):
    world = family[0]
    return types.SimpleNamespace(
        svc=world.api.app.state.services,
        action=types.SimpleNamespace(
            workspace_id=world.workspace_id, project_id=world.project
        ),
        token=world.api.app.state.services.apps["atc"].installation_token(8810).token,
    )


def _pr(base):
    return {
        "number": 21,
        "body": "Closes #5",
        "headRefName": "feat/issue-5",
        "headRefOid": SHA,
        "baseRefName": base,
    }


def test_the_merge_guard_requires_the_default_branch_for_a_direct_pr(family):
    fake, ctx = family[0].api.fake, _context(family)
    pull = fake.add_pull("acme/docs", 21, sha=SHA, ref="feat/issue-5", base="main")
    pull["body"] = "Closes #5"
    assert epic_routing.check_pr(ctx, "acme/docs", _pr("main")) == ""
    assert epic_routing.unchanged_pr(ctx, "acme/docs", _pr("main"))
    refusal = (
        "epic-base: child PR must target its repository's default branch "
        "(direct repository)"
    )
    assert epic_routing.check_pr(ctx, "acme/docs", _pr(BRANCH)) == refusal
    assert epic_routing.check_pr(ctx, "acme/docs", _pr("develop")) == refusal

    with family[0].api.db.transaction() as conn:
        conn.execute(
            "UPDATE github_repos SET default_branch = NULL WHERE id = %s",
            (DOCS["id"],),
        )
    fake.repo_default_branch["acme/docs"] = "develop"
    assert epic_routing.check_pr(ctx, "acme/docs", _pr("develop")) == ""
