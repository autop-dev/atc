from __future__ import annotations

import dataclasses
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from atc.flows import autop_blocker, followups, intake, outcomes
from atc.github import issues, pulls
from atc.solo import events
from atc.solo.repos import register
from atc.store import JobStore, WorkspaceStore, counters
from tests.test_solo_pulls import REPO, _create

pytest_plugins = ("tests.test_solo_pulls",)


@pytest.fixture
def event_solo(solo):
    services, project, repo_id, token, base, head = solo
    project = WorkspaceStore(services.database(), project.workspace_id).update_project(
        project.id,
        config={
            "agents": {
                "flows": {
                    "implement": {"runtime": "codex", "model": "terra"},
                    "pr_review": {"runtime": "claude"},
                    "address_review": {"runtime": "codex"},
                }
            }
        },
    )
    return services, project, repo_id, token, base, head


def _jobs(services, kind):
    with services.database().transaction() as conn:
        return conn.execute(
            "SELECT target, packet FROM jobs WHERE kind = %s AND state = 'queued'",
            (kind,),
        ).fetchall()


def _issue(solo, token, *, labels=None, repo=REPO):
    services = solo[0]
    return issues.create_issue(
        services.github,
        token,
        repo,
        title="Local task",
        body="Do the local work",
        labels=labels or [],
    )


def test_operator_task_queues_one_implement(event_solo):
    services = event_solo[0]
    created = _issue(event_solo, "operator", labels=["autop", "P0"])

    assert events.drain(services) == 1

    (job,) = _jobs(services, "implement")
    assert job["target"] == f"{REPO}#{created['number']}"
    assert job["packet"]["issue"]["number"] == created["number"]


def test_ready_queues_one_pr_review_for_the_head(event_solo):
    services, _project, _repo_id, token, _base, head = event_solo
    created = _create(event_solo)
    pulls.add_labels(services.github, token, REPO, created["number"], ["autop"])
    assert events.drain(services) == 2
    assert _jobs(services, "pr_review") == []

    pulls.mark_ready(services.github, token, created["node_id"])
    pulls.mark_ready(services.github, token, created["node_id"])

    assert events.drain(services) == 1

    (job,) = _jobs(services, "pr_review")
    assert job["packet"]["pr"]["head_sha"] == head


def test_requested_changes_queue_one_address_review(event_solo):
    services, _project, _repo_id, token, _base, head = event_solo
    created = _create(event_solo, draft=False)
    pulls.add_labels(services.github, token, REPO, created["number"], ["autop"])
    assert events.drain(services) == 2
    assert _jobs(services, "address_review") == []
    reviewer = services.apps["reviewer"].installation_token(-3).token
    review = pulls.post_review(
        services.github,
        reviewer,
        REPO,
        created["number"],
        commit_id=head,
        event="REQUEST_CHANGES",
        body="Please revise the local change",
    )

    assert events.drain(services) == 1

    (job,) = _jobs(services, "address_review")
    assert job["packet"]["review_id"] == review["id"]
    assert job["packet"]["feedback"] == "Please revise the local change"


@pytest.mark.parametrize("surface", ["issue_comment", "review_body"])
def test_operator_autop_request_reaches_intake(event_solo, surface):
    services, project, repo_id, _token, _base, head = event_solo
    forge = services.github
    if surface == "issue_comment":
        number = _issue(event_solo, "operator")["number"]
        posted = issues.comment(forge, "operator", REPO, number, "@autop status")
        permalink = (
            f"https://solo.invalid/{REPO}/issues/{number}#issuecomment-{posted['id']}"
        )
    else:
        number = _create(event_solo)["number"]
        posted = pulls.post_review(
            forge,
            "operator",
            REPO,
            number,
            commit_id=head,
            event="COMMENT",
            body="@autop status",
        )
        permalink = f"https://solo.invalid/{REPO}/pull/{number}#pullrequestreview-{posted['id']}"

    assert events.drain(services) == 2

    with services.database().transaction() as conn:
        (request,) = conn.execute(
            "SELECT id, source_surface, source_id, source_author, source_permalink, number "
            "FROM comment_requests WHERE workspace_id = %s AND project_id = %s AND repo_id = %s",
            (project.workspace_id, project.id, repo_id),
        ).fetchall()
        (action,) = conn.execute(
            "SELECT payload FROM plane_actions WHERE workspace_id = %s "
            "AND project_id = %s AND repo_id = %s AND kind = 'comment_advance'",
            (project.workspace_id, project.id, repo_id),
        ).fetchall()
    assert request["source_surface"] == surface
    assert request["source_id"] == posted["id"]
    assert request["number"] == number
    assert request["source_author"] == "operator"
    assert request["source_permalink"] == permalink
    assert action["payload"]["request_id"] == str(request["id"])


