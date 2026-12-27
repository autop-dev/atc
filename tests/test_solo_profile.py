import httpx
import pytest

from atc.github.client import GitHubClient
from atc.services import Services
from atc.settings import BoundaryViolation, SettingError, Settings
from atc.solo.apps import LocalApps
from atc.solo.bootstrap import INSTALLATION_IDS, ensure
from atc.solo.client import ForgeUnsupported, LocalForge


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
        installations = conn.execute(
            "SELECT app, repository_selection, status FROM app_installations ORDER BY app"
        ).fetchall()

    assert counts == {
        "tenants": 1,
        "workspaces": 1,
        "github_accounts": 1,
        "workspace_orgs": 1,
    }
    assert tenant == {"login": "operator"}
    assert account == {"login": "local", "type": "Organization"}
    assert ownership == {"role": "admin"}
    assert installations == [
        {"app": app, "repository_selection": "all", "status": "active"}
        for app in ("atc", "coder", "reviewer")
    ]
    services.releases.close()


def test_unknown_profile_is_a_setting_error(clean_env):
    with pytest.raises(SettingError) as caught:
        Settings.from_env({**clean_env, "ATC_PROFILE": "unknown"})
    assert caught.value.names == ("ATC_PROFILE",)
    assert "ATC_PROFILE" in str(caught.value)
