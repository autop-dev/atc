import logging

from fastapi.testclient import TestClient

from atc import __version__
from atc.app import create_app
from atc.db import Database
from atc.protocol import PROTOCOL_MAX, PROTOCOL_MIN
from atc.settings import Settings


def test_healthz_reports_version(clean_env):
    client = TestClient(create_app(Settings.from_env(clean_env)))
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "version": __version__,
        "protocol": {"min": PROTOCOL_MIN, "max": PROTOCOL_MAX},
        "build": "",
    }


def test_health_reports_the_deployed_build(clean_env):
    # CI deploys by commit and the version string does not change per push,
    # so an operator verifying a deploy needs the build and the protocol range.
    clean_env["ATC_BUILD"] = "8196094154b3878260a75f42b28427ccc301a65f"
    client = TestClient(create_app(Settings.from_env(clean_env)))
    body = client.get("/healthz").json()
    assert body["build"] == "8196094154b3878260a75f42b28427ccc301a65f"
    assert body["protocol"] == {"min": PROTOCOL_MIN, "max": PROTOCOL_MAX}


def test_readyz_is_503_without_database(clean_env):
    client = TestClient(create_app(Settings.from_env(clean_env)))
    r = client.get("/readyz")
    assert r.status_code == 503
    assert r.json()["status"] == "not_ready"


def test_readyz_is_503_when_the_database_is_unreachable(clean_env):
    # Configured is not ready: readiness pings PostgreSQL and checks the
    # applied revision (tests/test_api_v1.py covers the 200 and mismatch cases).
    clean_env["ATC_DATABASE_URL"] = (
        "postgresql://atc:atc@127.0.0.1:1/atc?connect_timeout=1"
    )
    settings = Settings.from_env(clean_env)
    # The production pool waits its full 5 s checkout timeout before giving up;
    # a short one proves the same 503 without idling the suite.
    db = Database(settings.database_url, timeout=0.5)
    client = TestClient(create_app(settings, db=db))
    r = client.get("/readyz")
    assert r.status_code == 503
    assert r.json() == {"status": "not_ready", "reason": "database unavailable"}


def test_cors_admits_only_the_web_origin(clean_env):
    client = TestClient(create_app(Settings.from_env(clean_env)))
    ok = client.options(
        "/healthz",
        headers={
            "Origin": "https://app.example.test",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert ok.headers.get("access-control-allow-origin") == "https://app.example.test"
    assert ok.headers.get("access-control-allow-credentials") == "true"
    bad = client.options(
        "/healthz",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in bad.headers


def test_no_interactive_docs_exposed(clean_env):
    client = TestClient(create_app(Settings.from_env(clean_env)))
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 200  # machine-readable stays


def _settings_lines(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "atc" and r.getMessage().startswith("settings: Settings(")
    ]


def test_startup_logs_a_value_free_settings_summary(clean_env, caplog):
    # The operator's check for a release (RUNBOOK, C46): what the plane runs
    # with, without a login or a secret value.
    caplog.set_level(logging.INFO, logger="atc")
    env = {**clean_env, "ATC_SIGNUP_ALLOWLIST": "example-user"}
    create_app(Settings.from_env(env))
    (line,) = _settings_lines(caplog)
    assert "signup=allowlist" in line
    assert "session_secret=set" in line
    assert "example-user" not in line
    assert "test-session-secret" not in line


def test_startup_summary_reports_open_signup(clean_env, caplog):
    caplog.set_level(logging.INFO, logger="atc")
    create_app(Settings.from_env(clean_env))
    (line,) = _settings_lines(caplog)
    assert "signup=open" in line
