"""FR-007 request reconciliation against fake GitHub, without PostgreSQL."""

from types import SimpleNamespace

import pytest

from atc.flows import review_context as rc
from atc.flows import spec_defect
from atc.github import issues, pulls
from atc.github.apps import GitHubApps
from atc.github.client import GitHubClient, GitHubError, GitHubUnavailable
from atc.verdicts import _Poster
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


@pytest.fixture
def poster(world):
    fake, client, _ = world
    fake.add_installation(
        12,
        "reviewer",
        {"id": 900, "login": "acme", "type": "Organization"},
        [{"id": 42, "full_name": REPO, "private": True}],
    )
    apps = GitHubApps.from_settings(
        harness.settings(None).apps, client, private_keys=PRIVATE_KEYS
    )
    packet = {
        "pr": {"number": 12, "head_sha": SHA},
        "files": ["db/migrations/0006.sql"],
        "pr_class": "feature",
    }
    scope = SimpleNamespace(
        job=SimpleNamespace(packet=packet, repo_id=42),
        repo=REPO,
        project_name="P",
        project_config={"obligatory_reviewers": {REPO: ["bob", "acme/db"]}},
        org_login="acme",
        atc_installation_id=11,
        reviewer_installation_id=12,
    )
    return _Poster(SimpleNamespace(github=client, apps=apps), scope, "spec-defect-job")


def defect_verdict():
    return {
        "verdict": {
            "repo": REPO,
            "pr": 12,
            "head_sha": SHA,
            "verdict": "REQUEST_CHANGES",
            "findings": "- [BLOCKING] app.py:1 — production hazard (spec: defect)",
        }
    }


@pytest.mark.parametrize("phase", ["lost-request-response", "before-verdict"])
@pytest.mark.parametrize("answered", ["reviewed", "review_request_removed"])
def test_overlapping_holds_do_not_notify_again_after_human_answers(
    world, poster, monkeypatch, phase, answered
):
    fake, client, _ = world
    real = client.request

    def interrupt(method, path, **kwargs):
        if method == "POST":
            if phase == "lost-request-response" and path.endswith(
                "/requested_reviewers"
            ):
                fake.fail_writes = 1
            elif phase == "before-verdict" and path.endswith("/reviews"):
                raise GitHubUnavailable(503, kwargs["what"])
        return real(method, path, **kwargs)

    monkeypatch.setattr(client, "request", interrupt)
    with pytest.raises(GitHubUnavailable):
        poster.pr_review("succeeded", defect_verdict())
    assert len(requests(fake)) == 1
    assert fake.reviews.get((REPO, 12), []) == []
    fake.timelines[REPO, 12].append(
        {
            "event": answered,
            "user": {"login": "bob"},
            "requested_reviewer": {"login": "bob"},
            "commit_id": SHA,
        }
    )

    monkeypatch.setattr(client, "request", real)
    posted = poster.pr_review("succeeded", defect_verdict())
    assert posted.state == "posted" and posted.spec_defect_hold
    assert not posted.fail_job
    (request,) = requests(fake)
    assert request["body"] == {"reviewers": ["bob"], "team_reviewers": ["db"]}
    (explanation,) = fake.comments[REPO, 12]
    why = explanation["body"]
    assert spec_defect.reason(1).text in why
    assert spec_defect.reason(1).action in why
    policy = issues.restricted_reason(poster.packet["files"])
    assert policy.text in why and policy.action in why
    assert '- `"db/migrations/0006.sql"`' in why
    (review,) = fake.reviews[REPO, 12]
    assert review["body"].startswith(rc.POLICY_HOLD_MARKER)
    assert spec_defect.NOTICE in review["body"]
    assert review["state"] == "CHANGES_REQUESTED"


@pytest.mark.parametrize("refusal", ["no-humans", "draft", "error"])
def test_overlapping_holds_preserve_restricted_policy_on_refusal(
    world, poster, monkeypatch, refusal
):
    fake, client, _ = world
    if refusal == "no-humans":
        poster.scope.project_config = {}
    elif refusal == "draft":
        fake.pulls[REPO, 12]["draft"] = True
    else:
        real = client.request

        def refuse(method, path, **kwargs):
            if method == "POST" and path.endswith("/requested_reviewers"):
                raise GitHubError(422, kwargs["what"])
            return real(method, path, **kwargs)

        monkeypatch.setattr(client, "request", refuse)
    posted = poster.pr_review("succeeded", defect_verdict())
    assert posted.state == "withheld"
    assert posted.fail_job is (refusal != "draft")
    assert requests(fake) == []
    assert fake.reviews.get((REPO, 12), []) == []
