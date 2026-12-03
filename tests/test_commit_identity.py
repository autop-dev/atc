"""The claim reply's commit identity (control spec 027 US1, FR-001 … FR-006,
FR-020): the project's `git_identity` or the Autop Coder bot, read at claim
time in the claiming workspace, never logged."""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from tests.conftest import requires_db
from tests.runnerworld import API_REPO, BOB_REPO, BOBCO, _enrolled, _noop, _tenant

pytestmark = requires_db


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


BOT_IDENTITY = {
    "name": "autop-coder[bot]",
    "email": "334160847+autop-coder[bot]@users.noreply.github.com",
}
ACME_IDENTITY = {"name": "Acme Autopilot", "email": "autopilot@acme.example"}


def _set_identity(who, project, pair):
    config = who.get(who.ws(f"/projects/{project}")).json()["config"] or {}
    config = {k: v for k, v in config.items() if k != "git_identity"}
    if pair is not None:
        config["git_identity"] = pair
    r = who.patch(who.ws(f"/projects/{project}"), json={"config": config})
    assert r.status_code == 200, r.text


def test_claim_reply_carries_the_bot_identity_by_default(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    _noop(alice, project)
    reply = runner.claim().json()["job"]
    assert reply["git_identity"] == BOT_IDENTITY


def test_claim_reply_carries_the_configured_identity(runner_world):
    api, alice, project = runner_world
    _set_identity(alice, project, ACME_IDENTITY)
    _, runner = _enrolled(api, alice)
    _noop(alice, project, repo_id=API_REPO["id"])
    reply = runner.claim().json()["job"]
    assert reply["git_identity"] == ACME_IDENTITY


def test_identity_is_read_at_claim_time(runner_world):
    """S1.3: two jobs queued under the bot default; the owner sets an identity
    between the claims and the second claim carries it, then clears it."""
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    _noop(alice, project)
    _noop(alice, project)
    _set_identity(alice, project, ACME_IDENTITY)
    first = runner.claim().json()["job"]
    assert first["git_identity"] == ACME_IDENTITY
    assert runner.lease(first, "complete").status_code == 200
    _set_identity(alice, project, None)
    second = runner.claim().json()["job"]
    assert second["job_id"] != first["job_id"]
    assert second["git_identity"] == BOT_IDENTITY


def test_a_bad_identity_is_refused_and_the_config_unchanged(runner_world):
    """S1.4 through the console route: 422 naming the problem, nothing stored."""
    _api, alice, project = runner_world
    _set_identity(alice, project, ACME_IDENTITY)
    bad = {"name": "Acme", "email": "a@b@acme.example"}
    r = alice.patch(
        alice.ws(f"/projects/{project}"), json={"config": {"git_identity": bad}}
    )
    assert r.status_code == 422
    assert "config:git_identity.email must contain exactly one '@'" in r.text
    stored = alice.get(alice.ws(f"/projects/{project}")).json()["config"]
    assert stored["git_identity"] == ACME_IDENTITY


@pytest.mark.parametrize(
    ("body", "what"),
    [
        ('{"config": {"git_identity": null}}', "git_identity must be an object"),
        (
            '{"config": {"git_identity": '
            '{"name": "Acme \\ud800", "email": "a@acme.example"}}}',
            "git_identity.name must be valid Unicode text",
        ),
    ],
)
def test_a_null_or_surrogate_identity_is_refused(runner_world, body, what):
    """FR-006: null is not absence; a lone surrogate is a 422, never a 500."""
    _api, alice, project = runner_world
    _set_identity(alice, project, ACME_IDENTITY)
    r = alice.client.patch(
        alice.ws(f"/projects/{project}"),
        content=body.encode(),
        headers={**alice.headers, "Content-Type": "application/json"},
    )
    assert r.status_code == 422, r.text
    assert f"config:{what}" in r.text
    stored = alice.get(alice.ws(f"/projects/{project}")).json()["config"]
    assert stored["git_identity"] == ACME_IDENTITY


def test_identity_is_read_in_the_claiming_workspace_only(runner_world):
    """bob's project configures an identity; alice's job still gets the bot."""
    api, alice, project = runner_world
    bob, bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _set_identity(bob, bob_project, ACME_IDENTITY)
    _, runner = _enrolled(api, alice)
    _noop(alice, project)
    assert runner.claim().json()["job"]["git_identity"] == BOT_IDENTITY


def test_the_identity_is_not_logged(runner_world, caplog):
    """FR-020: neither the default nor a configured identity in any log line."""
    import logging

    caplog.set_level(logging.DEBUG)
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    _noop(alice, project)
    first = runner.claim().json()["job"]
    assert first["git_identity"] == BOT_IDENTITY
    assert runner.lease(first, "complete").status_code == 200
    _set_identity(alice, project, ACME_IDENTITY)
    _noop(alice, project)
    assert runner.claim().json()["job"]["git_identity"] == ACME_IDENTITY
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "@users.noreply" not in logged
    assert ACME_IDENTITY["email"] not in logged
