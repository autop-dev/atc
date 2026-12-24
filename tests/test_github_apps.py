"""App JWTs, installation tokens, and webhook signatures (no database)."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from atc.github import repo_auth
from atc.github.apps import AppNotConfigured, GitHubApps
from atc.github.client import GitHubClient, GitHubError, GitHubUnavailable
from atc.github.webhooks import signature_valid
from tests import harness
from tests.fakegithub import API, PRIVATE_KEYS, WEB, FakeGitHub

ORG = {"id": 900, "login": "acme", "type": "Organization"}


@pytest.fixture
def world():
    fake = FakeGitHub()
    fake.add_installation(11, "atc", ORG, [])
    fake.add_installation(12, "coder", ORG, [])
    client = GitHubClient(api_url=API, web_url=WEB, transport=fake.transport())
    apps = GitHubApps.from_settings(
        harness.settings(None).apps, client, private_keys=PRIVATE_KEYS
    )
    return fake, apps


def test_jwt_is_accepted_and_tokens_are_cached(world):
    fake, apps = world
    first = apps["atc"].installation_token(11)
    second = apps["atc"].installation_token(11)
    assert first is second
    assert len(fake.minted) == 1


def test_narrowed_tokens_are_scoped_and_cached_separately(world):
    """D-A: a per-job Coder token names exactly the job's repository."""
    fake, apps = world
    broad = apps["coder"].installation_token(12)
    narrow = apps["coder"].installation_token(
        12, repository_ids=[42], permissions={"contents": "write"}
    )
    assert broad.token != narrow.token
    assert fake.minted[-1] == {
        "installation_id": 12,
        "repository_ids": [42],
        "permissions": {"contents": "write"},
    }
    assert narrow.repository_ids == (42,)


def test_an_app_cannot_mint_for_another_apps_installation(world):
    _, apps = world
    with pytest.raises(GitHubError) as exc:
        apps["coder"].installation_token(11)  # 11 belongs to the ATC App
    assert exc.value.status == 404


def test_forget_drops_cached_tokens(world):
    fake, apps = world
    apps["atc"].installation_token(11)
    apps["atc"].forget(11)
    apps["atc"].installation_token(11)
    assert len(fake.minted) == 2


def test_outage_is_unavailable_and_carries_no_secret(world):
    fake, apps = world
    fake.down = True
    with pytest.raises(GitHubUnavailable) as exc:
        apps["atc"].installation_token(11)
    assert "BEGIN" not in str(exc.value)
    assert str(exc.value) == "GitHub returned 503 for atc installation token"


def test_token_and_app_reprs_hide_secrets(world):
    _, apps = world
    token = apps["atc"].installation_token(11)
    assert token.token not in repr(token)
    assert "PRIVATE" not in repr(apps["atc"])


def test_unconfigured_app_is_an_error_not_a_fallback():
    apps = GitHubApps({})
    with pytest.raises(AppNotConfigured):
        apps["coder"]


def test_installation_token_passes_only_given_arguments(world):
    app = Mock()
    expected = object()
    app.installation_token.return_value = expected
    svc = Mock()
    svc.apps = {"coder": app}

    assert repo_auth.installation_token(svc, "coder", 12) is expected
    app.installation_token.assert_called_once_with(12)

    app.installation_token.reset_mock()
    assert (
        repo_auth.installation_token(
            svc,
            "coder",
            12,
            repository_ids=[42],
            permissions={"contents": "read"},
            fresh=True,
        )
        is expected
    )
    app.installation_token.assert_called_once_with(
        12,
        repository_ids=[42],
        permissions={"contents": "read"},
        fresh=True,
    )

    fake, apps = world
    actual = Mock()
    actual.apps = apps
    first = repo_auth.installation_token(
        actual, "coder", 12, repository_ids=[42], permissions={"contents": "read"}
    )
    second = repo_auth.installation_token(
        actual, "coder", 12, repository_ids=[42], permissions={"contents": "read"}
    )
    assert first is second
    assert len(fake.minted) == 1


def test_installation_token_unconfigured_app_raises_same():
    class Service:
        apps = GitHubApps({})

    with pytest.raises(AppNotConfigured, match="GitHub App 'coder' is not configured"):
        repo_auth.installation_token(Service(), "coder", 12)


@pytest.mark.parametrize(
    ("header", "ok"),
    [
        (harness.sign("s3cret", b"{}"), True),
        (harness.sign("other", b"{}"), False),
        ("sha1=" + "0" * 40, False),
        ("", False),
        (None, False),
    ],
)
def test_signature_valid(header, ok):
    assert signature_valid("s3cret", b"{}", header) is ok
    assert signature_valid("", b"{}", header) is False
