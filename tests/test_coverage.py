"""Control-repository coverage moves projects (spec 032 US2, S2.3/S2.4/S2.7):
an uncovered control repo pauses, the completing delivery resumes only what
the rule paused, co-owner workspaces are each reconciled through their own id,
and `ownership_lost` is never overwritten."""

from __future__ import annotations

import contextlib
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from atc.api import webhooks
from atc.db import Conflict, Rejected
from atc.flows import coverage_sync, prepare
from atc.github import queries
from atc.store import WorkspaceStore, coverage
from tests.conftest import requires_db

pytestmark = requires_db

ACME = {"id": 900, "login": "acme", "type": "Organization"}
API_REPO = {"id": 9001, "full_name": "acme/api", "private": True}
CTL_REPO = {"id": 9002, "full_name": "acme/control", "private": True}
# Autop ATC covers the control repo; Coder and Reviewer only the product repo.
INSTALLS = {"atc": 9100, "coder": 9101, "reviewer": 9102}


def _acme(api, *owners: str):
    for n, login in enumerate(owners):
        api.fake.add_user(login, 90 + n)
        api.fake.set_role("acme", login, "admin")
    api.fake.add_board("acme", 1, "PVT_acme_1")
    for app, inst in INSTALLS.items():
        repos = [API_REPO, CTL_REPO] if app == "atc" else [API_REPO]
        assert api.install(app, inst, ACME, repos).status_code == 200
    return [api.sign_in(login) for login in owners]


def _create(who, slug="alpha"):
    body = {
        "name": slug.title(),
        "slug": slug,
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": CTL_REPO["id"],
        "repo_ids": [API_REPO["id"]],
        "config": {},
    }
    r = who.post(who.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _add_control(api, app: str, delivery: str | None = None):
    return api.webhook(
        app,
        "installation_repositories",
        {
            "action": "added",
            "installation": {
                "id": INSTALLS[app],
                "account": ACME,
                "repository_selection": "selected",
            },
            "repositories_added": [CTL_REPO],
            "repositories_removed": [],
        },
        delivery=delivery,
    )


def _state(who, pid):
    p = who.get(who.ws(f"/projects/{pid}")).json()
    return p["status"], p["paused_reason"]


def _audit(api, action: str) -> list[dict]:
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT workspace_id, detail FROM audit_log WHERE action = %s ORDER BY id",
            (action,),
        ).fetchall()
    return [{"workspace_id": str(r["workspace_id"]), **r["detail"]} for r in rows]


def test_an_uncovered_control_repo_pauses_the_project_with_an_audit_row(api):
    (alice,) = _acme(api, "alice")
    for app in ("coder", "reviewer"):
        _add_control(api, app)
    pid = _create(alice)["id"]
    assert _state(alice, pid) == ("active", None)
    # Reviewer loses the control repo without a delivery; the store rule
    # pauses it and records why.
    api.db.execute(
        "DELETE FROM installation_repos WHERE installation_id = %s AND repo_id = %s",
        (INSTALLS["reviewer"], CTL_REPO["id"]),
    )
    with api.db.transaction() as conn:
        changes = coverage.reconcile_account(conn, ACME["id"])
    assert changes == [
        {
            "project_id": pid,
            "control_repo_id": CTL_REPO["id"],
            "workspace_id": alice.workspace_id,
            "status": "paused",
        }
    ]
    assert _state(alice, pid) == ("paused", coverage.CONTROL_UNCOVERED)
    assert _audit(api, "project_paused_control_uncovered") == [
        {
            "workspace_id": alice.workspace_id,
            "project_id": pid,
            "control_repo_id": CTL_REPO["id"],
        }
    ]
    with api.db.transaction() as conn:  # a second pass changes nothing
        assert coverage.reconcile_account(conn, ACME["id"]) == []


def test_the_completing_delivery_resumes_only_projects_paused_for_coverage(api):
    (alice,) = _acme(api, "alice")
    waiting = _create(alice, "alpha")
    assert (waiting["status"], waiting["paused_reason"]) == (
        "paused",
        coverage.CONTROL_UNCOVERED,
    )
    held = _create(alice, "beta")["id"]
    # A project the tenant paused before (a waiting one cannot be re-paused
    # by hand, S004).
    api.db.execute(
        "UPDATE projects SET paused_reason = 'holiday' WHERE id = %s", (held,)
    )
    _add_control(api, "coder")
    assert _state(alice, waiting["id"])[0] == "paused"
    _add_control(api, "reviewer")
    assert _state(alice, waiting["id"]) == ("active", None)
    assert _state(alice, held) == ("paused", "holiday")
    resumed = _audit(api, "project_resumed_control_covered")
    assert [a["project_id"] for a in resumed] == [waiting["id"]]


