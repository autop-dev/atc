"""The merge pass finalises an orphaned Autop status on the current head
through the outbox (control spec 037, user story 2)."""

import json

import pytest

from atc.flows import ci_rerun, targetmerge
from atc.flows import sweep as sweeps
from atc.github import issues
from atc.store import WorkspaceStore, counters, incidents
from atc.store import actions as outbox
from atc.store.workspace import OWNERSHIP_LOST
from tests.conftest import requires_db
from tests.test_epic_routing import family, merge_context  # noqa: F401
from tests.world import APP, SHA

pytestmark = requires_db
PR = 21
CI, REVISE = "Autop / ci-fix", "Autop / revise"
CI_WORDS = "no fix job running; repository CI decides"
FINALISE = targetmerge._orphaned_statuses
GREEN = {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED"}


@pytest.fixture
def ctx(family, merge_context, monkeypatch):  # noqa: F811
    """`merge_context` with the orphan finaliser live and a receiver-owned
    rule on `main`, plus PR 21 on `SHA`."""
    monkeypatch.setattr(targetmerge, "_orphaned_statuses", FINALISE)
    merge_context.config = {"automerge": {"target": [{"base": "main"}]}}
    merge_context.permissions = {"statuses": "write"}
    family[0].api.fake.add_pull("acme/app", PR, sha=SHA)
    return merge_context


def rollup(world, *pending: str, check: dict | None = None) -> None:
    """GitHub's view of SHA: `check` plus each context pending, as posted by
    the plane's claim."""
    for c in pending:
        world.api.fake.statuses.setdefault(("acme/app", SHA), []).append(
            {"app": "atc", "context": c, "state": "pending", "description": "working…"}
        )
    world.api.fake.rollups[("acme/app", PR)] = [
        check or GREEN | {"conclusion": "SUCCESS"},
        *(
            {"__typename": "StatusContext", "context": c, "state": "PENDING"}
            for c in pending
        ),
    ]


def landed(world) -> None:
    """The rollup GitHub reports once the plane's statuses landed on SHA."""
    latest = {s["context"]: s["state"].upper() for s in world.statuses(SHA)}
    for node in world.api.fake.rollups[("acme/app", PR)]:
        if node["__typename"] == "StatusContext" and node["context"] in latest:
            node["state"] = latest[node["context"]]


def approve(ctx, world) -> None:
    """Autop Reviewer's approval of the current head."""
    bot = f"{ctx.svc.apps['reviewer'].slug}[bot]"
    world.api.fake.reviews[("acme/app", PR)] = [
        {"id": 1, "state": "APPROVED", "user": {"login": bot}, "commit_id": SHA}
    ]


def consider(ctx) -> str:
    return targetmerge.consider(ctx, APP["id"], "acme/app", PR)


def orphans(world) -> list[dict]:
    return [a for a in world.actions() if a["dedup_key"].startswith("orphan:")]


def reasons(world) -> list[str]:
    with world.api.db.transaction() as conn:
        row = conn.execute(
            "SELECT payload FROM pr_snapshots WHERE workspace_id = %s "
            "AND repo_id = %s AND pr_number = %s",
            (world.workspace_id, APP["id"], PR),
        ).fetchone()
    return row["payload"]["reasons"]


def job(world, kind: str, state: str) -> None:
    world.api.db.execute(
        "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
        "target, priority, state, repo_id) VALUES (gen_random_uuid(), %s, %s, "
        "%s, %s, 'acme/app#21', 'P1', %s, %s)",
        (world.workspace_id, world.project, f"{kind}:{state}", kind, state, APP["id"]),
    )


def status_row(world, dedup: str, payload: dict, group: str = "") -> None:
    with world.api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            group or f"merge:{APP['id']}#{PR}",
            [outbox.Planned("status", dedup, APP["id"], PR, payload)],
        )


def posted(world) -> list[tuple[str, str]]:
    return [(s["context"], s["state"]) for s in world.statuses(SHA)]


