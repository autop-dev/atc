"""Native issue ↔ PR linkage before review readiness (control spec 007, US1).

The incident: web #11 sat in Ready for Review while its open PR #18, based on
`epic/006-console-design` and saying `Closes #11`, was missing from the
board's Linked pull requests — GitHub ignores closing keywords off the default
branch, and the plane only inferred the pair. These tests drive publication,
the outbox and the sweep against the fake GitHub, whose native links are each
pull's `closes` list.
"""

from __future__ import annotations

import dataclasses

import pytest

from atc import actions
from atc.api import runner_v1
from atc.flows import sweep as sweeps
from atc.store import WorkspaceStore
from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

pytestmark = requires_db

EPIC = "epic/006-console-design"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def issue(number: int, **over):
    return {
        "number": number,
        "state": "open",
        "body": "x",
        "labels": [],
        "node_id": f"I_{number}",
    } | over


def incident(api, *, status="In Progress", base=EPIC, draft=True, closes=()):
    """Issue #11 on the board and its Autop PR #18 (unlinked unless `closes`)."""
    fake = api.fake
    fake.issues[("acme/app", 11)] = issue(11)
    fake.add_card("acme", 1, "acme/app", 11, status=status)
    pull = fake.add_pull(
        "acme/app",
        18,
        sha=SHA,
        ref="feat/issue-11",
        base=base,
        draft=draft,
        body="Closes #11",
    )
    pull.update(
        closes=list(closes), author={"login": "autop-coder", "__typename": "Bot"}
    )
    return pull


def publish(world, job, pr=18):
    detail = {"run": run(True, pr=str(pr)), "pr": pr, "head_sha": SHA}
    return world.report(job, {**detail, "branch": "feat/issue-11"})


def by_kind(world, job_id):
    return {a["kind"]: a for a in world.actions(job_id) if a["kind"] != "status"}


def sweep(world, *, act=True):
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    report = sweeps.run(svc, project)
    if act:
        world.run_actions()
    return report


def due_now(api):
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")


def tokens(api) -> list[str]:
    return list(api.fake.inst_tokens)


# ── scenarios 1-2: publication ───────────────────────────────────────────────


@pytest.mark.parametrize("pre_review", [False, True])
def test_epic_publication_links_before_followups(api, pre_review):
    from atc.protocol import PROTOCOL_MAX

    fake = api.fake
    pull = incident(api)
    flows = {"pr_review": {"runtime": "claude"}}
    if pre_review:
        flows["pre_review"] = {"runtime": "codex", "model": "sol"}
    world = World(api, {"agents": {"flows": flows}})
    world.runner.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude", "codex"],
    )
    created = world.create("implement", issue=11)
    job = world.runner.claim(protocol_max=PROTOCOL_MAX).json()["job"]
    assert job["job_id"] == created["id"]
    assert publish(world, job).json()["job_state"] == "succeeded"
    # The native association exists and was read back …
    assert pull["closes"] == [11]
    planned = [a["kind"] for a in world.actions(job["job_id"])]
    link = planned.index("link_issue_pr")
    kinds = by_kind(world, job["job_id"])
    assert kinds["link_issue_pr"]["state"] == "done"
    assert kinds["link_issue_pr"]["result"]["note"] == "linked"
    # … before every dependent step, which keeps the epic base and the issue.
    assert pull["base"]["ref"] == EPIC and pull["head"]["sha"] == SHA
    assert fake.issues[("acme/app", 11)]["state"] == "open"
    writes = [w["what"] for w in world.writes() if w["number"] == 18]
    assert writes.index("labels") < writes.index("link")
    if pre_review:
        assert link < planned.index("enqueue")
        assert "ready" not in writes and pull["draft"] is True
        with api.db.transaction() as conn:
            row = conn.execute(
                "SELECT packet FROM jobs WHERE kind = 'pre_review'"
            ).fetchone()
        assert row["packet"]["issue"] == 11
        assert fake.card("acme", 1, "acme/app", 11)["status"] == "In Progress"
    else:
        assert link < planned.index("ready") < planned.index("card")
        assert writes.index("link") < writes.index("ready")
        assert pull["draft"] is False
        assert kinds["card"]["payload"]["pr"] == 18
        assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"


