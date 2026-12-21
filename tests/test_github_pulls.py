from unittest.mock import Mock

import pytest

from atc.github import issues, pulls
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
