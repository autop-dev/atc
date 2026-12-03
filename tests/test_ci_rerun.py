"""The `rerun_failed_ci` plane action (control spec 020, user story 1).

Rows are planned directly, as the settle of a classified `ci_fix` will plan
them, and run through the plane's action loop against the fake GitHub.
"""

from __future__ import annotations

import pytest

from atc.flows import ci_rerun
from atc.store import actions as outbox
from atc.store import counters
from tests.conftest import requires_db
from tests.world import APP, MOVED, SHA, World

pytestmark = requires_db

PR = 12
KEY = ci_rerun.key("acme/app", PR)


@pytest.fixture
def world(api):
    world = World(api)
    # Autop ATC with Actions: write, on the plane's record and on GitHub.
    api.db.execute(
        "UPDATE app_installations SET permissions = "
        '\'{"statuses": "write", "actions": "write"}\'::jsonb WHERE app = \'atc\''
    )
    api.fake.installations[8810].permissions = {"actions": "write"}
    api.fake.add_pull("acme/app", PR, sha=SHA)
    return world


def sequence(world, attempt: int = 1, head: str = SHA, seq: str = "") -> None:
    """The durable rerun sequence the settle leaves: position `attempt` on
    `head`, started by the job `seq`."""
    ws, pid = world.workspace_id, world.project
    with world.api.db.transaction() as conn:
        counters.reset(conn, ws, pid, KEY)
        for _ in range(attempt):
            counters.bump(conn, ws, pid, KEY)
        counters.set_evidence(
            conn,
            ws,
            pid,
            KEY,
            {
                "head": head,
                "attempt": attempt,
                "category": "github_outage",
                **({"sequence": seq} if seq else {}),
            },
        )


def schedule(world, attempt: int = 1, head: str = SHA, seq: str = "") -> None:
    sequence(world, attempt, head, seq)
    planned = outbox.Planned(
        ci_rerun.ACTION,
        f"cirerun:{APP['id']}#{PR}:{head}:{attempt}{seq and ':' + seq}",
        APP["id"],
        PR,
        {
            "head": head,
            "attempt": attempt,
            "category": "github_outage",
            **({"sequence": seq} if seq else {}),
        },
    )
    with world.api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            ci_rerun.group(APP["id"], PR),
            [planned],
        )


def runs(world, *specs: tuple[int, str, str | None]) -> None:
    for run_id, status, conclusion in specs:
        world.api.fake.add_workflow_run("acme/app", run_id, SHA, status, conclusion)


def rerun_row(world) -> dict:
    (row,) = [r for r in world.actions() if r["kind"] == ci_rerun.ACTION]
    return row


def reran(world) -> list[int]:
    return [w["number"] for w in world.writes("rerun_failed_jobs")]


def test_rerun_requests_only_completed_failed_runs_of_the_head(world):
    runs(
        world,
        (1, "completed", "failure"),
        (2, "completed", "failure"),
        (3, "completed", "success"),
        (4, "in_progress", None),
    )
    world.api.fake.add_workflow_run("acme/app", 5, MOVED, "completed", "failure")
    schedule(world)
    world.run_actions()
    row = rerun_row(world)
    assert row["state"] == "done"
    assert row["result"] == {"reran": [1, 2], "skipped": [3, 4]}
    assert reran(world) == [1, 2]
    assert {w["app"] for w in world.writes("rerun_failed_jobs")} == {"atc"}


def test_a_reconciled_rerun_skips_runs_already_queued(world, api):
    runs(world, (5, "completed", "failure"), (6, "completed", "failure"))
    schedule(world)
    # The first attempt is claimed and dies after its first request applied.
    (claimed,) = outbox.claim_due(api.app.state.services.database(), 1)
    assert claimed.kind == ci_rerun.ACTION and not claimed.reconcile
    api.fake.workflow_runs[("acme/app", 5)].update(status="queued", conclusion=None)
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert row["state"] == "done" and row["attempts"] == 2
    assert row["result"] == {"reran": [6], "skipped": [5]}
    assert reran(world) == [6]