def test_default_link_is_noop(api):
    fake = api.fake
    pull = incident(api, base="main", closes=[11])
    world = World(api)
    job = world.job("implement", issue=11)
    assert publish(world, job).json()["job_state"] == "succeeded"
    kinds = by_kind(world, job["job_id"])
    assert kinds["link_issue_pr"]["result"]["note"] == "already linked"
    assert world.writes("link") == []
    assert pull["draft"] is False and pull["closes"] == [11]
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"
    # Repeated sweeps accept the association: no repair, no mutation.
    sweep(world)
    sweep(world)
    assert world.writes("link") == []
    assert not [
        a for a in world.actions() if a["kind"] == "link_issue_pr" and not a["job_id"]
    ]
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"


# ── scenarios 4-5: failure, partial reads, ambiguous writes ──────────────────


def test_link_failure_blocks_ready_and_card(api):
    fake = api.fake
    pull = incident(api)
    fake.link_denied = True
    world = World(api)
    job = world.job("implement", issue=11)
    assert publish(world, job).json()["job_state"] == "succeeded"
    kinds = by_kind(world, job["job_id"])
    assert kinds["link_issue_pr"]["state"] == "failed"
    assert kinds["ready"]["state"] == "skipped"
    assert kinds["card"]["state"] == "skipped"
    assert pull["draft"] is True and pull["closes"] == []
    assert world.writes("ready") == [] and world.writes("link") == []
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "In Progress"
    # The recorded reason names the refusal, never a credential.
    error = kinds["link_issue_pr"]["last_error"]
    assert "addCloseIssueReferences" in error and "FORBIDDEN" in error
    assert not any(t in error for t in tokens(api))


@pytest.mark.parametrize("kind", ["ready", "card"])
def test_every_ready_planner_needs_live_proof(api, kind):
    """An alternative planner (no `link_issue_pr` ahead of it) cannot bypass
    the native link: `ready` and the card's Ready for Review re-prove it.
    `ready` retries; the card move is skipped with its reason — never done
    as best effort — and the sweep's backstop moves it once proven."""
    fake = api.fake
    pull = incident(api, draft=kind == "ready")
    world = World(api)
    payload = {"issue": 11} if kind == "ready" else {"to": "Ready for Review", "pr": 18}
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            "alt",
            [
                outbox.Planned(
                    kind=kind,
                    dedup="alt",
                    repo_id=APP["id"],
                    number=18 if kind == "ready" else 11,
                    payload={**payload, "from": ["In Progress"]},
                )
            ],
        )
    world.run_actions()
    (row,) = world.actions()
    assert row["state"] == ("pending" if kind == "ready" else "skipped")
    assert "not natively linked" in row["last_error"]
    assert pull["draft"] is (kind == "ready")
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "In Progress"
    pull["closes"] = [11]
    if kind == "ready":
        due_now(api)
        world.run_actions()
        assert world.actions()[0]["state"] == "done" and pull["draft"] is False
    else:
        sweep(world)
        assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"


def test_implement_ready_with_hold_issue_still_needs_live_proof(api):
    """An implement's `ready` (its holds read by the outbox's guard) still
    re-proves the native link: a link lost after `link_issue_pr` and before
    `ready` leaves the PR a draft and the row retrying."""
    pull = incident(api, draft=True)
    world = World(api)
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            "impl",
            [
                outbox.Planned(
                    kind="ready",
                    dedup="impl",
                    repo_id=APP["id"],
                    number=18,
                    payload={"issue": 11, "hold_issue": 11},
                )
            ],
        )
    world.run_actions()
    (row,) = world.actions()
    assert row["state"] == "pending"
    assert "not natively linked" in row["last_error"]
    assert pull["draft"] is True and world.writes("ready") == []
    pull["closes"] = [11]
    due_now(api)
    world.run_actions()
    assert world.actions()[0]["state"] == "done" and pull["draft"] is False


def test_standalone_ready_without_an_issue_is_unchanged(api):
    pull = api.fake.add_pull("acme/app", 30, sha=SHA, draft=True, body="Refactor")
    world = World(api)
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            "solo",
            [outbox.Planned(kind="ready", dedup="solo", repo_id=APP["id"], number=30)],
        )
    world.run_actions()
    assert world.actions()[0]["state"] == "done" and pull["draft"] is False
    assert api.fake.link_reads == 0  # no issue mapping: nothing to prove


