"""Late mutable deliveries preserve newer holds and concurrent facts."""

from __future__ import annotations

import datetime as dt
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from atc.flows import coverage_sync
from atc.flows import intake as intake_flow
from atc.github import pulls, queries
from atc.github.client import GitHubClient, GitHubUnavailable
from atc.store import coverage, intake
from tests.test_webhook_recovery import NOW, _observe
from tests.world import ACME, APP, CONTROL, SHA, World


@pytest.mark.parametrize(
    ("action", "present", "accepted"),
    [
        ("labeled", False, False),
        ("labeled", True, True),
        ("unlabeled", True, False),
        ("unlabeled", False, True),
    ],
)
def test_recovered_pull_label_must_match_current_state(
    monkeypatch, action, present, accepted
):
    current = {"number": 12, "labels": [{"name": "needs-human"}] if present else []}
    monkeypatch.setattr(pulls, "pull", lambda *args: current)
    work = SimpleNamespace(
        svc=SimpleNamespace(github=None), token="test", repo="acme/app"
    )
    delivery = intake_flow.Delivery(
        work.svc,
        "label-replay",
        "pull_request",
        action,
        {"pull_request": {"number": 12}, "label": {"name": "needs-human"}},
    )

    assert intake_flow._refresh_recovered(work, delivery) is accepted
    if accepted:
        assert delivery.payload["pull_request"] == current


def test_recovered_needs_human_removal_keeps_reapplied_hold(api):
    world = World(api)
    pull = api.fake.add_pull(
        APP["full_name"], 12, sha=SHA, labels=("autop", "needs-human")
    )
    api.db.execute(
        "INSERT INTO escalations (workspace_id, scope, reason, project_id) "
        "VALUES (%s, 'pr:acme/app#12', 'ci-fix-retry-cap', %s)",
        (world.workspace_id, world.project),
    )
    _observe(api, "old-label-removal", "pull_request", NOW)
    before = world.actions()

    response = api.webhook(
        "atc",
        "pull_request",
        {
            "action": "unlabeled",
            "repository": APP,
            "label": {"name": "needs-human"},
            "sender": {"login": "bob", "type": "User"},
            "pull_request": {**pull, "labels": [{"name": "autop"}]},
        },
        delivery="old-label-removal",
    )

    assert response.status_code == 200
    assert world.actions() == before
    assert {"name": "needs-human"} in api.fake.pulls[(APP["full_name"], 12)]["labels"]
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
        assert (
            conn.execute("SELECT status FROM escalations").fetchone()["status"]
            == "open"
        )
        assert (
            "superseded"
            in conn.execute(
                "SELECT outcome FROM webhook_deliveries WHERE delivery_id = 'old-label-removal'"
            ).fetchone()["outcome"]
        )


def test_issue_throttling_is_retryable():
    client = GitHubClient(transport=httpx.MockTransport(lambda _: httpx.Response(429)))
    try:
        with pytest.raises(GitHubUnavailable) as error:
            queries.issue(None, client, 1, "acme/app", 7, token="test")
        assert error.value.status == 429
    finally:
        client.close()


def test_recovered_issue_throttling_does_not_commit_dedup(api, monkeypatch):
    world = World(api)
    before = world.actions()
    issue = {"number": 7, "state": "open", "labels": [{"name": "P1"}]}
    api.fake.issues[(APP["full_name"], 7)] = issue
    _observe(api, "throttled-issue", "issues", NOW)
    client = api.app.state.services.github
    original = client._http.request

    def throttled(method, url, **kwargs):
        if url.endswith("/issues/7"):
            return httpx.Response(429)
        return original(method, url, **kwargs)

    monkeypatch.setattr(client._http, "request", throttled)
    payload = {"action": "opened", "repository": APP, "issue": issue}
    response = api.webhook("atc", "issues", payload, delivery="throttled-issue")

    assert response.status_code == 502
    with api.db.transaction() as conn:
        assert not intake.delivery_seen(conn, "atc", "throttled-issue")
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
    assert world.actions() == before
    monkeypatch.setattr(client._http, "request", original)
    assert (
        api.webhook("atc", "issues", payload, delivery="throttled-issue").status_code
        == 200
    )
    with api.db.transaction() as conn:
        assert intake.delivery_seen(conn, "atc", "throttled-issue")