def test_orphaned_ci_fix_pending_is_finalized_success_through_the_outbox(
    family,  # noqa: F811
    ctx,
):
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    (row,) = orphans(world)
    assert row["dedup_key"] == f"orphan:{APP['id']}#{PR}:{SHA}:ci_fix"
    assert row["group_key"] == f"merge:{APP['id']}#{PR}"
    assert row["payload"] == {
        "kind": "ci_fix",
        "state": "success",
        "description": CI_WORDS,
        "sha": SHA,
        "orphan": True,
        "rerun_fence": {},
    }
    assert reasons(world) == [f"orphaned-autop-status-finalized:{CI}"]
    world.run_actions()
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    assert world.statuses(SHA)[-1]["description"] == CI_WORDS
    # The finalisation already ran for this head: nothing new is planned and
    # the PR is evaluated as usual.
    second = consider(ctx)
    assert not second.startswith("wait:orphaned"), second
    assert len(orphans(world)) == 1


def test_orphaned_revise_pending_is_finalized_failure(family, ctx):  # noqa: F811
    world = family[0]
    rollup(world, REVISE)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{REVISE}"
    (row,) = orphans(world)
    assert row["dedup_key"] == f"orphan:{APP['id']}#{PR}:{SHA}:address_review"
    assert row["payload"] == {
        "kind": "address_review",
        "state": "failure",
        "description": "orphaned revise status",
        "sha": SHA,
        "orphan": True,
    }
    assert reasons(world) == [f"orphaned-autop-status-finalized:{REVISE}"]
    world.run_actions()
    assert posted(world) == [(REVISE, "pending"), (REVISE, "failure")]
    assert world.statuses(SHA)[-1]["description"] == "orphaned revise status"


@pytest.mark.parametrize(
    "live", ["queued", "leased", "reconciling", "pending-action", "running-action"]
)
def test_live_job_or_pending_status_action_blocks_finalization(
    family,  # noqa: F811
    ctx,
    live,
):
    world = family[0]
    rollup(world, CI)
    approve(ctx, world)
    if live.endswith("-action"):
        status_row(world, "claim", {"kind": "ci_fix", "state": "pending"})
        world.api.db.execute(
            "UPDATE plane_actions SET state = %s WHERE dedup_key = 'claim'",
            (live.removesuffix("-action"),),
        )
    else:
        job(world, "ci_fix", live)
    result = consider(ctx)
    assert result == f"wait:checks-pending:{CI}", result
    assert orphans(world) == []


def test_live_rerun_sequence_owns_the_ci_fix_pending(family, ctx):  # noqa: F811
    world = family[0]
    rollup(world, CI)
    key = ci_rerun.key("acme/app", PR)
    ws, pid = world.workspace_id, world.project
    with world.api.db.transaction() as conn:
        counters.bump(conn, ws, pid, key)
        counters.set_evidence(conn, ws, pid, key, {"head": SHA, "attempt": 1})
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world) == []
    # Planned anyway (a race with a sequence starting): the fence skips it.
    payload = {"kind": "ci_fix", "state": "success", "sha": SHA, "orphan": True}
    payload["rerun_fence"] = {}
    status_row(world, f"orphan:{APP['id']}#{PR}:{SHA}:ci_fix", payload)
    world.run_actions()
    (row,) = orphans(world)
    assert row["state"] == "skipped"
    assert row["last_error"] == "a rerun sequence is live on this head"
    assert posted(world) == [(CI, "pending")]