def test_partial_link_read_is_unknown(api):
    fake = api.fake
    pull = incident(api)
    fake.partial_link_reads = 1
    world = World(api)
    job = world.job("implement", issue=11)
    publish(world, job)
    kinds = by_kind(world, job["job_id"])
    # Unknown is not "absent": no mutation, the action retries, and nothing
    # that depends on it ran.
    assert kinds["link_issue_pr"]["state"] == "pending"
    assert "partial or unreadable" in kinds["link_issue_pr"]["last_error"]
    assert kinds["ready"]["state"] == "pending" and pull["draft"] is True
    assert world.writes("link") == []
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "In Progress"
    due_now(api)
    world.run_actions()
    assert pull["closes"] == [11] and pull["draft"] is False
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"


def test_partial_link_read_withholds_the_backstop(api):
    fake = api.fake
    incident(api, draft=False, closes=[11])
    fake.partial_link_reads = 1
    world = World(api)
    report = sweep(world)
    assert "Ready for Review withheld" in report["notes"]
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "In Progress"
    sweep(world)
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"


def test_a_link_present_in_a_partial_list_is_proof(api):
    """An unreadable *other* linked PR leaves the list incomplete, but the
    pair that is there is proven: no mutation, the backstop moves."""
    fake = api.fake
    incident(api, draft=False, closes=[11])
    fake.null_link_nodes = True
    world = World(api)
    _link_row(world)
    world.run_actions()
    (row,) = world.actions()
    assert row["state"] == "done" and row["result"]["note"] == "already linked"
    sweep(world)
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"
    assert world.writes("link") == []


def test_a_partial_list_without_the_pair_is_never_mutated(api):
    fake = api.fake
    pull = incident(api)
    fake.null_link_nodes = True
    world = World(api)
    _link_row(world)
    world.run_actions()
    (row,) = world.actions()
    assert row["state"] == "pending" and "partial" in row["last_error"]
    assert world.writes("link") == [] and pull["closes"] == []


def test_a_failing_repair_backs_off(api):
    fake = api.fake
    pull = incident(api, status="Ready for Review", draft=False)
    fake.link_denied = True
    world = World(api)
    sweep(world)
    sweep(world)
    repairs = [a for a in world.actions() if a["kind"] == "link_issue_pr"]
    assert [a["state"] for a in repairs] == ["failed"]
    # A day later the still-missing pair is tried again, and links.
    api.db.execute(
        "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - INTERVAL '2 days'"
    )
    fake.link_denied = False
    sweep(world)
    assert pull["closes"] == [11] and len(world.writes("link")) == 1


def test_ambiguous_write_reconciles_without_replay(api):
    fake = api.fake
    pull = incident(api)
    fake.ambiguous_links = 1  # GitHub links, the answer is lost
    world = World(api)
    job = world.job("implement", issue=11)
    publish(world, job)
    kinds = by_kind(world, job["job_id"])
    assert kinds["link_issue_pr"]["state"] == "pending" and pull["closes"] == [11]
    assert pull["draft"] is True
    due_now(api)
    world.run_actions()
    kinds = by_kind(world, job["job_id"])
    assert kinds["link_issue_pr"]["result"]["note"] == "already linked"
    assert len(world.writes("link")) == 1  # reread first, never replayed
    assert pull["draft"] is False
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"


def test_sweeps_plan_one_repair_per_observed_missing_pair(api):
    incident(api, status="Ready for Review", draft=False)
    world = World(api)
    sweep(world, act=False)
    sweep(world, act=False)
    repairs = [a for a in world.actions() if a["kind"] == "link_issue_pr"]
    assert len(repairs) == 1 and repairs[0]["state"] == "pending"
    assert (repairs[0]["number"], repairs[0]["payload"]) == (18, {"issue": 11})


# ── scenario 6: scope and authority ──────────────────────────────────────────


def _link_row(world, *, repo_id=APP["id"], number=18, issue_number=11, dedup="x"):
    with world.api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            f"link:{dedup}",
            [
                outbox.Planned(
                    kind="link_issue_pr",
                    dedup=dedup,
                    repo_id=repo_id,
                    number=number,
                    payload={"issue": issue_number},
                )
            ],
        )