def test_an_expired_claim_never_overwrites_the_replacement_progress(world, api):
    """Constitution III: an executor whose lease lapsed and was handed out
    again cannot rewrite the newer claim's rerun history or clear its
    request intent."""
    runs(world, (5, "completed", "failure"), (6, "completed", "failure"))
    schedule(world)
    db = api.app.state.services.database()
    (expired,) = outbox.claim_due(db, 1)
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    (current,) = outbox.claim_due(db, 1)
    assert current.id == expired.id and current.attempts == expired.attempts + 1
    intent = {"run": 6, "run_attempt": 1}
    assert outbox.save_progress(db, current, {"reran": [5], "requesting": intent})
    # The expired worker, still running, records its own request.
    assert not outbox.save_progress(db, expired, {"reran": [6]}, drop=("requesting",))
    assert rerun_row(world)["result"] == {"reran": [5], "requesting": intent}
    assert outbox.save_progress(db, current, {"reran": [5, 6]}, drop=("requesting",))
    assert rerun_row(world)["result"] == {"reran": [5, 6]}


@pytest.mark.parametrize(
    ("change", "note"),
    [
        ({"head": {"sha": MOVED, "ref": "feat/x"}}, "superseded by a new head"),
        ({"state": "closed"}, "PR is not open"),
        (
            {"labels": [{"name": "autop"}, {"name": "needs-human"}]},
            "held by needs-human",
        ),
    ],
)
def test_rerun_is_a_noop_for_moved_head_closed_pr_and_needs_human(world, change, note):
    runs(world, (1, "completed", "failure"))
    world.api.fake.pulls[("acme/app", PR)].update(change)
    schedule(world)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == ("done", {"note": note})
    assert reran(world) == []


def test_rerun_requests_failed_runs_beyond_the_first_page(world):
    """FR-010 has no 100-run limit: the listing is read across pages."""
    runs(world, *((i, "completed", "success") for i in range(1, 150)))
    runs(world, (150, "completed", "failure"))
    schedule(world)
    world.run_actions()
    row = rerun_row(world)
    assert row["state"] == "done"
    assert row["result"]["reran"] == [150]
    assert len(row["result"]["skipped"]) == 149
    assert reran(world) == [150]


def apply(world, change: str) -> None:
    """Close, push to, hold, or advance the sequence of the scheduled PR."""
    pull = world.api.fake.pulls[("acme/app", PR)]
    if change == "closed":
        pull["state"] = "closed"
    elif change == "moved":
        pull["head"] = {"sha": MOVED, "ref": "feat/x"}
    elif change == "needs-human":
        pull["labels"] = [{"name": "autop"}, {"name": "needs-human"}]
    else:
        sequence(world, attempt=2)


CHANGES = [
    ("closed", "PR is not open"),
    ("moved", "superseded by a new head"),
    ("needs-human", "held by needs-human"),
    ("advanced", "stale schedule"),
]


@pytest.mark.parametrize(("change", "note"), CHANGES)
def test_a_change_during_the_listing_stops_the_first_request(
    world, monkeypatch, change, note
):
    """FR-013 is re-checked after the (paged) runs listing, before the first
    request too."""
    runs(world, (1, "completed", "failure"))
    schedule(world)
    listing = ci_rerun.pulls.workflow_runs

    def list_then_change(*args):
        listed = listing(*args)
        apply(world, change)
        return listed

    monkeypatch.setattr(ci_rerun.pulls, "workflow_runs", list_then_change)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == ("done", {"note": note})
    assert reran(world) == []


@pytest.mark.parametrize(("change", "note"), CHANGES)
def test_a_change_during_the_requests_stops_the_next_one(
    world, monkeypatch, change, note
):
    """FR-013 holds before every request, not only the first."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    request = ci_rerun.pulls.rerun_failed_jobs

    def first_then_change(*args):
        request(*args)
        apply(world, change)

    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", first_then_change)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == ("done", {"note": note, "reran": [1]})
    assert reran(world) == [1]


@pytest.mark.parametrize(("change", "note"), CHANGES)
def test_a_change_during_the_run_read_stops_its_request(
    world, monkeypatch, change, note
):
    """FR-013 is re-checked after each target's fresh read, the last read
    before its request."""
    runs(world, (1, "completed", "failure"))
    schedule(world)
    read = ci_rerun.pulls.workflow_run

    def read_then_change(*args):
        run = read(*args)
        apply(world, change)
        return run

    monkeypatch.setattr(ci_rerun.pulls, "workflow_run", read_then_change)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == ("done", {"note": note})
    assert reran(world) == []


def unreadable_once(monkeypatch, run_id: int) -> None:
    """Reading `run_id` before its request answers 503 once: the attempt ends
    before any request for it, so its retry has nothing outstanding."""
    read, failed = ci_rerun.pulls.workflow_run, []

    def read_unless_first(gh, token, repo, wanted):
        if wanted == run_id and not failed:
            failed.append(wanted)
            raise ci_rerun.GitHubUnavailable(503, "GET /repos/{repo}/actions/runs")
        return read(gh, token, repo, wanted)

    monkeypatch.setattr(ci_rerun.pulls, "workflow_run", read_unless_first)


def test_an_earlier_sequences_row_is_stale_after_a_same_head_restart(world, api):
    """SC-002: a green run ended sequence `earlier` while its row was running;
    a new classification restarted the head at the same position. That row
    neither holds the head's next fix nor reruns for the new sequence."""
    runs(world, (1, "completed", "failure"))
    schedule(world, seq="earlier")
    api.db.execute("UPDATE plane_actions SET state = 'running'")
    sequence(world, attempt=1, seq="later")  # reset, then restarted at 1
    ws, pid = world.workspace_id, world.project
    with api.db.transaction() as conn:
        assert not ci_rerun.pending(conn, ws, pid, APP["id"], PR, SHA)
    sequence(world, attempt=1, seq="earlier")  # control: its own sequence holds
    with api.db.transaction() as conn:
        assert ci_rerun.pending(conn, ws, pid, APP["id"], PR, SHA)
    sequence(world, attempt=1, seq="later")
    # Its executor died: the lapsed claim is retried under another sequence.
    api.db.execute(
        "UPDATE plane_actions SET attempts = 1, not_before = CURRENT_TIMESTAMP"
    )
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == ("done", {"note": "stale schedule"})
    assert reran(world) == []