def test_closing_blocker_resumes_parked_implementation_once(event_solo):
    services, project, repo_id, token, _base, _head = event_solo
    db = services.database()
    ws, pid = project.workspace_id, project.id
    number = _issue(event_solo, token, labels=["autop", "P0"])["number"]
    blocker = _issue(event_solo, token, labels=["human-task"])["number"]
    assert events.drain(services) == 2
    record = followups.build(
        services, project, {"kind": "implement", "repo_id": repo_id, "number": number}
    )
    JobStore(db, ws).create_job(dataclasses.replace(record, state="failed"))
    job = outcomes.Job(
        record.id, ws, pid, record.kind, repo_id, REPO, record.packet, project.config
    )
    refusal = {"guard": "codex-git", "operation": "push origin main"}
    with db.transaction() as conn:
        autop_blocker.park(
            conn,
            outcomes.Plan(job, "test"),
            job,
            {"run": {"ok": False, "autop_blockers": [refusal]}},
            charged=None,
        )
        autop_blocker.bind(
            conn, ws, pid, REPO, autop_blocker.fingerprint(refusal), job.id, blocker
        )
    assert _jobs(services, "implement") == []

    for _ in range(2):
        issues.close_issue(services.github, "operator", REPO, blocker)
    assert events.drain(services) == 1

    (resumed,) = _jobs(services, "implement")
    assert resumed["target"] == record.target
    with db.transaction() as conn:
        assert not counters.evidence(
            conn, ws, pid, autop_blocker.key(REPO, number, "implement")
        )


def test_retarget_rearms_terminal_review_once(event_solo):
    services, project, repo_id, token, _base, head = event_solo
    db = services.database()
    forge = services.github
    number = _create(event_solo, base="work")["number"]
    pulls.add_labels(forge, token, REPO, number, ["autop", "needs-human"])
    key = f"prreview-terminal:{REPO}#{number}"
    with db.transaction() as conn:
        counters.set_evidence(
            conn,
            project.workspace_id,
            project.id,
            key,
            {"head": head, "base_ref": "work"},
        )
    pulls.mark_ready(forge, token, pulls.pull(forge, token, REPO, number)["node_id"])
    assert events.drain(services) == 4
    assert _jobs(services, "pr_review") == []

    for _ in range(2):
        pulls.set_base(forge, "operator", REPO, number, "main")
    assert events.drain(services) == 1

    (review,) = _jobs(services, "pr_review")
    assert review["packet"]["pr"]["head_sha"] == head
    with db.transaction() as conn:
        (edited,) = conn.execute(
            "SELECT payload FROM forge_events WHERE repo_id = %s "
            "AND event = 'pull_request' AND action = 'edited'",
            (repo_id,),
        ).fetchall()
        assert not counters.evidence(conn, project.workspace_id, project.id, key)
    assert edited["payload"]["changes"] == {"base": {"ref": {"from": "work"}}}
    assert edited["payload"]["pull_request"]["base"]["ref"] == "main"


def test_event_shares_the_change_transaction(event_solo, monkeypatch):
    services, _project, _repo_id, token, _base, _head = event_solo
    real_record = events.record

    def rollback_after_record(*args, **kwargs):
        real_record(*args, **kwargs)
        raise RuntimeError("roll back the local change")

    monkeypatch.setattr(events, "record", rollback_after_record)
    with pytest.raises(RuntimeError, match="roll back"):
        _issue(event_solo, token)
    assert events.drain(services) == 0

    monkeypatch.setattr(events, "record", real_record)
    _issue(event_solo, token)
    with services.database().transaction() as conn:
        assert (
            conn.execute("SELECT count(*) AS n FROM forge_items").fetchone()["n"] == 1
        )
        assert (
            conn.execute("SELECT count(*) AS n FROM forge_events").fetchone()["n"] == 1
        )


