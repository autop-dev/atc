"""Spec 012 (control C36, C14): a multi-repository epic releases as one
coordinated set from the shared `epic/<slug>` branch of each repository.

The pure half (`boardrules.integration_repos` / `single_repo_release` /
`rule_finalize_epic`, `release_set`) and the sweep against the fake GitHub:
the release set from branch evidence checked against `Integration
repositories:`, one finalize per repository with the epic's location behind
protocol 11, the status table on the epic and every release PR, `Release
order:` holding a merge until its predecessors merged and deployed, the
plane's close once every release merged, a story closing only when all its
PRs merged, and one escalation (never a retry every sweep) for a refusal.
"""

from __future__ import annotations

import re

import pytest

from atc import protocol
from atc.flows import boardrules as rules
from atc.flows import (
    deploy_gate,
    epic_findings,
    epic_release_hold,
    findings_gate,
    release_order,
    release_set,
)
from atc.store import counters
from tests.conftest import requires_db
from tests.test_boardrules import card, pr
from tests.test_deploy_gate import _approve
from tests.test_sweep import SCHEDULED, fast_poll, issue, jobs, run_sweep  # noqa: F401
from tests.world import APP, CONTROL, SHA, World, run

BRANCH = "epic/x"
ATC = {"id": 8803, "full_name": "acme/atc", "private": True}
RUNNER = {"id": 8804, "full_name": "acme/runner", "private": True}
WEB = {"id": 8805, "full_name": "acme/web", "private": True}
DOCS = {
    "id": 8811,
    "full_name": "acme/docs",
    "private": True,
    "node_id": "R_docs",
    "default_branch": "main",
}
MERGE_SHA = "f" * 40


# ── the pure half ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Integration branch: `epic/x`", None),
        ("Integration repositories: `autop-dev/web`.", ["autop-dev/web"]),
        (
            "Integration repositories: autop-dev/web, `autop-dev/atc`, autop-dev/WEB.",
            ["autop-dev/web", "autop-dev/atc"],
        ),
        ("Integration repository: autop-dev/runner", ["autop-dev/runner"]),
        ("Integration repositories: (to be decided)", []),
        # atc#9: prose after the list on the same line names no repository.
        (
            "Integration repositories: `autop-dev/atc`, `autop-dev/runner`. "
            "Merge actual current main/release bases without force-pushing.",
            ["autop-dev/atc", "autop-dev/runner"],
        ),
        (
            "Integration repositories: acme/site.io, acme/api. See a/b.",
            [
                "acme/site.io",
                "acme/api",
            ],
        ),
    ],
)
def test_integration_repos_line(body, expected):
    assert rules.integration_repos(body) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # atc#59: bare names, qualified by the epic's own organisation.
        (
            "Integration repositories: atc, runner",
            ["autop-dev/atc", "autop-dev/runner"],
        ),
        (
            "Integration repositories: `atc` and `web`.",
            ["autop-dev/atc", "autop-dev/web"],
        ),
        # A bare name beside a qualified one is qualified too, so the line
        # never reads shorter than written ("unlisted" for a listed repo).
        (
            "Integration repositories: atc, autop-dev/runner",
            ["autop-dev/atc", "autop-dev/runner"],
        ),
        # Prose is never a list of bare names.
        ("Integration repositories: to be decided", []),
        ("Integration repositories: (to be decided)", []),
        ("Integration repositories: autop-dev/atc, see below", ["autop-dev/atc"]),
        # A placeholder is unreadable, not `autop-dev/none` (escalated as such).
        ("Integration repositories: none", []),
        ("Integration repositories: `TBD`.", []),
        ("Integration repositories: n/a", []),
        ("Integration repositories: atc, tbd", []),
        # Only a spaced "and" separates; a hyphenated name stays whole.
        (
            "Integration repositories: acme/brand-and-co and acme/api",
            ["acme/brand-and-co", "acme/api"],
        ),
    ],
)
def test_integration_repos_qualifies_bare_names(body, expected):
    assert rules.integration_repos(body, "autop-dev") == expected
    # Without an owner, bare names stay unreadable (the escalation remains).
    if "/" not in body:
        assert rules.integration_repos(body) == []


def control_family(body: str, *, merged_in: str = "acme/app"):
    epic = card(
        repo="acme/control",
        number=1,
        status="In Progress",
        subs_total=1,
        subs_closed=1,
        body=f"Integration branch: `{BRANCH}`\n{body}",
    )
    sub = card(
        repo="acme/control",
        number=2,
        state="CLOSED",
        status="Done",
        parent="acme/control#1",
        prs=[pr(number=21, repo=merged_in, state="MERGED", base=BRANCH)],
    )
    return [epic, sub]


@pytest.mark.parametrize(
    "line", ["Integration repositories: `acme/app`.", "", "Integration repositories:"]
)
def test_an_epic_released_elsewhere_is_a_coordinated_release(line):
    assert rules.rule_finalize_epic(control_family(line)) == [
        ("epic_release", "acme/control", 1, BRANCH, "c1")
    ]


def test_a_single_repo_epic_keeps_todays_effect():
    family = control_family("", merged_in="acme/control")
    assert rules.rule_finalize_epic(family) == [
        ("epic_finalize", "acme/control", 1, BRANCH, "c1")
    ]
    listed = control_family(
        "Integration repositories: `acme/control`.", merged_in="acme/control"
    )
    assert rules.rule_finalize_epic(listed)[0][0] == "epic_finalize"


def test_a_held_epic_release_posts_nothing():
    family = control_family("Integration repositories: `acme/app`")
    family[0]["labels"] = {"needs-human"}
    assert rules.rule_finalize_epic(family) == [
        ("note", "acme/control#1: needs-human — epic release held")
    ]