@pytest.mark.parametrize("moved", ["reset", "advanced"])
def test_rerun_is_stale_when_the_sequence_record_moved(world, moved):
    runs(world, (1, "completed", "failure"))
    schedule(world)
    if moved == "reset":
        # A green head deleted the sequence.
        with world.api.db.transaction() as conn:
            counters.reset(conn, world.workspace_id, world.project, KEY)
    else:
        # A later classification moved it on to the next position.
        sequence(world, attempt=2)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == ("done", {"note": "stale schedule"})
    assert reran(world) == []


@pytest.mark.parametrize(
    ("missing", "note"),
    [
        ("plane", "no Actions: write; escalated"),
        ("github", "rerun forbidden; escalated"),
        ("read", "runs forbidden; escalated"),
    ],
)
def test_rerun_without_actions_write_escalates_ci_rerun_unavailable(
    world, api, missing, note
):
    runs(world, (1, "completed", "failure"))
    if missing == "plane":
        # The plane's record of the installation lacks the permission.
        api.db.execute(
            "UPDATE app_installations SET permissions = "
            "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
        )
    elif missing == "github":
        # The record is stale: GitHub refuses the request (403).
        api.fake.installations[8810].permissions = {"actions": "read"}
    else:
        # No Actions permission at all: even listing the runs is refused.
        api.fake.installations[8810].permissions = {}
    schedule(world)
    world.run_actions()
    row = rerun_row(world)
    assert row["state"] == "done"
    assert row["result"]["note"] == note
    assert reran(world) == []
    (escalation,) = [r for r in world.actions() if r["kind"] == "escalate"]
    assert escalation["group_key"] == ci_rerun.group(APP["id"], PR) + ":unavailable"
    assert escalation["dedup_key"] == f"cirerun:{APP['id']}#{PR}:{SHA}:1:unavailable"
    assert escalation["number"] == PR
    payload = escalation["payload"]
    assert payload["policy_id"] == "ci-rerun-unavailable"
    assert payload["entity"] == "pr" and payload["designated_reviewer"] is True
    assert "Actions: write" in payload["reason"]
    assert "github_outage" in payload["reason"]


def test_rerun_on_a_paused_project_is_skipped(world):
    runs(world, (1, "completed", "failure"))
    r = world.who.patch(
        world.who.ws(f"/projects/{world.project}"), json={"status": "paused"}
    )
    assert r.status_code == 200, r.text
    schedule(world)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["last_error"]) == ("skipped", "the project is paused")
    assert reran(world) == []