def test_redelivery_is_a_duplicate(event_solo, monkeypatch):
    services, _project, _repo_id, token, _base, _head = event_solo
    _issue(event_solo, token)
    outcomes = []
    real_handle = intake.handle

    def observed_handle(*args, **kwargs):
        outcome = real_handle(*args, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(intake, "handle", observed_handle)
    assert events.drain(services) == 1
    services.database().execute("UPDATE forge_events SET delivered_at = NULL")
    assert events.drain(services) == 1

    assert outcomes == ["applied", "duplicate"]
    with services.database().transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM webhook_deliveries "
                "WHERE delivery_id LIKE 'solo-%'"
            ).fetchone()["n"]
            == 1
        )


def test_failed_event_blocks_its_repository_and_retries(
    event_solo, monkeypatch, tmp_path
):
    services, project, _repo_id, token, _base, _head = event_solo
    workspace = WorkspaceStore(services.database(), project.workspace_id).workspace()
    register(
        services, workspace, project.id, "other", str(tmp_path / "other.git"), "main"
    )
    _issue(event_solo, token)
    _issue(event_solo, token)
    _issue(event_solo, token, repo="local/other")
    calls = []
    fail = True

    def flaky_handle(_svc, delivery, *_args):
        nonlocal fail
        calls.append(delivery)
        if fail:
            fail = False
            raise RuntimeError("intake unavailable")
        return "applied"

    monkeypatch.setattr(intake, "handle", flaky_handle)
    assert events.drain(services) == 1
    with services.database().transaction() as conn:
        rows = conn.execute(
            "SELECT delivery, delivered_at, attempts FROM forge_events ORDER BY id"
        ).fetchall()
    assert rows[0]["attempts"] == 1
    assert [row["delivered_at"] is not None for row in rows] == [False, False, True]
    first, second, other = [row["delivery"] for row in rows]

    assert events.drain(services) == 2
    assert calls == [first, other, first, second]


def test_two_drains_deliver_once(event_solo, monkeypatch):
    services, _project, _repo_id, token, _base, _head = event_solo
    _issue(event_solo, token)
    _issue(event_solo, token)
    with services.database().transaction() as conn:
        deliveries = conn.execute(
            "SELECT delivery FROM forge_events ORDER BY id"
        ).fetchall()
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def held_handle(_svc, delivery, *_args):
        with services.database().transaction() as conn:
            conn.execute(
                "SELECT id FROM forge_events WHERE delivery = %s FOR UPDATE NOWAIT",
                (delivery,),
            ).fetchone()
        calls.append(delivery)
        entered.set()
        assert release.wait(5)
        return "applied"

    monkeypatch.setattr(intake, "handle", held_handle)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(events.drain, services)
        try:
            assert entered.wait(2)
            second = workers.submit(events.drain, services)
            assert second.result(timeout=2) == 0
        finally:
            release.set()
        assert first.result(timeout=2) == 2

    assert calls == [row["delivery"] for row in deliveries]


def test_bot_created_issue_queues_nothing(event_solo):
    services, _project, _repo_id, token, _base, _head = event_solo
    _issue(event_solo, token, labels=["autop", "P0"])

    assert events.drain(services) == 1
    assert _jobs(services, "implement") == []


def test_labels_and_comments_record_the_changed_item_and_actor(event_solo):
    services, _project, repo_id, token, _base, _head = event_solo
    forge = services.github
    number = _create(event_solo)["number"]
    for _ in range(2):
        pulls.add_labels(forge, token, REPO, number, ["autop"])
    for _ in range(2):
        issues.remove_label(forge, token, REPO, number, "autop")
    comment = issues.comment(forge, "operator", REPO, number, "Local feedback")

    with services.database().transaction() as conn:
        opened, labeled, unlabeled, commented = conn.execute(
            "SELECT event, action, payload FROM forge_events WHERE repo_id = %s ORDER BY id",
            (repo_id,),
        ).fetchall()
    assert [
        (r["event"], r["action"]) for r in (opened, labeled, unlabeled, commented)
    ] == [
        ("pull_request", "opened"),
        ("pull_request", "labeled"),
        ("pull_request", "unlabeled"),
        ("issue_comment", "created"),
    ]
    assert labeled["payload"]["pull_request"]["labels"] == [{"name": "autop"}]
    assert unlabeled["payload"]["pull_request"]["labels"] == []
    payload = commented["payload"]
    assert "pull_request" in payload["issue"]
    assert payload["repository"]["id"] == repo_id
    assert payload["sender"] == {"login": "operator"}
    assert payload["comment"]["id"] == comment["id"]
    assert payload["comment"]["author_association"] == "OWNER"
