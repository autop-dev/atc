import subprocess
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from psycopg.errors import CheckViolation, InsufficientPrivilege

from atc import app as app_module
from atc.app import create_app
from atc.db import StoreUnavailable
from atc.github import queries
from atc.github.client import GitHubClient
from atc.services import Services
from atc.settings import BoundaryViolation, SettingError, Settings
from atc.solo import events
from atc.solo.apps import LOCAL_CODER_BOT_USER_ID, LocalApps
from atc.solo.bootstrap import (
    INSTALLATION_IDS,
    INSTALLATION_PERMISSIONS,
    TENANT_ID,
    WORKSPACE_ID,
    SoloDatabaseMismatch,
    ensure,
)
from atc.solo.client import ForgeUnsupported, LocalForge
from atc.store import WorkspaceStore


def _solo(clean_env, **extra):
    return Settings.from_env(
        {**clean_env, "ATC_PROFILE": "solo", "ATC_SOLO_USER": "operator", **extra}
    )


def test_default_profile_is_cloud_and_builds_the_http_client(clean_env):
    settings = Settings.from_env(clean_env)
    services = Services.build(
        settings, github_transport=httpx.MockTransport(lambda _: httpx.Response(500))
    )
    try:
        assert settings.profile == "cloud"
        assert settings.solo_user == "local"
        assert isinstance(services.github, GitHubClient)
    finally:
        services.close()


def test_cloud_profile_never_starts_git(clean_env, monkeypatch):
    def no_git(*_args, **_kwargs):
        pytest.fail("the cloud profile started git")

    monkeypatch.setattr(subprocess, "run", no_git)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=b"cloud"))
    services = Services.build(Settings.from_env(clean_env), github_transport=transport)
    try:
        assert (
            queries.repo_file(
                services.apps,
                services.github,
                1,
                "org/repo",
                "spec.md",
                "main",
                token="token",
            )
            == "cloud"
        )
    finally:
        services.close()


def test_cloud_never_touches_forge_events(clean_env, db, monkeypatch):
    started = threading.Event()

    def forbidden(*_args, **_kwargs):
        started.set()
        raise AssertionError("the cloud profile touched local forge events")

    monkeypatch.setattr(events, "record", forbidden)
    monkeypatch.setattr(events, "drain", forbidden)
    monkeypatch.setattr(app_module, "SOLO_EVENTS_INTERVAL_SECONDS", 0)

    with TestClient(create_app(Settings.from_env(clean_env), db=db)) as client:
        assert client.get("/readyz").status_code == 200
        with db.transaction() as conn:
            assert (
                conn.execute("SELECT id FROM forge_events LIMIT 1").fetchone() is None
            )
    assert not started.is_set()


@pytest.mark.parametrize(
    "configured",
    [
        {
            "ATC_APP_ID": "app-value",
            "ATC_CODER_APP_SLUG": "coder-value",
            "ATC_REVIEWER_PRIVATE_KEY_PATH": "key-value",
        },
        {
            "ATC_CLIENT_ID": "client-value",
            "ATC_CLIENT_SECRET": "oauth-value",
        },
        {
            "ATC_WEBHOOK_SECRET": "atc-value",
            "ATC_CODER_WEBHOOK_SECRET": "coder-value",
            "ATC_REVIEWER_WEBHOOK_SECRET": "reviewer-value",
        },
    ],
    ids=("apps", "oauth", "webhooks"),
)
def test_solo_refuses_app_oauth_and_webhook_settings(clean_env, configured):
    with pytest.raises(BoundaryViolation) as caught:
        _solo(clean_env, **configured)
    message = str(caught.value)
    for name, value in configured.items():
        assert name in message
        assert value not in message