def shared(world) -> str:
    """A second project of the workspace covering `acme/app` too."""
    body = {
        "name": "Q",
        "slug": "q",
        "org_id": 880,
        "board_number": 1,
        "control_repo_id": 8802,
        "repo_ids": [APP["id"]],
        "config": {},
    }
    r = world.who.post(world.who.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


@pytest.mark.parametrize(
    ("owner", "note"),
    [
        ("job", "a ci_fix job or status is live for the PR"),
        ("status", "a ci_fix job or status is live for the PR"),
        ("rerun", "a rerun sequence is live on this head"),
    ],
)
def test_another_project_sharing_the_repo_owns_the_pending(
    family,  # noqa: F811
    ctx,
    owner,
    note,
):
    """FR-009: projects that share a repository share its status contexts.
    A `ci_fix` job, status or rerun sequence live in another project of the
    workspace owns the pending, when the merge pass plans and when the
    finalisation executes."""
    world = family[0]
    rollup(world, CI)
    ws, other = world.workspace_id, shared(world)
    if owner == "job":
        world.api.db.execute(
            "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, "
            "kind, target, priority, state, repo_id) VALUES (gen_random_uuid(), "
            "%s, %s, 'q-fix', 'ci_fix', 'acme/app#21', 'P1', 'leased', %s)",
            (ws, other, APP["id"]),
        )
    elif owner == "status":
        claim = {"kind": "ci_fix", "state": "pending", "sha": SHA}
        with world.api.db.transaction() as conn:
            outbox.plan(
                conn,
                ws,
                other,
                "job",
                [outbox.Planned("status", "claim", APP["id"], PR, claim)],
            )
        world.api.db.execute(
            "UPDATE plane_actions SET state = 'running', "
            "not_before = CURRENT_TIMESTAMP + INTERVAL '1 hour' "
            "WHERE dedup_key = 'claim'"
        )
    else:
        key = ci_rerun.key("acme/app", PR)
        with world.api.db.transaction() as conn:
            counters.bump(conn, ws, other, key)
            counters.set_evidence(conn, ws, other, key, {"head": SHA, "attempt": 1})
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world) == []
    # Planned anyway (a race with the other project's owner): the fence,
    # under the lock every project's status of the PR shares, skips it.
    payload = {"kind": "ci_fix", "state": "success", "sha": SHA, "orphan": True}
    payload["rerun_fence"] = {}
    status_row(world, f"orphan:{APP['id']}#{PR}:{SHA}:ci_fix", payload)
    world.run_actions()
    (row,) = orphans(world)
    assert (row["state"], row["last_error"]) == ("skipped", note)
    assert posted(world) == [(CI, "pending")]


def test_a_check_run_named_like_an_autop_status_is_never_finalized(
    family,  # noqa: F811
    ctx,
):
    world = family[0]
    approve(ctx, world)
    rollup(world, check=GREEN | {"name": REVISE, "status": "IN_PROGRESS"})
    assert consider(ctx) == f"wait:checks-pending:{REVISE}"
    assert orphans(world) == []


@pytest.mark.parametrize("why", ["merged", "unlabelled", "expected"])
def test_a_closed_unlabelled_or_unposted_status_is_left_alone(
    family,  # noqa: F811
    ctx,
    why,
):
    world = family[0]
    rollup(world, CI)
    pull = world.api.fake.pulls[("acme/app", PR)]
    if why == "merged":
        pull.update(merged=True, state="closed")
    elif why == "expected":
        # A required context nobody posted yet is not an orphan.
        world.api.fake.rollups[("acme/app", PR)][1]["state"] = "EXPECTED"
    else:
        pull["labels"] = []
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world) == []


@pytest.mark.parametrize("shape", ["draft", "credential-hold"])
def test_a_draft_or_held_pr_s_orphan_is_finalized(family, ctx, shape):  # noqa: F811
    """FR-007: every open reactive PR, whatever its draft state or the
    project's credential incident."""
    world = family[0]
    rollup(world, CI)
    if shape == "draft":
        world.api.fake.pulls[("acme/app", PR)]["draft"] = True
    else:
        with world.api.db.transaction() as conn:
            incidents.record(
                conn,
                world.workspace_id,
                world.project,
                "acme",
                incidents.CREDENTIAL_INVALID,
                detail="refused",
                repo="acme/app",
                job_id="00000000-0000-4000-8000-000000000001",
            )
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    world.run_actions()
    assert posted(world) == [(CI, "pending"), (CI, "success")]


