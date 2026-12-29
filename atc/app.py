"""FastAPI application factory.

`create_app()` builds an application from a `Settings` object so tests can
construct isolated instances; the module-level `app` is what uvicorn and the
container image import (`atc.app:app`).

Health versus readiness is a deployment contract: Caddy routes traffic only
when `/readyz` is 200, and `/readyz` is 200 only when PostgreSQL answers *and*
its applied migrations are exactly this release's (version and checksum). A
stale, newer, or edited schema is "not ready", never "ready with a warning".

Error mapping is centralised here so no route can leak detail by accident:
store and GitHub failures become fixed, non-secret messages (FR-008), and a
`NotFound` — including an id that exists in another tenant's workspace — is the
same 404 either way and is audit-logged (FR-007).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from atc import __version__, actions, scheduler, webhook_recovery
from atc.api import (
    runner_v1,
    v1,
    v1_admin,
    v1_authoring,
    v1_board,
    v1_console,
    v1_members,
    v1_project_runners,
    v1_runners,
    v1_setup,
    webhooks,
)
from atc.auth import oauth
from atc.db import (
    Conflict,
    Database,
    NotFound,
    Rejected,
    SchemaMismatch,
    SequenceGap,
    StaleLease,
    StateStoreError,
    StoreUnavailable,
)
from atc.flows import outcomes
from atc.github.apps import AppNotConfigured
from atc.github.client import GitHubError, GitHubUnavailable
from atc.protocol import PROTOCOL_MAX, PROTOCOL_MIN
from atc.services import Services
from atc.settings import Settings
from atc.store.leases import expire_leases, grant_restart_grace

log = logging.getLogger("atc")


def create_app(
    settings: Settings | None = None,
    *,
    db: Database | None = None,
    github_transport: httpx.BaseTransport | None = None,
    private_keys: Mapping[str, str] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    log.info("settings: %r", settings)
    services = Services.build(
        settings, db=db, github_transport=github_transport, private_keys=private_keys
    )
    settings = services.settings

    contact = _RunnerContact()
    solo_bootstrap_complete = threading.Event()
    solo_mutations_ready = asyncio.Event()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        loops: list[asyncio.Task] = []
        if services.db is not None:
            services.db.open()
            if settings.profile == "solo":
                loops.extend(
                    [
                        asyncio.create_task(
                            _run_solo_plane(
                                services,
                                solo_bootstrap_complete,
                                solo_mutations_ready,
                            )
                        ),
                        asyncio.create_task(
                            _run_after_solo_bootstrap(
                                solo_mutations_ready,
                                lambda: _sweep_leases(
                                    services.db,
                                    contact,
                                    services.settings.runner_lease_seconds,
                                ),
                            )
                        ),
                        asyncio.create_task(
                            _run_after_solo_bootstrap(
                                solo_mutations_ready, lambda: _run_actions(services)
                            )
                        ),
                        asyncio.create_task(
                            _run_after_solo_bootstrap(
                                solo_mutations_ready,
                                lambda: _run_solo_events(services),
                            )
                        ),
                        asyncio.create_task(
                            _run_after_solo_bootstrap(
                                solo_mutations_ready, lambda: _run_timers(services)
                            )
                        ),
                        asyncio.create_task(
                            _run_after_solo_bootstrap(
                                solo_mutations_ready,
                                lambda: _run_webhook_recovery(services),
                            )
                        ),
                    ]
                )
            else:
                await _restart_grace(services)
                loops.append(
                    asyncio.create_task(
                        _sweep_leases(
                            services.db,
                            contact,
                            services.settings.runner_lease_seconds,
                        )
                    )
                )
                loops.append(asyncio.create_task(_run_actions(services)))
                loops.append(asyncio.create_task(_run_timers(services)))
                loops.append(asyncio.create_task(_run_webhook_recovery(services)))
        try:
            yield
        finally:
            try:
                for task in loops:
                    task.cancel()
                for task in loops:
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:  # noqa: BLE001 — close every service
                        log.warning("background loop stopped: %s", type(exc).__name__)
            finally:
                services.close()

    app = FastAPI(
        title="ATC",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.services = services
    app.state.runner_contact = contact

    @app.middleware("http")
    async def _first_runner_contact(request, call_next):
        # C31: before the first runner request after startup is handled,
        # restart every lease clock once more. A release starts this process
        # (and its grace) well before the proxy routes runners to it.
        if request.url.path.startswith("/api/runner/") and not contact.seen.is_set():
            async with contact.lock:
                if not contact.seen.is_set() and services.db is not None:
                    await _restart_grace(services)
                contact.seen.set()
        return await call_next(request)

    # The console lives on a different origin (app.autop.dev) but the same site,
    # so the session cookie rides along on credentialed fetches; CORS only has
    # to admit that one origin. Mutating routes additionally check Origin and
    # the CSRF header (atc.api.deps), so CORS is the first gate, not the only one.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.web_origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-CSRF-Token", "Last-Event-ID"],
    )

    @app.exception_handler(NotFound)
    def not_found(request: Request, exc: NotFound) -> JSONResponse:
        tenant = getattr(request.state, "tenant", None)
        if tenant is not None:
            with contextlib.suppress(StateStoreError):
                services.identity.audit(
                    "not_found",
                    tenant_id=tenant.id,
                    workspace_id=getattr(request.state, "workspace_id", None),
                    detail={"method": request.method, "path": request.url.path},
                )
        return JSONResponse({"detail": "not found"}, status_code=404)

    @app.exception_handler(Rejected)
    def rejected(_: Request, exc: Rejected) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(StaleLease)
    def stale_lease(_: Request, exc: StaleLease) -> JSONResponse:
        return JSONResponse(
            {"detail": "stale_lease", "reason": exc.reason}, status_code=409
        )

    @app.exception_handler(SequenceGap)
    def sequence_gap(_: Request, exc: SequenceGap) -> JSONResponse:
        return JSONResponse(
            {"detail": "sequence_gap", "expected_sequence": exc.expected},
            status_code=409,
        )

    @app.exception_handler(Conflict)
    def conflict(_: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(StoreUnavailable)
    @app.exception_handler(SchemaMismatch)
    def store_down(_: Request, exc: StateStoreError) -> JSONResponse:
        log.error("state store failure: %s", type(exc).__name__)
        return JSONResponse({"detail": "state store unavailable"}, status_code=503)

    @app.exception_handler(GitHubError)
    def github_failed(_: Request, exc: GitHubError) -> JSONResponse:
        log.warning("GitHub failure: %s", exc)
        if isinstance(exc, GitHubUnavailable):
            return JSONResponse({"detail": "GitHub is unavailable"}, status_code=502)
        return JSONResponse({"detail": "GitHub request failed"}, status_code=502)

    @app.exception_handler(AppNotConfigured)
    def app_not_configured(_: Request, exc: AppNotConfigured) -> JSONResponse:
        # A deployment without one of the three Apps' keys: a fixed 503 (with
        # CORS headers, unlike an unhandled 500), never a stack trace.
        log.error("GitHub App not configured: %s", exc)
        return JSONResponse(
            {"detail": "GitHub Apps are not configured"}, status_code=503
        )

    # What an operator checks after a deploy: the version string is the same
    # across pushes, so the deployed commit and the protocol range are what
    # tell a fresh plane from the previous one.
    def _identity() -> dict[str, object]:
        return {
            "version": __version__,
            "protocol": {"min": PROTOCOL_MIN, "max": PROTOCOL_MAX},
            "build": settings.build,
        }

    @app.get("/healthz")
    def healthz() -> dict[str, object]:
        return {"status": "ok", **_identity()}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        if services.db is None:
            return JSONResponse(
                {"status": "not_ready", "reason": "database not configured"},
                status_code=503,
            )
        if settings.profile == "solo" and not solo_bootstrap_complete.is_set():
            return JSONResponse(
                {"status": "not_ready", "reason": "solo bootstrap incomplete"},
                status_code=503,
            )
        try:
            services.db.readiness()
        except SchemaMismatch:
            return JSONResponse(
                {"status": "not_ready", "reason": "schema revision mismatch"},
                status_code=503,
            )
        except StateStoreError:
            return JSONResponse(
                {"status": "not_ready", "reason": "database unavailable"},
                status_code=503,
            )
        return JSONResponse({"status": "ready", **_identity()})

    app.include_router(oauth.router)
    app.include_router(webhooks.router)
    app.include_router(v1.router)
    app.include_router(v1_admin.router)
    app.include_router(v1_runners.router)
    app.include_router(v1_console.router)
    app.include_router(v1_members.router)
    app.include_router(v1_project_runners.router)
    app.include_router(v1_authoring.router)
    app.include_router(v1_board.router)
    app.include_router(v1_setup.router)
    app.include_router(runner_v1.router)
    return app


async def _restart_grace(services: Services) -> None:
    """Runners could not renew while this process was not serving; restart
    their lease clocks before the sweep below may fence them (C26)."""
    try:
        extended = await asyncio.to_thread(
            grant_restart_grace,
            services.db,
            services.settings.runner_lease_seconds,
        )
    except Exception as exc:  # noqa: BLE001 — a grace failure must not stop loops
        log.warning("restart lease grace skipped: %s", type(exc).__name__)
        return
    if extended:
        log.info("restart grace: extended %d live lease(s)", extended)


SOLO_BOOTSTRAP_RETRY_SECONDS = 5


async def _ensure_solo_bootstrap(services: Services) -> None:
    """Seed Solo identities once PostgreSQL is ready without delaying health."""
    from atc.solo.bootstrap import ensure

    while True:
        try:
            await asyncio.to_thread(ensure, services)
        except Exception as exc:  # noqa: BLE001 — startup must remain retryable
            log.warning("Solo bootstrap deferred: %s", type(exc).__name__)
            await asyncio.sleep(SOLO_BOOTSTRAP_RETRY_SECONDS)
            continue
        log.info("Solo bootstrap complete")
        return


async def _run_solo_plane(
    services: Services,
    bootstrap_complete: threading.Event,
    mutations_ready: asyncio.Event,
) -> None:
    """Start Solo's database mutations only after its ownership seed succeeds."""
    await _ensure_solo_bootstrap(services)
    bootstrap_complete.set()
    await _restart_grace(services)
    mutations_ready.set()