def _installation_delivery(api, app, inst, action, selection, delivery):
    return api.webhook(
        app,
        "installation",
        {
            "action": action,
            "installation": {
                "id": inst,
                "account": ACME,
                "repository_selection": selection,
                "permissions": {"metadata": "read"},
                "events": [],
            },
            "sender": {"id": 1, "login": "someone"},
        },
        delivery=delivery,
    )


def _resumed_once(api, alice, pid):
    assert _state(alice, pid) == ("active", None)
    resumed = _audit(api, "project_resumed_control_covered")
    assert resumed == [
        {
            "workspace_id": alice.workspace_id,
            "project_id": pid,
            "control_repo_id": CTL_REPO["id"],
        }
    ]


def test_an_all_repositories_reinstall_completes_coverage_once(api):
    """S2.3: Reviewer is reinstalled on "All repositories"; that one
    `installation` delivery activates the waiting project with one audit
    event, and its redelivery changes nothing."""
    (alice,) = _acme(api, "alice")
    _add_control(api, "coder")
    pid = _create(alice)["id"]
    assert _state(alice, pid) == ("paused", coverage.CONTROL_UNCOVERED)
    gone = _installation_delivery(
        api, "reviewer", INSTALLS["reviewer"], "deleted", "selected", None
    )
    assert gone.status_code == 200
    inst = api.fake.add_installation(9103, "reviewer", ACME, [API_REPO, CTL_REPO])
    inst.selection = "all"
    for _ in range(2):
        r = _installation_delivery(api, "reviewer", 9103, "created", "all", "all-1")
        assert r.status_code == 200, r.text
    assert r.json() == {"outcome": "duplicate"}
    with api.db.transaction() as conn:
        selection = conn.execute(
            "SELECT repository_selection FROM app_installations "
            "WHERE installation_id = 9103"
        ).fetchone()["repository_selection"]
    assert selection == "all"
    _resumed_once(api, alice, pid)


def test_an_accepted_permission_change_completes_coverage_once(api):
    """S2.3: GitHub added the control repo to Reviewer and that delivery was
    lost; the `new_permissions_accepted` delivery re-reads the grant from
    the API, activates the waiting project with one audit event, and its
    redelivery changes nothing."""
    (alice,) = _acme(api, "alice")
    _add_control(api, "coder")
    pid = _create(alice)["id"]
    assert _state(alice, pid) == ("paused", coverage.CONTROL_UNCOVERED)
    api.fake.installations[INSTALLS["reviewer"]].repos = [API_REPO, CTL_REPO]
    for _ in range(2):
        r = _installation_delivery(
            api,
            "reviewer",
            INSTALLS["reviewer"],
            "new_permissions_accepted",
            "selected",
            "accepted-1",
        )
        assert r.status_code == 200, r.text
    assert r.json() == {"outcome": "duplicate"}
    _resumed_once(api, alice, pid)


def test_both_co_owner_workspaces_are_reconciled_through_their_own_workspace(api):
    alice, bob = _acme(api, "alice", "bob")
    assert alice.workspace_id != bob.workspace_id
    a = _create(alice)["id"]
    b = _create(bob)["id"]
    _add_control(api, "coder")
    _add_control(api, "reviewer")
    assert _state(alice, a) == ("active", None)
    assert _state(bob, b) == ("active", None)
    rows = {
        r["project_id"]: r["workspace_id"]
        for r in _audit(api, "project_resumed_control_covered")
    }
    assert rows == {a: alice.workspace_id, b: bob.workspace_id}