@pytest.mark.parametrize("how", ["posted", "planned"])
def test_an_outcome_after_the_rollup_read_is_never_overwritten(
    family,  # noqa: F811
    ctx,
    how,
):
    """FR-007 at execution: the job's failure lands (or is about to) after
    the merge pass planned the finalisation; the finalisation is skipped."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    failure = {"kind": "ci_fix", "state": "failure", "sha": SHA}
    if how == "posted":
        world.api.fake.statuses[("acme/app", SHA)].append(
            {"app": "atc", "context": CI, "state": "failure", "description": "x"}
        )
        note = f"{CI} is failure; nothing to finalise"
    else:
        status_row(world, "outcome", failure | {"description": "x"}, group="job")
        note = "a ci_fix job or status is live for the PR"
    world.run_actions()
    (row,) = orphans(world)
    assert (row["state"], row["last_error"]) == ("skipped", note)
    assert posted(world) == [(CI, "pending"), (CI, "failure")]


@pytest.mark.parametrize("with_status", [False, True])
def test_a_job_claimed_after_planning_keeps_its_pending(
    family,  # noqa: F811
    ctx,
    with_status,
):
    """FR-009 at execution: a `ci_fix` claimed after the finalisation was
    planned keeps its pending; the finalisation is skipped."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    job(world, "ci_fix", "leased")
    if with_status:
        claim = {"kind": "ci_fix", "state": "pending", "description": "working…"}
        status_row(world, "claim", claim | {"sha": SHA}, group="job")
    world.run_actions()
    (row,) = orphans(world)
    assert row["state"] == "skipped"
    assert row["last_error"] == "a ci_fix job or status is live for the PR"
    assert posted(world)[-1] == (CI, "pending")
    assert (CI, "success") not in posted(world)


@pytest.mark.parametrize("owner", ["job", "status"])
def test_a_finalisation_skipped_for_its_owner_is_rearmed_once_it_is_gone(
    family,  # noqa: F811
    ctx,
    owner,
):
    """SC-002: the owner that skipped the finalisation ended without posting
    an outcome, and the context is still pending on the head: the next
    evaluation plans the same finalisation again, and it runs."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    if owner == "job":
        job(world, "ci_fix", "leased")
    else:
        claim = {"kind": "ci_fix", "state": "pending", "sha": SHA}
        status_row(world, "claim", claim | {"description": "working…"}, "job")
        world.api.db.execute(
            "UPDATE plane_actions SET state = 'running', "
            "not_before = CURRENT_TIMESTAMP + INTERVAL '1 hour' "
            "WHERE dedup_key = 'claim'"
        )
    world.run_actions()
    (row,) = orphans(world)
    assert row["state"] == "skipped"
    # The owner goes without posting; the pending stays on the head.
    world.api.db.execute("UPDATE jobs SET state = 'skipped'")
    world.api.db.execute(
        "UPDATE plane_actions SET state = 'failed' WHERE dedup_key = 'claim'"
    )
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    (rearmed,) = orphans(world)
    assert (rearmed["id"], rearmed["state"]) == (row["id"], "pending")
    assert (rearmed["attempts"], rearmed["last_error"]) == (0, None)
    assert rearmed["seq"] > row["seq"]
    world.run_actions()
    assert orphans(world)[0]["state"] == "done"
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    landed(world)
    assert not consider(ctx).startswith("wait:orphaned")
    assert len(orphans(world)) == 1


def test_a_repeat_orphan_on_a_finalised_head_reuses_its_row(
    family,  # noqa: F811
    ctx,
):
    """SC-002: after the head's finalisation posted, a later fix job sets
    the context pending again and ends without an outcome: the next
    evaluation re-arms the same row (one per head and context) and it runs."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    world.run_actions()
    landed(world)
    (row,) = orphans(world)
    assert row["state"] == "done"
    # A later ci_fix job's claim posts pending; the job ends without posting.
    rollup(world, CI)
    job(world, "ci_fix", "skipped")
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    (rearmed,) = orphans(world)
    assert (rearmed["id"], rearmed["state"]) == (row["id"], "pending")
    assert (rearmed["attempts"], rearmed["last_error"]) == (0, None)
    assert rearmed["seq"] > row["seq"]
    world.run_actions()
    assert orphans(world)[0]["state"] == "done"
    assert posted(world) == [(CI, "pending"), (CI, "success")] * 2
    landed(world)
    assert not consider(ctx).startswith("wait:orphaned")
    assert len(orphans(world)) == 1


