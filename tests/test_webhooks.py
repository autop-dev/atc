"""App webhook intake: verification before parsing, dedup, installation state."""

from __future__ import annotations

import concurrent.futures
import json

import pytest

from atc.flows import prepare
from atc.store import intake
from tests import harness
from tests.conftest import requires_db

pytestmark = requires_db

ORG = {"id": 500, "login": "acme", "type": "Organization"}
USER = {"id": 600, "login": "solo", "type": "User"}
REPOS = [
    {"id": 5001, "full_name": "acme/api", "private": True, "node_id": "R_1"},
    {"id": 5002, "full_name": "acme/web", "private": True, "node_id": "R_2"},
]


def _count(db, table: str) -> int:
    with db.transaction() as conn:
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def _installation(db, installation_id: int):
    with db.transaction() as conn:
        return intake.installation(conn, installation_id)


# ── verification ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "secret",
    [
        "wrong-secret",
        harness.WEBHOOK_SECRETS["coder"],  # another App's secret on the ATC route
    ],
)
def test_badly_signed_deliveries_are_rejected_before_parsing(api, db, secret):
    r = api.webhook("atc", "installation", {"action": "created"}, secret=secret)
    assert r.status_code == 401
    assert _count(api.db, "webhook_deliveries") == 0


def test_unsigned_and_unparseable_deliveries(api):
    r = api.anon.post(
        "/webhooks/github/atc",
        content=b"not json",
        headers={"X-GitHub-Event": "ping", "X-GitHub-Delivery": "d1"},
    )
    assert r.status_code == 401  # no signature: never parsed
    body = b"not json"
    r = api.anon.post(
        "/webhooks/github/atc",
        content=body,
        headers={
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "d2",
            "X-Hub-Signature-256": harness.sign(harness.WEBHOOK_SECRETS["atc"], body),
        },
    )
    assert r.status_code == 400
    assert api.anon.post("/webhooks/github/nope", content=b"{}").status_code == 404


def test_missing_delivery_id_is_rejected(api):
    body = json.dumps({"action": "x"}).encode()
    r = api.anon.post(
        "/webhooks/github/atc",
        content=body,
        headers={
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": harness.sign(harness.WEBHOOK_SECRETS["atc"], body),
        },
    )
    assert r.status_code == 400


# ── dedup ────────────────────────────────────────────────────────────────────


def test_a_replayed_delivery_is_a_noop(api):
    payload = {"action": "opened", "issue": {"number": 1}}
    first = api.webhook("atc", "issues", payload, delivery="same-id")
    second = api.webhook("atc", "issues", payload, delivery="same-id")
    # No project includes the (absent) repository: recorded, nothing to do.
    assert first.json() == {"outcome": "no project"}
    assert second.json() == {"outcome": "duplicate"}
    assert _count(api.db, "webhook_deliveries") == 1


