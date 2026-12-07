"""Plan the release-ready label for approved direct stories."""

from __future__ import annotations

from atc.flows import boardrules as rules
from atc.flows import mergepolicy, targetmerge
from atc.store import actions as outbox

HUMAN_TASK = "human-task"


def candidates(cards: list[dict]) -> list[tuple[dict, str, int]]:
    """Unlabelled direct stories with one eligible open linked PR."""
    out = []
    for epic in cards:
        if (
            epic.get("state") != "OPEN"
            or epic.get("labels_complete") is not True
            or rules.EPIC_LABEL not in epic.get("labels", ())
            or HUMAN_TASK in epic.get("labels", ())
        ):
            continue
        direct = rules.direct_repos(
            epic.get("body") or "", rules._owner(epic.get("repo") or "")
        )
        if not direct:
            continue
        names = {repo.casefold() for repo in direct}
        for story in cards:
            repo = story.get("repo") or ""
            if (
                story.get("parent") != epic.get("ref")
                or story.get("state") != "OPEN"
                or story.get("labels_complete") is not True
                or story.get("prs_complete") is not True
                or HUMAN_TASK in story.get("labels", ())
                or rules.READY_LABEL in story.get("labels", ())
                or repo.casefold() not in names
            ):
                continue
            opened = [p for p in story.get("prs") or () if p.get("state") == "OPEN"]
            if len(opened) != 1:
                continue
            pr = opened[0]
            if (
                pr.get("is_draft")
                or str(pr.get("base") or "").startswith("epic/")
                or type(pr.get("number")) is not int
            ):
                continue
            pr_repo = pr.get("repo")
            if not isinstance(pr_repo, str) or not rules.valid_ref(
                f"{pr_repo}#{pr['number']}"
            ):
                continue
            out.append((story, pr_repo, pr["number"]))
    return out


def approved(pr: dict | None, reviewer_bot: str) -> bool:
    """The reviewer App approved this default-branch PR's current head."""
    if (
        not isinstance(pr, dict)
        or str(pr.get("state") or "").upper() != "OPEN"
        or pr.get("isDraft") is not False
        or not isinstance(pr.get("defaultBranchRefName"), str)
        or not pr["defaultBranchRefName"]
        or pr.get("baseRefName") != pr["defaultBranchRefName"]
    ):
        return False
    head = str(pr.get("headRefOid") or "")
    latest = mergepolicy.latest_reviews(pr.get("reviews"))
    reviewer = mergepolicy.login_key(reviewer_bot)
    return (
        bool(head)
        and latest.get(reviewer) == ("APPROVED", head)
        and all(state != "CHANGES_REQUESTED" for state, _sha in latest.values())
    )


def stale(cards: list[dict]) -> list[dict]:
    """Labelled open stories whose complete linked-PR list has no open PR."""
    return [
        card
        for card in cards
        if card.get("state") == "OPEN"
        and rules.READY_LABEL in card.get("labels", ())
        and card.get("prs_complete") is True
        and not any(pr.get("state") == "OPEN" for pr in card.get("prs") or ())
    ]


def sweep_labels(sweep, cards: list[dict]) -> None:
    """Read eligible PR details and durably plan label changes."""
    ws, pid = sweep.project.workspace_id, sweep.project.id
    for story, pr_repo, number in candidates(cards):
        repo = story["repo"]
        repo_id = sweep._repo_id(repo)
        if repo_id is None or sweep._repo_id(pr_repo) is None:
            continue
        pr = targetmerge.detail(sweep.svc.github, sweep.token, pr_repo, number)
        if pr is None:
            sweep.notes.append(f"{story['ref']}: release-ready check unreadable")
            continue
        if not approved(pr, sweep.reviewer_bot):
            continue
        head = str(pr["headRefOid"])
        action = outbox.Planned(
            kind="label",
            dedup=f"release-ready:{repo_id}#{story['number']}:{head}",
            repo_id=repo_id,
            number=story["number"],
            payload={"labels": [rules.READY_LABEL]},
        )
        with sweep.svc.database().transaction() as conn:
            planned = outbox.plan(
                conn,
                ws,
                pid,
                f"release-ready:{repo_id}#{story['number']}",
                [action],
                rearm=("done",),
            )
        if planned:
            sweep.notes.append(f"{story['ref']}: release-ready")

    for story in stale(cards):
        repo_id = sweep._repo_id(story["repo"])
        if repo_id is None:
            continue
        action = outbox.Planned(
            kind="unlabel",
            dedup=f"release-ready-clear:{repo_id}#{story['number']}:{sweep.id}",
            repo_id=repo_id,
            number=story["number"],
            payload={"label": rules.READY_LABEL},
        )
        with sweep.svc.database().transaction() as conn:
            outbox.plan(
                conn,
                ws,
                pid,
                f"release-ready:{repo_id}#{story['number']}",
                [action],
            )