def test_a_finalisation_failed_in_an_outage_is_rearmed_after_a_cool_down(
    family,  # noqa: F811
    ctx,
):
    """SC-002: a GitHub outage outlasts the finalisation's attempts and the
    row fails. The next evaluations hold it within the cool-down (no retry
    beyond the attempt cap); past it the same row gets one more bounded
    budget, posts, and the PR is no longer held on the orphan."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    world.api.fake.down = True
    for _ in range(outbox.MAX_ATTEMPTS):
        world.api.db.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "WHERE dedup_key LIKE 'orphan:%%'"
        )
        world.run_actions()
    world.api.fake.down = False
    (row,) = orphans(world)
    assert (row["state"], row["attempts"]) == ("failed", outbox.MAX_ATTEMPTS)
    assert posted(world) == [(CI, "pending")]
    # Within the cool-down: not re-armed, and nothing new is planned.
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world)[0]["state"] == "failed"
    world.api.db.execute(
        "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - %s "
        "* INTERVAL '1 second' WHERE id = %s",
        (targetmerge.ORPHAN_RETRY_AFTER_SECONDS, row["id"]),
    )
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    (rearmed,) = orphans(world)
    assert (rearmed["id"], rearmed["state"]) == (row["id"], "pending")
    assert (rearmed["attempts"], rearmed["last_error"]) == (0, None)
    assert rearmed["seq"] > row["seq"]
    world.run_actions()
    assert orphans(world)[0]["state"] == "done"
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    landed(world)
    assert not consider(ctx).startswith("wait:orphaned")
    assert len(orphans(world)) == 1


def test_a_finalisation_failing_every_budget_escalates_instead_of_retrying(
    family,  # noqa: F811
    ctx,
):
    """Constitution IV: an outage that outlasts every re-armed budget never
    retries the row past its durable total cap; the PR is escalated once
    instead, and later evaluations neither re-arm nor escalate again."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    for budget in range(outbox.MAX_EXHAUSTED_REARMS + 1):
        world.api.fake.down = True
        for _ in range(outbox.MAX_ATTEMPTS):
            world.api.db.execute(
                "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
                "WHERE dedup_key LIKE 'orphan:%%'"
            )
            world.run_actions()
        (row,) = orphans(world)
        assert (row["state"], row["attempts"]) == ("failed", outbox.MAX_ATTEMPTS)
        assert row["result"].get("exhausted_rearms", 0) == budget
        world.api.db.execute(
            "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - %s "
            "* INTERVAL '1 second' WHERE id = %s",
            (targetmerge.ORPHAN_RETRY_AFTER_SECONDS, row["id"]),
        )
        world.api.fake.down = False
        outcome = consider(ctx)
        if budget < outbox.MAX_EXHAUSTED_REARMS:
            assert outcome == f"wait:orphaned-autop-status-finalized:{CI}"
    assert not outcome.startswith("wait:orphaned"), outcome
    (row,) = [a for a in orphans(world) if a["kind"] == "status"]
    assert (row["state"], row["attempts"]) == ("failed", outbox.MAX_ATTEMPTS)
    assert posted(world) == [(CI, "pending")]
    (escalation,) = [a for a in world.actions() if a["kind"] == "escalate"]
    assert escalation["dedup_key"] == f"{row['dedup_key']}:escalate"
    assert escalation["group_key"] == f"merge:{APP['id']}#{PR}:orphan-failed"
    payload = escalation["payload"]
    assert payload["policy_id"] == targetmerge.ORPHAN_FAILED_POLICY
    assert payload["entity"] == "pr" and payload["designated_reviewer"] is True
    assert CI in payload["reason"] and SHA[:12] in payload["reason"]
    world.run_actions()
    pull = world.api.fake.pulls[("acme/app", PR)]
    assert "needs-human" in {label["name"] for label in pull["labels"]}
    # Nothing re-arms it past the cap, and the escalation is not repeated.
    world.api.db.execute(
        "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - INTERVAL "
        "'1 day' WHERE id = %s",
        (row["id"],),
    )
    consider(ctx)
    assert orphans(world)[0]["id"] == row["id"]
    assert orphans(world)[0]["state"] == "failed"
    assert len([a for a in world.actions() if a["kind"] == "escalate"]) == 1
    assert posted(world) == [(CI, "pending")]


