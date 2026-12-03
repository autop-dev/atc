"""Attempt caps before a job is created (the core's pre-run gates): at the
cap the job is recorded in its terminal state with the core's note and the
hand-off happens as Autop ATC, in one transaction."""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows import outcomes, pre_review_cap
from atc.store import counters
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

pytestmark = requires_db


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def pr_world(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    return World(
        api,
        {
            "agents": {
                "flows": {
                    "pr_review": {"runtime": "claude"},
                    "pre_review": {"runtime": "codex"},
                }
            }
        },
    )


def _fail_ci(world, **run_over):
    job = world.job("ci_fix", pr=12)
    world.report(
        job,
        {"run": run(False, **run_over), "sha": SHA, "progress": False},
        "fail",
    )


def _at_cap(world, key, *, last="", preserved="", head=""):
    with world.api.db.transaction() as conn:
        counters.bump(conn, world.workspace_id, world.project, key)
        counters.bump(conn, world.workspace_id, world.project, key)
        if head:
            counters.set_evidence(
                conn,
                world.workspace_id,
                world.project,
                key,
                {"head": head},
            )
        outcomes.record_last_failure(
            conn,
            world.workspace_id,
            world.project,
            key,
            last,
            preserved,
        )


def test_ci_fix_stops_at_two_attempts_and_hands_off(pr_world, api):
    _fail_ci(pr_world)
    _fail_ci(pr_world)
    third = pr_world.create("ci_fix", pr=12)
    assert (third["state"], third["note"]) == (
        "needs_human",
        "max CI-fix attempts — needs a human",
    )
    body = api.fake.comments[("acme/app", 12)][-1]["body"]
    assert "CI-fix retry cap: Autop reached 2 attempts" in body
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]
    last = [s for s in pr_world.statuses() if s["context"] == "Autop / ci-fix"][-1]
    assert (last["state"], last["description"]) == ("failure", "needs a human")
    detail = pr_world.who.get(pr_world.who.ws(f"/jobs/{third['id']}")).json()
    assert {a["kind"] for a in detail["actions"]} == {"escalate", "status"}
    # Nothing is queued for a runner.
    assert pr_world.runner.claim().json()["job"] is None


def test_ci_fix_cap_quotes_last_failure(pr_world, api):
    _fail_ci(pr_world)
    reason = "Could not find a working\n container   runtime strategy " + "x" * 600
    _fail_ci(pr_world, result=reason)
    pr_world.create("ci_fix", pr=12)
    body = api.fake.comments[("acme/app", 12)][-1]["body"]
    expected = " ".join(reason.split())[: outcomes.LAST_FAILURE_MAX_CHARS]
    assert f"The last attempt ended with:\n\n> {expected}" in body
    assert "x" * 501 not in body


@pytest.mark.parametrize("draft", [False, True])
def test_the_designated_human_is_requested_only_when_escalated_pr_is_ready(api, draft):
    api.fake.add_pull(
        "acme/app", 12, sha=SHA, ref="feat/issue-3", base="main", draft=draft
    )
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "automerge": {"target": [{"base": "main", "human_reviewer": "@carol"}]},
        },
    )
    _fail_ci(world)
    _fail_ci(world)
    world.create("ci_fix", pr=12)
    requests = world.writes("requested_reviewers")
    assert bool(requests) is not draft
    if requests:
        assert requests[-1]["body"]["reviewers"] == ["carol"]
        assert requests[-1]["app"] == "atc"
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]


def test_escalation_designated_human_uses_repository_scoped_rule(api):
    """Spec 014 S9: the escalation's reviewer is the rule effective for this
    PR's repository: scoped beats unscoped; another repository's rule is
    never selected."""
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3", base="main")
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "automerge": {
                "target": [
                    {
                        "base": "main",
                        "repos": ["acme/other"],
                        "human_reviewer": "@dave",
                    },
                    {"base": "main", "human_reviewer": "@erin"},
                    {"base": "main", "repos": ["ACME/App"], "human_reviewer": "@carol"},
                ]
            },
        },
    )
    _fail_ci(world)
    _fail_ci(world)
    world.create("ci_fix", pr=12)
    requests = world.writes("requested_reviewers")
    assert requests[-1]["body"]["reviewers"] == ["carol"]


