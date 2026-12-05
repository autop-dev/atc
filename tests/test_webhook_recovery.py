"""Bounded, durable recovery of failed GitHub App webhook deliveries."""

from __future__ import annotations

import datetime as dt
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from atc import webhook_recovery
from atc.store import retention
from atc.store import webhook_recovery as recovery_store
from tests.world import APP, World

NOW = dt.datetime(2026, 12, 5, 12, tzinfo=dt.UTC)
FAR_FUTURE = NOW + dt.timedelta(days=365)


def _delivery(
    delivery_id: int,
    guid: str,
    status: int | None = 503,
    *,
    event: str = "issues",
    when: dt.datetime = NOW,
) -> dict:
    return {
        "id": delivery_id,
        "guid": guid,
        "delivered_at": when.isoformat().replace("+00:00", "Z"),
        "redelivery": delivery_id > 1000,
        "duration": 0.1,
        "status": "OK" if status is not None and status < 400 else "Failed",
        "status_code": status,
        "event": event,
        "action": "opened",
    }


def _row(api, guid: str) -> dict:
    with api.db.transaction() as conn:
        return dict(
            conn.execute(
                "SELECT * FROM webhook_redeliveries WHERE app = 'atc' "
                "AND delivery_guid = %s",
                (guid,),
            ).fetchone()
        )


def _observe(api, guid: str, event: str, when: dt.datetime) -> None:
    with api.db.transaction() as conn:
        recovery_store.observe(
            conn,
            app="atc",
            guid=guid,
            delivery_id=900,
            event=event,
            delivered_at=when,
        )


def test_failed_delivery_is_reserved_and_requested_once(api, fake):
    fake.hook_deliveries["atc"] = [_delivery(41, "failed-guid")]

    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 1

    assert fake.hook_redeliveries == [("atc", 41)]
    assert _row(api, "failed-guid")["request_count"] == 1
    # The immediate next pass observes the same failure but respects backoff.
    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 0
    assert fake.hook_redeliveries == [("atc", 41)]


@pytest.mark.parametrize(
    ("status", "missing"), [(None, False), (None, True), (0, False)]
)
def test_delivery_without_an_http_response_is_requested(api, fake, status, missing):
    delivery = _delivery(43, f"no-response-{status}", status)
    if missing:
        delivery.pop("status_code")
    fake.hook_deliveries["atc"] = [delivery]

    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 1
    assert fake.hook_redeliveries == [("atc", 43)]


def test_concurrent_passes_share_one_durable_claim(api, fake):
    fake.hook_deliveries["atc"] = [_delivery(42, "concurrent-guid")]
    services = api.app.state.services

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: webhook_recovery.run_app(services, "atc", now=NOW),
                range(2),
            )
        )

    assert sorted(results) == [0, 1]
    assert fake.hook_redeliveries == [("atc", 42)]


def test_successful_attempt_and_processed_guid_are_never_requested(api, fake):
    fake.hook_deliveries["atc"] = [
        _delivery(52, "eventually-ok", 200),
        _delivery(51, "eventually-ok"),
        _delivery(61, "already-processed"),
    ]
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO webhook_deliveries "
            "(app, delivery_id, event, action, outcome) "
            "VALUES ('atc', 'already-processed', 'issues', 'opened', 'applied')"
        )

    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 0

    assert fake.hook_redeliveries == []
    assert _row(api, "already-processed")["status"] == "processed"


def test_success_is_remembered_after_it_leaves_the_scan(api, fake):
    fake.hook_deliveries["atc"] = [_delivery(62, "success-first", 204)]
    services = api.app.state.services

    assert webhook_recovery.run_app(services, "atc", now=NOW) == 0
    assert _row(api, "success-first")["status"] == "succeeded"

    fake.hook_deliveries["atc"] = [_delivery(63, "success-first", 503)]
    assert webhook_recovery.run_app(services, "atc", now=NOW) == 0
    assert fake.hook_redeliveries == []
    assert _row(api, "success-first")["status"] == "succeeded"


