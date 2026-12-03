"""Control spec 023 US6: a filed post-release follow-up leaves Blocked only
once every exact release PR it recorded merged into its recorded base.

The US5 filing runs against the fake GitHub and board first (acme/app#34
merged, acme/control#35 open, both into `main`; or a three-repository
release, SC-003); the sweep then holds or releases the task, whatever a
person did to its epic, blocker, label or body, and no webhook path starts
work on it meanwhile.
"""

from __future__ import annotations

import httpx
import pytest

from atc import actions, protocol
from atc import human_followup_task as task
from atc.flows import human_followup_gate as gate
from atc.flows import human_followup_jobs as hf
from atc.flows import sweep as sweeps
from atc.store import actions as outbox
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.test_epic_release import BRANCH, WEB, _epic
from tests.test_human_followup_jobs import EPIC, _analyses, _merge
from tests.test_human_followup_results import LIVE, TAG, _claim, _proposal, _report
from tests.test_human_followup_task import EPIC_ID, _labels, _planned, _tasks
from tests.test_intake import jobs, send
from tests.test_sweep import SCHEDULED, fast_poll, run_sweep  # noqa: F401
from tests.world import SHA, World

pytestmark = requires_db


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


def _filed(world, api) -> dict:
    _planned(world, api)
    world.run_actions()
    (issue,) = _tasks(api)
    assert _status(api, issue) == "Blocked"
    return issue


def _status(api, issue: dict) -> str:
    return api.fake.card("acme", 1, "acme/app", issue["number"])["status"]


def _releases(world) -> list[dict]:
    return [a for a in world.actions() if a["kind"] == gate.ACTION]


def _notes(report: dict) -> str:
    return str(report["notes"])


def _tamper(api, issue: dict) -> None:
    """A person closes the epic early and strips every visible hold."""
    fake = api.fake
    fake.issues[EPIC]["state"] = "closed"
    fake.dependencies[("acme/app", issue["number"])] = []
    issue["labels"] = [
        x for x in issue["labels"] if x["name"] != "post-release-pending"
    ]
    issue["body"] = (
        issue["body"]
        .replace("Blocked-by: acme/control#1", "")
        .replace("<!-- autop:post-release-pending -->", "")
    )


def test_partial_release_keeps_task_blocked(world, api):
    issue = _filed(world, api)
    _tamper(api, issue)
    report = run_sweep(world)
    assert _status(api, issue) == "Blocked"
    assert _releases(world) == []
    assert "needs-human" not in _labels(issue)  # no freeform escalation either
    notes = _notes(report)
    assert f"acme/app#{issue['number']}: post-release follow-up held Blocked" in notes
    assert "acme/control#35 has not merged yet" in notes
    # Nor does a person's `needs-human` removal webhook release it.
    send(
        api,
        "issues",
        {
            "action": "unlabeled",
            "label": {"name": "needs-human"},
            "issue": {k: issue[k] for k in ("number", "state", "labels", "body")},
        },
    )
    world.run_actions()
    assert _status(api, issue) == "Blocked"


def test_complete_release_unblocks_once(world, api):
    issue = _filed(world, api)
    fake = api.fake
    fake.issues[EPIC]["state"] = "closed"  # as the release flow closes it
    # A routine review repair moved the head of the same PR before it merged.
    fake.pulls[("acme/control", 35)]["head"]["sha"] = "f" * 40
    _merge(fake, "acme/control", 35)
    run_sweep(world)
    assert _status(api, issue) == "Todo"
    assert "post-release-pending" not in _labels(issue)
    (row,) = _releases(world)
    assert row["state"] == "done" and row["result"]["note"] == "card → Todo"
    # Released for good: the next sweep neither plans nor moves it again.
    run_sweep(world)
    assert len(_releases(world)) == 1 and _status(api, issue) == "Todo"
    with api.db.transaction() as conn:
        assert gate.load(conn, world.workspace_id, world.project) == []


