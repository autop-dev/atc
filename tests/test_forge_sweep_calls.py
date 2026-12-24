from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from atc import orphans
from atc.flows import sweep
from atc.github import issues, reads, refs
from atc.github.client import GitHubError


def response(body):
    answer = Mock()
    answer.json.return_value = body
    return answer


def test_rate_limit_request():
    client = Mock()
    body = {"resources": {"graphql": {"remaining": 1000}}}
    client.request.return_value = response(body)

    assert reads.rate_limit(client, "token") is body
    client.request.assert_called_once_with(
        "GET", "/rate_limit", what="GET /rate_limit", bearer="token"
    )


def test_remove_sub_issue_request():
    client = Mock()

    refs.remove_sub_issue(client, "token", "acme/app", 12, 34)

    client.request.assert_called_once_with(
        "DELETE",
        "/repos/acme/app/issues/12/sub_issue",
        what="DELETE /repos/{repo}/issues/{number}/sub_issue",
        bearer="token",
        json={"sub_issue_id": 34},
        ok=(200, 204),
    )


def test_add_sub_issue_raw_request():
    client = Mock()

    refs.add_sub_issue_raw(client, "token", "acme/app", 12, 34)

    client.request.assert_called_once_with(
        "POST",
        "/repos/acme/app/issues/12/sub_issues",
        what="POST /repos/{repo}/issues/{number}/sub_issues",
        bearer="token",
        json={"sub_issue_id": 34},
        ok=(200, 201),
    )


def test_hold_reads_use_caller_path():
    client = Mock()
    issue_body = {"number": 7}
    dependencies = [{"number": 9}]
    client.request.side_effect = [response(issue_body), response(dependencies)]

    assert issues.hold_issue(client, "token", "custom/issues/7") is issue_body
    assert (
        issues.hold_dependencies(
            client, "token", "custom/issues/7/dependencies/blocked_by", 3
        )
        is dependencies
    )
    assert client.request.call_args_list == [
        call(
            "GET",
            "/custom/issues/7",
            bearer="token",
            what="GET implementation issue hold",
        ),
        call(
            "GET",
            "/custom/issues/7/dependencies/blocked_by",
            bearer="token",
            params={"per_page": 100, "page": 3},
            what="GET implementation dependencies",
        ),
    ]


def test_sub_issue_repair_failure_makes_no_further_request(monkeypatch):
    client = Mock()
    failure = GitHubError(422, "remove refused")
    client.request.side_effect = failure
    monkeypatch.setattr(issues, "issue", lambda *_: {"id": 34})
    monkeypatch.setattr(
        reads,
        "issue_parent",
        lambda *_: {
            "number": 12,
            "repository_url": "https://api.github.test/repos/acme/app",
        },
    )
    monkeypatch.setattr(
        reads, "root_epic", lambda *_: {"repo": "acme/app", "number": 10}
    )
    subject = SimpleNamespace(
        svc=SimpleNamespace(github=client),
        token="token",
    )

    assert sweep.Sweep._reparent(subject, "acme/app#34") is False
    client.request.assert_called_once_with(
        "DELETE",
        "/repos/acme/app/issues/12/sub_issue",
        what="DELETE /repos/{repo}/issues/{number}/sub_issue",
        bearer="token",
        json={"sub_issue_id": 34},
        ok=(200, 204),
    )


def test_blocked_by_refusal_reaches_same_handler():
    client = Mock()
    client.paginate_list.return_value = []
    failure = GitHubError(403, "dependency refused")
    client.request.side_effect = failure
    ctx = SimpleNamespace(
        svc=SimpleNamespace(github=client),
        token="token",
        repo="acme/app",
    )

    with pytest.raises(GitHubError) as caught:
        orphans._depends(ctx, SimpleNamespace(number=7), {"id": 99})

    assert caught.value is failure
    client.paginate_list.assert_called_once_with(
        "/repos/acme/app/issues/7/dependencies/blocked_by",
        bearer="token",
        what="GET /repos/{repo}/issues/{n}/dependencies/blocked_by",
    )
    client.request.assert_called_once_with(
        "POST",
        "/repos/acme/app/issues/7/dependencies/blocked_by",
        what="POST /repos/{repo}/issues/{n}/dependencies/blocked_by",
        bearer="token",
        json={"issue_id": 99},
        ok=(200, 201),
    )