TARGETS = ["acme/atc", "acme/runner", "acme/web"]


@pytest.mark.parametrize(
    ("line", "order", "why"),
    [
        ("", [], None),
        ("Release order: atc → runner → web", TARGETS, None),
        ("Release order: `acme/atc` -> acme/web.", ["acme/atc", "acme/web"], None),
        ("Release order: atc → mobile", [], "names `mobile`"),
        ("Release order: atc, acme/atc", [], "names `acme/atc` twice"),
    ],
)
def test_release_order_line(line, order, why):
    got, problem = release_set.parse_order(line, TARGETS)
    assert got == order
    assert (problem is None) if why is None else why in problem


def test_a_release_waits_until_its_predecessors_merged_and_deployed():
    states = {
        "acme/atc": {"state": "merged", "deployed": False},
        "acme/runner": {"state": "open"},
    }
    assert release_set.waits(TARGETS, "acme/runner", states) == ["acme/atc"]
    states["acme/atc"]["deployed"] = True
    assert release_set.waits(TARGETS, "acme/runner", states) == []
    assert release_set.waits(TARGETS, "acme/web", states) == ["acme/runner"]
    assert release_set.waits([], "acme/web", states) == []


def test_the_status_table_names_every_sibling():
    body = release_set.render(
        "acme/control#1",
        BRANCH,
        TARGETS,
        ["acme/atc", "acme/runner"],
        {
            "acme/atc": {"state": "merged", "pr": 7, "deployed": True},
            "acme/runner": {"state": "open", "pr": 8},
            "acme/web": {"state": "ready"},
        },
    )
    assert "1 of 3 repositories released" in body
    assert "- [x] `acme/atc` — acme/atc#7 merged, deployed" in body
    assert "- [ ] `acme/runner` — acme/runner#8 open, awaiting approval" in body
    assert "- [ ] `acme/web` — release PR not opened yet" in body
    assert body.endswith(release_set.marker("acme/control#1"))


# ── the sweep ────────────────────────────────────────────────────────────────


def _epic(fake, line: str, *, merged_in=("acme/app",)) -> None:
    """acme/control#1: an epic with one closed child per repository in
    `merged_in`, each merged into `epic/x` there (a qualified closing ref)."""
    fake.issues[("acme/control", 1)] = issue(
        1,
        "epic",
        title="Fallback-runtime claims",
        body=(
            "Delivers X.\n\n<!-- autop:x -->\n## Stories\n"
            f"- [ ] acme/app — US1\n\nIntegration branch: `{BRANCH}`\n{line}"
        ),
    )
    fake.subs[("acme/control", 1)] = []
    fake.add_card("acme", 1, "acme/control", 1, status="In Progress")
    for n, repo in enumerate(merged_in, start=2):
        fake.issues[("acme/control", n)] = issue(n, "P1", state="closed")
        fake.subs[("acme/control", 1)].append({"number": n, "state": "closed"})
        fake.parents[("acme/control", n)] = fake.issues[("acme/control", 1)]
        child = fake.add_pull(repo, 20 + n, sha=SHA, ref=f"feat/issue-{n}", base=BRANCH)
        child.update(closes=[f"acme/control#{n}"], merged=True, state="closed")
        fake.add_card("acme", 1, "acme/control", n, status="Done")


def _merged(fake, repo: str, number: int, sha: str = MERGE_SHA) -> None:
    pull = fake.pulls.get((repo, number))
    if pull is not None:
        pull.update(state="closed", merged=True, merge_commit_sha=sha)
        # GitHub closes natively linked stories on a default-branch merge.
        # Direct release tests must advance the issue as well as the PR.
        if pull["base"]["ref"] == "main":
            for ref in pull.get("closes", []):
                issue_repo, _, issue_number = str(ref).rpartition("#")
                story = fake.issues.get((issue_repo or repo, int(issue_number)))
                if story is not None:
                    story["state"] = "closed"
    fake.pull_list.setdefault(repo, []).append(
        {
            "number": number,
            "merged_at": "2026-10-07T00:00:00Z",
            "merge_commit_sha": sha,
            "head": {
                "ref": BRANCH,
                "sha": str(((pull or {}).get("head") or {}).get("sha") or ""),
            },
            "base": {"ref": "main"},
        }
    )


def _rows(api):
    with api.db.transaction() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT id, repo_id, target, state, packet FROM jobs "
                "WHERE kind = 'epic_finalize' ORDER BY repo_id"
            ).fetchall()
        ]


def _done(api):
    with api.db.transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'succeeded' WHERE kind = 'epic_finalize'")


def _escalations(fake) -> list[dict]:
    return [
        c
        for c in fake.comments.get(("acme/control", 1), [])
        if "Epic release" in c["body"] and "**Epic release**" not in c["body"]
    ]


def _table(fake, repo: str, number: int) -> str:
    found = [
        c["body"]
        for c in fake.comments.get((repo, number), [])
        if release_set.marker("acme/control#1") in c["body"]
    ]
    assert len(found) == 1, found
    return found[0]


def _labels(fake) -> set[str]:
    return {x["name"] for x in fake.issues[("acme/control", 1)]["labels"]}