@pytest.mark.parametrize(
    "how", ["closed-unmerged", "retargeted", "replaced", "unreadable"]
)
def test_unproven_merge_never_unblocks(world, api, how):
    issue = _filed(world, api)
    _tamper(api, issue)
    fake = api.fake
    pull = fake.pulls[("acme/control", 35)]
    if how == "closed-unmerged":
        pull.update(state="closed", merged=False, merged_at=None)
        why = "acme/control#35 was closed without merge"
    elif how == "retargeted":
        pull["base"]["ref"] = "develop"
        _merge(fake, "acme/control", 35)
        why = "acme/control#35 targets acme/control:develop, not the recorded main"
    elif how == "replaced":
        # A replacement PR from the same branch into the same base merges;
        # the exact recorded one stays open and unmerged.
        fake.add_pull("acme/control", 37, sha="e" * 40, ref=BRANCH, base="main")
        _merge(fake, "acme/control", 37)
        why = "acme/control#35 has not merged yet"
    else:
        del fake.pulls[("acme/control", 35)]
        why = "acme/control#35 is unreadable"
    report = run_sweep(world)
    assert _status(api, issue) == "Blocked"
    assert _releases(world) == []
    note = next(n for n in _notes(report).split("; ") if "held Blocked" in n)
    assert why in note and len(note) <= 400


def test_a_failed_release_stays_held_and_is_replanned(world, api, monkeypatch):
    """The release's label write fails until its attempts run out: the task
    stays pending (no ordinary path releases it, retention keeps its gate)
    and, once GitHub recovers, the next sweep releases it through the gate."""
    issue = _filed(world, api)
    fake = api.fake
    _merge(fake, "acme/control", 35)
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    sweeps.run(svc, project)  # plans the release; not yet run
    (row,) = _releases(world)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET attempts = %s WHERE id = %s",
            (outbox.MAX_ATTEMPTS - 1, row["id"]),
        )
    monkeypatch.setattr(
        fake,
        "_label_delete",
        lambda bearer, path: httpx.Response(503, json={"message": "unavailable"}),
    )
    world.run_actions()
    (row,) = _releases(world)
    assert row["state"] == "failed"
    assert "post-release-pending" in _labels(issue) and _status(api, issue) == "Blocked"
    ref = f"acme/app#{issue['number']}"
    with api.db.transaction() as conn:
        assert gate.holds(conn, world.workspace_id, world.project, ref)
    _prune_aged(api)  # the failed release leaves the filing row, the gate
    assert task.ACTION in _kinds(world)
    monkeypatch.undo()  # GitHub recovers
    report = run_sweep(world)
    assert "release planned again after a failed release" in _notes(report)
    assert _status(api, issue) == "Todo"
    assert "post-release-pending" not in _labels(issue)
    first, second = _releases(world)
    assert (first["state"], second["state"]) == ("failed", "done")
    with api.db.transaction() as conn:
        assert gate.load(conn, world.workspace_id, world.project) == []
    run_sweep(world)
    assert len(_releases(world)) == 2


def test_failed_releases_stop_after_the_generation_cap(world, api, monkeypatch):
    """A release that keeps failing is re-planned at most `MAX_RELEASES`
    times in all; the task then stays pending and Blocked with an operator
    note instead of retrying for ever."""
    issue = _filed(world, api)
    fake = api.fake
    _merge(fake, "acme/control", 35)
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    monkeypatch.setattr(
        fake,
        "_label_delete",
        lambda bearer, path: httpx.Response(503, json={"message": "unavailable"}),
    )
    for n in range(1, gate.MAX_RELEASES + 1):
        sweeps.run(svc, project)  # plans generation n; not yet run
        rows = _releases(world)
        assert len(rows) == n
        with api.db.transaction() as conn:
            conn.execute(
                "UPDATE plane_actions SET attempts = %s WHERE id = %s",
                (outbox.MAX_ATTEMPTS - 1, rows[-1]["id"]),
            )
        world.run_actions()
        assert _releases(world)[-1]["state"] == "failed"
    report = run_sweep(world)
    assert len(_releases(world)) == gate.MAX_RELEASES
    assert f"{gate.MAX_RELEASES} releases failed" in _notes(report)
    assert "post-release-pending" in _labels(issue) and _status(api, issue) == "Blocked"
    ref = f"acme/app#{issue['number']}"
    with api.db.transaction() as conn:
        assert gate.holds(conn, world.workspace_id, world.project, ref)
    monkeypatch.undo()  # GitHub recovers: still no fourth generation
    run_sweep(world)
    assert len(_releases(world)) == gate.MAX_RELEASES
    assert _status(api, issue) == "Blocked"


