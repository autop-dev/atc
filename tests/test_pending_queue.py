"""The pending-work queue (core c81652d, #391, spec 296): everything waiting
to start, in start order, each with what it waits on — queued implement
requests, then the board cards the last sweep would start (beyond the free
slots too), then the other queued jobs and the held PR reviews."""

from __future__ import annotations

import pytest
from psycopg.types.json import Jsonb

from atc.api import runner_v1
from atc.flows import pending_queue
from atc.flows import sweep as sweeps
from atc.store import WorkspaceStore, incidents
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.world import APP, CONTROL, World

pytestmark = requires_db

SCHEDULED = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "scheduler": {"poll_minutes": 15, "max_agents": 1},
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def issue(number, *labels, body="x", autop=True):
    return {
        "number": number,
        "state": "open",
        "body": body,
        # Every board card here opts in to Autop; `autop=False` is a
        # person's own card.
        "labels": [{"name": n} for n in dict.fromkeys((*labels, *("autop",) * autop))],
        "node_id": f"I_{number}",
    }


def run_sweep(world):
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    report = sweeps.run(svc, project)
    world.run_actions()
    return report


def queue(world):
    r = world.who.get(world.who.ws(f"/projects/{world.project}/queue"))
    assert r.status_code == 200, r.text
    return r.json()


def rows(body):
    # A sweep also queues the runner's due worktree reaps (protocol 5 and up,
    # test_reap.py covers their queue line); these tests are about the rest.
    return [
        (i["source"], i["kind"], i["target"], i["waiting_on"])
        for i in body["items"]
        if i["kind"] != "reap_worktrees"
    ]


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


def test_before_any_sweep_the_queue_says_so(world):
    body = queue(world)
    assert body["items"] == []
    assert body["board"] == {"swept_at": None, "note": "no sweep yet"}
    assert body["agents"] == {"running": 0, "cap": 1}
    assert body["holds"] == []


def test_a_job_waiting_on_a_fallback_runtime_says_so(world, api):
    job = world.create("noop")
    route = {
        "full": {"provider": "claude", "model": "opus"},
        "fallbacks": [{"provider": "codex", "model": "astra"}],
        "open_circuits": [],
    }
    api.db.execute(
        "UPDATE jobs SET runtime = 'claude', packet = packet || %s WHERE id = %s",
        (Jsonb({"route": route}), job["id"]),
    )

    def waiting_on():
        return next(i for i in queue(world)["items"] if i["job_id"] == job["id"])[
            "waiting_on"
        ]

    registered = world.runner.register(
        protocol_max=27,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["codex"],
    )
    assert registered.status_code == 200, registered.text
    assert waiting_on() == "a free runner slot"

    world.runner.register(
        protocol_max=27,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["gemini"],
    )
    assert waiting_on() == (
        "a runner with the claude runtime, or codex through its fallback"
    )

    world.runner.register(
        protocol_max=26,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["codex"],
    )
    assert waiting_on() == (
        "a runner with the claude runtime, or codex through its fallback "
        "(fallback claims need autop at protocol 27)"
    )

    api.db.execute(
        "UPDATE jobs SET packet = jsonb_set(packet, '{route,fallbacks}', '[]') "
        "WHERE id = %s",
        (job["id"],),
    )
    assert waiting_on() == "a runner with the claude runtime"


def test_reason_names_missing_capabilities_in_order(api):
    config = SCHEDULED | {
        "runner_requires": {
            "acme/app": ["mobile-ios", "mobile-android"],
        }
    }
    world = World(api, config, runtimes=("gemini",))
    job = world.create("noop")
    api.db.execute("UPDATE jobs SET runtime = 'claude' WHERE id = %s", (job["id"],))

    def waiting_on():
        return next(
            item for item in queue(world)["items"] if item["job_id"] == job["id"]
        )["waiting_on"]

    world.runner.register(
        repos_ready=["acme/control"], runtimes_ready=["gemini"], tools_ready=[]
    )
    assert waiting_on() == "a runner with acme/app ready"

    world.runner.register(
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["gemini"],
        tools_ready=[],
    )
    assert waiting_on() == "a runner with mobile-ios, mobile-android ready"

    world.runner.register(
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["gemini"],
        tools_ready=["mobile-android"],
    )
    assert waiting_on() == "a runner with mobile-ios ready"

    info_response = world.who.post(
        world.who.ws("/runners"), json={"name": "offline-full"}
    )
    assert info_response.status_code == 201, info_response.text
    info = info_response.json()
    offline = RunnerClient(api, info["enrollment_token"])
    registered = offline.register(
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["gemini"],
        tools_ready=["mobile-ios", "mobile-android"],
    )
    assert registered.status_code == 200, registered.text
    api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '1 hour' "
        "WHERE id = %s",
        (info["id"],),
    )
    assert waiting_on() == "a runner with mobile-ios ready"

    world.runner.register(
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["gemini"],
        tools_ready=["mobile-ios", "mobile-android"],
    )
    assert waiting_on() == "a runner with the claude runtime"