def _direct_epic(
    api,
    *,
    integration: bool = True,
    direct: tuple[str, ...] = ("acme/docs",),
    order: str = "",
    blocker: bool = False,
    stories_closed: bool = False,
    without_pr: bool = False,
    unused: bool = False,
):
    """A releasable epic with one integration story and/or direct stories."""
    world = World(
        api,
        {**SCHEDULED, "automerge": {"target": [{"base": "main"}]}},
        extra_repos=(DOCS,),
    )
    lines = [f"Integration branch: `{BRANCH}`"]
    if integration:
        lines.append("Integration repositories: acme/app")
    lines.append("Direct repositories: " + ", ".join(direct))
    if order:
        lines.append(f"Release order: {order}")
    if blocker:
        lines.append("Blocked-by: acme/control#9")
    parent = issue(1, "epic", title="Direct release", body="\n".join(lines))
    parent["repository_url"] = "https://api.github.test/repos/acme/control"
    fake = api.fake
    fake.issues[("acme/control", 1)] = parent
    fake.subs[("acme/control", 1)] = []
    fake.add_card("acme", 1, "acme/control", 1, status="In Progress")
    if integration:
        story = issue(2, "P1", state="closed")
        story["repository_url"] = "https://api.github.test/repos/acme/app"
        fake.issues[("acme/app", 2)] = story
        fake.parents[("acme/app", 2)] = parent
        fake.subs[("acme/control", 1)].append(story)
        pull = fake.add_pull("acme/app", 22, sha=SHA, ref="feat/issue-2", base=BRANCH)
        pull.update(closes=[2], merged=True, state="closed")
        fake.add_card("acme", 1, "acme/app", 2, status="Done")
        fake.branches.add(("acme/app", BRANCH))
    if unused:
        return world
    for offset, repo in enumerate(direct, start=5):
        story = issue(offset, "P1", state="closed" if stories_closed else "open")
        story["repository_url"] = f"https://api.github.test/repos/{repo}"
        fake.issues[(repo, offset)] = story
        fake.parents[(repo, offset)] = parent
        fake.subs[("acme/control", 1)].append(story)
        if not without_pr:
            pull = fake.add_pull(
                repo,
                offset + 2,
                sha=SHA,
                ref=f"feat/issue-{offset}",
                base="main",
            )
            pull["closes"] = [offset]
        fake.add_card(
            "acme",
            1,
            repo,
            offset,
            status="Done" if stories_closed else "Ready for Review",
        )
    if blocker:
        fake.issues[("acme/control", 9)] = issue(9, "human-task")
    return world


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


@requires_db
def test_an_epic_in_control_releases_once_in_its_product_repo(world, api):
    fake = api.fake
    _epic(fake, "Integration repositories: `acme/app`.")
    fake.branches.add(("acme/app", BRANCH))
    report = run_sweep(world)
    (job,) = _rows(api)
    assert job["repo_id"] == APP["id"] and job["target"] == "acme/control#1"
    packet = job["packet"]
    assert packet["issue"] == 1 and packet["branch"] == BRANCH
    assert packet["epic_repo"] == "acme/control"
    assert packet["epic_repo_id"] == CONTROL["id"]
    assert packet["closes"] is True and packet["release_repos"] == ["acme/app"]
    assert packet["epic_title"] == "Fallback-runtime claims"
    assert packet["epic_excerpt"] == "Delivers X.\n\n## Stories\n- [ ] acme/app — US1"
    assert packet["min_protocol"] == protocol.CROSS_REPO_EPIC
    assert "acme/control#1: release pending in acme/app" in report["notes"]
    assert "0 of 1 repositories released" in _table(fake, "acme/control", 1)
    # A second sweep while the job is live creates nothing new.
    run_sweep(world)
    assert len(_rows(api)) == 1
    assert _escalations(fake) == []


@requires_db
def test_a_present_branch_with_a_non_json_body_still_releases(world, api):
    fake = api.fake
    _epic(fake, "Integration repositories: `acme/app`.")
    fake.branch_non_json.add(("acme/app", BRANCH))

    run_sweep(world)

    (job,) = _rows(api)
    assert job["repo_id"] == APP["id"]
    assert job["packet"]["branch"] == BRANCH
    assert _escalations(fake) == []


@requires_db
def test_release_builds_no_finalize_for_a_repo_with_an_unfiled_finding(world, api):
    fake = api.fake
    _epic(
        fake,
        "Integration repositories: `acme/control`, `acme/app`.",
        merged_in=("acme/control", "acme/app"),
    )
    fake.branches.update({("acme/control", BRANCH), ("acme/app", BRANCH)})
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/control#1"),
            {
                "findings": {
                    "fp": {
                        "repo": "acme/app",
                        "title": "Broken release",
                        "issue": None,
                    }
                }
            },
        )
    report = run_sweep(world)
    (job,) = _rows(api)
    assert job["repo_id"] == CONTROL["id"]
    assert (
        "acme/control#1: finalize of `acme/app` waits on 1 finding(s) being filed"
        in report["notes"]
    )


@requires_db
def test_an_older_runner_is_never_handed_the_cross_repo_release(world, api):
    fake = api.fake
    _epic(fake, "Integration repositories: `acme/app`.")
    fake.branches.add(("acme/app", BRANCH))
    run_sweep(world)
    # Below the floor (16, spec 027) an older runner is refused outright.
    older = world.runner.claim(protocol_max=protocol.CROSS_REPO_EPIC - 1)
    assert older.status_code == 426
    job = world.runner.claim().json()["job"]
    assert job["kind"] == "epic_finalize"
    assert job["packet"]["epic_repo"] == "acme/control"


@requires_db
def test_the_release_settles_on_the_epic_in_its_own_repo(world, api):
    fake = api.fake
    _epic(fake, "Integration repositories: `acme/app`.")
    fake.branches.add(("acme/app", BRANCH))
    run_sweep(world)
    job = world.runner.claim().json()["job"]
    key = "epicfinal:acme/app<acme/control#1"
    assert world.counter(key) == 1
    fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH, draft=True, labels=())
    world.report(job, {"run": run(True), "pr": 34, "issue": 1})
    world.run_actions()
    assert fake.pulls[("acme/app", 34)]["draft"] is False
    assert {x["name"] for x in fake.pulls[("acme/app", 34)]["labels"]} == {"autop"}
    # The epic's card in acme/control moves, never an acme/app#1 card.
    assert fake.card("acme", 1, "acme/control", 1)["status"] == "Ready for Review"
    kinds = [a["kind"] for a in world.actions(job["job_id"])]
    assert "link_issue_pr" not in kinds
    # The one release says `Closes acme/control#1`: GitHub links it to the
    # epic natively, so no separate board item is planned.
    assert "board_item" not in kinds
    assert _pr_items(fake) == []
    assert world.counter(key) == 0


