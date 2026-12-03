"""A missing or unreadable waiter must not prevent other work from resuming."""

import pytest

from atc.flows import autop_blocker, followups, sweep
from atc.github.client import GitHubError
from atc.store import WorkspaceStore, counters
from tests.conftest import requires_db
from tests.test_autop_blocker import (
    BLOCKER,
    BLOCKER_ISSUE,
    _bind,
    _claim,
    _close,
    _fetch,
    _rebuilt,
    outbox_held,  # noqa: F401 (autouse: the filing action stays pending)
)
from tests.world import World, run

pytestmark = requires_db


@pytest.mark.parametrize("status", [404, 403, 503])
@pytest.mark.parametrize("trigger", ["webhook", "sweep"])
def test_target_read_error_does_not_stop_other_waiters(
    api, monkeypatch, status, trigger
):
    world = World(api)
    for number in (12, 13):
        _recorded, claimed = _claim(world, "implement", target=f"acme/app#{number}")
        world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    api.fake.issues[("acme/app", BLOCKER_ISSUE)] = {
        "number": BLOCKER_ISSUE,
        "state": "closed",
        "body": "",
        "labels": [{"name": "autop-blocker"}],
    }
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )
    svc = api.app.state.services
    request = svc.github.request

    def unreadable(method, path, **kwargs):
        if method == "GET" and path == "/repos/acme/app/issues/12":
            raise GitHubError(status, "GET target issue")
        return request(method, path, **kwargs)

    monkeypatch.setattr(svc.github, "request", unreadable)
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    if trigger == "webhook":
        assert _close(api, value) == "applied"
        (card,) = [item for item in world.actions() if item["kind"] == "card"]
        assert card["payload"]["to"] == "Done"
    else:
        report = sweep.run(svc, project)
        assert report["state"] == "succeeded"
        assert "resumed 1 Autop-blocker target(s)" in report["notes"]

    queued = _fetch(
        api, "SELECT target FROM jobs WHERE state = 'queued' AND kind = 'implement'"
    )
    assert [row["target"] for row in queued] == ["acme/app#13"]
    park_key = autop_blocker.key("acme/app", 12, "implement")
    reverse_key = autop_blocker.reverse_key("acme/app", value)
    with api.db.transaction() as conn:
        parked = counters.evidence(conn, world.workspace_id, world.project, park_key)
        reverse = counters.evidence(
            conn, world.workspace_id, world.project, reverse_key
        )
    assert parked["job_id"]
    assert reverse == {"targets": [park_key], "issues": {park_key: BLOCKER_ISSUE}}
    monkeypatch.setattr(svc.github, "request", request)
    report = sweep.run(svc, project)
    assert report["state"] == "succeeded"
    assert "resumed 1 Autop-blocker target(s)" in report["notes"]
    with api.db.transaction() as conn:
        assert not counters.evidence(conn, world.workspace_id, world.project, park_key)
        assert not counters.evidence(
            conn, world.workspace_id, world.project, reverse_key
        )
    assert sweep.run(svc, project)["state"] == "succeeded"
    queued = _fetch(
        api,
        "SELECT kind, target FROM jobs WHERE state = 'queued' "
        "AND kind = 'implement' ORDER BY target",
    )
    assert [(row["kind"], row["target"]) for row in queued] == [
        ("implement", "acme/app#12"),
        ("implement", "acme/app#13"),
    ]


@pytest.mark.parametrize("job_id", [None, ""])
def test_legacy_bound_park_without_filing_action_is_released(api, job_id):
    world = World(api)
    value = autop_blocker.fingerprint(BLOCKER)
    park_key = autop_blocker.key("acme/app", 12, "implement")
    reverse_key = autop_blocker.reverse_key("acme/app", value)
    parked = {"fingerprints": [value], "blocker_repo": "acme/app"}
    if job_id is not None:
        parked["job_id"] = job_id
    with api.db.transaction() as conn:
        counters.set_evidence(conn, world.workspace_id, world.project, park_key, parked)
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            reverse_key,
            {"targets": [park_key], "issue": BLOCKER_ISSUE},
        )

    assert _close(api, value) == "applied"

    with api.db.transaction() as conn:
        assert (
            counters.evidence(conn, world.workspace_id, world.project, park_key) == {}
        )
        assert (
            counters.evidence(conn, world.workspace_id, world.project, reverse_key)
            == {}
        )
    assert _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"] == 0


@pytest.mark.parametrize("bound", [True, False])
def test_unrelated_close_does_not_reconcile_parks(api, monkeypatch, bound):
    world = World(api)
    _recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    if bound:
        _bind(world, value)

    def unexpected_reconcile(*args):
        pytest.fail("an unrelated close must not lock or rewrite park records")

    monkeypatch.setattr(autop_blocker, "_reconcile_legacy", unexpected_reconcile)
    assert _close(api, value, issue=BLOCKER_ISSUE + 1) == "applied"
    with api.db.transaction() as conn:
        assert autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 12, "implement"
        )