def test_scan_paginates_but_caps_requests_per_pass(api, fake):
    fake.hook_deliveries["atc"] = [
        _delivery(number, f"guid-{number}") for number in range(1, 102)
    ]

    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 10

    lists = [
        path
        for method, path in fake.requests
        if method == "GET" and path == "/app/hook/deliveries"
    ]
    assert len(lists) == 2
    assert len(fake.hook_redeliveries) == 10


def test_scan_stops_at_lookback_cutoff(api, fake):
    recent = [_delivery(number, f"recent-{number}") for number in range(1, 101)]
    old = [
        _delivery(
            number,
            f"old-{number}",
            when=NOW - webhook_recovery.LOOKBACK - dt.timedelta(seconds=1),
        )
        for number in range(101, 301)
    ]
    fake.hook_deliveries["atc"] = recent + old

    webhook_recovery.run_app(api.app.state.services, "atc", now=NOW)

    lists = [
        path
        for method, path in fake.requests
        if method == "GET" and path == "/app/hook/deliveries"
    ]
    assert len(lists) == 2
    with api.db.transaction() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM webhook_redeliveries WHERE app = 'atc'"
        ).fetchone()["n"]
    assert count == 100


def test_scan_stops_after_three_pages(api, fake):
    fake.hook_deliveries["atc"] = [
        _delivery(number, f"bounded-{number}") for number in range(1, 351)
    ]

    webhook_recovery.run_app(api.app.state.services, "atc", now=NOW)

    lists = [
        path
        for method, path in fake.requests
        if method == "GET" and path == "/app/hook/deliveries"
    ]
    assert len(lists) == webhook_recovery.MAX_PAGES
    with api.db.transaction() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM webhook_redeliveries WHERE app = 'atc'"
        ).fetchone()["n"]
    assert count == 300


def test_request_cap_and_give_up_are_durable(api, fake, caplog):
    fake.hook_deliveries["atc"] = [_delivery(71, "always-fails")]
    services = api.app.state.services
    for _ in range(recovery_store.MAX_REQUESTS):
        webhook_recovery.run_app(services, "atc", now=NOW)
        api.db.execute(
            "UPDATE webhook_redeliveries SET next_request_at = CURRENT_TIMESTAMP "
            "WHERE app = 'atc' AND delivery_guid = 'always-fails'"
        )

    assert len(fake.hook_redeliveries) == recovery_store.MAX_REQUESTS
    webhook_recovery.run_app(services, "atc", now=NOW)
    assert _row(api, "always-fails")["status"] == "gave_up"
    assert "guid=always-fails event=issues" in caplog.text


def test_one_app_list_failure_does_not_stop_other_apps(api, fake, monkeypatch):
    fake.hook_delivery_errors = 1
    fake.hook_deliveries["coder"] = [_delivery(81, "coder-failure")]
    monkeypatch.setattr(webhook_recovery, "_utcnow", lambda: FAR_FUTURE)

    assert webhook_recovery.run_once(api.app.state.services, now=NOW) == 1
    assert fake.hook_redeliveries == [("coder", 81)]


def test_one_app_rate_limit_does_not_stop_other_apps(api, fake, monkeypatch):
    fake.hook_delivery_errors = 1
    fake.hook_delivery_error_status = 429
    fake.hook_deliveries["coder"] = [_delivery(82, "coder-after-limit")]
    monkeypatch.setattr(webhook_recovery, "_utcnow", lambda: FAR_FUTURE)

    assert webhook_recovery.run_once(api.app.state.services, now=NOW) == 1
    assert fake.hook_redeliveries == [("coder", 82)]


