from unittest.mock import Mock

import pytest

from atc.github import boardreads, issues


def test_issue_details_query_per_chunk():
    client = Mock()
    answer = {
        "i0": {"issue": {"number": 12}},
        "i1": {"issue": {"number": 34}},
    }
    client.graphql.return_value = answer

    assert (
        boardreads.issue_details(client, "token", ["acme/app#12", "acme/service#34"])
        is answer
    )
    query = client.graphql.call_args.args[0]
    assert 'i0: repository(owner: "acme", name: "app") {' in query
    assert "issue(number: 12)" in query
    assert 'i1: repository(owner: "acme", name: "service") {' in query
    assert "issue(number: 34)" in query
    client.graphql.assert_called_once_with(
        query, {}, bearer="token", what="issue details"
    )


def test_open_pulls_page_cursor():
    client = Mock()
    answer = {"repository": {"pullRequests": {"nodes": []}}}
    client.graphql.return_value = answer

    assert (
        boardreads.open_pulls_page(client, "token", "acme", "app", "cursor-1") is answer
    )
    client.graphql.assert_called_once_with(
        boardreads._OPEN_PRS,
        {"owner": "acme", "name": "app", "cursor": "cursor-1"},
        bearer="token",
        what="open pull requests",
    )


def test_blocker_states_returns_data_and_failed():
    client = Mock()
    answer = ({"b0": {"issueOrPullRequest": None}}, {"b0"})
    client.graphql_aliases.return_value = answer

    assert boardreads.blocker_states(client, "token", ["acme/app#12"]) is answer
    client.graphql_aliases.assert_called_once_with(
        'query RefStates {\nb0: repository(owner: "acme", name: "app") '
        "{ issueOrPullRequest(number: 12) "
        "{ ... on Issue { state labels(first: 50) { nodes { name } } } "
        "... on PullRequest { state } } }\n}",
        bearer="token",
        what="blocker states",
    )


def test_blocker_states_rejects_malformed_ref():
    client = Mock()

    with pytest.raises(boardreads.SnapshotError, match="malformed ref"):
        boardreads.blocker_states(client, "token", ['acme/app") { evil }#12'])

    client.graphql_aliases.assert_not_called()


def test_blocked_by_items_lists_dependencies():
    client = Mock()
    rows = [{"number": 11}, {"number": 12}]
    client.paginate_list.return_value = rows

    assert issues.blocked_by(client, "token", "acme/app", 10) is rows
    client.paginate_list.assert_called_once_with(
        "/repos/acme/app/issues/10/dependencies/blocked_by",
        bearer="token",
        what="GET /repos/{repo}/issues/{n}/dependencies/blocked_by",
    )


def test_timeline_keeps_caller_limit():
    client = Mock()
    rows = [{"event": "labeled"}]
    client.paginate_list.return_value = rows

    assert issues.timeline(client, "token", "acme/app", 10, limit=1000) is rows
    client.paginate_list.assert_called_once_with(
        "/repos/acme/app/issues/10/timeline",
        bearer="token",
        what="GET /repos/{repo}/issues/{number}/timeline",
        limit=1000,
    )
