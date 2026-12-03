import os

import httpx
import pytest

from atc.runner_releases import RunnerReleases
from atc.settings import (
    FORBIDDEN_ENV_KEYS,
    BoundaryViolation,
    Settings,
    boundary_violations,
)
from tests.conftest import UNDONE_JOB_DIR


def test_suite_env_is_clean():
    leaked = [k for k in os.environ if k.startswith(("ATC_", "AUTOP_", "GIT_CONFIG_"))]
    leaked += [k for k in os.environ if k in FORBIDDEN_ENV_KEYS]
    if UNDONE_JOB_DIR:
        real_job_dir = os.path.realpath(UNDONE_JOB_DIR)
        leaked += [
            path
            for path in os.environ.get("PATH", "").split(os.pathsep)
            if path == UNDONE_JOB_DIR
            or path.startswith(UNDONE_JOB_DIR + os.sep)
            or os.path.realpath(path) == real_job_dir
            or os.path.realpath(path).startswith(real_job_dir + os.sep)
        ]
    assert leaked == [], f"conftest scrub failed: {leaked}"


def test_defaults(clean_env):
    s = Settings.from_env(clean_env)
    assert s.database_url is None
    assert s.public_url == "https://api.example.test"
    assert s.web_origin == "https://app.example.test"
    assert s.event_retention_days == 90
    assert s.runner_claim_wait_seconds == 30
    assert s.runner_lease_seconds == 60
    assert s.runner_heartbeat_seconds == 15
    assert s.trusted_origins == ("https://app.example.test", "https://api.example.test")


def test_trailing_slashes_are_normalised(clean_env):
    clean_env["ATC_PUBLIC_URL"] = "https://api.example.test/"
    assert Settings.from_env(clean_env).public_url == "https://api.example.test"


@pytest.mark.parametrize(
    "value, url",
    [
        (None, "https://pypi.org/pypi/autop-runner/json"),
        ("", "https://pypi.org/pypi/autop-runner/json"),
        (" ", "https://pypi.org/pypi/autop-runner/json"),
        (
            "https://index.example.test/simple/autop-runner/json/",
            "https://index.example.test/simple/autop-runner/json/",
        ),
    ],
)
def test_the_runner_index_url_defaults_to_pypi(clean_env, value, url):
    if value is not None:
        clean_env["ATC_RUNNER_INDEX_URL"] = value
    assert Settings.from_env(clean_env).runner_index_url == url


def test_the_configured_index_endpoint_is_requested_unchanged(clean_env):
    configured = "https://index.example.test/simple/autop-runner/json/"
    clean_env["ATC_RUNNER_INDEX_URL"] = configured
    asked = []

    def index(request):
        asked.append(str(request.url))
        if str(request.url) != configured:
            return httpx.Response(404)
        return httpx.Response(200, json={"info": {"version": "0.2.3"}})

    url = Settings.from_env(clean_env).runner_index_url
    releases = RunnerReleases(url, transport=httpx.MockTransport(index))
    try:
        assert releases.fetch() == "0.2.3"
    finally:
        releases.close()
    assert asked == [configured]


@pytest.mark.parametrize(
    "forbidden",
    [
        "ANTHROPIC_API_KEY",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "AUTOPILOT_MAX_AGENTS",
        "AUTOPILOT_TOKEN_EXAMPLE_USER",
    ],
)
def test_boundary_refuses_credentials(clean_env, forbidden):
    clean_env[forbidden] = "secret-value"
    with pytest.raises(BoundaryViolation) as exc:
        Settings.from_env(clean_env)
    assert forbidden in str(exc.value)
    assert "secret-value" not in str(exc.value)


def test_boundary_violations_lists_names_only():
    env = {"GH_TOKEN": "x", "AUTOPILOT_STATE": "/tmp", "ATC_PUBLIC_URL": "u"}
    assert boundary_violations(env) == ["AUTOPILOT_STATE", "GH_TOKEN"]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ATC_EVENT_RETENTION_DAYS", "0"),
        ("ATC_RUNNER_LEASE_SECONDS", "1"),
        ("ATC_RUNNER_HEARTBEAT_SECONDS", "abc"),
    ],
)
def test_invalid_integers_are_rejected(clean_env, name, value):
    clean_env[name] = value
    with pytest.raises(ValueError, match=name):
        Settings.from_env(clean_env)


def test_repr_never_contains_secrets(clean_env):
    clean_env["ATC_DATABASE_URL"] = "postgresql://atc:hunter2@db/atc"
    text = repr(Settings.from_env(clean_env))
    assert "hunter2" not in text
    assert "test-session-secret" not in text
    assert "database=set" in text


def test_signup_is_open_when_the_allowlist_is_unset(clean_env):
    assert Settings.from_env(clean_env).signup_allowlist is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("alice", {"alice"}),
        ("Alice, @bob\n carol-x ", {"alice", "bob", "carol-x"}),
        ("", set()),  # present but empty: nobody new may register
        (" , ", set()),
    ],
)
def test_signup_allowlist_parses_logins(clean_env, raw, expected):
    s = Settings.from_env({**clean_env, "ATC_SIGNUP_ALLOWLIST": raw})
    assert s.signup_allowlist == frozenset(expected)


@pytest.mark.parametrize("bad", ["-alice", "al_ice", "a" * 40, "alice/bob"])
def test_signup_allowlist_rejects_non_logins(clean_env, bad):
    with pytest.raises(ValueError, match="ATC_SIGNUP_ALLOWLIST"):
        Settings.from_env({**clean_env, "ATC_SIGNUP_ALLOWLIST": f"ok,{bad}"})


def _with_apps(env: dict[str, str], *names: str) -> dict[str, str]:
    for name in names:
        prefix = {"atc": "ATC_", "coder": "ATC_CODER_", "reviewer": "ATC_REVIEWER_"}
        env[f"{prefix[name]}APP_ID"] = "123"
        env[f"{prefix[name]}PRIVATE_KEY_PATH"] = f"/keys/{name}.pem"
        env[f"{prefix[name]}WEBHOOK_SECRET"] = f"{name}-webhook-secret"
    return env


@pytest.mark.parametrize("value", [None, "", "0", "-5", "autop-coder", "1.5", "٣"])
def test_coder_app_requires_the_bot_user_id(clean_env, value):
    env = _with_apps(clean_env, "coder")
    if value is not None:
        env["ATC_CODER_BOT_USER_ID"] = value
    with pytest.raises(ValueError) as exc:
        Settings.from_env(env)
    assert str(exc.value) == (
        "GitHub App 'coder' needs ATC_CODER_BOT_USER_ID (the bot account's numeric"
        " user id: gh api /users/<slug>[bot] --jq .id)"
    )
    assert exc.value.names == ("ATC_CODER_BOT_USER_ID",)


def test_coder_bot_user_id_is_parsed(clean_env):
    env = _with_apps(clean_env, "coder")
    env["ATC_CODER_BOT_USER_ID"] = "334160847"
    settings = Settings.from_env(env)
    assert settings.apps["coder"].bot_user_id == 334160847
    assert "334160847" not in repr(settings.apps["coder"])  # repr unchanged


def test_other_apps_ignore_the_bot_user_id(clean_env):
    env = _with_apps(clean_env, "atc", "reviewer")
    env["ATC_REVIEWER_BOT_USER_ID"] = "not-a-number"
    settings = Settings.from_env(env)
    assert settings.apps["atc"].bot_user_id is None
    assert settings.apps["reviewer"].bot_user_id is None
    assert "coder" not in settings.apps