def test_ownership_lost_wins_over_coverage(api):
    (alice,) = _acme(api, "alice")
    lost = _create(alice, "alpha")["id"]
    waiting = _create(alice, "beta")["id"]
    _add_control(api, "coder")
    api.db.execute(
        "UPDATE projects SET status = 'active', paused_reason = NULL WHERE id = %s",
        (lost,),
    )
    store = WorkspaceStore(api.db, alice.workspace_id)
    store.set_org_role(ACME["id"], "member")
    assert _state(alice, lost) == ("paused", "ownership_lost")
    # The coverage-paused project keeps its reason, but a non-owner
    # workspace resumes nothing when coverage completes.
    _add_control(api, "reviewer")
    assert _state(alice, lost) == ("paused", "ownership_lost")
    assert _state(alice, waiting) == ("paused", coverage.CONTROL_UNCOVERED)
    # Nor can the tenant resume it by hand while ownership is lost.
    with pytest.raises(Rejected, match="ownership of the organisation"):
        store.update_project(waiting, status="active")
    # Removing coverage again never overwrites `ownership_lost`.
    api.db.execute(
        "DELETE FROM installation_repos WHERE installation_id = %s AND repo_id = %s",
        (INSTALLS["reviewer"], CTL_REPO["id"]),
    )
    assert store.reconcile_control_coverage() == []
    assert _state(alice, lost) == ("paused", "ownership_lost")
    # Restored ownership resumes the ownership pause, and the coverage rule
    # in the same transaction makes the still-uncovered project wait.
    store.set_org_role(ACME["id"], "admin")
    assert _state(alice, lost) == ("paused", coverage.CONTROL_UNCOVERED)
    assert _state(alice, waiting) == ("paused", coverage.CONTROL_UNCOVERED)


class _Recorder:
    """A connection wrapper that records every statement it executes."""

    def __init__(self, conn):
        self.conn = conn
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql, params=()):
        self.statements.append((" ".join(str(sql).split()), tuple(params)))
        return self.conn.execute(sql, params)


def test_reconcile_account_runs_no_statement_without_a_workspace_id(api):
    alice, bob = _acme(api, "alice", "bob")
    _create(alice)
    _create(bob)
    _add_control(api, "coder")
    workspaces = {alice.workspace_id, bob.workspace_id}
    with api.db.transaction() as conn:
        rec = _Recorder(conn)
        coverage.reconcile_account(rec, ACME["id"])
        # Reviewer completes the coverage: both workspaces' projects resume.
        conn.execute(
            "INSERT INTO installation_repos (installation_id, repo_id) VALUES (%s, %s)",
            (INSTALLS["reviewer"], CTL_REPO["id"]),
        )
        assert len(coverage.reconcile_account(rec, ACME["id"])) == 2
    data = [s for s in rec.statements if "pg_advisory_xact_lock" not in s[0]]
    fanout = [s for s in data if s[0].startswith("SELECT workspace_id")]
    assert len(fanout) == 2  # one per call, the only unscoped read
    writes = [s for s in data if s not in fanout]
    assert len(writes) == 2 * 2 * 2 + 2  # two UPDATEs per workspace per call
    assert all(s[0].split()[0] in {"UPDATE", "INSERT"} for s in writes)
    for sql, params in writes:
        assert "workspace_id = %s" in sql or "audit_log (workspace_id" in sql
        assert workspaces & {str(p) for p in params}, sql
    # An organisation linked to no workspace runs only the fan-out read.
    with api.db.transaction() as conn:
        rec = _Recorder(conn)
        assert coverage.reconcile_account(rec, 123456) == []
    assert [s[0].split()[1] for s in rec.statements] == [
        "pg_advisory_xact_lock(hashtextextended(%s,",
        "workspace_id",
    ]


def test_restored_ownership_prepares_the_projects_its_coverage_rule_resumed(
    api, monkeypatch
):
    (alice,) = _acme(api, "alice")
    waiting = _create(alice)["id"]
    store = WorkspaceStore(api.db, alice.workspace_id)
    store.set_org_role(ACME["id"], "member")
    # Coverage completes while ownership is lost: nothing resumes yet.
    _add_control(api, "coder")
    _add_control(api, "reviewer")
    assert _state(alice, waiting) == ("paused", coverage.CONTROL_UNCOVERED)
    planned: list[str] = []
    monkeypatch.setattr(prepare, "plan", lambda svc, ws: planned.append(ws))
    # The owner re-verifies: the ownership restore's coverage rule resumes the
    # project, and its repos are prepared after that transaction committed.
    r = alice.post(alice.ws(f"/orgs/{ACME['id']}/verify"))
    assert r.status_code == 200, r.text
    assert _state(alice, waiting) == ("active", None)
    assert planned == [alice.workspace_id]
    assert [
        a["project_id"] for a in _audit(api, "project_resumed_control_covered")
    ] == [waiting]


