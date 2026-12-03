"""The mutation guard re-reads parent policy after the initial evaluation."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from atc import store
from atc.flows import epic_routing
from tests.world import SHA


@pytest.mark.parametrize(
    "changed_body",
    [
        "Integration branch: epic/changed",
        "Integration branch: epic/x\nDirect repositories: acme/app",
    ],
)
def test_unchanged_pr_refuses_a_parent_policy_change(monkeypatch, changed_body):
    parent = {"ref": "acme/control#1", "body": "Integration branch: epic/x"}
    lookup = Mock(side_effect=[parent, {**parent, "body": changed_body}])
    monkeypatch.setattr(epic_routing, "root_parent", lookup)
    monkeypatch.setattr(epic_routing, "project_repos", lambda *_: {"acme/app"})
    monkeypatch.setattr(epic_routing, "_default_branch", lambda *_: "main")
    monkeypatch.setattr(store, "WorkspaceStore", Mock())
    github = Mock()
    github.request.return_value.json.return_value = {
        "state": "open",
        "draft": False,
        "head": {"sha": SHA, "ref": "feat/issue-7"},
        "base": {"ref": "epic/x"},
        "body": "Closes #7",
    }
    ctx = SimpleNamespace(
        svc=SimpleNamespace(github=github, database=Mock()),
        action=SimpleNamespace(workspace_id="workspace", project_id="project"),
        token="test-token",
    )
    pr = {
        "number": 21,
        "headRefOid": SHA,
        "headRefName": "feat/issue-7",
        "baseRefName": "epic/x",
        "body": "Closes #7",
    }

    assert epic_routing.check_pr(ctx, "acme/app", pr) == ""
    assert not epic_routing.direct_story(ctx, "acme/app", pr)
    assert lookup.call_count == 1
    assert not epic_routing.unchanged_pr(ctx, "acme/app", pr)
    assert lookup.call_count == 2
