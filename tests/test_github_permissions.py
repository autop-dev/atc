"""Permission reads distinguish explicit denial from transient uncertainty."""

from unittest.mock import Mock

import pytest

from atc.github.client import GitHubError, GitHubUnavailable
from atc.github.reads import has_write_access


@pytest.mark.parametrize("status", [0, 403, 429, 500, 503])
def test_strict_permission_read_preserves_transient_failure(status):
    client = Mock()
    client.request.side_effect = GitHubUnavailable(status, "permission read")

    with pytest.raises(GitHubUnavailable):
        has_write_access(client, "token", "acme/app", "bob", strict=True)
    assert not has_write_access(client, "token", "acme/app", "bob")


@pytest.mark.parametrize("status", [403, 404])
def test_strict_permission_read_keeps_explicit_denial(status):
    client = Mock()
    client.request.side_effect = GitHubError(status, "permission read")

    assert not has_write_access(client, "token", "acme/app", "bob", strict=True)