def test_retention_prunes_only_finished_recovery_rows_past_boundary(api):
    assert webhook_recovery.LOOKBACK.days < retention.WEBHOOK_RECOVERY_DAYS
    api.db.execute(
        """
        INSERT INTO webhook_redeliveries (
            app, delivery_guid, delivery_id, event, original_delivered_at,
            status, updated_at
        ) VALUES
            ('atc', 'old-success', 91, 'issues', CURRENT_TIMESTAMP,
             'succeeded', CURRENT_TIMESTAMP - INTERVAL '31 days'),
            ('atc', 'old-processed', 92, 'issues', CURRENT_TIMESTAMP,
             'processed', CURRENT_TIMESTAMP - INTERVAL '31 days'),
            ('atc', 'old-gave-up', 93, 'issues', CURRENT_TIMESTAMP,
             'gave_up', CURRENT_TIMESTAMP - INTERVAL '31 days'),
            ('atc', 'inside-boundary', 94, 'issues', CURRENT_TIMESTAMP,
             'succeeded', CURRENT_TIMESTAMP - INTERVAL '29 days'),
            ('atc', 'old-pending', 95, 'issues', CURRENT_TIMESTAMP,
             'pending', CURRENT_TIMESTAMP - INTERVAL '31 days'),
            ('atc', 'recent-pending', 96, 'issues', CURRENT_TIMESTAMP,
             'pending', CURRENT_TIMESTAMP - INTERVAL '1 day')
        """
    )

    assert retention.prune(api.db, event_days=90, batch=2)["webhook_redeliveries"] == 2
    assert retention.prune(api.db, event_days=90, batch=2)["webhook_redeliveries"] == 1
    assert retention.prune(api.db, event_days=90, batch=2)["webhook_redeliveries"] == 0
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT delivery_guid, status FROM webhook_redeliveries "
            "ORDER BY delivery_guid"
        ).fetchall()
    assert [(row["delivery_guid"], row["status"]) for row in rows] == [
        ("inside-boundary", "succeeded"),
        ("old-pending", "pending"),
        ("recent-pending", "pending"),
    ]


def test_redelivery_post_failure_is_bounded_and_retried_after_backoff(api, fake):
    fake.hook_deliveries["atc"] = [_delivery(83, "post-failure")]
    fake.hook_redelivery_errors = 1
    services = api.app.state.services

    assert webhook_recovery.run_app(services, "atc", now=NOW) == 1
    assert fake.hook_redeliveries == []
    assert _row(api, "post-failure")["request_count"] == 1
    assert webhook_recovery.run_app(services, "atc", now=NOW) == 0
    assert fake.hook_redeliveries == []


def test_recovered_installation_reconciles_current_state(api, fake):
    account = {"id": 700, "login": "acme", "type": "Organization"}
    repo = {"id": 701, "full_name": "acme/api", "private": True}
    assert api.install("atc", 702, account, [repo]).status_code == 200
    with api.db.transaction() as conn:
        recovery_store.observe(
            conn,
            app="atc",
            guid="late-suspend",
            delivery_id=91,
            event="installation",
            delivered_at=NOW - dt.timedelta(hours=1),
        )

    response = api.webhook(
        "atc",
        "installation",
        {
            "action": "suspend",
            "installation": {"id": 702, "account": account},
        },
        delivery="late-suspend",
    )

    assert response.status_code == 200
    with api.db.transaction() as conn:
        status = conn.execute(
            "SELECT status FROM app_installations WHERE installation_id = 702"
        ).fetchone()["status"]
    assert status == "active"


def test_recovered_repository_grant_reconciles_current_state(api):
    account = {"id": 720, "login": "acme", "type": "Organization"}
    repo = {"id": 721, "full_name": "acme/api", "private": True}
    assert api.install("atc", 722, account, [repo]).status_code == 200
    _observe(
        api,
        "late-grant-removal",
        "installation_repositories",
        NOW - dt.timedelta(hours=1),
    )

    response = api.webhook(
        "atc",
        "installation_repositories",
        {
            "action": "removed",
            "installation": {"id": 722, "account": account},
            "repositories_removed": [repo],
        },
        delivery="late-grant-removal",
    )

    assert response.status_code == 200
    with api.db.transaction() as conn:
        linked = conn.execute(
            "SELECT 1 FROM installation_repos "
            "WHERE installation_id = 722 AND repo_id = 721"
        ).fetchone()
    assert linked is not None


