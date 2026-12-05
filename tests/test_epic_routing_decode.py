# ruff: noqa: F811
"""Undecodable GitHub responses remain dispatch and merge refusals."""

import json

import httpx
import pytest

from atc.db import Rejected
from atc.flows import epic_routing, implement
from atc.github import repo_auth
from atc.github.client import GitHubError
from tests.test_action_repo_scope import scoped  # noqa: F401
from tests.test_nested_action_scope import nested  # noqa: F401
from tests.world import APP, CONTROL


@pytest.fixture(params=[b"<html>unavailable</html>", b'{"token":'])
def unreadable(request):
    return request.param


@pytest.fixture
def broken_mint(nested, monkeypatch, unreadable):
    mint = nested.fake._mint

    def response(installation_id, bearer, request):
        if json.loads(request.content).get("permissions") == {"issues": "read"}:
            return httpx.Response(201, content=unreadable)
        return mint(installation_id, bearer, request)

    monkeypatch.setattr(nested.fake, "_mint", response)
    return nested


def test_non_json_relationship_mint_is_a_github_error(broken_mint):
    with pytest.raises(GitHubError, match="unreadable body") as caught:
        repo_auth.relationship_token(
            broken_mint.ctx.svc, 8810, [APP["id"], CONTROL["id"]]
        )
    assert caught.value.__suppress_context__


def test_non_json_relationship_mint_refuses_dispatch(broken_mint):
    with pytest.raises(Rejected) as caught:
        implement.build_job(
            broken_mint.ctx.svc, broken_mint.project, APP["id"], 7, "P1"
        )
    assert str(caught.value) == (
        "could not verify the holds on #7 (parent lookup failed); no new implement run"
    )
    assert broken_mint.jobs == []
    assert broken_mint.fake.writes == []


def test_non_json_relationship_mint_refuses_merge(broken_mint):
    pr = broken_mint.fake.pulls["acme/app", 12]
    assert epic_routing.check_pr(broken_mint.ctx, "acme/app", pr) == (
        "epic-base: lookup unavailable"
    )
    assert not epic_routing.unchanged_pr(broken_mint.ctx, "acme/app", pr)
    assert broken_mint.fake.writes == []


def test_non_json_parent_response_refuses_merge(nested, monkeypatch, unreadable):
    route = nested.fake._plane_route

    def response(method, path, url, bearer, request):
        if path.endswith("/parent"):
            return httpx.Response(200, content=unreadable)
        return route(method, path, url, bearer, request)

    monkeypatch.setattr(nested.fake, "_plane_route", response)
    pr = nested.fake.pulls["acme/app", 12]
    assert epic_routing.check_pr(nested.ctx, "acme/app", pr) == (
        "epic-base: parent lookup unavailable"
    )
    assert not epic_routing.unchanged_pr(nested.ctx, "acme/app", pr)
    assert nested.fake.writes == []