# ── races on the coverage lock ───────────────────────────────────────────────


@contextlib.contextmanager
def _coverage_lock_held(api):
    """Hold acme's coverage lock, so racing transactions queue behind it."""
    with api.db.transaction() as conn:
        coverage.serialize(conn, ACME["id"])
        yield


def _await_lock_waiters(api, n: int) -> None:
    """Until `n` sessions of this database wait on a lock."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with api.db.transaction() as conn:
            waiting = conn.execute(
                "SELECT count(*) AS n FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()["n"]
        if waiting >= n:
            return
        time.sleep(0.02)
    raise AssertionError(f"{n} transactions never queued on a lock")


def _deliver_control(api, app: str) -> str:
    """The `installation_repositories` *added* delivery, handled in this thread."""
    return webhooks._installation_repositories(
        api.app.state.services,
        app,
        f"race-{app}",
        "added",
        {
            "action": "added",
            "installation": {
                "id": INSTALLS[app],
                "account": ACME,
                "repository_selection": "selected",
            },
            "repositories_added": [CTL_REPO],
            "repositories_removed": [],
        },
    )


def test_two_racing_deliveries_that_complete_coverage_resume_the_project_once(api):
    (alice,) = _acme(api, "alice")
    pid = _create(alice)["id"]
    with ThreadPoolExecutor(2) as pool:
        with _coverage_lock_held(api):
            futures = [
                pool.submit(_deliver_control, api, app) for app in ("coder", "reviewer")
            ]
            # Each has recorded its delivery and queues on the coverage lock
            # before its first installation write: neither has committed its
            # coverage when the lock is released.
            _await_lock_waiters(api, 2)
        assert [f.result(timeout=10) for f in futures] == ["applied", "applied"]
    assert _state(alice, pid) == ("active", None)
    assert [
        a["project_id"] for a in _audit(api, "project_resumed_control_covered")
    ] == [pid]
    assert _audit(api, "project_paused_control_uncovered") == []


@pytest.mark.parametrize("first", ["create", "deliver"])
def test_a_creation_racing_the_completing_delivery_ends_active(api, first):
    (alice,) = _acme(api, "alice")
    _add_control(api, "coder")
    store = WorkspaceStore(api.db, alice.workspace_id)

    def create():
        return store.create_project(
            name="Alpha",
            slug="alpha",
            account_id=ACME["id"],
            board_number=1,
            board_node_id="PVT_acme_1",
            control_repo_id=CTL_REPO["id"],
            repo_ids=[API_REPO["id"]],
            config={},
        )

    def deliver():
        return _deliver_control(api, "reviewer")

    order = [create, deliver] if first == "create" else [deliver, create]
    with ThreadPoolExecutor(2) as pool:
        with _coverage_lock_held(api):
            # Both queue on the coverage lock in this order (Postgres grants
            # a lock's waiters first come, first served); the delivery queues
            # before it writes Reviewer's coverage.
            futures = []
            for n, step in enumerate(order, start=1):
                futures.append(pool.submit(step))
                _await_lock_waiters(api, n)
        results = dict(
            zip(
                (s.__name__ for s in order),
                (f.result(10) for f in futures),
                strict=True,
            )
        )
    project = results["create"]
    assert results["deliver"] == "applied"
    resumed = _audit(api, "project_resumed_control_covered")
    if first == "create":
        # The creation could not see the uncommitted coverage: it stored the
        # project waiting, and the delivery's reconciliation resumed it.
        assert (project.status, project.paused_reason) == (
            "paused",
            coverage.CONTROL_UNCOVERED,
        )
        assert [a["project_id"] for a in resumed] == [project.id]
    else:
        # The delivery committed first: the creation saw full coverage.
        assert (project.status, project.paused_reason) == ("active", None)
        assert resumed == []
    assert _state(alice, project.id) == ("active", None)
    assert _audit(api, "project_paused_control_uncovered") == []


def test_a_coverage_refresh_racing_an_installation_delivery_never_deadlocks(api):
    """FR-005 with the sweep's refresh (FR-008): the refresh queues on the
    coverage lock first, then a delivery for an installation it will lock.
    Both take the coverage lock before any installation row, so neither
    waits on the other's row while holding the lock it needs."""
    (alice,) = _acme(api, "alice")
    pid = _create(alice)["id"]
    svc = api.app.state.services
    for app in ("coder", "reviewer"):  # GitHub covers the control repo now
        api.fake.installations[INSTALLS[app]].repos = [API_REPO, CTL_REPO]
    with ThreadPoolExecutor(2) as pool:
        with _coverage_lock_held(api):
            refresh = pool.submit(coverage_sync.refresh_account, svc, ACME["id"])
            _await_lock_waiters(api, 1)
            deliver = pool.submit(_deliver_control, api, "coder")
            _await_lock_waiters(api, 2)
        changes = refresh.result(timeout=10)
        assert deliver.result(timeout=10) == "applied"
    assert [c["project_id"] for c in changes] == [pid]
    assert _state(alice, pid) == ("active", None)
    assert [
        a["project_id"] for a in _audit(api, "project_resumed_control_covered")
    ] == [pid]