@pytest.mark.parametrize("late", [False, True])
def test_a_server_error_retries_the_rerun_row(world, api, late):
    """US1-S6 / FR-012: a 5xx leaves the row pending on the outbox's schedule
    and the next attempt reconciles first. A run whose attempt moved on (the
    request landed after its 503) counts as requested (SC-004); one still
    completed with failure at the saved attempt was not applied and is
    requested again, never escalated (FR-016)."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    api.fake.reruns_down = True
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["attempts"]) == ("pending", 1)
    assert "503" in row["last_error"]
    assert row["result"] == {"requesting": {"run": 1, "run_attempt": 1}}
    with api.db.transaction() as conn:
        ahead = conn.execute(
            "SELECT not_before > CURRENT_TIMESTAMP AS ahead FROM plane_actions "
            "WHERE id = %s",
            (row["id"],),
        ).fetchone()["ahead"]
    assert ahead and reran(world) == []
    api.fake.reruns_down = False
    if late:
        # GitHub applies the answered request after its 503.
        api.fake.workflow_runs[("acme/app", 1)].update(
            status="queued", conclusion=None, run_attempt=2
        )
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["attempts"]) == ("done", 2)
    assert row["result"] == {"reran": [1, 2], "skipped": []}
    assert reran(world) == ([2] if late else [1, 2])
    assert escalations(world) == []


def assert_handed_off(world, api) -> None:
    """The failed rerun row's hand-off ran: `ci-rerun-failed` on the PR and
    its `Autop / ci-fix` status no longer pending."""
    (escalation,) = escalations(world)
    assert escalation["state"] == "done"
    assert escalation["group_key"] == ci_rerun.group(APP["id"], PR) + ":failed"
    assert escalation["dedup_key"] == f"cirerun:{APP['id']}#{PR}:{SHA}:1:failed"
    payload = escalation["payload"]
    assert payload["policy_id"] == "ci-rerun-failed"
    assert payload["entity"] == "pr" and payload["designated_reviewer"] is True
    assert "github_outage" in payload["reason"]
    pull = api.fake.pulls[("acme/app", PR)]
    assert "needs-human" in {label["name"] for label in pull["labels"]}
    (status,) = [s for s in world.statuses() if s["context"] == "Autop / ci-fix"]
    assert status["state"] == "failure"


def test_an_outage_outlasting_the_outbox_retries_hands_the_pr_off(world, api):
    """US1-S6 / SC-002 / constitution III: a request that keeps answering 5xx
    past the outbox's attempts ends the row failed; no rerun ran, so no run
    will end the sequence, and the PR is handed to a human instead of keeping
    its pending status unnoticed."""
    runs(world, (1, "completed", "failure"))
    schedule(world)
    api.fake.reruns_down = True
    for attempt in range(1, outbox.MAX_ATTEMPTS + 1):
        assert escalations(world) == []
        api.db.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP WHERE kind = %s",
            (ci_rerun.ACTION,),
        )
        world.run_actions()
        assert rerun_row(world)["attempts"] == attempt
    row = rerun_row(world)
    assert row["state"] == "failed" and "503" in row["last_error"]
    assert reran(world) == []
    assert_handed_off(world, api)


@pytest.mark.parametrize("call", ["workflow_runs", "rerun_failed_jobs"])
def test_a_refusal_other_than_403_hands_the_pr_off(world, api, monkeypatch, call):
    """A 4xx other than 403 on the runs listing or on the request ends the
    row failed at once: the PR is handed to a human the same way."""
    runs(world, (1, "completed", "failure"))
    schedule(world)

    def refused(*args):
        raise ci_rerun.GitHubError(422, "the workflow runs")

    monkeypatch.setattr(ci_rerun.pulls, call, refused)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["attempts"]) == ("failed", 1)
    assert reran(world) == []
    assert_handed_off(world, api)


def test_a_failure_after_the_sequence_ended_hands_nothing_off(world, api, monkeypatch):
    """The hand-off is fenced on the sequence in the failing transaction: a
    green reset that landed during the failed request leaves no escalation
    and no failure status."""
    runs(world, (1, "completed", "failure"))
    schedule(world)

    def green_then_refused(*args):
        with api.db.transaction() as conn:
            counters.reset(conn, world.workspace_id, world.project, KEY)
        raise ci_rerun.GitHubError(422, "the workflow run")

    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", green_then_refused)
    world.run_actions()
    assert rerun_row(world)["state"] == "failed"
    assert escalations(world) == []
    assert [r["kind"] for r in world.actions()] == [ci_rerun.ACTION]
    pull = api.fake.pulls[("acme/app", PR)]
    assert "needs-human" not in {label["name"] for label in pull["labels"]}


def test_a_lapsed_claim_requests_nothing(world, monkeypatch):
    runs(world, (1, "completed", "failure"))
    schedule(world)
    monkeypatch.setattr(outbox, "claim_current", lambda db, action: False)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["last_error"]) == ("failed", "claim lapsed")
    assert reran(world) == []


def test_a_claim_lost_during_the_fence_read_stops_the_request(world, api, monkeypatch):
    """Constitution III: the claim is confirmed after the fence's network
    reads, right before each request, not before them."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    read = ci_rerun.pulls.pull
    reads = []

    def read_then_expire(*args):
        reads.append(args)
        pull = read(*args)
        # The third read is the fence before the second request: the lease
        # runs out while it is in flight.
        if len(reads) == 3:
            api.db.execute(
                "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
                "- INTERVAL '1 second' WHERE kind = %s",
                (ci_rerun.ACTION,),
            )
        return pull

    monkeypatch.setattr(ci_rerun.pulls, "pull", read_then_expire)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["last_error"]) == ("failed", "claim lapsed")
    # The second request's intent was saved; it was never sent.
    assert row["result"] == {"reran": [1], "requesting": {"run": 2, "run_attempt": 1}}
    assert reran(world) == [1]