@pytest.mark.parametrize("old_status", ["suspended", "deleted"])
def test_recovered_installation_status_read_is_fenced(api, monkeypatch, old_status):
    world = World(api)
    fake = api.fake
    saved = fake.installations[8810]
    if old_status == "suspended":
        saved.suspended = True
    else:
        del fake.installations[8810]
    delivery = f"stale-{old_status}"
    _observe(api, delivery, "installation", NOW)
    original = fake._app_installation
    interleaved = False

    def read_then_unsuspend(installation_id, bearer):
        nonlocal interleaved
        result = original(installation_id, bearer)
        if installation_id == 8810 and not interleaved:
            interleaved = True
            # GitHub answered the old status; a newer delivery commits before
            # that answer reaches the recovered delivery's write transaction.
            saved.suspended = False
            fake.installations[8810] = saved
            reply = api.webhook(
                "atc",
                "installation",
                {"action": "unsuspend", "installation": {"id": 8810, "account": ACME}},
            )
            assert reply.status_code == 200
        return result

    monkeypatch.setattr(fake, "_app_installation", read_then_unsuspend)
    response = api.webhook(
        "atc",
        "installation",
        {"action": "suspend", "installation": {"id": 8810, "account": ACME}},
        delivery=delivery,
    )

    assert interleaved
    assert response.status_code == 200
    with api.db.transaction() as conn:
        assert intake.installation(conn, 8810).status == "active"
        assert (
            conn.execute(
                "SELECT status FROM projects WHERE id = %s", (world.project,)
            ).fetchone()["status"]
            == "active"
        )


def test_recovered_deletion_preserves_a_later_organisation_rename(api):
    assert api.install("atc", 8810, ACME, [APP]).status_code == 200
    _observe(api, "deletion-before-rename", "installation", NOW)
    assert (
        api.webhook(
            "atc",
            "installation_target",
            {"action": "renamed", "account": {**ACME, "login": "new-name"}},
        ).status_code
        == 200
    )
    del api.fake.installations[8810]

    response = api.webhook(
        "atc",
        "installation",
        {"action": "deleted", "installation": {"id": 8810, "account": ACME}},
        delivery="deletion-before-rename",
    )

    assert response.status_code == 200
    with api.db.transaction() as conn:
        record = intake.installation(conn, 8810)
        assert record.status == "deleted"
        assert record.account_login == "new-name"


def test_repository_deletion_and_coverage_refresh_share_lock_order(api, monkeypatch):
    world = World(api)
    svc = api.app.state.services
    refresh_holds_org = threading.Event()
    deletion_waits_for_org = threading.Event()
    original = coverage.serialize

    def serialize(conn, account_id):
        refreshing = threading.current_thread().name.startswith("coverage-refresh")
        if not refreshing:
            deletion_waits_for_org.set()
        original(conn, account_id)
        if refreshing and not refresh_holds_org.is_set():
            refresh_holds_org.set()
            assert deletion_waits_for_org.wait(timeout=5)

    monkeypatch.setattr(coverage, "serialize", serialize)
    with ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="coverage-refresh"
    ) as pool:
        future = pool.submit(coverage_sync.refresh_account, svc, ACME["id"])
        assert refresh_holds_org.wait(timeout=5)
        try:
            # Refresh owns the organisation lock and will next write repos.
            # Deletion must wait without already holding the repository row.
            response = api.webhook(
                "atc",
                "repository",
                {"action": "deleted", "repository": {**CONTROL, "owner": ACME}},
            )
        finally:
            deletion_waits_for_org.set()
        future.result(timeout=5)

    assert response.status_code == 200
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT absent_since FROM github_repos WHERE id = %s", (CONTROL["id"],)
            ).fetchone()["absent_since"]
            is not None
        )
        assert (
            conn.execute(
                "SELECT status FROM projects WHERE id = %s", (world.project,)
            ).fetchone()["status"]
            == "paused"
        )


def test_repository_deletion_revalidates_owner_after_coverage_lock(api, monkeypatch):
    assert api.install("atc", 8810, ACME, [APP]).status_code == 200
    original = coverage.serialize
    transferred = False

    def transfer_before_lock(conn, account_id):
        nonlocal transferred
        if not transferred:
            transferred = True
            reply = api.webhook(
                "atc",
                "repository",
                {
                    "action": "transferred",
                    "repository": {
                        **APP,
                        "full_name": "new-owner/app",
                        "owner": {
                            "id": 990,
                            "login": "new-owner",
                            "type": "Organization",
                        },
                    },
                },
            )
            assert reply.status_code == 200
        original(conn, account_id)

    monkeypatch.setattr(coverage, "serialize", transfer_before_lock)
    _observe(api, "delete-during-transfer", "repository", NOW - dt.timedelta(hours=1))
    response = api.webhook(
        "atc",
        "repository",
        {"action": "deleted", "repository": {**APP, "owner": ACME}},
        delivery="delete-during-transfer",
    )

    assert response.status_code == 503
    with api.db.transaction() as conn:
        assert not intake.delivery_seen(conn, "atc", "delete-during-transfer")
        repo = conn.execute(
            "SELECT account_id, absent_since FROM github_repos WHERE id = %s",
            (APP["id"],),
        ).fetchone()
        assert repo["account_id"] == 990
        assert repo["absent_since"] is None