# ── an installation delivery's grant read vs a newer delivery (FR-005) ───────


def _covered_project(api):
    (alice,) = _acme(api, "alice")
    for app in ("coder", "reviewer"):
        _add_control(api, app)
        api.fake.installations[INSTALLS[app]].repos = [API_REPO, CTL_REPO]
    pid = _create(alice)["id"]
    assert _state(alice, pid) == ("active", None)
    return alice, pid


def _accept_permissions(api, delivery: str, selection: str = "selected") -> str:
    """Reviewer's `new_permissions_accepted` delivery, handled in this thread."""
    return webhooks._installation(
        api.app.state.services,
        "reviewer",
        delivery,
        "new_permissions_accepted",
        {
            "action": "new_permissions_accepted",
            "installation": {
                "id": INSTALLS["reviewer"],
                "account": ACME,
                "repository_selection": selection,
                "permissions": {"metadata": "read"},
                "events": [],
            },
            "sender": {"id": 1, "login": "someone"},
        },
    )


def _remove_control(api, delivery: str):
    api.fake.installations[INSTALLS["reviewer"]].repos = [API_REPO]
    reply = api.webhook(
        "reviewer",
        "installation_repositories",
        {
            "action": "removed",
            "installation": {
                "id": INSTALLS["reviewer"],
                "account": ACME,
                "repository_selection": "selected",
            },
            "repositories_added": [],
            "repositories_removed": [CTL_REPO],
        },
        delivery=delivery,
    )
    assert reply.json() == {"outcome": "applied"}


def _reviewer_control_rows(api) -> int:
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM installation_repos "
            "WHERE installation_id = %s AND repo_id = %s",
            (INSTALLS["reviewer"], CTL_REPO["id"]),
        ).fetchone()["n"]


def test_a_removal_during_an_installation_delivery_read_is_never_undone(
    api, monkeypatch
):
    """FR-005: the permissions delivery reads Reviewer's grant (control repo
    listed); GitHub then removes the control repo and that delivery commits
    first. The stale listing must not restore it: the grant is read again,
    and the project stays paused."""
    alice, pid = _covered_project(api)
    read = queries.installation_repositories
    calls = []

    def racing_read(apps, client, app, installation_id):
        repos = read(apps, client, app, installation_id)
        calls.append(installation_id)
        if len(calls) == 1:
            _remove_control(api, "removed-meanwhile")
        return repos

    monkeypatch.setattr(queries, "installation_repositories", racing_read)
    assert _accept_permissions(api, "accepted-race") == "applied"
    assert len(calls) == 2
    assert _reviewer_control_rows(api) == 0
    assert _state(alice, pid) == ("paused", coverage.CONTROL_UNCOVERED)
    paused = _audit(api, "project_paused_control_uncovered")
    assert [a["project_id"] for a in paused] == [pid]
    assert _audit(api, "project_resumed_control_covered") == []