@pytest.mark.parametrize(
    ("change", "note"),
    [
        *CHANGES,
        ("read", "runs forbidden; escalated"),
        ("plane", "no Actions: write; escalated"),
    ],
)
def test_a_retry_that_ends_early_keeps_the_saved_runs(
    world, api, monkeypatch, change, note
):
    """FR-010: a run requested by an earlier attempt stays on the row when
    the retry ends at a fence or a permission check."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    unreadable_once(monkeypatch, 2)
    world.run_actions()
    assert rerun_row(world)["result"] == {"reran": [1]}
    if change == "read":
        api.fake.installations[8810].permissions = {}
    elif change == "plane":
        api.db.execute(
            "UPDATE app_installations SET permissions = "
            "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
        )
    else:
        apply(world, change)
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert row["state"] == "done"
    assert (row["result"]["note"], row["result"]["reran"]) == (note, [1])
    assert reran(world) == [1]


def test_a_stale_row_never_escalates_for_the_permission(world, api):
    """The read-only fences come first: a closed PR without Actions: write
    is a no-op, not a needs-human escalation."""
    runs(world, (1, "completed", "failure"))
    api.db.execute(
        "UPDATE app_installations SET permissions = '{}'::jsonb WHERE app = 'atc'"
    )
    api.fake.pulls[("acme/app", PR)]["state"] = "closed"
    schedule(world)
    world.run_actions()
    assert rerun_row(world)["result"] == {"note": "PR is not open"}
    assert [r for r in world.actions() if r["kind"] == "escalate"] == []


def test_a_retry_never_requests_a_saved_run_again(world, api, monkeypatch):
    """A run requested by an earlier attempt is on the row: a retry skips it
    even when its rerun already failed again."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    unreadable_once(monkeypatch, 2)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == ("pending", {"reran": [1]})
    api.fake.workflow_runs[("acme/app", 1)].update(
        status="completed", conclusion="failure"
    )
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert row["state"] == "done"
    assert row["result"] == {"reran": [1, 2], "skipped": []}
    assert reran(world) == [1, 2]


def lacking(world, api, missing: str) -> None:
    """The installation lacks Actions: write on the plane's record, on
    GitHub, or lacks any Actions permission (even the listing is refused)."""
    if missing == "plane":
        api.db.execute(
            "UPDATE app_installations SET permissions = "
            "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
        )
    elif missing == "github":
        api.fake.installations[8810].permissions = {"actions": "read"}
    else:
        api.fake.installations[8810].permissions = {}


def during_the_read(monkeypatch, missing: str, change) -> None:
    """Run `change` while the read that leads to the escalation is in flight:
    the listing, or the refused request."""
    name = "rerun_failed_jobs" if missing == "github" else "workflow_runs"
    read = getattr(ci_rerun.pulls, name)

    def changed(*args):
        if missing == "plane":
            listed = read(*args)
            change()
            return listed
        change()
        return read(*args)

    monkeypatch.setattr(ci_rerun.pulls, name, changed)


def escalations(world) -> list[dict]:
    return [r for r in world.actions() if r["kind"] == "escalate"]


@pytest.mark.parametrize("missing", ["plane", "github", "read"])
@pytest.mark.parametrize(("change", "note"), CHANGES)
def test_a_change_before_a_permission_escalation_escalates_nothing(
    world, api, monkeypatch, missing, change, note
):
    """FR-013: the fences are repeated before the `ci-rerun-unavailable`
    escalation is planned, so stale work is never handed to a human."""
    runs(world, (1, "completed", "failure"))
    lacking(world, api, missing)
    schedule(world)
    during_the_read(monkeypatch, missing, lambda: apply(world, change))
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]["note"]) == ("done", note)
    assert escalations(world) == []
    assert reran(world) == []