def crash_status_writes(monkeypatch) -> None:
    """The status write dies on an unexpected answer: the executor fails the
    row on its first attempt, long before the attempt cap."""

    def crash(*_args, **_kwargs):
        raise RuntimeError("unexpected answer")

    monkeypatch.setattr(issues, "set_status", crash)


def test_a_finalisation_failed_early_is_rearmed_once_github_recovers(
    family,  # noqa: F811
    ctx,
    monkeypatch,
):
    """SC-002: the finalisation fails on its first attempt, long before its
    attempt cap. Within the cool-down nothing retries it; once the cause is
    gone and the cool-down has passed the same row gets one more bounded
    budget, posts, and the PR is no longer held."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    with monkeypatch.context() as broken:
        crash_status_writes(broken)
        world.run_actions()
    (row,) = orphans(world)
    assert (row["state"], row["attempts"]) == ("failed", 1)
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world)[0]["state"] == "failed"
    world.api.db.execute(
        "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - %s "
        "* INTERVAL '1 second' WHERE id = %s",
        (targetmerge.ORPHAN_RETRY_AFTER_SECONDS, row["id"]),
    )
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    (rearmed,) = orphans(world)
    assert (rearmed["id"], rearmed["state"], rearmed["attempts"]) == (
        row["id"],
        "pending",
        0,
    )
    assert rearmed["result"] == {"exhausted_rearms": 1}
    world.run_actions()
    assert orphans(world)[0]["state"] == "done"
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    landed(world)
    assert not consider(ctx).startswith("wait:orphaned")
    assert len(orphans(world)) == 1


def test_a_finalisation_refused_is_rearmed_once_access_is_restored(
    family,  # noqa: F811
    ctx,
):
    """SC-002: GitHub refuses the status write (403). An orphan's
    finalisation is not best effort: the row fails, nothing retries it
    within the cool-down, and once access is restored and the cool-down has
    passed the same row gets one more bounded budget, posts, and the PR is
    no longer held."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    world.api.fake.status_denied = True
    world.run_actions()
    (row,) = orphans(world)
    assert (row["state"], row["attempts"]) == ("failed", 1)
    assert "403" in row["last_error"]
    assert posted(world) == [(CI, "pending")]
    world.api.fake.status_denied = False
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world)[0]["state"] == "failed"
    world.api.db.execute(
        "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - %s "
        "* INTERVAL '1 second' WHERE id = %s",
        (targetmerge.ORPHAN_RETRY_AFTER_SECONDS, row["id"]),
    )
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    (rearmed,) = orphans(world)
    assert (rearmed["id"], rearmed["state"]) == (row["id"], "pending")
    assert rearmed["result"] == {"exhausted_rearms": 1}
    world.run_actions()
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    landed(world)
    assert not consider(ctx).startswith("wait:orphaned")
    assert len(orphans(world)) == 1


def refuse_status_writes(world) -> None:
    """GitHub answers every status write 403 (nothing applied)."""
    world.api.fake.status_denied = True