@requires_db
def test_one_of_several_releases_never_links_the_epic_natively(world, api):
    """A native link is a closing reference: the epic's own repository's
    release PR among several must not close the epic on its merge."""
    fake = api.fake
    _epic(
        fake,
        "Integration repositories: `acme/control`, `acme/app`.",
        merged_in=("acme/control", "acme/app"),
    )
    fake.branches.update({("acme/app", BRANCH), ("acme/control", BRANCH)})
    run_sweep(world)
    own = next(r for r in _rows(api) if r["repo_id"] == CONTROL["id"])
    assert own["packet"]["closes"] is False
    with api.db.transaction() as conn:  # settle only the epic repo's release
        conn.execute("DELETE FROM jobs WHERE id <> %s", (own["id"],))
    world.runner.register(
        repos_ready=["acme/app", "acme/control"], runtimes_ready=["claude", "codex"]
    )
    job = world.runner.claim().json()["job"]
    assert job["job_id"] == str(own["id"])
    fake.add_pull("acme/control", 36, sha=SHA, ref=BRANCH, draft=True, labels=())
    world.report(job, {"run": run(True), "pr": 36, "issue": 1})
    world.run_actions()
    kinds = [a["kind"] for a in world.actions(job["job_id"])]
    assert "link_issue_pr" not in kinds
    assert fake.pulls[("acme/control", 36)].get("closes", []) == []
    assert fake.card("acme", 1, "acme/control", 1)["status"] == "Ready for Review"


def _pr_items(fake) -> list[dict]:
    return [c for c in fake.board_cards[("acme", 1)] if c["type"] == "PULL_REQUEST"]


@requires_db
def test_one_of_several_release_prs_goes_on_the_board_once(world, api):
    """A `Part of` release PR shows on no epic card's "Linked pull requests",
    so the plane adds it to the board itself, Ready for Review, once."""
    fake = api.fake
    _epic(
        fake,
        "Integration repositories: `acme/control`, `acme/app`.",
        merged_in=("acme/control", "acme/app"),
    )
    fake.branches.update({("acme/app", BRANCH), ("acme/control", BRANCH)})
    run_sweep(world)
    app = next(r for r in _rows(api) if r["repo_id"] == APP["id"])
    with api.db.transaction() as conn:  # settle only acme/app's release
        conn.execute("DELETE FROM jobs WHERE id <> %s", (app["id"],))
    job = world.runner.claim().json()["job"]
    assert job["job_id"] == str(app["id"])
    fake.add_pull("acme/app", 37, sha=SHA, ref=BRANCH, draft=True, labels=())
    world.report(job, {"run": run(True), "pr": 37, "issue": 1})
    world.run_actions()
    planned = [a for a in world.actions() if a["kind"] == "board_item"]
    assert len(planned) == 1
    assert (planned[0]["repo_id"], planned[0]["number"]) == (APP["id"], 37)
    assert planned[0]["payload"] == {"to": "Ready for Review"}
    assert planned[0]["state"] == "done"
    (item,) = _pr_items(fake)
    assert (item["repo"], item["number"]) == ("acme/app", 37)
    assert item["status"] == "Ready for Review"
    assert fake.card("acme", 1, "acme/control", 1)["status"] == "Ready for Review"
    # The sweep's Issue-only board read tolerates the PR item, and a later
    # sweep plans no second add.
    run_sweep(world)
    world.run_actions()
    assert len([a for a in world.actions() if a["kind"] == "board_item"]) == 1
    assert len(_pr_items(fake)) == 1


@requires_db
def test_two_release_repos_close_the_epic_only_after_both_merge(world, api):
    fake = api.fake
    _epic(
        fake,
        "Integration repositories: `acme/control`, `acme/app`.",
        merged_in=("acme/control", "acme/app"),
    )
    fake.branches.update({("acme/app", BRANCH), ("acme/control", BRANCH)})
    fake.issues[("acme/app", 9)] = issue(9, "P1", body="Blocked-by: acme/control#1")
    fake.add_card("acme", 1, "acme/app", 9, status="Todo")
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 9)["status"] == "Blocked"
    rows = _rows(api)
    assert [r["repo_id"] for r in rows] == sorted([APP["id"], CONTROL["id"]])
    for r in rows:
        assert r["packet"]["closes"] is False and r["packet"]["releases"] == 2
        assert r["packet"]["epic_repo"] == "acme/control"
    _done(api)
    # acme/app's release merged; acme/control's is open: the epic stays open.
    fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(fake, "acme/app", 34)
    fake.add_pull("acme/control", 35, sha=SHA, ref=BRANCH, base="main")
    report = run_sweep(world)
    assert fake.issues[("acme/control", 1)]["state"] == "open"
    assert report["epic_releases"] == [
        {
            "epic": "acme/control#1",
            "branch": BRANCH,
            "released": ["acme/app"],
            "pending": ["acme/control"],
        }
    ]
    epic_table = _table(fake, "acme/control", 1)
    assert "1 of 2 repositories released" in epic_table
    assert "- [ ] `acme/control` — acme/control#35 open" in epic_table
    assert "acme/app#34 merged" in _table(fake, "acme/control", 35)
    assert len(_rows(api)) == 2  # no new finalize for either repo
    assert fake.card("acme", 1, "acme/app", 9)["status"] == "Blocked"
    # Both merged: the plane closes the epic and its card goes to Done.
    _merged(fake, "acme/control", 35)
    run_sweep(world)
    assert fake.issues[("acme/control", 1)]["state"] == "closed"
    assert fake.card("acme", 1, "acme/control", 1)["status"] == "Done"
    assert "2 of 2 repositories released" in _table(fake, "acme/control", 1)
    # Its dependant unblocks through the normal closed-blocker path.
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 9)["status"] in {"Todo", "In Progress"}


