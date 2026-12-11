"""`boardsnap.ref_details` reads blocker states per alias: GitHub answers a
deleted or unreadable blocker with a NOT_FOUND error for that alias alone,
and the other refs of the chunk keep their states (example-mail board: one
deleted `Blocked-by: #1257` left every Blocked card on the board waiting)."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from atc.flows import boardrules as rules
from atc.flows import boardsnap
from atc.github.client import GitHubClient, GitHubError

ALIAS = re.compile(
    r'(b\d+): repository\(owner: "[^"]+", name: "[^"]+"\) \{ ?'
    r"issueOrPullRequest\(number: (\d+)\)"
)


def _client(states: dict[int, str], *, errors=None, data=True):
    def handler(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        out, errs = {}, []
        for alias, number in ALIAS.findall(query):
            state = states.get(int(number))
            if state is None:
                out[alias] = {"issueOrPullRequest": None}
                errs.append(
                    {"type": "NOT_FOUND", "path": [alias, "issueOrPullRequest"]}
                )
            else:
                out[alias] = {"issueOrPullRequest": {"state": state}}
        body = {"data": out if data else None}
        if errors is not None:
            errs = errors
        if errs:
            body["errors"] = errs
        return httpx.Response(200, json=body)

    return GitHubClient(transport=httpx.MockTransport(handler))


REFS = {"o/web#1257", "o/web#1259", "o/web#1260", "o/admin#94", "o/web#1381"}


def test_one_deleted_blocker_leaves_only_itself_unknown():
    client = _client({1259: "CLOSED", 1260: "CLOSED", 94: "CLOSED", 1381: "OPEN"})
    states, _, _ = boardsnap.ref_details(client, "t", REFS)
    assert states == {
        "o/web#1259": "CLOSED",
        "o/web#1260": "CLOSED",
        "o/admin#94": "CLOSED",
        "o/web#1381": "OPEN",
    }


def test_closed_blockers_release_despite_a_deleted_one_elsewhere():
    client = _client({1259: "CLOSED", 1260: "CLOSED", 94: "CLOSED", 1381: "OPEN"})
    states, _, _ = boardsnap.ref_details(client, "t", REFS)
    cards = [
        {
            "ref": "o/web#1266",
            "repo": "o/web",
            "number": 1266,
            "card_id": "c1",
            "status": "Blocked",
            "labels": {"P1"},
            "body": "Blocked-by: #1259\nBlocked-by: #1260",
        },
        {
            "ref": "o/web#1258",
            "repo": "o/web",
            "number": 1258,
            "card_id": "c2",
            "status": "Blocked",
            "labels": {"P1"},
            "body": "Blocked-by: #1257",
        },
    ]
    effects = rules.rule_unblock(cards, native={}, states=states)
    # The deleted blocker's dependant stays Blocked: unknown counts as open.
    assert effects == [("set_status", "c1", "Todo"), ("unblocked", "o/web#1266")]


def test_an_error_without_an_alias_path_fails_the_chunk():
    client = _client({1259: "CLOSED"}, errors=[{"type": "RATE_LIMITED"}])
    states, _, _ = boardsnap.ref_details(client, "t", {"o/web#1259"})
    assert states == {}


def test_graphql_aliases_raises_without_data():
    client = _client({}, errors=[{"type": "NOT_FOUND", "path": ["b0"]}], data=False)
    with pytest.raises(GitHubError):
        client.graphql_aliases("query { b0: x }", bearer="t", what="w")
