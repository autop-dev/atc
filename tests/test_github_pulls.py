from unittest.mock import Mock

import pytest

from atc.github import issues, pulls, reads, refs
from atc.github.apps import GitHubApps
from atc.github.client import GitHubClient
from tests import harness
from tests.fakegithub import API, PRIVATE_KEYS, WEB, FakeGitHub

REPO = "acme/app"
DETAIL = """
query PullDetail($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequest(number: $number) {
      id number title state baseRefName headRefName headRefOid isDraft
      mergeable mergeStateStatus body
      autoMergeRequest { enabledAt }
      labels(first: 100) { nodes { name } }
      reviews(last: 100) { nodes { state author { login } commit { oid } } }
      reviewRequests(first: 100) {
        nodes { requestedReviewer { __typename ... on User { login } ... on Team { slug } } }
      }
      commits(last: 1) { nodes { commit { statusCheckRollup {
        contexts(first: 100) { nodes {
          __typename
          ... on CheckRun { databaseId name status conclusion detailsUrl }
          ... on StatusContext { context state }
        } }
      } } } }
    }
  }
}
""".strip()

AUTO_MERGE = """
mutation Arm($id: ID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH}) {
    pullRequest { number }
  }
}
""".strip()

DISABLE_AUTO_MERGE = """
mutation Disarm($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) {
    pullRequest { number }
  }
}
""".strip()


@pytest.fixture
def github():
    fake = FakeGitHub()
    fake.add_installation(
        11,
        "atc",
        {"id": 900, "login": "acme", "type": "Organization"},
        [{"id": 42, "full_name": REPO, "private": True}],
    )
    fake.add_pull(REPO, 12, sha="a" * 40)
    fake.timelines[REPO, 12] = [{"event": "labeled"}]
    client = GitHubClient(api_url=API, web_url=WEB, transport=fake.transport())
    apps = GitHubApps.from_settings(
        harness.settings(None).apps, client, private_keys=PRIVATE_KEYS
    )
    token = apps["atc"].installation_token(11).token
    yield fake, client, token
    client.close()


def test_detail_graph_issues_pull_detail_query(github, monkeypatch):
    _fake, client, token = github
    graphql = Mock(wraps=client.graphql)
    monkeypatch.setattr(client, "graphql", graphql)

    data = pulls.detail_graph(client, token, REPO, 12)

    assert data["repository"]["pullRequest"]["number"] == 12
    graphql.assert_called_once_with(
        DETAIL,
        {"owner": "acme", "name": "app", "number": 12},
        bearer=token,
        what="pullRequest detail",
    )


def test_enable_auto_merge_request():
    client = Mock()
    answer = {"enablePullRequestAutoMerge": {"pullRequest": {"number": 12}}}
    client.graphql.return_value = answer

    assert pulls.enable_auto_merge(client, "token", "PR_node") is answer
    client.graphql.assert_called_once_with(
        AUTO_MERGE,
        {"id": "PR_node"},
        bearer="token",
        what="enablePullRequestAutoMerge",
    )


def test_disable_auto_merge_request():
    client = Mock()
    answer = {"disablePullRequestAutoMerge": {"pullRequest": {"number": 12}}}
    client.graphql.return_value = answer

    assert pulls.disable_auto_merge(client, "token", "PR_node") is answer
    client.graphql.assert_called_once_with(
        DISABLE_AUTO_MERGE,
        {"id": "PR_node"},
        bearer="token",
        what="disablePullRequestAutoMerge",
    )


def test_merge_squash_request_carries_head_sha():
    client = Mock()
    response = Mock()
    client.request.return_value = response
    head = "a" * 40

    assert pulls.merge_squash(client, "token", REPO, 12, head) is response
    client.request.assert_called_once_with(
        "PUT",
        "/repos/acme/app/pulls/12/merge",
        what="PUT /repos/{repo}/pulls/{number}/merge",
        bearer="token",
        json={"merge_method": "squash", "sha": head},
        ok=(200,),
    )