@pytest.mark.parametrize("missing", ["plane", "github", "read"])
def test_a_claim_lost_before_a_permission_escalation_escalates_nothing(
    world, api, monkeypatch, missing
):
    """FR-013: the claim is confirmed after the reads, before the escalation
    is planned."""
    runs(world, (1, "completed", "failure"))
    lacking(world, api, missing)
    schedule(world)

    def expire():
        api.db.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "- INTERVAL '1 second' WHERE kind = %s",
            (ci_rerun.ACTION,),
        )

    during_the_read(monkeypatch, missing, expire)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["last_error"]) == ("failed", "claim lapsed")
    assert escalations(world) == []
    assert reran(world) == []


class Died(BaseException):
    """The executor's process ends mid-action: nothing records an outcome."""


def die_after_applying(world, monkeypatch) -> None:
    """The first request is applied on GitHub, then the process dies before
    the plane saves it; the row is handed out again once its lease runs out."""
    request = ci_rerun.pulls.rerun_failed_jobs

    def apply_then_die(*args):
        request(*args)
        raise Died

    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", apply_then_die)
    with pytest.raises(Died):
        world.run_actions()
    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", request)
    row = rerun_row(world)
    assert row["state"] == "running"
    assert row["result"] == {"requesting": {"run": 1, "run_attempt": 1}}


def test_a_request_applied_before_a_crash_is_never_replayed(world, api, monkeypatch):
    """Constitution III: the rerun GitHub applied before the plane saved it
    already failed again when the row is reconciled; it is counted as
    requested, not requested twice."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    die_after_applying(world, monkeypatch)
    api.fake.workflow_runs[("acme/app", 1)].update(
        status="completed", conclusion="failure"
    )
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["attempts"]) == ("done", 2)
    assert row["result"] == {"reran": [1, 2], "skipped": []}
    assert reran(world) == [1, 2]
    assert escalations(world) == []


@pytest.mark.parametrize("lost", ["attempt", "run"])
def test_an_unknown_request_outcome_escalates_instead_of_replaying(
    world, api, monkeypatch, lost
):
    """Constitution III: ambiguity escalates. When the run no longer shows
    whether the saved request was applied, nothing is requested again."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    die_after_applying(world, monkeypatch)
    if lost == "attempt":
        api.fake.workflow_runs[("acme/app", 1)].pop("run_attempt")
    else:
        del api.fake.workflow_runs[("acme/app", 1)]
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]["note"]) == (
        "done",
        "rerun outcome unknown; escalated",
    )
    assert reran(world) == [1]
    (escalation,) = escalations(world)
    assert escalation["dedup_key"] == f"cirerun:{APP['id']}#{PR}:{SHA}:1:ambiguous"
    payload = escalation["payload"]
    assert payload["policy_id"] == "ci-rerun-ambiguous"
    assert "workflow run 1" in payload["reason"]
    assert "github_outage" in payload["reason"]


def test_an_unknown_request_outcome_on_stale_work_escalates_nothing(
    world, api, monkeypatch
):
    """The ambiguity escalation is fenced too: a closed PR ends the row."""
    runs(world, (1, "completed", "failure"))
    schedule(world)
    die_after_applying(world, monkeypatch)
    api.fake.workflow_runs[("acme/app", 1)].pop("run_attempt")
    listing = ci_rerun.pulls.workflow_runs

    def list_then_close(*args):
        listed = listing(*args)
        apply(world, "closed")
        return listed

    monkeypatch.setattr(ci_rerun.pulls, "workflow_runs", list_then_close)
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]["note"]) == ("done", "PR is not open")
    assert escalations(world) == []
    assert reran(world) == [1]


def test_a_reclaimed_row_never_applies_a_request_still_in_flight_twice(
    world, api, monkeypatch
):
    """SC-004 / FR-012: a row handed out again while the earlier claim's
    request is still outstanding finds the run still failed at the saved
    attempt and requests it again; the late request lands on a queued run,
    which GitHub refuses, so the rerun is applied once and nothing escalates."""
    runs(world, (1, "completed", "failure"))
    schedule(world)
    request = ci_rerun.pulls.rerun_failed_jobs
    reclaimed = []

    def reclaim_while_in_flight(*args):
        if not reclaimed:
            reclaimed.append(True)
            # The lease runs out while the POST is outstanding; another
            # executor claims the row and reconciles before GitHub applies it.
            api.db.execute(
                "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
                "- INTERVAL '1 second' WHERE kind = %s",
                (ci_rerun.ACTION,),
            )
            world.run_actions()
        request(*args)

    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", reclaim_while_in_flight)
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["attempts"]) == ("done", 2)
    # The late refusal is not recorded over the newer claim's outcome.
    assert row["result"] == {"reran": [1], "skipped": []}
    assert reran(world) == [1]
    assert api.fake.workflow_runs[("acme/app", 1)]["run_attempt"] == 2
    assert escalations(world) == []