@requires_db
def test_a_story_merged_after_release_gets_a_second_release(world, api):
    fake = api.fake
    _epic(fake, "Integration repositories: `acme/app`.")
    fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(fake, "acme/app", 34)
    moved = "b" * 40
    story = issue(3, "P1", state="closed")
    fake.issues[("acme/control", 3)] = story
    fake.subs[("acme/control", 1)].append({"number": 3, "state": "closed"})
    fake.parents[("acme/control", 3)] = fake.issues[("acme/control", 1)]
    child = fake.add_pull("acme/app", 23, sha=moved, ref="feat/issue-3", base=BRANCH)
    child.update(closes=["acme/control#3"], merged=True, state="closed")
    fake.add_card("acme", 1, "acme/control", 3, status="Done")
    fake.branch_heads[("acme/app", BRANCH)] = moved

    report = run_sweep(world)

    assert fake.issues[("acme/control", 1)]["state"] == "open"
    assert report["epic_releases"] == [
        {
            "epic": "acme/control#1",
            "branch": BRANCH,
            "released": [],
            "pending": ["acme/app"],
        }
    ]
    (row,) = _rows(api)
    assert row["repo_id"] == APP["id"]

    job = world.runner.claim().json()["job"]
    fake.add_pull("acme/app", 35, sha=moved, ref=BRANCH, draft=True, labels=())
    world.report(job, {"run": run(True), "pr": 35, "issue": 1})
    world.run_actions()
    assert fake.pulls[("acme/app", 35)]["draft"] is False
    assert {x["name"] for x in fake.pulls[("acme/app", 35)]["labels"]} == {"autop"}
    assert fake.issues[("acme/control", 1)]["state"] == "open"
    assert not any(
        "Released:" in comment["body"] for comment in fake.comments[("acme/control", 1)]
    )

    _merged(fake, "acme/app", 35)
    run_sweep(world)
    assert fake.issues[("acme/control", 1)]["state"] == "closed"
    assert any(
        "Released:" in comment["body"] for comment in fake.comments[("acme/control", 1)]
    )


@requires_db
def test_an_atc_runner_web_epic_releases_three_linked_prs(api):
    fake = api.fake
    world = World(api, SCHEDULED, extra_repos=(ATC, RUNNER, WEB))
    repos = ("acme/atc", "acme/runner", "acme/web")
    _epic(
        fake,
        "Integration repositories: acme/atc, acme/runner, acme/web",
        merged_in=repos,
    )
    fake.branches.update((r, BRANCH) for r in repos)
    run_sweep(world)
    rows = _rows(api)
    assert sorted(r["repo_id"] for r in rows) == [ATC["id"], RUNNER["id"], WEB["id"]]
    for r in rows:
        assert r["packet"]["release_repos"] == list(repos)
        assert r["packet"]["closes"] is False
        assert r["packet"]["epic_title"] == "Fallback-runtime claims"
        assert r["packet"]["epic_excerpt"] == (
            "Delivers X.\n\n## Stories\n- [ ] acme/app — US1"
        )
    _done(api)
    for n, repo in enumerate(repos, start=40):
        fake.add_pull(repo, n, sha=SHA, ref=BRANCH)
    run_sweep(world)
    # Every release PR carries the table naming the epic and its siblings.
    for n, repo in enumerate(repos, start=40):
        table = _table(fake, repo, n)
        assert "acme/control#1" in table
        assert all(f"{r}#{m}" in table for m, r in enumerate(repos, start=40))
    _merged(fake, "acme/atc", 40)
    _merged(fake, "acme/runner", 41)
    run_sweep(world)
    assert fake.issues[("acme/control", 1)]["state"] == "open"
    assert "2 of 3 repositories released" in _table(fake, "acme/control", 1)
    _merged(fake, "acme/web", 42)
    run_sweep(world)
    assert fake.issues[("acme/control", 1)]["state"] == "closed"
    assert len(_rows(api)) == 3


@requires_db
def test_release_order_holds_the_runner_release_until_atc_deployed(api):
    """`Release order: atc → app`: app's release PR (the runner's role) is
    approved first, yet merges only once atc's release merged and its merge
    commit's checks (CI and deploy) are green."""
    fake = api.fake
    config = {**SCHEDULED, "automerge": {"target": [{"base": "main"}]}}
    world = World(api, config, extra_repos=(ATC,))
    _epic(
        fake,
        "Integration repositories: acme/atc, acme/app\nRelease order: atc → app",
        merged_in=("acme/atc", "acme/app"),
    )
    fake.branches.update({("acme/atc", BRANCH), ("acme/app", BRANCH)})
    run_sweep(world)
    assert all(
        r["packet"]["release_order"] == ["acme/atc", "acme/app"] for r in _rows(api)
    )
    _done(api)
    fake.add_pull("acme/atc", 40, sha=SHA, ref=BRANCH)
    fake.add_pull("acme/app", 12, sha=SHA, ref=BRANCH)
    run_sweep(world)
    assert "merge waits for `acme/atc`" in _table(fake, "acme/app", 12)
    statuses = [
        s
        for s in fake.statuses.get(("acme/app", SHA), [])
        if "release-order" in s["context"]
    ]
    assert [s["state"] for s in statuses] == ["pending"]
    _approve(api, 12)
    merges = lambda: [w for w in fake.writes if w["what"] == "merge"]  # noqa: E731
    assert merges() == []
    # atc merged, its deploy still running: still held.
    _merged(fake, "acme/atc", 40)
    fake.check_runs[("acme/atc", MERGE_SHA)] = [
        {"name": "deploy", "status": "in_progress", "conclusion": None}
    ]
    run_sweep(world)
    assert merges() == []
    # Deploy succeeded: the gate clears and the approved PR merges.
    fake.check_runs[("acme/atc", MERGE_SHA)] = [
        {"name": "ci", "status": "completed", "conclusion": "success"},
        {"name": "deploy", "status": "completed", "conclusion": "success"},
    ]
    run_sweep(world)
    assert [w["number"] for w in merges()] == [12]


