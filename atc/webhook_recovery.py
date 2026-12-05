"""Recover recent failed deliveries for each configured GitHub App.

Only the metadata returned by ``GET /app/hook/deliveries`` is inspected and
persisted. The payload-bearing single-delivery endpoint is never called.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any

from atc.github.client import GitHubError
from atc.services import Services
from atc.store import webhook_recovery as store

log = logging.getLogger("atc.webhook_recovery")

LOOKBACK = dt.timedelta(days=3)
PAGE_SIZE = 100
MAX_PAGES = 3
MAX_REQUESTS_PER_PASS = 10
_UNKNOWN_ORIGINAL_AT = dt.datetime.min.replace(tzinfo=dt.UTC)


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@dataclass(frozen=True)
class Delivery:
    id: int
    guid: str
    event: str
    delivered_at: dt.datetime
    status_code: int | None
    redelivery: bool


def _delivery(value: Any) -> Delivery | None:
    if not isinstance(value, dict):
        return None
    try:
        redelivery = value["redelivery"]
        if not isinstance(redelivery, bool):
            return None
        delivered_at = dt.datetime.fromisoformat(str(value["delivered_at"]))
        raw_status = value.get("status_code")
        item = Delivery(
            id=int(value["id"]),
            guid=str(value["guid"]),
            event=str(value["event"]),
            delivered_at=delivered_at,
            status_code=int(raw_status) if raw_status is not None else None,
            redelivery=redelivery,
        )
    except (KeyError, TypeError, ValueError):
        return None
    if not item.guid or len(item.guid) > 100 or not item.event or len(item.event) > 100:
        return None
    if item.delivered_at.tzinfo is None:
        return None
    return item


def _recent(svc: Services, app: str, now: dt.datetime) -> list[Delivery]:
    """Newest-first bounded cursor scan; stop once the look-back is crossed."""
    url = "/app/hook/deliveries"
    params: dict[str, Any] | None = {"per_page": PAGE_SIZE}
    result: list[Delivery] = []
    cutoff = now - LOOKBACK
    for _ in range(MAX_PAGES):
        response = svc.github.request(
            "GET",
            url,
            what=f"{app} webhook deliveries",
            bearer=svc.apps[app].jwt(),
            params=params,
        )
        body = response.json()
        if not isinstance(body, list):
            raise GitHubError(200, f"{app} webhook deliveries (not a list)")
        page = [item for raw in body if (item := _delivery(raw)) is not None]
        result.extend(item for item in page if item.delivered_at >= cutoff)
        if len(body) < PAGE_SIZE or any(item.delivered_at < cutoff for item in page):
            break
        next_url = (response.links.get("next") or {}).get("url")
        if not next_url:
            break
        url, params = next_url, None
    return result


def run_app(svc: Services, app: str, *, now: dt.datetime | None = None) -> int:
    now = _utcnow() if now is None else now
    deliveries = _recent(svc, app, now)
    successes = {
        d.guid: d
        for d in deliveries
        if d.status_code is not None and 200 <= d.status_code < 400
    }
    failures: dict[str, Delivery] = {}
    original_failures: dict[str, dt.datetime] = {}
    for delivery in deliveries:
        if delivery.guid not in successes:
            failures.setdefault(delivery.guid, delivery)
            if not delivery.redelivery:
                original_failures[delivery.guid] = min(
                    original_failures.get(delivery.guid, delivery.delivered_at),
                    delivery.delivered_at,
                )

    with svc.database().transaction() as conn:
        for delivery in successes.values():
            store.observe_success(
                conn,
                app=app,
                guid=delivery.guid,
                delivery_id=delivery.id,
                event=delivery.event,
                delivered_at=delivery.delivered_at,
            )
        for delivery in failures.values():
            store.observe(
                conn,
                app=app,
                guid=delivery.guid,
                delivery_id=delivery.id,
                event=delivery.event,
                # A redelivery can remain after its original attempt falls
                # outside the bounded scan. Fence that unknown origin before
                # all local facts instead of trusting the retry timestamp.
                delivered_at=original_failures.get(delivery.guid, _UNKNOWN_ORIGINAL_AT),
            )
        store.resolve_seen(conn, app)
        gave_up = store.give_up_due(conn, app)
    for item in gave_up:
        log.error(
            "webhook redelivery gave up: app=%s guid=%s event=%s",
            app,
            item["delivery_guid"],
            item["event"],
        )

    requested = 0
    for guid in failures:
        if requested >= MAX_REQUESTS_PER_PASS:
            break
        with svc.database().transaction() as conn:
            claim = store.claim(conn, app, guid)
        if claim is None:
            continue
        requested += 1
        try:
            svc.github.request(
                "POST",
                f"/app/hook/deliveries/{claim['delivery_id']}/attempts",
                what=f"{app} webhook redelivery",
                bearer=svc.apps[app].jwt(),
                ok=(202,),
            )
        except GitHubError as exc:
            log.warning(
                "webhook redelivery request failed: app=%s kind=%s",
                app,
                type(exc).__name__,
            )
            continue
    return requested


def run_once(svc: Services, *, now: dt.datetime | None = None) -> int:
    """Run every App against one shared, injectable scan time."""
    now = _utcnow() if now is None else now
    requested = 0
    for app in svc.apps.names():
        try:
            requested += run_app(svc, app, now=now)
        except Exception as exc:  # noqa: BLE001 - one App must not stop the loop
            log.warning(
                "webhook recovery skipped: app=%s kind=%s", app, type(exc).__name__
            )
    return requested