def test_an_escalated_epic_child_is_labelled_but_requests_no_reviewer(api):
    """C28: the hand-off label and comment stay; no human review request on
    a PR into an epic integration branch."""
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3", base="epic/x")
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "automerge": {"target": [{"base": "epic/*", "human_reviewer": "@carol"}]},
        },
    )
    _fail_ci(world)
    _fail_ci(world)
    world.create("ci_fix", pr=12)
    assert world.writes("requested_reviewers") == []
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]


def test_conflict_fix_and_its_cap(pr_world, api):
    for _ in range(2):
        job = pr_world.job("conflict_fix", pr=12)
        pr_world.report(job, {"run": run(False), "progress": False}, "fail")
    stopped = pr_world.create("conflict_fix", pr=12)
    assert (stopped["state"], stopped["note"]) == (
        "needs_human",
        "max conflict-fix attempts",
    )
    assert "Conflict-fix retry cap" in api.fake.comments[("acme/app", 12)][-1]["body"]


@pytest.mark.parametrize("kind", ["ci_fix", "conflict_fix", "epic_finalize"])
def test_configured_fix_attempts_govern_the_retry_caps(api, kind):
    if kind == "epic_finalize":
        targets = (40, 41)
        for number in targets:
            branch = f"epic/{number}"
            api.fake.issues[("acme/app", number)] = {
                "number": number,
                "body": f"Integration branch: `{branch}`",
                "state": "open",
                "labels": [],
            }
            api.fake.branches.add(("acme/app", branch))
        keys = tuple(f"epicfinal:acme/app#{number}" for number in targets)
        target_key = "issue"
        quoted = "reached 3 attempts"
    else:
        targets = (12, 13)
        for number in targets:
            api.fake.add_pull("acme/app", number, sha=SHA, ref=f"feat/issue-{number}")
        prefix = "cifix" if kind == "ci_fix" else "conflictfix"
        keys = tuple(f"{prefix}:acme/app#{number}" for number in targets)
        target_key = "pr"
        quoted = (
            "reached 3 attempts"
            if kind == "ci_fix"
            else "reached 3 conflict-resolution attempts"
        )
    config = {
        "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
        "limits": {"fix_attempts": 3},
    }
    world = World(api, config)
    with api.db.transaction() as conn:
        for key, attempts in zip(keys, (2, 3), strict=True):
            for _ in range(attempts):
                counters.bump(conn, world.workspace_id, world.project, key)

    allowed = world.create(kind, **{target_key: targets[0]})
    assert allowed["state"] == "queued"
    stopped = world.create(kind, **{target_key: targets[1]})
    assert stopped["state"] == "needs_human"
    escalation = next(
        action
        for action in world.actions(stopped["id"])
        if action["kind"] == "escalate"
    )
    assert quoted in escalation["payload"]["reason"]


def test_configured_pre_review_rounds_hand_off(api):
    for number in (12, 13):
        api.fake.add_pull(
            "acme/app", number, sha=SHA, ref=f"feat/issue-{number}", draft=True
        )
    config = {
        "agents": {
            "flows": {
                "pr_review": {"runtime": "claude"},
                "pre_review": {"runtime": "codex"},
            }
        },
        "limits": {"pre_review_rounds": 2},
    }
    world = World(api, config)
    with api.db.transaction() as conn:
        for number, rounds in ((12, 1), (13, 2)):
            for _ in range(rounds):
                counters.bump(
                    conn,
                    world.workspace_id,
                    world.project,
                    f"pre_review_rounds:acme/app#{number}",
                )

    assert world.create("pre_review", pr=12)["state"] == "queued"
    handed = world.create("pre_review", pr=13)
    assert (handed["state"], handed["note"]) == (
        "skipped",
        pre_review_cap.HANDOFF_NOTE,
    )
    assert {"comment", "ready"} <= {
        action["kind"] for action in world.actions(handed["id"])
    }