@requires_db
def test_a_story_with_prs_in_two_repos_closes_after_both_merge(api):
    fake = api.fake
    world = World(api, SCHEDULED, extra_repos=(ATC,))
    fake.issues[("acme/control", 3)] = issue(3, "P1")
    fake.add_card("acme", 1, "acme/control", 3, status="Ready for Review")
    first = fake.add_pull("acme/atc", 21, sha=SHA, ref="feat/issue-3", base=BRANCH)
    first.update(closes=["acme/control#3"], merged=True, state="closed")
    second = fake.add_pull("acme/app", 22, sha=SHA, ref="feat/issue-3", base=BRANCH)
    second.update(closes=["acme/control#3"])
    run_sweep(world)
    assert fake.issues[("acme/control", 3)]["state"] == "open"
    second.update(merged=True, state="closed")
    run_sweep(world)
    assert fake.issues[("acme/control", 3)]["state"] == "closed"
    assert fake.card("acme", 1, "acme/control", 3)["status"] == "Done"


@requires_db
def test_a_branch_in_an_unlisted_repo_escalates_once_without_a_release(api):
    fake = api.fake
    world = World(api, SCHEDULED, extra_repos=(ATC,))
    _epic(fake, "Integration repositories: `acme/app`.")
    fake.branches.update({("acme/app", BRANCH), ("acme/atc", BRANCH)})
    run_sweep(world)
    assert _rows(api) == []
    (posted,) = _escalations(fake)
    assert "exists in acme/atc, which its `Integration repositories:`" in posted["body"]
    assert "needs-human" in _labels(fake)
    report = run_sweep(world)
    assert len(_escalations(fake)) == 1
    assert "acme/control#1: needs-human — epic release held" in report["notes"]
    assert _rows(api) == []


@requires_db
def test_a_closed_release_pr_escalates_once_and_reverts_nothing(world, api):
    fake = api.fake
    _epic(
        fake,
        "Integration repositories: `acme/control`, `acme/app`.",
        merged_in=("acme/control", "acme/app"),
    )
    fake.branches.update({("acme/app", BRANCH), ("acme/control", BRANCH)})
    run_sweep(world)
    _done(api)
    fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(fake, "acme/app", 34)
    fake.pull_list.setdefault("acme/control", []).append(
        {
            "number": 35,
            "merged_at": None,
            "head": {"ref": BRANCH},
            "base": {"ref": "main"},
        }
    )
    run_sweep(world)
    (posted,) = _escalations(fake)
    assert "acme/control#35 was closed without merging" in posted["body"]
    assert "already released stay released (acme/app)" in posted["body"]
    assert fake.pulls[("acme/app", 34)]["merged"] is True
    run_sweep(world)
    assert len(_escalations(fake)) == 1
    # A person removes the hold: the repository gets a fresh release job.
    fake.issues[("acme/control", 1)]["labels"] = [{"name": "epic"}]
    with api.db.transaction() as conn:
        conn.execute("DELETE FROM jobs WHERE kind = 'epic_finalize'")
    run_sweep(world)
    assert [r["repo_id"] for r in _rows(api)] == [CONTROL["id"]]
    assert len(_escalations(fake)) == 1


@requires_db
def test_a_repo_outside_the_organisation_is_escalated_once(world, api):
    fake = api.fake
    _epic(fake, "Integration repositories: `acme/app`, `other/lib`.")
    fake.branches.add(("acme/app", BRANCH))
    run_sweep(world)
    assert _rows(api) == []
    (posted,) = _escalations(fake)
    assert (
        "`other/lib` is not a repository of this project's organisation"
        in (posted["body"])
    )
    assert "needs-human" in _labels(fake)
    report = run_sweep(world)
    assert len(_escalations(fake)) == 1
    assert "acme/control#1: needs-human — epic release held" in report["notes"]
    assert _rows(api) == []


@requires_db
def test_a_branch_missing_everywhere_escalates_once_and_rearms(world, api):
    fake = api.fake
    _epic(fake, "Integration repositories: `acme/app`.")
    run_sweep(world)
    assert _rows(api) == []
    (posted,) = _escalations(fake)
    assert (
        f"integration branch `{BRANCH}` does not exist in acme/app" in (posted["body"])
    )
    assert "needs-human" in _labels(fake)
    run_sweep(world)
    assert len(_escalations(fake)) == 1
    # A person removes the hold: the next refusal is escalated again.
    fake.issues[("acme/control", 1)]["labels"] = [{"name": "epic"}]
    run_sweep(world)
    assert len(_escalations(fake)) == 2