@pytest.mark.parametrize("since", ["queued", "failed again"])
def test_a_run_rerun_by_another_actor_is_read_again_before_its_request(
    world, api, monkeypatch, since
):
    """FR-011: the listing is a snapshot. A run another actor reran while an
    earlier request was outstanding is read again before its own request: a
    queued one is skipped, a failed one is requested at its fresh attempt."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    request = ci_rerun.pulls.rerun_failed_jobs

    def first_then_other_actor(*args):
        request(*args)
        if args[-1] == 1:
            status, conclusion = (
                ("queued", None) if since == "queued" else ("completed", "failure")
            )
            api.fake.workflow_runs[("acme/app", 2)].update(
                status=status, conclusion=conclusion, run_attempt=2
            )

    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", first_then_other_actor)
    if since == "queued":
        world.run_actions()
        row = rerun_row(world)
        assert (row["state"], row["result"]) == (
            "done",
            {"reran": [1], "skipped": [2]},
        )
        assert reran(world) == [1]
        return
    # The second request is answered 503: the saved attempt is the fresh one.
    api.fake.fail_rerun_after = 1
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]) == (
        "pending",
        {"reran": [1], "requesting": {"run": 2, "run_attempt": 2}},
    )
    assert reran(world) == [1]


def test_a_refused_request_stays_the_permission_hand_off_on_retry(
    world, api, monkeypatch
):
    """FR-014: a 403 is saved as an answered refusal before its escalation;
    when the escalation's reads fail and the row retries, the unchanged run
    is the refusal's `ci-rerun-unavailable`, never `ci-rerun-ambiguous`."""
    runs(world, (1, "completed", "failure"))
    lacking(world, api, "github")
    schedule(world)
    request, read = ci_rerun.pulls.rerun_failed_jobs, ci_rerun.pulls.pull
    refused = []

    def refuse(*args):
        refused.append(True)
        request(*args)

    def pull_unless_just_refused(*args):
        if refused and refused.pop():
            raise ci_rerun.GitHubUnavailable(503, "GET /repos/{repo}/pulls/{n}")
        return read(*args)

    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", refuse)
    monkeypatch.setattr(ci_rerun.pulls, "pull", pull_unless_just_refused)
    world.run_actions()
    row = rerun_row(world)
    assert row["state"] == "pending"
    assert row["result"]["requesting"] == {"run": 1, "run_attempt": 1, "answered": 403}
    assert escalations(world) == []
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    world.run_actions()
    row = rerun_row(world)
    assert (row["state"], row["result"]["note"]) == (
        "done",
        "rerun forbidden; escalated",
    )
    assert reran(world) == []
    (escalation,) = escalations(world)
    assert escalation["payload"]["policy_id"] == "ci-rerun-unavailable"


def test_each_position_escalates_a_missing_permission_again(world, api):
    """FR-014: a human who cleared the first `ci-rerun-unavailable` hand-off
    without granting the permission gets the PR back at the next position;
    the later escalation is not deduplicated against the completed one."""
    runs(world, (1, "completed", "failure"))
    lacking(world, api, "plane")
    pull = api.fake.pulls[("acme/app", PR)]
    for attempt in (1, 2):
        schedule(world, attempt=attempt)
        world.run_actions()
        assert {label["name"] for label in pull["labels"]} >= {"needs-human"}
        # A human re-runs nothing and removes the label.
        pull["labels"] = [{"name": "autop"}]
    assert reran(world) == []
    held = escalations(world)
    assert [e["dedup_key"] for e in held] == [
        f"cirerun:{APP['id']}#{PR}:{SHA}:{attempt}:unavailable" for attempt in (1, 2)
    ]
    assert [e["state"] for e in held] == ["done", "done"]
    assert {e["payload"]["policy_id"] for e in held} == {"ci-rerun-unavailable"}