def test_requests_then_every_board_card_then_jobs_in_start_order(world, api):
    fake = api.fake
    # The runner lacks the control repo's clone (its prepare job set aside).
    world.runner.register(repos_ready=["acme/app"], runtimes_ready=["claude", "codex"])
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")
    for n, prio in ((1, "P2"), (2, "P1"), (3, "P3")):
        fake.issues[("acme/app", n)] = issue(n, prio)
        fake.add_card("acme", 1, "acme/app", n, status="Todo")
    fake.issues[("acme/app", 9)] = issue(9, "P0", body="PACKET-ONLY-TEXT")
    request = world.create("implement", issue=9, priority="P0")
    control = world.create("noop", repo_id=CONTROL["id"])
    anywhere = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"), json={"kind": "noop"}
    ).json()
    report = run_sweep(world)
    # The queued request fills the one slot: every Todo card is deferred,
    # and all of them are listed, not only the free-slot share.
    assert report["dispatched"] == []
    assert [q["ref"] for q in report["queue"]] == [
        "acme/app#2",
        "acme/app#1",
        "acme/app#3",
    ]
    body = queue(world)
    assert rows(body) == [
        ("request", "implement", "acme/app#9", "a free runner slot"),
        ("board", "implement", "acme/app#2", "a free agent slot at the next sweep"),
        ("board", "implement", "acme/app#1", "a free agent slot at the next sweep"),
        ("board", "implement", "acme/app#3", "a free agent slot at the next sweep"),
        ("job", "noop", control["target"], "a runner with acme/control ready"),
        ("job", "noop", anywhere["target"], "a free runner slot"),
    ]
    positions = [i["position"] for i in body["items"]]  # with the reap rows
    assert positions == list(range(1, len(body["items"]) + 1))
    assert body["items"][0]["job_id"] == request["id"]
    assert body["items"][0]["priority"] == "P0"
    assert body["items"][1]["job_id"] is None
    assert body["board"]["swept_at"] and body["board"]["note"] == ""
    # Packet contents never leave the plane through this view.
    assert "PACKET-ONLY-TEXT" not in str(body)

    # The request starts; a console implement of a board card is a request
    # now, waits on the agent cap, and is not listed twice.
    claimed = world.runner.claim().json()["job"]
    assert claimed["job_id"] == request["id"]
    world.create("implement", issue=2, priority="P1")
    body = queue(world)
    assert rows(body)[:3] == [
        ("request", "implement", "acme/app#2", "an agent slot (1 of 1 in use)"),
        ("board", "implement", "acme/app#1", "a free agent slot at the next sweep"),
        ("board", "implement", "acme/app#3", "a free agent slot at the next sweep"),
    ]
    assert body["agents"] == {"running": 1, "cap": 1}


def test_an_epic_sibling_waits_on_the_epic_lock(world, api):
    fake = api.fake
    fake.issues[("acme/app", 60)] = issue(
        60, "epic", body="Integration branch: epic/lock-test"
    )
    fake.branches.add(("acme/app", "epic/lock-test"))
    for n in (61, 62):
        fake.issues[("acme/app", n)] = issue(n, "P1")
        fake.parents[("acme/app", n)] = fake.issues[("acme/app", 60)]
        fake.add_card("acme", 1, "acme/app", n, status="Todo")
    fake.subs[("acme/app", 60)] = [{"number": 61}, {"number": 62}]
    api.db.execute(
        "UPDATE projects SET config = jsonb_set(config, '{scheduler,max_agents}', '2')"
    )
    report = run_sweep(world)
    entry = next(t for t in report["trace"] if t["ref"] == "acme/app#62")
    assert entry["decision"] == "deferred"
    wait = "epic acme/app#60 (a sibling is being worked)"
    assert rows(queue(world)) == [
        ("request", "implement", "acme/app#61", "a free runner slot"),
        ("board", "implement", "acme/app#62", wait),
    ]
    # The next sweep sees the sibling's live job: the card is skipped as
    # "already being worked", and still listed as waiting on the epic.
    run_sweep(world)
    assert rows(queue(world))[1:] == [("board", "implement", "acme/app#62", wait)]


