from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from atc.flows import implementation_hold
from atc.github import issues, pulls, queries
from atc.github.client import GitHubError
from atc.redact import MARK
from atc.solo.repos import register
from tests.test_solo_repos import _solo


@pytest.fixture
def solo(clean_env, db, tmp_path):
    services, workspace, project = _solo(clean_env, db)
    repo_id = register(
        services,
        workspace,
        project.id,
        "product",
        str(tmp_path / "product.git"),
        "main",
    )
    token = services.apps["atc"].installation_token(-1).token
    yield services, repo_id, token
    services.releases.close()


def _create(solo, *, title="Task", body="Body", labels=None):
    services, _, token = solo
    return issues.create_issue(
        services.github,
        token,
        "local/product",
        title=title,
        body=body,
        labels=labels or [],
    )


def test_create_then_read_has_the_fields_callers_read(solo):
    services, repo_id, token = solo
    secret = "ghp_" + "a" * 24
    created = _create(
        solo, title=f"Task {secret}", body=f"Body {secret}", labels=["autop"]
    )

    assert created == {
        "number": 1,
        "title": f"Task {MARK}",
        "body": f"Body {MARK}",
        "state": "open",
        "labels": [{"name": "autop"}],
        "user": {"login": "autop-atc[bot]"},
        "node_id": f"solo-issue-{repo_id}-1",
        "html_url": "",
    }
    assert (
        queries.repository_id(services.apps, services.github, -1, "local/product")
        == repo_id
    )
    assert (
        queries.issue(services.apps, services.github, -1, "local/product", 1) == created
    )
    issues.edit_body(services.github, token, "local/product", 1, "Edited")
    assert issues.issue(services.github, token, "local/product", 1)["body"] == "Edited"
    issues.close_issue(services.github, token, "local/product", 1)
    assert issues.issue(services.github, token, "local/product", 1)["state"] == "closed"


def test_labels_add_remove_and_absent_removal(solo):
    services, _, token = solo
    _create(solo, labels=["one"])
    issues.ensure_label(services.github, token, "local/product", "two", "fff", "")
    issues.add_labels(services.github, token, "local/product", 1, ["two", "one"])
    pulls.add_labels(services.github, token, "local/product", 1, ["three"])
    issues.remove_label(services.github, token, "local/product", 1, "one")
    issues.remove_label(services.github, token, "local/product", 1, "absent")

    found = issues.issue(services.github, token, "local/product", 1)
    assert found["labels"] == [{"name": "three"}, {"name": "two"}]


def test_comments_post_list_and_find_comment(solo):
    services, _, token = solo
    _create(solo)
    first = issues.comment(services.github, token, "local/product", 1, "marker")
    second = pulls.post_comment(
        services.github,
        token,
        "local/product",
        1,
        "secret " + "sk-" + "a" * 24,
    )

    assert first["id"] < second["id"]
    assert first["issue_url"] == "/repos/local/product/issues/1"
    assert second["body"] == f"secret {MARK}"
    assert pulls.issue_comments(services.github, token, "local/product", 1) == [
        first,
        second,
    ]
    assert (
        pulls.issue_comment(services.github, token, "local/product", first["id"])
        == first
    )
    assert (
        issues.find_comment(
            services.github,
            token,
            "local/product",
            1,
            "marker",
            "autop-atc[bot]",
        )
        == first
    )


def test_long_bodies_and_comments_round_trip(solo):
    services, _, token = solo
    issue_body = "issue body\n" + "a" * 9_000 + "\nSpec: trailing"
    edited_body = "edited body\n" + "b" * 9_000 + "\nBlocked-by: trailing"
    marker = "<!-- trailing-marker -->"
    comment_body = "comment\n" + "c" * 9_000 + "\n" + marker

    created = _create(solo, body=issue_body)
    assert created["body"] == issue_body

    edited = issues.edit_body(
        services.github, token, "local/product", created["number"], edited_body
    )
    assert edited["body"] == edited_body

    posted = issues.comment(
        services.github, token, "local/product", created["number"], comment_body
    )
    assert posted["body"] == comment_body
    assert (
        issues.find_comment(
            services.github,
            token,
            "local/product",
            created["number"],
            marker,
            "autop-atc[bot]",
        )
        == posted
    )


def test_hold_check_reads_verified_no_blockers(solo):
    services, _, token = solo
    _create(solo)

    assert issues.blocked_by(services.github, token, "local/product", 1) == []
    assert implementation_hold.check(services.github, token, "local/product", 1) == ""


def test_pull_number_read_as_issue_carries_the_marker(solo, db):
    services, repo_id, token = solo
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO forge_items "
            "(repo_id, number, kind, title, body, state, author, node_id, draft) "
            "VALUES (%s, 7, 'pull', 'Change', '', 'open', 'local', 'pull-7', TRUE)",
            (repo_id,),
        )

    found = issues.issue(services.github, token, "local/product", 7)
    assert found["pull_request"] == {}


def test_unknown_number_is_404(solo):
    services, _, token = solo
    with pytest.raises(GitHubError) as missing:
        issues.issue(services.github, token, "local/product", 404)
    assert missing.value.status == 404
    assert (
        queries.issue(services.apps, services.github, -1, "local/product", 404) is None
    )


def test_numbers_are_sequential_under_concurrent_creates(solo):
    services, _, token = solo

    def create(index):
        return issues.create_issue(
            services.github,
            token,
            "local/product",
            title=f"Task {index}",
            body="",
            labels=[],
        )["number"]

    with ThreadPoolExecutor(max_workers=8) as workers:
        numbers = list(workers.map(create, range(12)))

    assert sorted(numbers) == list(range(1, 13))