def test_changing_the_cap_never_touches_the_counter(api):
    for number in (12, 13, 14):
        api.fake.add_pull("acme/app", number, sha=SHA, ref=f"feat/issue-{number}")
    base = {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}}
    world = World(api, base)
    keys = [f"cifix:acme/app#{number}" for number in (12, 13, 14)]
    with api.db.transaction() as conn:
        for key in keys:
            counters.bump(conn, world.workspace_id, world.project, key)
            counters.bump(conn, world.workspace_id, world.project, key)

    assert world.create("ci_fix", pr=12)["state"] == "needs_human"
    url = world.who.ws(f"/projects/{world.project}")
    raised = world.who.patch(
        url, json={"config": base | {"limits": {"fix_attempts": 4}}}
    )
    assert raised.status_code == 200, raised.text
    assert world.create("ci_fix", pr=13)["state"] == "queued"
    lowered = world.who.patch(
        url, json={"config": base | {"limits": {"fix_attempts": 1}}}
    )
    assert lowered.status_code == 200, lowered.text
    assert world.create("ci_fix", pr=14)["state"] == "needs_human"
    assert [world.counter(key) for key in keys] == [2, 2, 2]


def test_conflict_and_pre_review_caps_quote_last_failure(pr_world, api):
    old_ref = "attempt-preserve/old-aaaaaaaaaaaa"
    latest_ref = "attempt-preserve/latest-bbbbbbbbbbbb"
    for reason, preserved in (
        ("old merge failure", old_ref),
        ("latest merge tool unavailable", latest_ref),
    ):
        job = pr_world.job("conflict_fix", pr=12)
        pr_world.report(
            job,
            {
                "run": run(False, result=reason),
                "progress": False,
                "preserved_branch": preserved,
            },
            "fail",
        )
    pr_world.create("conflict_fix", pr=12)
    body = api.fake.comments[("acme/app", 12)][-1]["body"]
    assert "The last attempt ended with:\n\n> latest merge tool unavailable" in body
    assert f"Unpublished work from that attempt was pushed to `{latest_ref}`." in body
    assert "old merge failure" not in body
    assert old_ref not in body

    api.fake.pulls[("acme/app", 12)]["draft"] = True
    api.fake.pulls[("acme/app", 12)]["labels"] = []
    _at_cap(
        pr_world,
        "pre_review:acme/app#12",
        last="repair gate unavailable",
        head=SHA,
    )
    pr_world.create("pre_review", pr=12)
    body = api.fake.comments[("acme/app", 12)][-1]["body"]
    assert "The last attempt ended with:\n\n> repair gate unavailable" in body


def test_caps_name_the_preserved_ref(pr_world, api):
    preserved = "attempt-preserve/epic-x-0123456789ab"
    api.fake.pulls[("acme/app", 12)]["draft"] = True
    for kind, key in (
        ("ci_fix", "cifix:acme/app#12"),
        ("conflict_fix", "conflictfix:acme/app#12"),
        ("pre_review", "pre_review:acme/app#12"),
    ):
        _at_cap(
            pr_world,
            key,
            preserved=preserved,
            head=SHA if kind == "pre_review" else "",
        )
        pr_world.create(kind, pr=12)
        body = api.fake.comments[("acme/app", 12)][-1]["body"]
        assert (
            f"Unpublished work from that attempt was pushed to `{preserved}`." in body
        )
        api.fake.pulls[("acme/app", 12)]["labels"] = []

    api.fake.issues[("acme/app", 40)] = {
        "number": 40,
        "body": "Integration branch: `epic/x`",
        "state": "open",
        "labels": [],
    }
    api.fake.branches.add(("acme/app", "epic/x"))
    _at_cap(pr_world, "epicfinal:acme/app#40", preserved=preserved)
    pr_world.create("epic_finalize", issue=40)
    body = api.fake.comments[("acme/app", 40)][-1]["body"]
    assert f"Unpublished work from that attempt was pushed to `{preserved}`." in body


