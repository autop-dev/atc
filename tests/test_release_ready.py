from __future__ import annotations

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
        "body": "",
        "parent": epic["ref"],
        "prs": [
            pr
            or {
                "number": 20,
                "state": "OPEN",
                "is_draft": False,
                "base": "main",
            }
        ],
        "prs_complete": True,
    }
    return [epic, story]


def _detail(*, approved_sha=HEAD, change_request=False):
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
        "headRefOid": HEAD,
        "reviews": reviews,
    }


def test_approved_direct_story_is_a_candidate_and_approved():
    cards = _family()
    assert release_ready.candidates(cards) == [(cards[1], 20)]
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
    pr = {"number": 20, "state": "OPEN", "is_draft": False, "base": "main"}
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


def test_story_without_open_pr_is_stale_only_with_a_complete_pr_list():
    cards = _family(story_labels={"release-ready"})
    story = cards[1]
    story["prs"] = [{"number": 20, "state": "CLOSED"}]
    assert release_ready.stale(cards) == [story]
    story["prs_complete"] = False
    assert release_ready.stale(cards) == []