@requires_db
def test_a_single_repo_epic_whose_branch_is_gone_escalates_once(world, api):
    fake = api.fake
    fake.issues[("acme/app", 50)] = issue(
        50, "epic", body=f"Integration branch: `{BRANCH}`"
    )
    fake.issues[("acme/app", 51)] = issue(51, "P1", state="closed")
    fake.subs[("acme/app", 50)] = [{"number": 51, "state": "closed"}]
    fake.add_card("acme", 1, "acme/app", 50, status="In Progress")
    run_sweep(world)
    run_sweep(world)
    posted = [
        c
        for c in fake.comments.get(("acme/app", 50), [])
        if "cannot find integration branch" in c["body"]
    ]
    assert len(posted) == 1
    assert "needs-human" in {x["name"] for x in fake.issues[("acme/app", 50)]["labels"]}
    assert jobs(api, "epic_finalize") == []


@requires_db
def test_the_issue_closed_path_never_finalizes_a_cross_repo_epic_at_home(world, api):
    fake = api.fake
    _epic(fake, "")
    fake.branches.update({("acme/control", BRANCH), ("acme/app", BRANCH)})
    r = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "epic_finalize", "repo_id": CONTROL["id"], "issue": 1},
    )
    assert r.status_code >= 400
    assert "cross-repository epic — the sweep releases it in acme/app" in r.text
    assert _rows(api) == []


# ── direct members (spec 074 US3) ───────────────────────────────────────────


@requires_db
def test_a_direct_member_joins_the_release_set(api):
    world = _direct_epic(api)

    run_sweep(world)

    (job,) = _rows(api)
    assert job["repo_id"] == APP["id"]
    assert job["packet"]["releases"] == 2
    assert job["packet"]["release_repos"] == ["acme/app", "acme/docs"]
    assert "acme/docs#7 open" in _table(api.fake, "acme/control", 1)
    assert _escalations(api.fake) == []


@requires_db
def test_publish_clears_the_hold_with_the_table_and_order_record(api):
    world = _direct_epic(api, order="app → docs")

    run_sweep(world)

    assert "acme/docs#7 open" in _table(api.fake, "acme/control", 1)
    assert "acme/app" in _table(api.fake, "acme/docs", 7)
    with api.db.transaction() as conn:
        assert epic_release_hold.released(
            conn, world.workspace_id, world.project, "acme/docs", 7
        )
        order = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            release_order.key("acme/docs", 7),
        )
    assert order["state"] == "pending"
    assert order["waits"] == ["acme/app"]
    release_statuses = [
        status
        for status in api.fake.statuses.get(("acme/docs", SHA), [])
        if status["context"] == "Autop / epic-release"
    ]
    assert release_statuses[-1]["state"] == "success"
    group = f"epic-release:{CONTROL['id']}#1"
    kinds = {a["kind"] for a in world.actions() if a["group_key"] == group}
    assert {"release_status", "status"} <= kinds


def _approve_docs(api):
    api.fake.reviews.setdefault(("acme/docs", 7), []).append(
        {
            "id": 107,
            "state": "APPROVED",
            "body": "",
            "commit_id": SHA,
            "user": {"login": "autop-reviewer[bot]"},
        }
    )
    response = api.webhook(
        "atc",
        "pull_request_review",
        {
            "action": "submitted",
            "review": {
                "id": 107,
                "state": "approved",
                "body": "",
                "user": {"login": "autop-reviewer[bot]"},
            },
            "pull_request": {
                "number": 7,
                "state": "open",
                "draft": False,
                "labels": [{"name": "autop"}],
                "head": {"sha": SHA, "ref": "feat/issue-5"},
                "base": {"ref": "main"},
            },
            "repository": {"id": DOCS["id"], "full_name": "acme/docs"},
            "sender": {"login": "autop-reviewer[bot]", "type": "Bot"},
        },
        delivery="direct-docs-approved",
    )
    assert response.status_code == 200, response.text


@requires_db
def test_release_order_holds_the_direct_pr_until_the_earlier_release_deployed(api):
    world = _direct_epic(api, order="app → docs")
    run_sweep(world)
    _approve_docs(api)
    merges = lambda: [w for w in api.fake.writes if w["what"] == "merge"]  # noqa: E731
    assert merges() == []

    api.fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(api.fake, "acme/app", 34)
    api.fake.check_runs[("acme/app", MERGE_SHA)] = [
        {"name": "deploy", "status": "in_progress", "conclusion": None}
    ]
    run_sweep(world)
    assert merges() == []

    api.fake.check_runs[("acme/app", MERGE_SHA)] = [
        {"name": "deploy", "status": "completed", "conclusion": "success"}
    ]
    run_sweep(world)
    assert [write["number"] for write in merges()] == [7]


@requires_db
def test_deploy_blockers_gate_the_direct_pr_after_release(api):
    world = _direct_epic(api, blocker=True)

    run_sweep(world)

    with api.db.transaction() as conn:
        hold = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            deploy_gate.key("acme/docs", 7),
        )
        assert epic_release_hold.released(
            conn, world.workspace_id, world.project, "acme/docs", 7
        )
    assert hold["state"] == "pending"
    assert hold["refs"] == ["acme/control#9"]


@requires_db
def test_the_epic_closes_only_when_the_direct_member_merged(api):
    world = _direct_epic(api)
    run_sweep(world)
    api.fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(api.fake, "acme/app", 34)

    run_sweep(world)
    assert api.fake.issues[("acme/control", 1)]["state"] == "open"

    _merged(api.fake, "acme/docs", 7)
    run_sweep(world)
    assert api.fake.issues[("acme/control", 1)]["state"] == "closed"
    assert api.fake.card("acme", 1, "acme/control", 1)["status"] == "Done"
    comments = api.fake.comments[("acme/control", 1)]
    assert any(
        "Released:" in c["body"]
        and "acme/app" in c["body"]
        and "acme/docs" in c["body"]
        for c in comments
    )


