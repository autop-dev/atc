"""FR-007 request reconciliation against fake GitHub, without PostgreSQL."""

import pytest

from atc.flows import spec_defect
from atc.github import pulls
from atc.github.apps import GitHubApps
from atc.github.client import GitHubClient, GitHubUnavailable
from tests import harness
from tests.fakegithub import API, PRIVATE_KEYS, WEB, FakeGitHub

REPO = "acme/app"
SHA = "a" * 40
BOT = "autop-atc[bot]"


@pytest.fixture
def world():
    fake = FakeGitHub()
    fake.add_installation(
        11,
        "atc",
        {"id": 900, "login": "acme", "type": "Organization"},
        [{"id": 42, "full_name": REPO, "private": True}],
    )
    fake.add_pull(REPO, 12, sha=SHA)
    client = GitHubClient(api_url=API, web_url=WEB, transport=fake.transport())
    apps = GitHubApps.from_settings(
        harness.settings(None).apps, client, private_keys=PRIVATE_KEYS
    )
    token = apps["atc"].installation_token(11).token

    def request(reviewers=("bob",), head=SHA):
        return pulls.request_reviewers(
            client,
            token,
            REPO,
            12,
            list(reviewers),
            reason=spec_defect.reason(1),
            author=BOT,
            head=head,
            once_per_head=True,
        )

    yield fake, client, request
    client.close()


def requests(fake):
    return [w for w in fake.writes if w["what"] == "requested_reviewers"]


@pytest.mark.parametrize("reviewers", [("@Bob",), ("acme/DB",), ("bob", "acme/db")])
def test_lost_request_response_is_reconciled(world, monkeypatch, reviewers):
    fake, client, request = world
    real = client.request

    def lose_response(method, path, **kwargs):
        if method == "POST" and path.endswith("/requested_reviewers"):
            fake.fail_writes = 1
        return real(method, path, **kwargs)

    monkeypatch.setattr(client, "request", lose_response)
    with pytest.raises(GitHubUnavailable):
        request(reviewers)
    assert len(requests(fake)) == 1
    assert request(reviewers) is True
    assert len(requests(fake)) == 1
    assert len(fake.comments[REPO, 12]) == 1


@pytest.mark.parametrize(
    "phase", ["before-explanation", "explanation", "before-request"]
)
def test_explanation_without_request_does_not_suppress_retry(world, monkeypatch, phase):
    fake, client, request = world
    real = client.request

    def interrupt(method, path, **kwargs):
        suffix = "/requested_reviewers" if phase == "before-request" else "/comments"
        if method == "POST" and path.endswith(suffix):
            if phase == "explanation":
                fake.fail_writes = 1
            else:
                raise GitHubUnavailable(503, kwargs["what"])
        return real(method, path, **kwargs)

    monkeypatch.setattr(client, "request", interrupt)
    with pytest.raises(GitHubUnavailable):
        request()
    assert requests(fake) == []
    monkeypatch.setattr(client, "request", real)
    assert request() is True
    assert len(requests(fake)) == 1


def test_fulfilled_or_removed_request_is_not_repeated_but_new_head_is(world):
    fake, _, request = world
    assert request() is True
    fake.timelines[REPO, 12].extend(
        [
            {"event": "reviewed", "user": {"login": "bob"}, "commit_id": SHA},
            {"event": "review_request_removed", "requested_reviewer": {"login": "bob"}},
        ]
    )
    assert request() is True
    assert len(requests(fake)) == 1
    moved = "b" * 40
    fake.pulls[REPO, 12]["head"]["sha"] = moved
    assert request(head=moved) is True
    assert len(requests(fake)) == 2


@pytest.mark.parametrize("case", ["prior-head", "foreign-actor", "missing-team"])
def test_unrelated_or_partial_request_history_does_not_count(world, case):
    fake, _, request = world
    assert request(("bob", "acme/db")) is True
    events = fake.timelines[REPO, 12]
    if case == "prior-head":
        events[:] = events[1:] + events[:1]
    elif case == "foreign-actor":
        for event in events[1:]:
            event["actor"] = {"login": "mallory"}
    else:
        events.pop()
    assert request(("bob", "acme/db")) is True
    assert len(requests(fake)) == 2


@pytest.mark.parametrize(
    "case", ["unavailable", "missing-anchor", "foreign-anchor", "truncated"]
)
def test_incomplete_reconciliation_never_repeats_request(world, monkeypatch, case):
    fake, client, request = world
    assert request() is True
    if case == "unavailable":
        real = client.request

        def down(method, path, **kwargs):
            if path.endswith("/timeline"):
                raise GitHubUnavailable(503, kwargs["what"])
            return real(method, path, **kwargs)

        monkeypatch.setattr(client, "request", down)
    elif case == "missing-anchor":
        fake.timelines[REPO, 12].pop(0)
    elif case == "foreign-anchor":
        fake.timelines[REPO, 12][0]["user"] = {"login": "mallory"}
    else:
        fake.timelines[REPO, 12].extend({"event": "committed"} for _ in range(3000))
    with pytest.raises(GitHubUnavailable):
        request()
    assert len(requests(fake)) == 1


def test_request_history_is_read_across_pages(world):
    fake, _, request = world
    fake.timelines[REPO, 12] = [{"event": "committed"} for _ in range(100)]
    assert request() is True
    assert request() is True
    assert len(requests(fake)) == 1