def test_solo_services_use_local_forge_and_apps(clean_env, db):
    settings = _solo(clean_env)
    services = Services.build(settings, db=db)

    assert isinstance(services.github, LocalForge)
    assert services.github.db is db
    assert isinstance(services.apps, LocalApps)
    assert services.apps.names() == ["atc", "coder", "reviewer"]
    for name in services.apps.names():
        app = services.apps[name]
        assert app.name == name
        assert app.slug == f"autop-{name}"
        assert app.webhook_secret == ""
        token = app.installation_token(INSTALLATION_IDS[name])
        assert token.token == f"solo-local-{name}"
        assert token.installation_id == INSTALLATION_IDS[name]
    coder = services.settings.apps["coder"]
    assert coder.slug == "autop-coder"
    assert coder.bot_user_id == LOCAL_CODER_BOT_USER_ID

    with pytest.raises(ValueError, match="do not accept GitHub"):
        Services.build(
            settings,
            db=db,
            github_transport=httpx.MockTransport(lambda _: None),
        )
    with pytest.raises(ValueError, match="do not accept GitHub"):
        Services.build(settings, db=db, private_keys={})
    services.releases.close()


@pytest.mark.parametrize(
    "method",
    (
        "request",
        "graphql",
        "graphql_aliases",
        "paginate",
        "paginate_list",
        "get_capped",
    ),
)
def test_raw_request_is_refused_and_named(method):
    forge = LocalForge(None)
    operation = f"raw {method} operation"

    with pytest.raises(ForgeUnsupported) as caught:
        getattr(forge, method)("credential-value", what=operation)

    assert str(caught.value) == f"{operation} is not available in Solo"
    assert caught.value.status == 0
    assert "credential-value" not in str(caught.value)
    assert forge.refused == [operation]


def test_bootstrap_is_idempotent(clean_env, db):
    services = Services.build(_solo(clean_env), db=db)
    ensure(services)
    WorkspaceStore(db, WORKSPACE_ID).rename("My Solo workspace")
    ensure(services)

    with db.transaction() as conn:
        counts = {
            table: conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]
            for table in (
                "tenants",
                "workspaces",
                "github_accounts",
                "workspace_orgs",
            )
        }
        tenant = conn.execute("SELECT login FROM tenants").fetchone()
        account = conn.execute("SELECT login, type FROM github_accounts").fetchone()
        ownership = conn.execute("SELECT role FROM workspace_orgs").fetchone()
        workspace = conn.execute("SELECT name FROM workspaces").fetchone()
        installations = conn.execute(
            "SELECT app, repository_selection, status, permissions "
            "FROM app_installations ORDER BY app"
        ).fetchall()

    assert counts == {
        "tenants": 1,
        "workspaces": 1,
        "github_accounts": 1,
        "workspace_orgs": 1,
    }
    assert tenant == {"login": "operator"}
    assert workspace == {"name": "My Solo workspace"}
    assert account == {"login": "local", "type": "Organization"}
    assert ownership == {"role": "admin"}
    assert installations == [
        {
            "app": app,
            "repository_selection": "all",
            "status": "active",
            "permissions": INSTALLATION_PERMISSIONS[app],
        }
        for app in ("atc", "coder", "reviewer")
    ]
    services.releases.close()


@pytest.mark.parametrize(
    "failure",
    [StoreUnavailable("still starting"), InsufficientPrivilege("not permitted")],
    ids=("store-error", "psycopg-error"),
)
def test_solo_startup_retries_bootstrap_without_blocking(
    clean_env, db, monkeypatch, caplog, failure
):
    first_started = threading.Event()
    release_first = threading.Event()
    seeded = threading.Event()
    attempts = 0

    def flaky_ensure(_services):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            first_started.set()
            assert release_first.wait(2)
            raise failure
        seeded.set()

    monkeypatch.setattr("atc.solo.bootstrap.ensure", flaky_ensure)
    monkeypatch.setattr(app_module, "SOLO_BOOTSTRAP_RETRY_SECONDS", 0.01)

    with TestClient(create_app(_solo(clean_env), db=db)) as client:
        assert first_started.wait(2)
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").json() == {
            "status": "not_ready",
            "reason": "solo bootstrap incomplete",
        }
        release_first.set()
        assert seeded.wait(2)
        assert client.get("/readyz").status_code == 200

    assert attempts == 2
    assert type(failure).__name__ in caplog.text