def test_recovered_repository_fact_cannot_overwrite_a_newer_row(api):
    account = {"id": 710, "login": "acme", "type": "Organization"}
    repo = {"id": 711, "full_name": "acme/current", "private": True}
    assert api.install("atc", 712, account, [repo]).status_code == 200
    with api.db.transaction() as conn:
        recovery_store.observe(
            conn,
            app="atc",
            guid="late-rename",
            delivery_id=92,
            event="repository",
            delivered_at=NOW - dt.timedelta(hours=1),
        )

    response = api.webhook(
        "atc",
        "repository",
        {
            "action": "renamed",
            "repository": {
                "id": 711,
                "full_name": "acme/stale",
                "owner": account,
            },
        },
        delivery="late-rename",
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "superseded"}
    with api.db.transaction() as conn:
        full_name = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = 711"
        ).fetchone()["full_name"]
    assert full_name == "acme/current"


def test_earliest_failed_attempt_is_the_replay_fence(api, fake):
    account = {"id": 730, "login": "acme", "type": "Organization"}
    repo = {"id": 731, "full_name": "acme/current", "private": True}
    assert api.install("atc", 732, account, [repo]).status_code == 200
    api.db.execute(
        "UPDATE github_repos SET updated_at = %s WHERE id = 731",
        (NOW - dt.timedelta(minutes=30),),
    )
    fake.hook_deliveries["atc"] = [
        _delivery(734, "two-failures", when=NOW),
        _delivery(733, "two-failures", when=NOW - dt.timedelta(hours=1)),
    ]

    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 1
    assert _row(api, "two-failures")["original_delivered_at"] == NOW - dt.timedelta(
        hours=1
    )
    response = api.webhook(
        "atc",
        "repository",
        {
            "action": "renamed",
            "repository": {
                "id": 731,
                "full_name": "acme/stale",
                "owner": account,
            },
        },
        delivery="two-failures",
    )
    assert response.json() == {"outcome": "superseded"}
    with api.db.transaction() as conn:
        name = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = 731"
        ).fetchone()["full_name"]
    assert name == "acme/current"


def test_redelivery_without_bounded_original_cannot_overwrite_newer_fact(api, fake):
    account = {"id": 735, "login": "acme", "type": "Organization"}
    repo = {"id": 736, "full_name": "acme/current", "private": True}
    assert api.install("atc", 737, account, [repo]).status_code == 200
    api.db.execute(
        "UPDATE github_repos SET updated_at = %s WHERE id = 736",
        (NOW - dt.timedelta(hours=1),),
    )
    fake.hook_deliveries["atc"] = [
        _delivery(1001, "truncated-original", when=NOW),
        *[
            _delivery(2000 + number, f"filler-{number}", when=NOW)
            for number in range(299)
        ],
        _delivery(
            735,
            "truncated-original",
            when=NOW - dt.timedelta(hours=2),
        ),
    ]

    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 10
    response = api.webhook(
        "atc",
        "repository",
        {
            "action": "renamed",
            "repository": {
                "id": 736,
                "full_name": "acme/stale",
                "owner": account,
            },
        },
        delivery="truncated-original",
    )

    assert response.json() == {"outcome": "superseded"}
    with api.db.transaction() as conn:
        name = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = 736"
        ).fetchone()["full_name"]
    assert name == "acme/current"