@requires_db
def test_a_direct_member_ignores_a_pr_merged_to_a_non_default_branch(api):
    world = _direct_epic(api, stories_closed=True)
    api.fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(api.fake, "acme/app", 34)
    api.fake.pulls[("acme/docs", 7)]["base"]["ref"] = "staging"
    _merged(api.fake, "acme/docs", 7)

    run_sweep(world)

    assert api.fake.issues[("acme/control", 1)]["state"] == "open"
    assert "story PR not opened yet" in _table(api.fake, "acme/control", 1)


@requires_db
def test_a_direct_member_ignores_a_linked_pr_from_another_repository(api):
    world = _direct_epic(api)
    api.fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH)
    _merged(api.fake, "acme/app", 34)
    foreign = api.fake.add_pull("acme/app", 7, sha=SHA, ref="feat/other")
    foreign["closes"] = ["acme/docs#5"]
    _merged(api.fake, "acme/app", 7)

    run_sweep(world)

    assert api.fake.issues[("acme/control", 1)]["state"] == "open"
    assert "acme/docs#7 open" in _table(api.fake, "acme/control", 1)


@requires_db
def test_an_all_direct_epic_releases_without_finalize(api):
    world = _direct_epic(api, integration=False, direct=("acme/app", "acme/docs"))

    run_sweep(world)
    assert _rows(api) == []
    assert "acme/app#7 open" in _table(api.fake, "acme/docs", 8)
    with api.db.transaction() as conn:
        assert epic_release_hold.released(
            conn, world.workspace_id, world.project, "acme/app", 7
        )
        assert epic_release_hold.released(
            conn, world.workspace_id, world.project, "acme/docs", 8
        )

    _merged(api.fake, "acme/app", 7)
    _merged(api.fake, "acme/docs", 8)
    run_sweep(world)
    assert api.fake.issues[("acme/control", 1)]["state"] == "closed"


@requires_db
def test_a_finding_in_a_direct_repo_holds_the_direct_pr(api):
    world = _direct_epic(api)
    run_sweep(world)

    finding = issue(8, "bug")
    finding["repository_url"] = "https://api.github.test/repos/acme/docs"
    parent = api.fake.issues[("acme/control", 1)]
    api.fake.issues[("acme/docs", 8)] = finding
    api.fake.parents[("acme/docs", 8)] = parent
    api.fake.subs[("acme/control", 1)].append(finding)
    card = api.fake.add_card("acme", 1, "acme/docs", 8, status="Todo")
    cards = api.fake.board_cards[("acme", 1)]
    cards.remove(card)
    story_index = next(
        i
        for i, item in enumerate(cards)
        if item["repo"] == "acme/docs" and item["number"] == 5
    )
    cards.insert(story_index, card)
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/control#1"),
            {
                "findings": {
                    "docs-bug": {
                        "repo": "acme/docs",
                        "title": "A direct finding",
                        "round": 1,
                        "issue": 8,
                    }
                }
            },
        )

    run_sweep(world)

    assert "acme/docs#7 open" in _table(api.fake, "acme/control", 1)
    with api.db.transaction() as conn:
        gate = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            findings_gate.key("acme/docs", 7),
        )
    assert gate["state"] == "pending"
    assert gate["refs"] == ["acme/docs#8"]


@requires_db
def test_a_closed_direct_pr_escalates_once_then_waits(api):
    world = _direct_epic(api, stories_closed=True)
    run_sweep(world)
    api.fake.pulls[("acme/docs", 7)].update(state="closed", merged=False)

    run_sweep(world)
    (posted,) = _escalations(api.fake)
    assert "acme/docs#7 was closed without merging" in posted["body"]

    api.fake.issues[("acme/control", 1)]["labels"] = [{"name": "epic"}]
    run_sweep(world)
    assert len(_escalations(api.fake)) == 1
    assert "story PR not opened yet" in _table(api.fake, "acme/control", 1)
    assert len(_rows(api)) == 1


@requires_db
def test_a_closed_direct_story_without_a_pr_is_omitted(api):
    world = _direct_epic(
        api,
        integration=False,
        order="docs",
        stories_closed=True,
        without_pr=True,
    )

    report = run_sweep(world)

    assert report["epic_releases"] == [
        {
            "epic": "acme/control#1",
            "branch": BRANCH,
            "released": [],
            "pending": [],
        }
    ]
    assert api.fake.issues[("acme/control", 1)]["state"] == "closed"
    assert api.fake.card("acme", 1, "acme/control", 1)["status"] == "Done"
    assert "acme/docs" not in _table(api.fake, "acme/control", 1)
    assert any(
        re.fullmatch(
            r"No release repositories remain; closing the epic\.\n\n"
            r"<!-- autop-action \d+ -->",
            comment["body"],
        )
        for comment in api.fake.comments[("acme/control", 1)]
    )
    assert (
        "acme/control#1: no release repositories remain — closing epic"
        in report["notes"]
    )
    assert all("follow-up analysis" not in note for note in report["notes"])
    with api.db.transaction() as conn:
        assert (
            counters.evidence(
                conn,
                world.workspace_id,
                world.project,
                "human-followups:acme/control#1",
            )
            == {}
        )
    assert _rows(api) == []
    assert _escalations(api.fake) == []


@requires_db
def test_an_unused_direct_repository_escalates(api):
    world = _direct_epic(api, unused=True)

    run_sweep(world)

    (posted,) = _escalations(api.fake)
    assert (
        "Epic release refused: `Direct repositories:` names acme/docs, which has "
        "no story of this epic."
    ) in posted["body"]
    assert any(
        action["payload"].get("policy_id") == "epic-release-direct-unused"
        for action in world.actions()
    )
    assert _rows(api) == []
