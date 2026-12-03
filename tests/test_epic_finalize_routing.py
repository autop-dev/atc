"""Historical main merges must not hide an epic's remaining release."""

import pytest

from atc.db import Rejected
from atc.flows import boardrules, epic
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.test_boardrules import epic_family
from tests.test_sweep import SCHEDULED, issue
from tests.world import APP, World


@pytest.mark.parametrize(
    "bases", [("main", "main"), ("main", "epic/blog"), ("epic/blog", "epic/blog")]
)
def test_declared_epic_requires_final_release_even_with_historical_main_merges(bases):
    family = epic_family(body="Integration branch: epic/blog")
    for child, base in zip(family[1:], bases, strict=True):
        child["prs"][0]["base"] = base
    assert boardrules.rule_finalize_epic(family) == [
        ("epic_finalize", "o/r", 9, "epic/blog", family[0]["card_id"])
    ]


def test_all_main_merges_without_branch_do_not_silently_close_epic():
    effects = boardrules.rule_finalize_epic(epic_family(branch="main"))
    assert effects and all(e[0] == "note" for e in effects)
    assert "no `Integration branch:`" in effects[0][1]


def test_open_direct_story_with_a_ready_pr_does_not_hold_the_finalize():
    family = epic_family(body="Integration branch: epic/blog\nDirect repositories: o/r")
    family[1].update(state="OPEN", status="Ready for Review")
    family[1]["prs"] = [
        {
            "number": 31,
            "state": "OPEN",
            "is_draft": False,
            "base": "main",
            "head": "feat/issue-1",
        }
    ]
    family[0]["subs_closed"] = 1
    assert boardrules.rule_finalize_epic(family) == [
        ("epic_release", "o/r", 9, "epic/blog", family[0]["card_id"])
    ]
    family[1]["prs"][0]["is_draft"] = True
    assert boardrules.rule_finalize_epic(family) == []
    family[1]["prs"] = []
    assert boardrules.rule_finalize_epic(family) == []


def test_a_direct_epic_is_not_a_single_repo_release():
    family = epic_family(
        body=(
            "Integration branch: epic/blog\n"
            "Integration repositories: o/r\n"
            "Direct repositories: o/docs"
        )
    )
    family[1].update(repo="o/docs", ref="o/docs#1")

    assert not boardrules.single_repo_release(family[0], family[1:], "epic/blog")


@requires_db
def test_the_builder_refuses_the_single_repo_path_for_direct_epics(api):
    world = World(api, SCHEDULED)
    api.fake.issues[("acme/app", 50)] = issue(
        50,
        "epic",
        body="Integration branch: epic/x\nDirect repositories: acme/app",
    )
    api.fake.branches.add(("acme/app", "epic/x"))
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    with pytest.raises(
        Rejected, match="epic with direct repositories — the sweep releases it"
    ):
        epic.build_epic_finalize_job(
            api.app.state.services, project, APP["id"], 50, branch="epic/x"
        )