def test_an_uncovered_repository_waits_on_the_coder_app(world, api):
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    api.db.execute(
        "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
    )
    run_sweep(world)
    assert rows(queue(world)) == [
        ("board", "implement", "acme/app#1", "Autop Coder installed on acme/app"),
    ]


def test_a_paused_or_credential_held_project_says_what_holds_it(world, api):
    api.fake.issues[("acme/app", 1)] = issue(1, "P2")
    api.fake.issues[("acme/app", 2)] = issue(2, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    world.create("implement", issue=2)
    run_sweep(world)
    with api.db.transaction() as conn:
        incidents.record(
            conn,
            world.workspace_id,
            world.project,
            "acme",
            incidents.CREDENTIAL_INVALID,
            detail="refused ghs_" + "B" * 36,
            repo="acme/app",
            job_id="00000000-0000-4000-8000-000000000001",
        )
    body = queue(world)
    assert body["holds"] == [pending_queue.CREDENTIAL_HOLD]
    # Webhook and console jobs keep flowing under the hold (D78); the board
    # waits for it.
    assert rows(body) == [
        ("request", "implement", "acme/app#2", "a free runner slot"),
        ("board", "implement", "acme/app#1", pending_queue.CREDENTIAL_HOLD),
    ]
    assert "ghs_" not in str(body)

    paused = world.who.patch(
        world.who.ws(f"/projects/{world.project}"), json={"status": "paused"}
    )
    assert paused.status_code == 200, paused.text
    body = queue(world)
    assert body["holds"] == ["project paused", pending_queue.CREDENTIAL_HOLD]
    assert {i["waiting_on"] for i in body["items"]} == {"project paused"}


def test_reviews_held_by_an_unhealthy_runtime_are_listed_once(world, api):
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence) "
        "VALUES (%s, %s, 'review-runtime:claude', 0, %s::jsonb)",
        (
            world.workspace_id,
            world.project,
            '{"failures": [], "pending": [], "unhealthy": true, "affected": '
            f'[{{"repo_id": {APP["id"]}, "number": 12}}, '
            f'{{"repo_id": {APP["id"]}, "number": 12}}, '
            '{"repo_id": 999, "number": 3}]}',
        ),
    )
    body = queue(world)
    # A target outside the project's repositories is not shown.
    assert rows(body) == [
        (
            "held",
            "pr_review",
            "acme/app#12",
            "reviewer runtime claude to recover",
        )
    ]


def test_board_reasons_for_every_sweep_decision():
    reason = pending_queue.board_waiting_on
    assert reason({"decision": "deferred", "reason": "no free agent slot"}) == (
        "a free agent slot at the next sweep"
    )
    assert reason(
        {"decision": "suppressed", "reason": "suppressed:unchanged", "ref": "o/r#1"}
    ) == ("a change to the issue or its branch (unchanged since its hand-off)")
    assert reason(
        {"decision": "suppressed", "reason": "suppressed:hand-off pending"}
    ) == ("its needs-human hand-off to land")
    assert reason(
        {"decision": "skipped", "reason": "coder_app_uncovered", "ref": "o/r#1"}
    ) == ("Autop Coder installed on o/r")
    assert reason(
        {"decision": "deferred", "reason": "epic o/r#9", "epic": "o/r#9"}
    ) == ("epic o/r#9 (a sibling is being worked)")


def test_foreign_and_signed_out_queue_reads_are_404_and_401(world, api):
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    for path in (
        f"/api/v1/workspaces/{world.workspace_id}/projects/{world.project}/queue",
        mallory.ws(f"/projects/{world.project}/queue"),
    ):
        r = mallory.client.get(path)
        assert r.status_code == 404, path
        assert r.json() == {"detail": "not found"}
    assert (
        api.client().get(world.who.ws(f"/projects/{world.project}/queue")).status_code
        == 401
    )
