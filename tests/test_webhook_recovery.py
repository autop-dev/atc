"""Bounded, durable recovery of failed GitHub App webhook deliveries."""

from __future__ import annotations

import datetime as dt
from concurrent.futures import ThreadPoolExecutor

from atc import webhook_recovery
from atc.store import webhook_recovery as recovery_store

NOW = dt.datetime(2026, 12, 5, 12, tzinfo=dt.UTC)


def _delivery(
    delivery_id: int,
    guid: str,
    status: int = 503,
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
        "status": "OK" if status < 400 else "Internal Server Error",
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


def test_failed_delivery_is_reserved_and_requested_once(api, fake):
    fake.hook_deliveries["atc"] = [_delivery(41, "failed-guid")]

    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 1

    assert fake.hook_redeliveries == [("atc", 41)]
    assert _row(api, "failed-guid")["request_count"] == 1
    # The immediate next pass observes the same failure but respects backoff.
    assert webhook_recovery.run_app(api.app.state.services, "atc", now=NOW) == 0
    assert fake.hook_redeliveries == [("atc", 41)]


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


def test_one_app_list_failure_does_not_stop_other_apps(api, fake):
    fake.hook_delivery_errors = 1
    fake.hook_deliveries["coder"] = [_delivery(81, "coder-failure")]

    assert webhook_recovery.run_once(api.app.state.services) == 1
    assert fake.hook_redeliveries == [("coder", 81)]


def test_recovered_installation_delta_reconciles_current_state(api, fake):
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