def test_linkage_rejects_foreign_scope_and_stale_claim(api):
    fake = api.fake
    pull = incident(api)
    world = World(api)
    svc = api.app.state.services
    # A repository of the organisation outside the project.
    api.db.execute(
        "INSERT INTO github_repos (id, account_id, full_name) VALUES (8899, 880, %s)",
        ("acme/other",),
    )
    fake.issues[("acme/other", 11)] = issue(11)
    other = fake.add_pull("acme/other", 18, sha=SHA, body="Closes #11")
    _link_row(world, repo_id=8899, dedup="foreign-repo")
    # A PR number that is not an open PR of the project's repository.
    fake.add_pull("acme/app", 19, sha=SHA, state="closed", body="Closes #11")
    _link_row(world, number=19, dedup="closed-pr")
    world.run_actions()
    rows = {a["dedup_key"]: a for a in world.actions()}
    assert rows["foreign-repo"]["state"] == "skipped"
    assert "no longer part of the project" in rows["foreign-repo"]["last_error"]
    assert rows["closed-pr"]["state"] == "skipped"
    assert "not an open pull request" in rows["closed-pr"]["last_error"]
    assert other.get("closes", []) == [] and world.writes("link") == []

    # A row of this project replayed under another workspace: no project.
    _link_row(world, dedup="stale")
    (claimed,) = outbox.claim_due(api.db, 1)
    fake.add_user("mallory", 66)
    elsewhere = api.sign_in("mallory").workspace_id
    foreign = dataclasses.replace(claimed, workspace_id=elsewhere)
    assert actions.execute(svc, foreign) == "skipped"
    # A slower executor whose claim was superseded performs no mutation.
    api.db.execute(
        "UPDATE plane_actions SET attempts = attempts + 1 WHERE id = %s",
        (claimed.id,),
    )
    assert actions.execute(svc, claimed) == "skipped"
    assert pull["closes"] == [] and world.writes("link") == []
    # The current claim still links.
    due_now(api)
    api.db.execute(
        "UPDATE plane_actions SET state = 'pending' WHERE id = %s", (claimed.id,)
    )
    world.run_actions()
    assert pull["closes"] == [11]


def test_a_cross_organisation_reference_is_never_linked(api):
    fake = api.fake
    fake.issues[("acme/app", 11)] = issue(11)
    fake.add_card("acme", 1, "acme/app", 11, status="In Progress")
    fake.add_pull("acme/app", 18, sha=SHA, ref="feat/x", body="Closes evil/app#11")
    world = World(api)
    sweep(world)
    assert not [a for a in world.actions() if a["kind"] == "link_issue_pr"]
    assert world.writes("link") == []
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "In Progress"


def test_a_board_card_outside_the_project_is_never_linked(api):
    fake = api.fake
    fake.issues[("acme/other", 11)] = issue(11)
    fake.add_card("acme", 1, "acme/other", 11, status="Ready for Review")
    pull = fake.add_pull("acme/other", 18, sha=SHA, body="Closes #11")
    world = World(api)
    report = sweep(world)
    assert "acme/other#18: outside the project — not linked" in report["notes"]
    assert not [a for a in world.actions() if a["kind"] == "link_issue_pr"]
    assert "closes" not in pull and world.writes("link") == []


def test_stale_sweep_authority_moves_and_links_nothing(api):
    fake = api.fake
    incident(api, draft=False, closes=[11])
    fake.issues[("acme/app", 12)] = issue(12)
    fake.add_card("acme", 1, "acme/app", 12, status="Ready for Review")
    fake.add_pull("acme/app", 22, sha=SHA, ref="feat/issue-12", body="Closes #12")
    world = World(api)
    svc = api.app.state.services
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    started = sweeps.Sweep(svc, project)
    # Ownership is lost while the sweep runs.
    api.db.execute("UPDATE workspace_orgs SET role = 'none'")
    report = started.run()
    world.run_actions()
    assert "stale sweep" in report["notes"]
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "In Progress"
    repairs = [a for a in world.actions() if a["kind"] == "link_issue_pr"]
    assert repairs and all(a["state"] == "skipped" for a in repairs)
    assert world.writes("link") == []