def test_a_narrowed_selection_during_an_installation_delivery_read_is_never_undone(
    api, monkeypatch
):
    """FR-005: the permissions delivery's payload says "All repositories";
    during its grant read GitHub narrows Reviewer to selected repositories
    without the control repo and that delivery commits first. The retry
    re-reads the selection with the listing, so the stale `all` is never
    written back and the project stays paused."""
    alice, pid = _covered_project(api)
    api.fake.installations[INSTALLS["reviewer"]].selection = "all"
    read = queries.installation_repositories
    calls = []

    def racing_read(apps, client, app, installation_id):
        repos = read(apps, client, app, installation_id)
        calls.append(installation_id)
        if len(calls) == 1:
            api.fake.installations[INSTALLS["reviewer"]].selection = "selected"
            _remove_control(api, "narrowed-meanwhile")
        return repos

    monkeypatch.setattr(queries, "installation_repositories", racing_read)
    assert _accept_permissions(api, "accepted-all", selection="all") == "applied"
    assert len(calls) == 2
    with api.db.transaction() as conn:
        selection = conn.execute(
            "SELECT repository_selection FROM app_installations "
            "WHERE installation_id = %s",
            (INSTALLS["reviewer"],),
        ).fetchone()["repository_selection"]
    assert selection == "selected"
    assert _reviewer_control_rows(api) == 0
    assert _state(alice, pid) == ("paused", coverage.CONTROL_UNCOVERED)
    paused = _audit(api, "project_paused_control_uncovered")
    assert [a["project_id"] for a in paused] == [pid]
    assert _audit(api, "project_resumed_control_covered") == []


@pytest.mark.parametrize("payload_selection", ["all", None])
def test_a_removal_from_an_all_repositories_installation_pauses_in_its_delivery(
    api, payload_selection
):
    """FR-005: Reviewer selects all repositories; a delivery removing the
    control repo pauses the project in its own transaction with one audit
    event (the payload's selection, or the recorded one when it omits it),
    not at a later refresh."""
    alice, pid = _covered_project(api)
    api.db.execute(
        "UPDATE app_installations SET repository_selection = 'all' "
        "WHERE installation_id = %s",
        (INSTALLS["reviewer"],),
    )
    installation = {"id": INSTALLS["reviewer"], "account": ACME}
    if payload_selection:
        installation["repository_selection"] = payload_selection
    reply = api.webhook(
        "reviewer",
        "installation_repositories",
        {
            "action": "removed",
            "installation": installation,
            "repositories_added": [],
            "repositories_removed": [CTL_REPO],
        },
    )
    assert reply.json() == {"outcome": "applied"}
    assert _reviewer_control_rows(api) == 0
    assert _state(alice, pid) == ("paused", coverage.CONTROL_UNCOVERED)
    paused = _audit(api, "project_paused_control_uncovered")
    assert paused == [
        {
            "workspace_id": alice.workspace_id,
            "project_id": pid,
            "control_repo_id": CTL_REPO["id"],
        }
    ]
    # The API repo it still covers is untouched.
    with api.db.transaction() as conn:
        absent = conn.execute(
            "SELECT id FROM github_repos WHERE account_id = %s "
            "AND absent_since IS NOT NULL",
            (ACME["id"],),
        ).fetchall()
    assert [r["id"] for r in absent] == [CTL_REPO["id"]]


def test_an_installation_changed_during_every_read_is_left_for_redelivery(
    api, monkeypatch
):
    """FR-005: a newer delivery lands during each grant read; the delivery
    writes nothing (not even its id) and answers 503, so GitHub redelivers."""
    alice, pid = _covered_project(api)
    read = queries.installation_repositories
    calls = []

    def racing_read(apps, client, app, installation_id):
        repos = read(apps, client, app, installation_id)
        calls.append(installation_id)
        _remove_control(api, f"removed-{len(calls)}")
        api.fake.installations[INSTALLS["reviewer"]].repos = [API_REPO, CTL_REPO]
        return repos

    monkeypatch.setattr(queries, "installation_repositories", racing_read)
    with pytest.raises(Conflict):
        _accept_permissions(api, "accepted-busy")
    assert len(calls) == webhooks._READ_ATTEMPTS
    with api.db.transaction() as conn:
        seen = conn.execute(
            "SELECT count(*) AS n FROM webhook_deliveries WHERE delivery_id = %s",
            ("accepted-busy",),
        ).fetchone()["n"]
    assert seen == 0
    assert _state(alice, pid) == ("paused", coverage.CONTROL_UNCOVERED)