@pytest.mark.parametrize("cause", ["crash", "refusal"])
def test_a_finalisation_failing_early_every_budget_escalates(
    family,  # noqa: F811
    ctx,
    monkeypatch,
    cause,
):
    """Constitution IV: a cause that never clears — a crash, or a persistent
    403 refusal — re-arms an early-failed row at most `MAX_EXHAUSTED_REARMS`
    times, each after a cool-down, then escalates the PR once."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    if cause == "crash":
        crash_status_writes(monkeypatch)
    else:
        refuse_status_writes(world)
    for budget in range(outbox.MAX_EXHAUSTED_REARMS + 1):
        world.run_actions()
        (row,) = orphans(world)
        assert (row["state"], row["attempts"]) == ("failed", 1)
        assert row["result"].get("exhausted_rearms", 0) == budget
        world.api.db.execute(
            "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - %s "
            "* INTERVAL '1 second' WHERE id = %s",
            (targetmerge.ORPHAN_RETRY_AFTER_SECONDS, row["id"]),
        )
        outcome = consider(ctx)
        if budget < outbox.MAX_EXHAUSTED_REARMS:
            assert outcome == f"wait:orphaned-autop-status-finalized:{CI}"
    assert not outcome.startswith("wait:orphaned"), outcome
    (escalation,) = [a for a in world.actions() if a["kind"] == "escalate"]
    assert escalation["dedup_key"] == f"{row['dedup_key']}:escalate"
    assert escalation["payload"]["policy_id"] == targetmerge.ORPHAN_FAILED_POLICY
    consider(ctx)
    assert orphans(world)[0]["state"] == "failed"
    assert len([a for a in world.actions() if a["kind"] == "escalate"]) == 1
    assert posted(world) == [(CI, "pending")]


@pytest.mark.parametrize("reason", [OWNERSHIP_LOST, "holiday"])
def test_a_finalisation_planned_before_a_pause_posts_after_resume(
    family,  # noqa: F811
    ctx,
    reason,
):
    """SC-002: the project is paused between planning and execution. An
    ownership pause skips the finalisation; once the project is active
    again the next evaluation re-arms the same row and it runs. A plain
    pause lets the hand-off post. Either way no pending is left behind."""
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"

    def project(status: str, paused_reason: str | None) -> None:
        world.api.db.execute(
            "UPDATE projects SET status = %s, paused_reason = %s "
            "WHERE workspace_id = %s AND id = %s",
            (status, paused_reason, world.workspace_id, world.project),
        )

    project("paused", reason)
    world.run_actions()
    (row,) = orphans(world)
    if reason == OWNERSHIP_LOST:
        note = "organisation ownership is not verified"
        assert (row["state"], row["last_error"]) == ("skipped", note)
        assert posted(world) == [(CI, "pending")]
    project("active", None)
    if reason == OWNERSHIP_LOST:
        assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
        (rearmed,) = orphans(world)
        assert (rearmed["id"], rearmed["state"]) == (row["id"], "pending")
        assert rearmed["seq"] > row["seq"]
        world.run_actions()
    assert orphans(world)[0]["state"] == "done"
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    landed(world)
    assert not consider(ctx).startswith("wait:orphaned")
    assert len(orphans(world)) == 1


def test_a_finalisation_skipped_while_its_owner_lives_stays_skipped(
    family,  # noqa: F811
    ctx,
):
    world = family[0]
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    job(world, "ci_fix", "leased")
    world.run_actions()
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world)[0]["state"] == "skipped"


def test_orphan_is_finalized_with_automerge_disabled(family, ctx):  # noqa: F811
    """FR-007: the automerge policy decides merging, not the orphan."""
    world = family[0]
    ctx.config = {}
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    assert reasons(world) == [f"orphaned-autop-status-finalized:{CI}"]
    world.run_actions()
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    landed(world)
    assert consider(ctx) == "disabled"
    assert len(orphans(world)) == 1
    assert [w for w in world.api.fake.writes if w["what"] == "merge"] == []


def test_orphan_is_finalized_before_the_epic_base_refusal(family, ctx):  # noqa: F811
    """FR-007: a child PR of an epic that targets the wrong base is refused a
    merge, and its orphan is finalised all the same."""
    world = family[0]
    world.api.fake.pulls[("acme/app", PR)]["body"] = "Closes #7"
    rollup(world, REVISE)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{REVISE}"
    world.run_actions()
    assert posted(world) == [(REVISE, "pending"), (REVISE, "failure")]
    landed(world)
    refusal = "epic-base: child PR must target its parent's integration branch"
    assert consider(ctx) == f"wait:{refusal}"
    assert reasons(world) == [refusal]


def test_the_sweep_finalizes_an_orphan_with_automerge_disabled(
    family,  # noqa: F811
    ctx,
):
    """SC-002: within one sweep, whatever the automerge policy."""
    world = family[0]
    rollup(world, CI)
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    assert not project.config.get("automerge", {}).get("target")
    sweeps.run(svc, project)
    world.run_actions()  # merge_consider plans the finalisation …
    world.run_actions()  # … which then runs
    assert len(orphans(world)) == 1
    assert posted(world) == [(CI, "pending"), (CI, "success")]


def test_orphan_is_finalized_beside_a_real_pending_check(family, ctx):  # noqa: F811
    world = family[0]
    approve(ctx, world)
    rollup(world, CI, check=GREEN | {"status": "IN_PROGRESS", "conclusion": None})
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    assert len(orphans(world)) == 1
    world.run_actions()
    landed(world)
    assert consider(ctx) == "wait:checks-pending:ci"


def test_missing_statuses_permission_skips_the_action(family, ctx):  # noqa: F811
    world = family[0]
    world.api.db.execute(
        "UPDATE app_installations SET permissions = '{}'::jsonb WHERE app = 'atc'"
    )
    ctx.permissions = {}
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    world.run_actions()
    (row,) = orphans(world)
    assert row["state"] == "skipped"
    assert row["last_error"] == "Autop ATC has no Commit statuses: write permission"
    assert posted(world) == [(CI, "pending")]
    # The executor's own skip would only skip again: not re-armed while the
    # permission is missing.
    assert not consider(ctx).startswith("wait:orphaned")
    assert orphans(world)[0]["state"] == "skipped"


def test_a_finalisation_skipped_for_permission_posts_once_granted(
    family,  # noqa: F811
    ctx,
):
    """SC-002: an installation without *Commit statuses: write* skips the
    finalisation; once it is granted the next evaluation re-arms the same
    row, which posts, and the PR is no longer held on the orphan."""
    world = family[0]

    def grant(permissions: dict) -> None:
        world.api.db.execute(
            "UPDATE app_installations SET permissions = %s::jsonb WHERE app = 'atc'",
            (json.dumps(permissions),),
        )
        ctx.permissions = permissions

    grant({})
    rollup(world, CI)
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    world.run_actions()
    (row,) = orphans(world)
    assert row["state"] == "skipped"
    grant({"statuses": "write"})
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    (rearmed,) = orphans(world)
    assert (rearmed["id"], rearmed["state"]) == (row["id"], "pending")
    assert rearmed["seq"] > row["seq"]
    world.run_actions()
    assert orphans(world)[0]["state"] == "done"
    assert posted(world) == [(CI, "pending"), (CI, "success")]
    landed(world)
    assert not consider(ctx).startswith("wait:orphaned")
    assert len(orphans(world)) == 1


def test_runner_60_shape_merges_after_finalization(family, ctx):  # noqa: F811
    world = family[0]
    rollup(world, CI)
    approve(ctx, world)
    job(world, "ci_fix", "skipped")
    assert consider(ctx) == f"wait:orphaned-autop-status-finalized:{CI}"
    world.run_actions()
    landed(world)
    assert consider(ctx) == "merged"
    merge = next(w for w in world.api.fake.writes if w["what"] == "merge")
    assert merge["body"]["sha"] == SHA
