"""A replacement direct PR remains the active release member (spec 074)."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from atc.flows import epic_release
from tests.conftest import requires_db
from tests.test_boardrules import card, pr
from tests.test_epic_release import BRANCH, _direct_epic, _merged, _table
from tests.test_sweep import run_sweep
from tests.world import SHA


@pytest.mark.parametrize("open_first", [False, True])
@pytest.mark.parametrize("snapshot", ["complete", "incomplete", "missing", "absent"])
def test_active_direct_pr_takes_precedence_over_a_historical_merge(
    monkeypatch, open_first, snapshot
):
    parent = card(repo="acme/control", number=1)
    pulls = [
        pr(repo="acme/docs", number=7, state="MERGED"),
        pr(repo="acme/docs", number=8, state="OPEN"),
    ]
    if open_first:
        pulls.reverse()
    story = card(repo="acme/docs", number=5, parent=parent["ref"], prs=pulls)
    row = {"number": 8, "headRefOid": SHA, "baseRefName": "main"}
    rows = {"acme/docs": [row]}
    if snapshot == "missing":
        rows["acme/docs"] = []
    elif snapshot == "absent":
        rows = {}
    github = Mock()
    sweep = SimpleNamespace(
        cards={parent["ref"]: parent, story["ref"]: story},
        rows=rows,
        pr_list_complete=snapshot != "incomplete",
        svc=SimpleNamespace(github=github),
        token="test-token",
    )
    monkeypatch.setattr(epic_release, "_default_branch", lambda *args: "main")

    state = epic_release._direct_state(sweep, parent, "acme/docs", 8811)

    assert state == (
        {"direct": True, "state": "open", "pr": 8, "head": SHA, "base": "main"}
        if snapshot == "complete"
        else {}
    )
    github.request.assert_not_called()


@requires_db
def test_reopened_direct_story_keeps_epic_open_until_replacement_merges(api):
    world = _direct_epic(api, stories_closed=True)
    fake = api.fake
    fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(fake, "acme/app", 34)
    _merged(fake, "acme/docs", 7)
    fake.issues[("acme/docs", 5)]["state"] = "open"
    fake.card("acme", 1, "acme/docs", 5)["status"] = "Ready for Review"
    replacement = fake.add_pull("acme/docs", 8, sha=SHA, ref="feat/issue-5-retry")
    replacement["closes"] = [5]

    report = run_sweep(world)

    assert report["epic_releases"] == [
        {
            "epic": "acme/control#1",
            "branch": BRANCH,
            "released": ["acme/app"],
            "pending": ["acme/docs"],
        }
    ]
    assert fake.issues[("acme/control", 1)]["state"] == "open"
    assert fake.card("acme", 1, "acme/control", 1)["status"] != "Done"
    assert "acme/docs#8 open" in _table(fake, "acme/control", 1)
    assert "acme/docs#8 open" in _table(fake, "acme/docs", 8)

    _merged(fake, "acme/docs", 8)
    run_sweep(world)

    assert fake.issues[("acme/control", 1)]["state"] == "closed"
    assert fake.card("acme", 1, "acme/control", 1)["status"] == "Done"