def test_progress_resets_the_cap(pr_world):
    _fail_ci(pr_world)
    job = pr_world.job("ci_fix", pr=12)
    moved = "e" * 40  # only a head verified to have moved forgives the charge
    proof = {"remote_head_before": SHA, "remote_head_after": moved, "final_sha": moved}
    pr_world.report(job, {"run": run(True), "sha": SHA, "progress": True} | proof)
    assert pr_world.create("ci_fix", pr=12)["state"] == "queued"


def test_a_mention_bypasses_the_human_round_cap(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    world = World(api)
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
        "VALUES (%s, %s, 'review-human:acme/app#12', 9)",
        (world.workspace_id, world.project),
    )
    fake.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": "@autop-coder go",
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    assert world.create("address_review", pr=12, comment_id=55)["state"] == "queued"


def test_a_capped_human_review_round_needs_a_human(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    fake.reviews[("acme/app", 12)] = [
        {
            "id": 70,
            "body": "please rename",
            "state": "CHANGES_REQUESTED",
            "user": {"login": "bob"},
        }
    ]
    world = World(api)
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
        "VALUES (%s, %s, 'review-human:acme/app#12', 5)",
        (world.workspace_id, world.project),
    )
    stopped = world.create("address_review", pr=12, review_id=70)
    assert stopped["note"] == "max review rounds — needs a human"
    body = fake.comments[("acme/app", 12)][-1]["body"]
    assert "after 5 attempts" in body and "retry attempt cap reached" in body


def test_configured_review_attempts_govern_the_bot_review_cap(api):
    world = World(api, {"limits": {"review_attempts": 3}})

    def review(number, review_id, login):
        api.fake.add_pull("acme/app", number, sha=SHA, ref=f"feat/issue-{number}")
        api.fake.reviews[("acme/app", number)] = [
            {
                "id": review_id,
                "body": "- [BLOCKING] app.py:1 — fix it (spec: none)",
                "state": "CHANGES_REQUESTED",
                "user": {"login": login},
            }
        ]

    review(20, 70, "autop-reviewer[bot]")
    review(21, 71, "autop-reviewer[bot]")
    review(22, 72, "bob")
    with api.db.transaction() as conn:
        for key, attempts in (
            ("review:acme/app#20", 2),
            ("review:acme/app#21", 3),
            ("review:acme/app#22", 3),
            ("review-human:acme/app#22", 4),
        ):
            for _ in range(attempts):
                counters.bump(conn, world.workspace_id, world.project, key)

    assert world.create("address_review", pr=20, review_id=70)["state"] == "queued"
    stopped = world.create("address_review", pr=21, review_id=71)
    assert stopped["state"] == "needs_human"
    escalations = world.who.get(world.who.ws("/escalations")).json()
    assert [(e["policy_id"], e["target"]) for e in escalations] == [
        ("review-response-retry-cap", "pr:acme/app#21")
    ]
    assert "after 3 attempts" in api.fake.comments[("acme/app", 21)][-1]["body"]
    assert world.create("address_review", pr=22, review_id=72)["state"] == "queued"


# The pre-review cap (per PR head since core ed6add5) is tested in
# tests/test_review_runtime.py.


