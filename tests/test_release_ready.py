from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from atc.flows import release_ready

HEAD = "a" * 40
REVIEWER = "autop-reviewer[bot]"


def _family(*, direct="acme/api", story_labels=(), story_state="OPEN", pr=None):
    epic = {
        "ref": "acme/api#1",
        "repo": "acme/api",
        "number": 1,
        "state": "OPEN",
        "labels": {"epic"},
        "labels_complete": True,
        "body": f"Direct repositories: {direct}",
        "parent": None,
        "prs": [],
        "prs_complete": True,
    }
    story = {
        "ref": "acme/api#2",
        "repo": "acme/api",
        "number": 2,
        "state": story_state,
        "labels": set(story_labels),
        "labels_complete": True,
        "body": "",
        "parent": epic["ref"],
        "prs": [
            pr
            or {
                "repo": "acme/api",
                "number": 20,
                "state": "OPEN",
                "is_draft": False,
                "base": "main",
            }
        ],
        "prs_complete": True,
    }
    return [epic, story]


def _detail(
    *,
    approved_sha=HEAD,
    change_request=False,
    base="main",
    default_branch="main",
):
    reviews = [
        {
            "state": "APPROVED",
            "author": {"login": REVIEWER},
            "commit": {"oid": approved_sha},
        }
    ]
    if change_request:
        reviews.append(
            {
                "state": "CHANGES_REQUESTED",
                "author": {"login": "a-person"},
                "commit": {"oid": HEAD},
            }
        )
    return {
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": base,
        "defaultBranchRefName": default_branch,
        "headRefOid": HEAD,
        "reviews": reviews,
    }


def test_approved_direct_story_is_a_candidate_and_approved():
    cards = _family()
    assert release_ready.candidates(cards) == [(cards[1], "acme/api", 20)]
    assert release_ready.approved(_detail(), REVIEWER)


@pytest.mark.parametrize(
    ("case", "candidate", "approval"),
    [
        ("old-head", True, False),
        ("change-request", True, False),
        ("draft", False, True),
        ("epic-base", False, True),
        ("non-direct", False, True),
        ("human-task", False, True),
    ],
)
def test_old_head_change_request_draft_epic_base_non_direct_or_human_task_is_not_labelled(
    case, candidate, approval
):
    pr = {
        "repo": "acme/api",
        "number": 20,
        "state": "OPEN",
        "is_draft": False,
        "base": "main",
    }
    cards = _family(pr=pr)
    detail = _detail()
    if case == "old-head":
        detail = _detail(approved_sha="b" * 40)
    elif case == "change-request":
        detail = _detail(change_request=True)
    elif case == "draft":
        pr["is_draft"] = True
    elif case == "epic-base":
        pr["base"] = "epic/x"
    elif case == "non-direct":
        cards[0]["body"] = "Direct repositories: acme/web"
    elif case == "human-task":
        cards[1]["labels"].add("human-task")
    assert bool(release_ready.candidates(cards)) is candidate
    assert release_ready.approved(detail, REVIEWER) is approval
    assert not (candidate and approval)


def test_labelled_story_is_not_a_candidate():
    assert release_ready.candidates(_family(story_labels={"release-ready"})) == []


def test_incomplete_linked_pr_list_is_retried_before_labelling(monkeypatch):
    cards = _family()
    cards[1]["prs_complete"] = False
    detail = Mock(return_value=_detail())
    plan = Mock(return_value=1)
    monkeypatch.setattr(release_ready.targetmerge, "detail", detail)
    monkeypatch.setattr(release_ready.outbox, "plan", plan)
    sweep = SimpleNamespace(
        project=SimpleNamespace(workspace_id="ws", id="project"),
        svc=SimpleNamespace(
            github=object(),
            database=lambda: SimpleNamespace(transaction=lambda: nullcontext(None)),
        ),
        token="token",
        reviewer_bot=REVIEWER,
        notes=[],
        _repo_id={"acme/api": 1}.get,
    )

    release_ready.sweep_labels(sweep, cards)
    detail.assert_not_called()
    plan.assert_not_called()

    cards[1]["prs_complete"] = True
    release_ready.sweep_labels(sweep, cards)
    detail.assert_called_once_with(sweep.svc.github, sweep.token, "acme/api", 20)
    assert plan.call_count == 1
    assert plan.call_args.args[4][0].payload == {"labels": ["release-ready"]}