def test_concurrent_duplicates_apply_once(api):
    """Twenty copies of one installation delivery racing: one applies."""
    api.fake.add_installation(77, "atc", ORG, REPOS)
    payload = {
        "action": "created",
        "installation": {"id": 77, "account": ORG, "repository_selection": "selected"},
        "sender": {"id": 1, "login": "x"},
    }

    def send(_):
        return api.webhook("atc", "installation", payload, delivery="race").json()[
            "outcome"
        ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = list(pool.map(send, range(20)))
    assert outcomes.count("applied") == 1
    assert outcomes.count("duplicate") == 19
    assert _count(api.db, "webhook_deliveries") == 1


def test_same_delivery_id_from_two_apps_is_two_deliveries(api):
    api.webhook("atc", "ping", {"zen": "x"}, delivery="shared")
    r = api.webhook("coder", "ping", {"zen": "x"}, delivery="shared")
    assert r.json() == {"outcome": "ignored"}


# ── installation state ───────────────────────────────────────────────────────


def test_org_installation_is_recorded_with_repos_synced_from_the_api(api):
    r = api.install("atc", 71, ORG, REPOS)
    assert r.json() == {"outcome": "applied"}
    inst = _installation(api.db, 71)
    assert (inst.app, inst.status, inst.account_login) == ("atc", "active", "acme")
    with api.db.transaction() as conn:
        repos = conn.execute(
            "SELECT repo_id FROM installation_repos WHERE installation_id = 71 "
            "ORDER BY repo_id"
        ).fetchall()
    assert [r["repo_id"] for r in repos] == [5001, 5002]


def test_personal_account_installation_is_rejected_and_never_tokened(api):
    """FR-003: recorded as rejected with a visible reason; no token minted."""
    r = api.install("atc", 72, USER, [{"id": 6001, "full_name": "solo/x"}])
    assert r.json() == {"outcome": "rejected_personal"}
    inst = _installation(api.db, 72)
    assert inst.status == "rejected"
    assert "organisation" in inst.status_reason
    assert [m for m in api.fake.minted if m["installation_id"] == 72] == []
    # Repositories of a personal account never enter the system.
    assert _count(api.db, "github_repos") == 0
    # Later events cannot resurrect it.
    api.webhook(
        "atc",
        "installation",
        {
            "action": "unsuspend",
            "installation": {"id": 72, "account": USER},
        },
    )
    assert _installation(api.db, 72).status == "rejected"


def test_installation_repositories_added_and_removed(api):
    api.install("coder", 73, ORG, REPOS[:1])
    r = api.webhook(
        "coder",
        "installation_repositories",
        {
            "action": "added",
            "installation": {
                "id": 73,
                "account": ORG,
                "repository_selection": "selected",
            },
            "repositories_added": [REPOS[1]],
            "repositories_removed": [{"id": 5001, "full_name": "acme/api"}],
        },
    )
    assert r.json() == {"outcome": "applied"}
    with api.db.transaction() as conn:
        ids = [
            row["repo_id"]
            for row in conn.execute(
                "SELECT repo_id FROM installation_repos WHERE installation_id = 73"
            ).fetchall()
        ]
    assert ids == [5002]


def test_repositories_for_an_unknown_installation_are_ignored(api):
    r = api.webhook(
        "atc",
        "installation_repositories",
        {
            "action": "added",
            "installation": {"id": 999, "account": ORG},
            "repositories_added": REPOS,
        },
    )
    assert r.json() == {"outcome": "ignored"}
    assert _count(api.db, "github_repos") == 0


def test_suspend_unsuspend_delete(api):
    api.install("reviewer", 74, ORG, REPOS)
    api.webhook(
        "reviewer",
        "installation",
        {
            "action": "suspend",
            "installation": {"id": 74, "account": ORG},
        },
    )
    assert _installation(api.db, 74).status == "suspended"
    api.webhook(
        "reviewer",
        "installation",
        {
            "action": "unsuspend",
            "installation": {
                "id": 74,
                "account": ORG,
                "repository_selection": "selected",
            },
        },
    )
    assert _installation(api.db, 74).status == "active"
    api.webhook(
        "reviewer",
        "installation",
        {
            "action": "deleted",
            "installation": {"id": 74, "account": ORG},
        },
    )
    assert _installation(api.db, 74).status == "deleted"


def test_reinstall_retires_the_previous_installation(api):
    api.install("atc", 75, ORG, REPOS)
    api.install("atc", 76, ORG, REPOS)
    assert _installation(api.db, 75).status == "deleted"
    assert _installation(api.db, 76).status == "active"


def test_github_outage_during_sync_records_nothing(api):
    api.fake.add_installation(78, "atc", ORG, REPOS)
    api.fake.down = True
    r = api.webhook(
        "atc",
        "installation",
        {
            "action": "created",
            "installation": {"id": 78, "account": ORG},
        },
        delivery="retry-me",
    )
    assert r.status_code == 502
    assert _count(api.db, "webhook_deliveries") == 0  # redelivery will process it
    api.fake.down = False
    r = api.webhook(
        "atc",
        "installation",
        {
            "action": "created",
            "installation": {"id": 78, "account": ORG},
        },
        delivery="retry-me",
    )
    assert r.json() == {"outcome": "applied"}


def test_signed_but_misshapen_payload_is_a_400_not_a_500(api):
    r = api.webhook("atc", "installation", {"action": "created", "installation": {}})
    assert r.status_code == 400
    assert r.json() == {"outcome": "malformed payload"}


def test_oversized_declared_body_is_refused_unread(api):
    r = api.anon.post(
        "/webhooks/github/atc",
        content=b"{}",
        headers={"Content-Length": str(26 * 1024 * 1024)},
    )
    assert r.status_code == 413


# ── control-repository coverage moves projects (spec 032 US2) ────────────────

CTL = {"id": 5003, "full_name": "acme/control", "private": True, "node_id": "R_3"}
CODER, REVIEWER = 82, 83


def _waiting_project(api, *, covered: bool):
    """alice owns acme; ATC covers api + control, Coder and Reviewer cover api
    (and control when `covered`). Returns her session and the project id."""
    api.fake.add_user("alice", 42)
    api.fake.set_role("acme", "alice", "admin")
    api.fake.add_board("acme", 1, "PVT_acme_1")
    api.install("atc", 81, ORG, [REPOS[0], CTL])
    for inst, app in ((CODER, "coder"), (REVIEWER, "reviewer")):
        api.install(app, inst, ORG, [REPOS[0], CTL] if covered else [REPOS[0]])
    alice = api.sign_in("alice")
    r = alice.post(
        alice.ws("/projects"),
        json={
            "name": "Alpha",
            "slug": "alpha",
            "org_id": ORG["id"],
            "board_number": 1,
            "control_repo_id": CTL["id"],
            "repo_ids": [REPOS[0]["id"]],
            "config": {},
        },
    )
    assert r.status_code == 201, r.text
    return alice, r.json()["id"]


def _control_delivery(api, app, inst, action, *, delivery=None):
    key = "repositories_added" if action == "added" else "repositories_removed"
    return api.webhook(
        app,
        "installation_repositories",
        {
            "action": action,
            "installation": {
                "id": inst,
                "account": ORG,
                "repository_selection": "selected",
            },
            key: [CTL],
        },
        delivery=delivery,
    )


def _status(alice, pid):
    p = alice.get(alice.ws(f"/projects/{pid}")).json()
    return p["status"], p["paused_reason"]


def _audits(api) -> list[str]:
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT action FROM audit_log WHERE action LIKE 'project_%%control%%' "
            "ORDER BY id"
        ).fetchall()
    return [r["action"] for r in rows]


