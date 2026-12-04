"""A merge waits for a head that contains its base branch's tip.

GitHub reports BEHIND only under an up-to-date branch protection; without
one, green checks from an older base read CLEAN (web#243 merged after
web#242 and left main red). The plane compares the base itself and has
GitHub merge the base into the head, as Autop Coder, before it merges."""

import pytest

from atc.flows import review_rounds, targetmerge
from atc.github import pulls
from atc.github.client import GitHubError
from atc.store import counters
from tests.conftest import requires_db
from tests.test_epic_routing import family, merge_context  # noqa: F401
from tests.test_targetmerge_orphans import approve, ctx, reasons, rollup  # noqa: F401
from tests.world import APP, SHA

pytestmark = requires_db
PR = 21


@pytest.fixture
def ready(family, ctx, monkeypatch):  # noqa: F811
    """PR 21 green and approved on SHA, the action's claim current."""
    world = family[0]
    rollup(world)
    approve(ctx, world)
    monkeypatch.setattr(targetmerge.outbox, "claim_current", lambda *a, **k: True)
    return world


def consider(context) -> str:
    return targetmerge.consider(context, APP["id"], "acme/app", PR)


def writes(world, what: str) -> list[dict]:
    return [w for w in world.api.fake.writes if w["what"] == what]


def test_an_up_to_date_head_merges(ready, ctx):  # noqa: F811
    assert consider(ctx) == "merged"
    assert not writes(ready, "update_branch")


def test_a_head_behind_its_base_is_updated_as_coder_not_merged(ready, ctx):  # noqa: F811
    ready.api.fake.behind[("acme/app", SHA)] = 2
    assert consider(ctx) == "wait:behind,branch-updated"
    assert not writes(ready, "merge")
    [update] = writes(ready, "update_branch")
    # Coder's push is the one whose `synchronize` re-reviews the new head.
    assert update["app"] == "coder"
    assert update["body"] == {"expected_head_sha": SHA}
    assert reasons(ready) == ["behind", "branch-updated"]
    with ready.api.db.transaction() as conn:
        evidence = counters.evidence(
            conn,
            ready.workspace_id,
            ready.project,
            review_rounds.base_update_key("acme/app", PR),
        )
    assert evidence == {"before": SHA, "base_ref": "main", "base_sha": "0" * 40}


def test_an_unknown_base_comparison_never_merges(ready, ctx, monkeypatch):  # noqa: F811
    def down(*_a, **_k):
        raise GitHubError(502, "GET compare")

    monkeypatch.setattr(pulls, "compare", down)
    assert consider(ctx) == "wait:base-freshness-unknown"
    assert not writes(ready, "merge") and not writes(ready, "update_branch")


def test_a_refused_update_waits_with_its_status(ready, ctx, monkeypatch):  # noqa: F811
    ready.api.fake.behind[("acme/app", SHA)] = 1

    def conflict(*_a, **_k):
        raise GitHubError(422, "PUT update-branch")

    monkeypatch.setattr(pulls, "update_branch", conflict)
    assert consider(ctx) == "wait:behind,branch-update-failed:422"
    assert not writes(ready, "merge")


def test_a_lost_claim_skips_the_update(ready, ctx, monkeypatch):  # noqa: F811
    ready.api.fake.behind[("acme/app", SHA)] = 1
    monkeypatch.setattr(targetmerge.outbox, "claim_current", lambda *a, **k: False)
    assert consider(ctx) == "wait:behind,branch-update-skipped:claim-lost"
    assert not writes(ready, "merge") and not writes(ready, "update_branch")


def test_without_coder_on_the_repo_the_update_is_skipped(ready, ctx):  # noqa: F811
    ready.api.fake.behind[("acme/app", SHA)] = 1
    ready.api.db.execute(
        "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
    )
    assert consider(ctx) == "wait:behind,branch-update-skipped:coder-not-installed"
    assert not writes(ready, "merge") and not writes(ready, "update_branch")


def test_native_arming_also_waits_for_a_fresh_head(ready, ctx):  # noqa: F811
    ctx.config = {
        "automerge": {"target": [{"base": "main", "arm_github_automerge": True}]}
    }
    ready.api.fake.pulls[("acme/app", PR)]["merge_state"] = "CLEAN"
    ready.api.fake.behind[("acme/app", SHA)] = 3
    assert consider(ctx) == "wait:behind,branch-updated"
    assert not writes(ready, "merge") and not writes(ready, "auto_merge")
    assert len(writes(ready, "update_branch")) == 1