@pytest.mark.parametrize("card_index", [0, 1], ids=["epic", "story"])
@pytest.mark.parametrize("complete", [False, None, "missing"])
def test_unknown_labels_are_retried_before_labelling(monkeypatch, card_index, complete):
    cards = _family()
    card = cards[card_index]
    # A human-task label may be beyond the snapshot's first 30 labels.
    card["labels"].update(f"label-{i}" for i in range(30 - len(card["labels"])))
    if complete == "missing":
        del card["labels_complete"]
    else:
        card["labels_complete"] = complete
    detail = Mock(return_value=_detail())
    plan = Mock(return_value=1)
    monkeypatch.setattr(release_ready.targetmerge, "detail", detail)
    monkeypatch.setattr(release_ready.outbox, "plan", plan)
    sweep = SimpleNamespace(
        project=SimpleNamespace(workspace_id="ws", id="project"),
        svc=SimpleNamespace(
            github=object(),
            database=lambda: SimpleNamespace(transaction=lambda: nullcontext(None)),
        ),
        token="token",
        reviewer_bot=REVIEWER,
        notes=[],
        _repo_id={"acme/api": 1}.get,
    )

    release_ready.sweep_labels(sweep, cards)
    detail.assert_not_called()
    plan.assert_not_called()

    card["labels_complete"] = True
    card["labels"].add("human-task")
    release_ready.sweep_labels(sweep, cards)
    detail.assert_not_called()
    plan.assert_not_called()

    card["labels"].remove("human-task")
    release_ready.sweep_labels(sweep, cards)
    detail.assert_called_once_with(sweep.svc.github, sweep.token, "acme/api", 20)
    assert plan.call_count == 1
    assert plan.call_args.args[4][0].payload == {"labels": ["release-ready"]}


def test_approved_pr_must_target_a_known_repository_default_branch():
    assert not release_ready.approved(_detail(base="develop"), REVIEWER)
    assert release_ready.approved(
        _detail(base="develop", default_branch="develop"), REVIEWER
    )
    assert not release_ready.approved(_detail(base="", default_branch=""), REVIEWER)


@pytest.mark.parametrize("repo", [None, "", "web", "acme/web/extra", 42])
def test_missing_or_invalid_linked_pr_repository_is_not_a_candidate(repo):
    cards = _family()
    cards[1]["prs"][0]["repo"] = repo
    assert release_ready.candidates(cards) == []


@pytest.mark.parametrize("linked_approved", [False, True])
def test_sweep_uses_linked_pr_approval_despite_number_collision(
    monkeypatch, linked_approved
):
    cards = _family()
    cards[1]["prs"][0]["repo"] = "acme/web"
    details = {
        ("acme/api", 20): _detail(),
        ("acme/web", 20): _detail(change_request=not linked_approved),
    }
    detail = Mock(side_effect=lambda _gh, _token, repo, n: details[(repo, n)])
    plan = Mock(return_value=1)
    monkeypatch.setattr(release_ready.targetmerge, "detail", detail)
    monkeypatch.setattr(release_ready.outbox, "plan", plan)
    sweep = SimpleNamespace(
        project=SimpleNamespace(workspace_id="ws", id="project"),
        svc=SimpleNamespace(
            github=object(),
            database=lambda: SimpleNamespace(transaction=lambda: nullcontext(None)),
        ),
        token="token",
        reviewer_bot=REVIEWER,
        notes=[],
        _repo_id={"acme/api": 1, "acme/web": 2}.get,
    )

    release_ready.sweep_labels(sweep, cards)

    detail.assert_called_once_with(sweep.svc.github, sweep.token, "acme/web", 20)
    assert plan.call_count == int(linked_approved)
    if linked_approved:
        action = plan.call_args.args[4][0]
        assert (action.repo_id, action.number) == (1, 2)
        assert action.payload == {"labels": ["release-ready"]}

    # Even an approved linked PR must belong to the story's project.
    detail.reset_mock()
    plan.reset_mock()
    sweep._repo_id = {"acme/api": 1}.get
    release_ready.sweep_labels(sweep, cards)
    detail.assert_not_called()
    plan.assert_not_called()


def test_story_without_open_pr_is_stale_only_with_a_complete_pr_list():
    cards = _family(story_labels={"release-ready"})
    story = cards[1]
    story["prs"] = [{"number": 20, "state": "CLOSED"}]
    assert release_ready.stale(cards) == [story]
    story["prs_complete"] = False
    assert release_ready.stale(cards) == []
