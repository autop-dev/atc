from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest

from atc import github
from atc.github.client import GitHubClient
from atc.github.dispatch import local
from atc.solo import ops
from atc.solo.client import ForgeUnsupported, LocalForge
from tests.fakegithub import API, WEB, FakeGitHub


@local
def _sample(client, value, *, label):
    response = client.request(
        "GET", "/rate_limit", what=label, params={"sample": value}
    )
    return response.json()


def _marked_names() -> set[str]:
    marked = set()
    for found in pkgutil.iter_modules(github.__path__, f"{github.__name__}."):
        module = importlib.import_module(found.name)
        marked.update(
            fn.local_name
            for _, fn in inspect.getmembers(module, inspect.isfunction)
            if hasattr(fn, "local_name")
        )
    return marked


def _assert_sets_match(marked: set[str], local_ops: set[str]) -> None:
    missing = sorted(marked - local_ops)
    unmarked = sorted(local_ops - marked)
    assert not missing and not unmarked, (
        f"marked without local counterpart: {missing}; "
        f"local counterpart without marker: {unmarked}"
    )


def test_marked_set_equals_local_set():
    with pytest.raises(AssertionError) as mismatch:
        _assert_sets_match({"issues.marked_only"}, {"issues.local_only"})
    assert "issues.marked_only" in str(mismatch.value)
    assert "issues.local_only" in str(mismatch.value)

    _assert_sets_match(_marked_names(), set(ops.OPS))


def test_cloud_client_request_is_unchanged():
    fake = FakeGitHub()
    client = GitHubClient(api_url=API, web_url=WEB, transport=fake.transport())
    try:
        result = _sample(client, 7, label="sample cloud request")
    finally:
        client.close()

    assert result["resources"]["graphql"]["remaining"] == fake.graphql_remaining
    assert fake.requests == [("GET", "/rate_limit")]


def test_local_client_reaches_the_counterpart_with_the_same_arguments(monkeypatch):
    monkeypatch.setattr(ops, "OPS", {})
    received = []

    @ops.op(_sample.local_name)
    def counterpart(forge, client, value, *, label):
        received.append((forge, client, value, label))
        return f"local-{value}"

    forge = LocalForge(None)
    assert _sample(forge, 8, label="positional") == "local-8"
    assert _sample(client=forge, value=9, label="keyword") == "local-9"
    assert received == [
        (forge, forge, 8, "positional"),
        (forge, forge, 9, "keyword"),
    ]


def test_unmarked_name_is_unsupported():
    forge = LocalForge(None)
    with pytest.raises(ForgeUnsupported, match=r"issues\.unmarked is not available"):
        forge.call("issues.unmarked", forge, 1)
    assert forge.refused == ["issues.unmarked"]