def test_closed_task_stays_closed(world, api):
    issue = _filed(world, api)
    fake = api.fake
    fake.issues[EPIC]["state"] = "closed"
    _merge(fake, "acme/control", 35)
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    sweeps.run(svc, project)  # plans the release; not yet run
    (row,) = _releases(world)
    assert row["state"] == "pending"
    issue["state"] = "closed"  # the person finished it meanwhile
    world.run_actions()
    (row,) = _releases(world)
    assert row["state"] == "done"
    assert row["result"]["note"] == "closed task: left closed"
    assert issue["state"] == "closed" and _status(api, issue) == "Blocked"
    created = len([w for w in fake.writes if w["what"] == "create_issue"])
    # Later sweeps and outbox rounds neither reopen nor refile it.
    run_sweep(world)
    assert issue["state"] == "closed"
    assert len(_releases(world)) == 1
    assert len([w for w in fake.writes if w["what"] == "create_issue"]) == created
    assert len(_tasks(api)) == 1


def test_question_label_removal_never_resumes_a_pending_task(world, api):
    """A person who strips the task's labels and toggles the question label
    does not start an implement run on it while it is pending."""
    issue = _filed(world, api)
    _tamper(api, issue)
    issue["labels"] = [{"name": "P1"}]
    send(
        api,
        "issues",
        {
            "action": "unlabeled",
            "label": {"name": "blocked-on-question"},
            "issue": {k: issue[k] for k in ("number", "state", "labels", "body")},
        },
    )
    assert jobs(api, "implement") == []
    assert _status(api, issue) == "Blocked"


def _prune_aged(api) -> None:
    from atc.store import retention

    api.db.execute(
        "UPDATE plane_actions SET updated_at = CURRENT_TIMESTAMP - INTERVAL '400 days'"
    )
    retention.prune(api.db, event_days=90)


def _kinds(world) -> set[str]:
    return {a["kind"] for a in world.actions()}


def test_retention_keeps_the_gate_until_released(world, api):
    issue = _filed(world, api)
    _prune_aged(api)  # still pending: the filing row is the gate
    assert "file_epic_human_followup" in _kinds(world)
    with api.db.transaction() as conn:
        assert [p.ref for p in gate.load(conn, world.workspace_id, world.project)] == [
            f"acme/app#{issue['number']}"
        ]
    _merge(api.fake, "acme/control", 35)
    run_sweep(world)
    assert _status(api, issue) == "Todo"
    _prune_aged(api)  # released: the filing row goes, its release row stays
    assert "file_epic_human_followup" not in _kinds(world)
    assert gate.ACTION in _kinds(world)
    _prune_aged(api)
    assert gate.ACTION not in _kinds(world)
    run_sweep(world)
    assert _releases(world) == [] and _status(api, issue) == "Todo"


def test_a_pending_task_dragged_to_todo_is_never_picked(world, api):
    issue = _filed(world, api)
    _tamper(api, issue)
    issue["labels"] = [{"name": "P1"}]
    api.fake.card("acme", 1, "acme/app", issue["number"])["status"] = "Todo"
    report = run_sweep(world)
    assert jobs(api, "implement") == []
    assert gate.PICK_HOLD in str(report["trace"])


def test_a_person_adding_p0_never_starts_a_pending_task(world, api):
    issue = _filed(world, api)
    _tamper(api, issue)
    issue["labels"] = [{"name": "P0"}]
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "P0"},
            "issue": {k: issue[k] for k in ("number", "state", "labels", "body")},
        },
    )
    assert jobs(api, "implement") == []
    assert _status(api, issue) == "Blocked"


def test_a_reconciled_lost_filing_stays_gated(world, api, monkeypatch):
    """The last filing attempt's create lands but its answer is lost; the
    hand-off finds the issue by its marker. That issue is pending too: a
    person completing its card and stripping every visible hold never
    releases it before the exact merges."""
    row = _planned(world, api)
    fake = api.fake
    real_create = fake._issue_create
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET attempts = %s WHERE id = %s",
            (outbox.MAX_ATTEMPTS - 1, row["id"]),
        )

    def lost(bearer, path, body):
        real_create(bearer, path, body)
        return httpx.Response(503, json={"message": "unavailable"})

    monkeypatch.setattr(fake, "_issue_create", lost)
    world.run_actions()
    (issue,) = _tasks(api)
    ref = f"acme/app#{issue['number']}"
    (unfiled,) = [a for a in world.actions() if a["kind"] == task.UNFILED]
    assert unfiled["state"] == "done" and unfiled["result"]["issue"] == issue["number"]
    with api.db.transaction() as conn:
        pending = gate.load(conn, world.workspace_id, world.project)
    assert [p.ref for p in pending] == [ref]
    # As the hand-off asks, a person adds the Blocked card; then strips holds.
    fake.add_card("acme", 1, "acme/app", issue["number"], status="Blocked")
    _tamper(api, issue)
    issue["labels"] = [{"name": "P1"}]
    report = run_sweep(world)
    assert _status(api, issue) == "Blocked" and _releases(world) == []
    assert "needs-human" not in _labels(issue)
    assert jobs(api, "implement") == []
    assert f"{ref}: post-release follow-up held Blocked" in _notes(report)
    _merge(fake, "acme/control", 35)
    run_sweep(world)
    assert _status(api, issue) == "Todo"
    (release,) = _releases(world)
    assert release["state"] == "done"