def test_a_failure_held_by_a_running_rerun_is_replayed_once_it_ends(
    world, api, monkeypatch
):
    """SC-002 and FR-019: a rerun that failed again while the row still runs
    is held (no agent beside the rerun), and the row never requests a saved
    run again, so the failure is replayed as the PR's `ci_fix` once the row
    has ended, not lost."""
    runs(world, (1, "completed", "failure"), (2, "completed", "failure"))
    schedule(world)
    request = ci_rerun.pulls.rerun_failed_jobs
    held = []

    def run_one_fails_again(gh, token, repo, run_id):
        request(gh, token, repo, run_id)
        if run_id == 2:
            # Run 1's rerun already failed: its delivery queues a ci_fix.
            held.append(world.create("ci_fix", pr=PR))

    monkeypatch.setattr(ci_rerun.pulls, "rerun_failed_jobs", run_one_fails_again)
    world.run_actions()
    (skipped,) = held
    assert (skipped["state"], skipped["note"]) == ("skipped", ci_rerun.PENDING_NOTE)
    assert rerun_row(world)["state"] == "done" and reran(world) == [1, 2]
    (replay,) = [a for a in world.actions() if a["kind"] == "enqueue"]
    assert replay["state"] == "done"
    assert world.state(replay["result"]["job_id"])["state"] == "queued"


def test_a_failure_held_by_a_rerun_not_yet_started_is_not_replayed(world, api):
    """FR-019: a row whose listing is still ahead reruns that failure
    itself; no replay is planned."""
    schedule(world)
    skipped = world.create("ci_fix", pr=PR)
    assert (skipped["state"], skipped["note"]) == ("skipped", ci_rerun.PENDING_NOTE)
    assert [a for a in world.actions() if a["kind"] == "enqueue"] == []


# ── the settle's pure helpers (user story 2) ────────────────────────────────


def test_backoff_schedule_and_jitter_bounds():
    bases = [300, 600, 1200, 2400, 4800, 9600]
    for n, base in enumerate(bases, start=1):
        assert ci_rerun.backoff_seconds(n, lambda: 0.0) == base
        assert ci_rerun.backoff_seconds(n, lambda: 0.999999) == base + base // 10 - 1
        assert base <= ci_rerun.backoff_seconds(n) <= base + base // 10


def test_validate_bounds_and_redacts_evidence():
    token = "ghp_" + "A" * 36
    accepted = ci_rerun.validate(
        {
            "cause": "infrastructure",
            "category": "network",
            "evidence": f"reset by peer {token} " + "x" * 900,
            "checks": [f"t{i}" for i in range(30)] + ["n" * 300],
            "extra": "dropped",
        }
    )
    assert accepted is not None and set(accepted) == {
        "cause",
        "category",
        "evidence",
        "checks",
    }
    assert token not in accepted["evidence"]
    assert len(accepted["evidence"]) == ci_rerun.EVIDENCE_LIMIT
    assert accepted["checks"] == [f"t{i}" for i in range(20)]
    long = ci_rerun.validate(
        {
            "cause": "billing",
            "category": "payment_failed",
            "evidence": "",
            "checks": ["n" * 300],
        }
    )
    assert long["checks"] == ["n" * 120]
    bare = {"cause": "billing", "category": "spending_limit", "evidence": "limit"}
    assert ci_rerun.validate(bare)["checks"] == []
    for bad in (
        None,
        "github_outage",
        ["infrastructure"],
        {"cause": "infrastructure", "category": "spending_limit", "evidence": "e"},
        {"cause": "billing", "category": "network", "evidence": "e"},
        {"cause": "code", "category": "network", "evidence": "e"},
        {"cause": "infrastructure", "category": "unknown", "evidence": "e"},
        {"cause": "infrastructure", "category": ["network"], "evidence": "e"},
        {"cause": ["billing"], "category": "network", "evidence": "e"},
        {"cause": "infrastructure", "category": "network", "evidence": 7},
        {
            "cause": "infrastructure",
            "category": "network",
            "evidence": "e",
            "checks": "tests",
        },
    ):
        assert ci_rerun.validate(bad) is None, bad
    body = ci_rerun.comment_body(
        {
            **bare,
            "cause": "infrastructure",
            "category": "network",
            "evidence": "@team `x` <!-- autop -->",
            "checks": ["@ci"],
        },
        2,
        600,
        SHA,
    )
    assert body.startswith("<!-- autop -->\n<!-- autop-ci-rerun aaaaaaaaaaaa 2 -->")
    assert "@" not in body.replace("&#64;", "") and body.count("<!--") == 2
    assert "rerun 2 of 6" in body and "10 min" in body and "20 min" in body