def test_solo_loops_survive_unexpected_database_errors_and_close(
    clean_env, db, monkeypatch, caplog
):
    action_ran = threading.Event()
    events_drained = threading.Event()
    sweep_recovered = threading.Event()
    closed = threading.Event()
    grace_calls = 0
    sweep_calls = 0

    def flaky_grace(_db, _lease_seconds):
        nonlocal grace_calls
        grace_calls += 1
        if grace_calls == 1:
            raise InsufficientPrivilege("not permitted")
        return 0

    def flaky_expire(_db, *, on_cancel):
        nonlocal sweep_calls
        sweep_calls += 1
        if sweep_calls == 1:
            raise CheckViolation("invalid lease")
        sweep_recovered.set()
        return 0

    def run_actions(_services):
        action_ran.set()
        return 0

    def drain(_services):
        events_drained.set()
        return 0

    monkeypatch.setattr(app_module, "grant_restart_grace", flaky_grace)
    monkeypatch.setattr(app_module, "expire_leases", flaky_expire)
    monkeypatch.setattr(app_module.actions, "run_due", run_actions)
    monkeypatch.setattr(events, "drain", drain)
    monkeypatch.setattr(app_module, "CONTACT_WAIT_SECONDS", 0)
    monkeypatch.setattr(app_module, "SWEEP_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(app_module, "ACTIONS_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(app_module, "SOLO_EVENTS_INTERVAL_SECONDS", 0.01)

    app = create_app(_solo(clean_env), db=db)
    close_services = app.state.services.close

    def observed_close():
        try:
            close_services()
        finally:
            closed.set()

    monkeypatch.setattr(app.state.services, "close", observed_close)

    with TestClient(app) as client:
        assert action_ran.wait(2)
        assert events_drained.wait(2)
        assert sweep_recovered.wait(2)
        assert client.get("/readyz").status_code == 200

    assert closed.is_set()
    assert grace_calls >= 2
    assert sweep_calls >= 2
    assert "InsufficientPrivilege" in caplog.text
    assert "CheckViolation" in caplog.text


def test_solo_refuses_cloud_database_before_starting_mutations(
    clean_env, db, monkeypatch
):
    cloud_tenant_id = "00000000-0000-4000-8000-000000000999"
    db.execute(
        "INSERT INTO tenants (id, github_user_id, login, name) "
        "VALUES (%s, 999, 'cloud-owner', 'Cloud owner')",
        (cloud_tenant_id,),
    )
    attempted = threading.Event()
    mutated = threading.Event()

    def observed_ensure(services):
        try:
            ensure(services)
        finally:
            attempted.set()

    def mutation_attempted(*_args, **_kwargs):
        mutated.set()

    monkeypatch.setattr("atc.solo.bootstrap.ensure", observed_ensure)
    monkeypatch.setattr(app_module, "_restart_grace", mutation_attempted)
    monkeypatch.setattr(app_module.actions, "run_due", mutation_attempted)
    monkeypatch.setattr(app_module.webhook_recovery, "run_once", mutation_attempted)
    monkeypatch.setattr(app_module, "SOLO_BOOTSTRAP_RETRY_SECONDS", 0.01)

    with TestClient(create_app(_solo(clean_env), db=db)) as client:
        assert attempted.wait(2)
        assert client.get("/readyz").json() == {
            "status": "not_ready",
            "reason": "solo bootstrap incomplete",
        }
        assert not mutated.wait(0.05)
        with db.transaction() as conn:
            tenant_ids = [
                str(row["id"]) for row in conn.execute("SELECT id FROM tenants")
            ]
        assert tenant_ids == [cloud_tenant_id]
        assert TENANT_ID not in tenant_ids
        with pytest.raises(SoloDatabaseMismatch):
            ensure(client.app.state.services)


def test_unknown_profile_is_a_setting_error(clean_env):
    with pytest.raises(SettingError) as caught:
        Settings.from_env({**clean_env, "ATC_PROFILE": "unknown"})
    assert caught.value.names == ("ATC_PROFILE",)
    assert "ATC_PROFILE" in str(caught.value)