def test_a_mention_or_comment_never_starts_a_pending_task(world, api):
    """A trusted `@autop-coder` mention is refused once and a plain comment
    queues no reply while the task is pending, its visible holds removed."""
    issue = _filed(world, api)
    _tamper(api, issue)
    issue["labels"] = [{"name": "P1"}]
    payload = {k: issue[k] for k in ("number", "state", "labels", "body")}
    for cid, body in ((4242, "@autop-coder do this now"), (4243, "Any news?")):
        # What each job builder would re-read, were the comment let through.
        api.fake.issue_comment_by_id[("acme/app", cid)] = {
            "id": cid,
            "body": body,
            "user": {"login": "example-user", "type": "User"},
            "issue_url": f"https://api.github.test/repos/acme/app/issues/{issue['number']}",
        }
        comment = {
            "id": cid,
            "body": body,
            "user": {"login": "example-user"},
            "author_association": "OWNER",
        }
        send(
            api,
            "issue_comment",
            {"action": "created", "issue": payload, "comment": comment},
            delivery=f"c{cid}",
        )
    world.run_actions()
    assert jobs(api, "issue_mention") == []
    assert jobs(api, "address_issue_comment") == []
    refusals = [
        c["body"]
        for c in api.fake.comments.get(("acme/app", issue["number"]), [])
        if "reason=post-release-pending" in c["body"]
    ]
    assert len(refusals) == 1 and "post-release follow-up" in refusals[0]
    assert _status(api, issue) == "Blocked"


THREE = "Integration repositories: `acme/control`, `acme/app`, `acme/web`."
RELEASES = (("acme/app", 34), ("acme/control", 35), ("acme/web", 36))


def test_three_repository_release_unblocks_after_the_third_merge(api):
    """SC-003: zero Todo follow-ups after one or two exact merges, every
    open one in Todo after the third, though the epic closed early."""
    world = World(api, SCHEDULED, extra_repos=(WEB,))
    fake = api.fake
    _epic(fake, THREE, merged_in=("acme/control", "acme/app", "acme/web"))
    fake.branches.update({(repo, BRANCH) for repo, _ in RELEASES})
    for repo, number in RELEASES:
        fake.add_pull(repo, number, sha=SHA, ref=BRANCH, base="main")
    fake.pulls[("acme/app", 34)]["body"] = f"Release notes.\n{TAG}\n{LIVE}"
    run_sweep(world)
    (job,) = _analyses(api)
    job = job | {"id": str(job["id"])}
    world.runner.register(
        protocol_max=protocol.HUMAN_FOLLOWUPS,
        repos_ready=["acme/app"],
        runtimes_ready=["claude"],
    )
    with api.db.transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'succeeded' WHERE kind <> %s", (hf.KIND,))
    fake.issues[EPIC]["id"] = EPIC_ID
    live = _proposal(title="Run the live smoke test", quote=LIVE)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(actions, "run_due", lambda _svc: 0)
        r = world.report(_claim(world), _report(job, [_proposal(), live]))
    assert r.status_code == 200, r.text
    world.run_actions()
    tasks = _tasks(api)
    assert len(tasks) == 2
    (filing,) = {
        tuple((x["repo"], x["number"]) for x in a["payload"]["releases"])
        for a in world.actions()
        if a["kind"] == task.ACTION
    }
    assert sorted(filing) == sorted(RELEASES)
    fake.issues[EPIC]["state"] = "closed"  # a person closed the epic early
    for merged, (repo, number) in enumerate(RELEASES, start=1):
        _merge(fake, repo, number)
        run_sweep(world)
        if merged < len(RELEASES):
            assert [_status(api, t) for t in tasks] == ["Blocked", "Blocked"]
            assert _releases(world) == []
    assert [_status(api, t) for t in tasks] == ["Todo", "Todo"]
    assert len(_releases(world)) == 2