WAITING = ("paused", "control_repo_uncovered")


def test_installation_repositories_added_resumes_the_waiting_project(api, monkeypatch):
    alice, pid = _waiting_project(api, covered=False)
    assert _status(alice, pid) == WAITING
    planned = []
    monkeypatch.setattr(prepare, "plan", lambda svc, ws: planned.append(ws))
    r = _control_delivery(api, "coder", CODER, "added")
    assert r.json() == {"outcome": "applied"}
    assert _status(alice, pid) == WAITING
    assert planned == []
    _control_delivery(api, "reviewer", REVIEWER, "added")
    assert _status(alice, pid) == ("active", None)
    assert _audits(api) == ["project_resumed_control_covered"]
    # The resumed project's repos are prepared, as a resume request would.
    assert planned == [alice.workspace_id]


def test_installation_repositories_removed_pauses_the_active_project(api):
    alice, pid = _waiting_project(api, covered=True)
    assert _status(alice, pid) == ("active", None)
    r = _control_delivery(api, "reviewer", REVIEWER, "removed")
    assert r.json() == {"outcome": "applied"}
    assert _status(alice, pid) == WAITING
    assert _audits(api) == ["project_paused_control_uncovered"]


def test_suspend_and_delete_pause_and_reinstall_resumes(api):
    alice, pid = _waiting_project(api, covered=True)

    def installation(action):
        return api.webhook(
            "reviewer",
            "installation",
            {
                "action": action,
                "installation": {
                    "id": REVIEWER,
                    "account": ORG,
                    "repository_selection": "selected",
                },
            },
        )

    installation("suspend")
    assert _status(alice, pid) == WAITING
    installation("unsuspend")
    assert _status(alice, pid) == ("active", None)
    installation("deleted")
    assert _status(alice, pid) == WAITING
    api.install("reviewer", 84, ORG, [REPOS[0], CTL])  # a reinstall
    assert _status(alice, pid) == ("active", None)
    assert _audits(api) == [
        "project_paused_control_uncovered",
        "project_resumed_control_covered",
        "project_paused_control_uncovered",
        "project_resumed_control_covered",
    ]


def test_a_replayed_coverage_delivery_changes_nothing(api):
    alice, pid = _waiting_project(api, covered=False)
    _control_delivery(api, "coder", CODER, "added")
    _control_delivery(api, "reviewer", REVIEWER, "added", delivery="cov-1")
    assert _status(alice, pid) == ("active", None)
    alice.patch(
        alice.ws(f"/projects/{pid}"),
        json={"status": "paused", "paused_reason": "holiday"},
    )
    r = _control_delivery(api, "reviewer", REVIEWER, "added", delivery="cov-1")
    assert r.json() == {"outcome": "duplicate"}
    assert _status(alice, pid) == ("paused", "holiday")
    assert _audits(api) == ["project_resumed_control_covered"]