def test_timeline_lists_issue_timeline(github, monkeypatch):
    fake, client, token = github
    paginate = Mock(wraps=client.paginate_list)
    monkeypatch.setattr(client, "paginate_list", paginate)

    assert issues.timeline(client, token, REPO, 12) == fake.timelines[REPO, 12]
    paginate.assert_called_once_with(
        "/repos/acme/app/issues/12/timeline",
        bearer=token,
        what="GET /repos/{repo}/issues/{number}/timeline",
    )


def test_repository_request():
    client = Mock()
    client.request.return_value.json.return_value = {"default_branch": "main"}

    assert reads.repository(client, "token", REPO, what="repository") == {
        "default_branch": "main"
    }
    client.request.assert_called_once_with(
        "GET", "/repos/acme/app", bearer="token", what="repository"
    )


def test_issue_parent_request():
    client = Mock()
    client.request.return_value.json.return_value = {"number": 50}

    assert reads.issue_parent(client, "token", REPO, 12) == {"number": 50}
    client.request.assert_called_once_with(
        "GET",
        "/repos/acme/app/issues/12/parent",
        bearer="token",
        what="GET /repos/{repo}/issues/{number}/parent",
    )


def test_branch_request():
    client = Mock()
    client.request.return_value.json.return_value = {"name": "epic/x"}

    assert refs.branch(client, "token", REPO, "epic/x") == {"name": "epic/x"}
    client.request.assert_called_once_with(
        "GET",
        "/repos/acme/app/branches/epic/x",
        bearer="token",
        what="GET /repos/{repo}/branches/{branch}",
    )


def test_pulls_page_request():
    client = Mock()
    client.request.return_value.json.return_value = []
    params = {"state": "closed", "head": "acme:epic/x"}

    assert pulls.pulls_page(client, "token", REPO, params) == []
    client.request.assert_called_once_with(
        "GET",
        "/repos/acme/app/pulls",
        what="GET /repos/{repo}/pulls",
        bearer="token",
        params=params,
    )


def test_check_runs_request():
    client = Mock()
    client.request.return_value.json.return_value = {"check_runs": []}
    sha = "a" * 40

    assert pulls.check_runs(client, "token", REPO, sha) == {"check_runs": []}
    client.request.assert_called_once_with(
        "GET",
        f"/repos/acme/app/commits/{sha}/check-runs",
        what="GET /repos/{repo}/commits/{sha}/check-runs",
        bearer="token",
        params={"per_page": 100},
    )


def test_workflow_runs_of_request():
    client = Mock()
    client.request.return_value.json.return_value = {"workflow_runs": []}
    params = {"branch": "main", "event": "push", "per_page": 1}

    assert pulls.workflow_runs_of(client, "token", REPO, 456, params) == {
        "workflow_runs": []
    }
    client.request.assert_called_once_with(
        "GET",
        "/repos/acme/app/actions/workflows/456/runs",
        what="GET /repos/{repo}/actions/workflows/{id}/runs",
        bearer="token",
        params=params,
    )


def test_list_path_keeps_query_in_path():
    client = Mock()
    client.paginate_list.return_value = []

    assert (
        issues.list_path(
            client,
            "token",
            REPO,
            "state=open&labels=autop",
            "GET /repos/{repo}/issues?labels=autop",
        )
        == []
    )
    client.paginate_list.assert_called_once_with(
        "/repos/acme/app/issues?state=open&labels=autop",
        bearer="token",
        what="GET /repos/{repo}/issues?labels=autop",
    )


def test_list_params_keeps_params():
    client = Mock()
    client.paginate_list.return_value = []
    params = {"state": "all", "creator": "autop-atc[bot]"}

    assert issues.list_params(client, "token", REPO, params, "issue listing") == []
    client.paginate_list.assert_called_once_with(
        "/repos/acme/app/issues",
        params=params,
        bearer="token",
        what="issue listing",
    )


def test_issues_page_is_one_page():
    client = Mock()
    client.request.return_value.json.return_value = []
    params = {"state": "all", "per_page": 100, "page": 2}

    assert issues.issues_page(client, "token", REPO, params) == []
    client.request.assert_called_once_with(
        "GET",
        "/repos/acme/app/issues",
        what="GET /repos/{repo}/issues",
        bearer="token",
        params=params,
    )