def test_recovered_issue_and_pull_actions_follow_current_github_state(api):
    World(api)
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "closed",
        "labels": [{"name": "P0"}],
        "body": "x",
    }
    api.fake.pulls[(APP["full_name"], 8)] = {
        "number": 8,
        "state": "closed",
        "draft": False,
        "labels": [],
    }
    _observe(api, "late-issue", "issues", NOW - dt.timedelta(hours=1))
    _observe(api, "late-pull", "pull_request", NOW - dt.timedelta(hours=1))

    issue_reply = api.webhook(
        "atc",
        "issues",
        {
            "action": "opened",
            "repository": APP,
            "issue": {
                "number": 7,
                "state": "open",
                "labels": [{"name": "P0"}],
            },
        },
        delivery="late-issue",
    )
    pull_reply = api.webhook(
        "atc",
        "pull_request",
        {
            "action": "opened",
            "repository": APP,
            "pull_request": {"number": 8, "state": "open", "draft": False},
        },
        delivery="late-pull",
    )

    assert issue_reply.status_code == pull_reply.status_code == 200
    with api.db.transaction() as conn:
        jobs = conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"]
    assert jobs == 0


def test_recovered_organisation_rename_cannot_overwrite_newer_state(api):
    account = {"id": 740, "login": "current", "type": "Organization"}
    repo = {"id": 741, "full_name": "current/api", "private": True}
    assert api.install("atc", 742, account, [repo]).status_code == 200
    _observe(api, "late-org-rename", "installation_target", NOW - dt.timedelta(hours=1))
    api.db.execute(
        "UPDATE github_accounts SET login = 'newest', updated_at = clock_timestamp() "
        "WHERE id = 740"
    )

    response = api.webhook(
        "atc",
        "installation_target",
        {"action": "renamed", "account": {**account, "login": "stale"}},
        delivery="late-org-rename",
    )

    assert response.json() == {"outcome": "superseded"}
    with api.db.transaction() as conn:
        login = conn.execute(
            "SELECT login FROM github_accounts WHERE id = 740"
        ).fetchone()["login"]
    assert login == "newest"


@pytest.mark.parametrize(
    ("event", "table", "row_id", "column", "new_value", "payload"),
    [
        (
            "repository",
            "github_repos",
            751,
            "full_name",
            "acme/newest",
            {
                "action": "renamed",
                "repository": {
                    "id": 751,
                    "full_name": "acme/stale",
                    "owner": {"id": 750, "login": "acme", "type": "Organization"},
                },
            },
        ),
        (
            "installation_target",
            "github_accounts",
            750,
            "login",
            "newest",
            {
                "action": "renamed",
                "account": {"id": 750, "login": "stale", "type": "Organization"},
            },
        ),
    ],
)
def test_recovered_fact_serializes_with_concurrent_newer_update(
    api, monkeypatch, event, table, row_id, column, new_value, payload
):
    account = {"id": 750, "login": "acme", "type": "Organization"}
    repo = {"id": 751, "full_name": "acme/api", "private": True}
    assert api.install("atc", 752, account, [repo]).status_code == 200
    delivery = f"concurrent-{event}"
    _observe(api, delivery, event, NOW - dt.timedelta(hours=1))
    claimed = threading.Event()
    original = recovery_store.recovered_at

    def seen(conn, app, guid):
        value = original(conn, app, guid)
        claimed.set()
        return value

    monkeypatch.setattr(recovery_store, "recovered_at", seen)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with api.db.transaction() as newer:
            newer.execute(
                f"UPDATE {table} SET {column} = %s, updated_at = clock_timestamp() "
                "WHERE id = %s",
                (new_value, row_id),
            )
            future = pool.submit(api.webhook, "atc", event, payload, delivery=delivery)
            assert claimed.wait(timeout=5)
        response = future.result(timeout=5)

    assert response.json() == {"outcome": "superseded"}
    with api.db.transaction() as conn:
        value = conn.execute(
            f"SELECT {column} AS value FROM {table} WHERE id = %s", (row_id,)
        ).fetchone()["value"]
    assert value == new_value