def test_implement_stops_after_two_consecutive_timeouts(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    world = World(api)
    for elapsed in (3600, 3500):
        job = world.job("implement", issue=7)
        timeout = run(
            False, subtype="timeout", elapsed_seconds=elapsed, last_gate="pytest"
        )
        world.report(job, {"run": timeout, "branch": "feat/issue-7"}, "fail")
        # A human reads the hand-off and removes the label before a retry.
        fake.issues[("acme/app", 7)]["labels"] = []
    stopped = world.create("implement", issue=7)
    assert stopped["note"] == "implement timeout cap — needs a human"
    body = fake.comments[("acme/app", 7)][-1]["body"]
    assert "after 2 consecutive wall-clock timeouts (3600s, 3500s)" in body
    assert "Last observed phase: pytest." in body


def test_escalations_are_listed_per_workspace_only(pr_world, api):
    _fail_ci(pr_world)
    _fail_ci(pr_world)
    pr_world.create("ci_fix", pr=12)
    listed = pr_world.who.get(pr_world.who.ws("/escalations")).json()
    assert [(e["policy_id"], e["target"]) for e in listed] == [
        ("ci-fix-retry-cap", "pr:acme/app#12")
    ]
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    foreign = mallory.get(f"/api/v1/workspaces/{pr_world.workspace_id}/escalations")
    assert foreign.status_code == 404
    assert mallory.get(mallory.ws("/escalations")).json() == []


def _rerun_row(world, head: str) -> None:
    from atc.flows import ci_rerun
    from atc.store import actions as outbox

    planned = outbox.Planned(
        ci_rerun.ACTION,
        f"cirerun:{APP['id']}#12:{head}:1",
        APP["id"],
        12,
        {"head": head, "attempt": 1, "category": "github_outage"},
    )
    with world.api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            ci_rerun.group(APP["id"], 12),
            [planned],
            delay_seconds=300,
        )


def test_a_ci_fix_is_skipped_while_a_rerun_is_pending_for_its_head(pr_world, api):
    from atc.flows import ci_rerun
    from atc.store import counters

    key = ci_rerun.key("acme/app", 12)
    with api.db.transaction() as conn:
        ws, pid = pr_world.workspace_id, pr_world.project
        counters.bump(conn, ws, pid, key)
        counters.set_evidence(conn, ws, pid, key, {"head": SHA, "attempt": 1})
    _rerun_row(pr_world, SHA)  # the PR's current head
    skipped = pr_world.create("ci_fix", pr=12)
    assert (skipped["state"], skipped["note"]) == ("skipped", "CI rerun pending")
    assert pr_world.counter("cifix:acme/app#12") == 0
    assert not [a for a in pr_world.actions() if a["kind"] == "escalate"]
    assert pr_world.runner.claim().json()["job"] is None
    # A rerun of an older head does not hold the new one's fix.
    with api.db.transaction() as conn:
        conn.execute("UPDATE plane_actions SET state = 'done'")
    _rerun_row(pr_world, "b" * 40)
    assert pr_world.create("ci_fix", pr=12)["state"] == "queued"


def test_a_rerun_made_stale_by_a_green_run_never_holds_the_head(pr_world, api):
    # A pending row whose sequence a green rollup removed will end as
    # "stale schedule": the head's next failure gets its fix.
    _rerun_row(pr_world, SHA)
    assert pr_world.create("ci_fix", pr=12)["state"] == "queued"


def test_provider_auth_faults_never_trip_the_pre_review_cap(api):
    """Spec 029 US4: two login faults on one head (the cap is two) leave the
    per-head counter at zero, so the requeued pre-review passes the gate."""
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    world = World(api, {"agents": {"flows": {"pre_review": {"runtime": "codex"}}}})
    fault = run(False, subtype="provider_auth_fault", provider="codex")
    block = {"repo": "acme/app", "pr": 12, "head_sha": SHA, "run": fault}
    job = world.job("pre_review", pr=12)
    for _ in range(2):
        state = world.report(job, {"pre_review": block}, "fail").json()["job_state"]
        assert state == "skipped"
        world.run_actions()
        job = world.runner.claim().json()["job"]
        assert job is not None
    assert world.counter("pre_review:acme/app#12") == 1  # only the live claim
    assert not [a for a in world.actions() if a["kind"] == "escalate"]