async def _run_after_solo_bootstrap(
    mutations_ready: asyncio.Event,
    run: Callable[[], Awaitable[None]],
) -> None:
    """Keep each Solo loop independent behind the successful bootstrap."""
    await mutations_ready.wait()
    await run()


class _RunnerContact:
    """Whether any runner has reached this process since it started (C31)."""

    def __init__(self) -> None:
        self.seen = asyncio.Event()
        self.lock = asyncio.Lock()


# Expired leases are fenced here as well as on the claim path, so a job whose
# runner vanished is recovered even when no other runner is polling.
SWEEP_INTERVAL_SECONDS = 5
# C31: how long a fresh process holds the lease sweep for the first runner
# request. During a release the proxy is recreated after this process is
# healthy; runners cannot renew until it routes again. If none ever arrives,
# the sweep resumes so a lease whose runner really died is still recovered.
CONTACT_WAIT_SECONDS = 600


async def _sweep_leases(
    db: Database,
    contact: _RunnerContact | None = None,
    lease_seconds: int = 60,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    if contact is not None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(contact.seen.wait(), CONTACT_WAIT_SECONDS)
    # A store outage while this process keeps running (PostgreSQL crash
    # recovery, 2026-10-17 18:47: every heartbeat answered 503 for ~70 s and
    # the first sweep afterwards fenced all five running jobs, hours of agent
    # work) or a stall of this loop longer than one lease window leaves
    # runners unable to renew through no fault of theirs. The restart grace
    # (C26) already covers the process being down; the same window is granted
    # here on the first sweep after such a gap, and fencing resumes on the
    # next one, so a runner that really died is fenced one window later.
    outage = False
    renewed_at = clock()
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        stalled = clock() - renewed_at > lease_seconds
        if outage or stalled:
            try:
                extended = await asyncio.to_thread(
                    grant_restart_grace, db, lease_seconds
                )
            except Exception as exc:  # noqa: BLE001 — the sweep must keep retrying
                log.warning("lease sweep skipped: %s", type(exc).__name__)
                outage = True
                continue
            log.warning(
                "lease sweep: store %s; extended %d live lease(s) instead of fencing",
                "outage" if outage else "stall",
                extended,
            )
            outage = False
            renewed_at = clock()
            continue
        try:
            fenced = await asyncio.to_thread(
                expire_leases, db, on_cancel=outcomes.cancel_hook
            )
        except Exception as exc:  # noqa: BLE001 — the sweep must keep retrying
            log.warning("lease sweep skipped: %s", type(exc).__name__)
            outage = True
            continue
        renewed_at = clock()
        if fenced:
            log.info("lease sweep fenced %d expired lease(s)", fenced)


# The plane-actions outbox is drained after every terminal report and claim;
# this loop picks up retries, backoffs and anything a crash left behind.
ACTIONS_INTERVAL_SECONDS = 10
SOLO_EVENTS_INTERVAL_SECONDS = 2


async def _run_actions(services: Services) -> None:
    while True:
        await asyncio.sleep(ACTIONS_INTERVAL_SECONDS)
        try:
            ran = await asyncio.to_thread(actions.run_due, services)
        except Exception as exc:  # noqa: BLE001 — the loop must survive a bad row
            log.warning("plane actions loop error: %s", type(exc).__name__)
            continue
        if ran:
            log.info("plane actions: %d run", ran)


async def _run_solo_events(services: Services) -> None:
    from atc.solo import events

    while True:
        await asyncio.sleep(SOLO_EVENTS_INTERVAL_SECONDS)
        try:
            delivered = await asyncio.to_thread(events.drain, services)
        except Exception as exc:  # noqa: BLE001 -- the loop must keep retrying
            log.warning("Solo event loop error: %s", type(exc).__name__)
            continue
        if delivered:
            log.info("Solo events: %d delivered", delivered)


async def _run_timers(services: Services) -> None:
    """Board sweeps, reconciliation, retros and retention (`atc.scheduler`)."""
    timers = scheduler.Timers()
    while True:
        await asyncio.sleep(scheduler.TICK_SECONDS)
        try:
            await asyncio.to_thread(timers.tick, services)
        except Exception as exc:  # noqa: BLE001 — the loop must survive a bad tick
            log.warning("scheduler tick error: %s", type(exc).__name__)


WEBHOOK_RECOVERY_INTERVAL_SECONDS = 60


async def _run_webhook_recovery(services: Services) -> None:
    """Recover failures immediately after startup, then on a fixed cadence."""
    while True:
        await asyncio.to_thread(webhook_recovery.run_once, services)
        await asyncio.sleep(WEBHOOK_RECOVERY_INTERVAL_SECONDS)


app = create_app()
