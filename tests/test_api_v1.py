"""`/api/v1`: org/repo/project rules (D-B), cross-tenant 404s, ownership loss."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import logging
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from atc import projectconfig, scheduler
from atc.api.v1 import COVERAGE_REREADS
from atc.flows import prepare, targetmerge
from atc.github import queries
from atc.github.client import GitHubUnavailable
from atc.github.repos import CREATE_PERMISSIONS
from atc.store import WorkspaceStore, sweeps
from tests.conftest import requires_db
from tests.fakegithub import WEB

pytestmark = requires_db

ACME = {"id": 800, "login": "acme", "type": "Organization"}
OTHER = {"id": 801, "login": "other", "type": "Organization"}
SOLO = {"id": 802, "login": "alice", "type": "User"}
API_REPO = {"id": 8001, "full_name": "acme/api", "private": True}
CTL_REPO = {"id": 8002, "full_name": "acme/control", "private": True}
BARE_REPO = {"id": 8003, "full_name": "acme/bare", "private": True}
OTHER_REPO = {"id": 8101, "full_name": "other/x", "private": True}
SOLO_REPO = {"id": 8201, "full_name": "alice/dotfiles", "private": True}


@pytest.fixture
def alice(api):
    """Alice owns acme (all three Apps cover api + control; only ATC covers
    bare), is a member of other, and has a personal-account install."""
    fake = api.fake
    fake.add_user("alice", 42)
    fake.set_role("acme", "alice", "admin")
    fake.set_role("other", "alice", "admin")
    fake.add_board("acme", 1, "PVT_acme_1")
    fake.add_board("acme", 2, "PVT_acme_2", closed=True)
    fake.add_board("other", 1, "PVT_other_1")
    api.install_all(8100, ACME, [API_REPO, CTL_REPO])
    api.install("atc", 8110, ACME | {}, [API_REPO, CTL_REPO, BARE_REPO])  # reinstall
    api.install("atc", 8120, OTHER, [OTHER_REPO])
    api.install_all(8130, OTHER, [OTHER_REPO])
    api.install("atc", 8140, SOLO, [SOLO_REPO])
    return api.sign_in("alice")


@pytest.fixture
def creator(alice, api):
    """Alice, with acme's Autop ATC reinstalled granting Administration write."""
    perms = {"administration": "write", "members": "read", "metadata": "read"}
    repos = [API_REPO, CTL_REPO, BARE_REPO]
    r = api.install("atc", 8150, ACME, repos, permissions=perms)
    assert r.status_code == 200, r.text
    return alice


def _project(**over):
    body = {
        "name": "Alpha",
        "slug": "alpha",
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": CTL_REPO["id"],
        "repo_ids": [API_REPO["id"]],
        "config": {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}},
    }
    return body | over


def test_org_coverage_grid(alice):
    orgs = {o["login"]: o for o in alice.get(alice.ws("/orgs")).json()}
    assert set(orgs) == {"acme", "other"}  # never the personal account
    assert orgs["acme"]["install_urls"]["coder"].endswith("target_id=800")
    repos = {r["full_name"]: r for r in alice.get(alice.ws("/orgs/800/repos")).json()}
    assert repos["acme/api"]["covered"] is True
    assert repos["acme/bare"]["coverage"] == {
        "atc": True,
        "coder": False,
        "reviewer": False,
    }


def test_create_read_update_delete_project(alice):
    r = alice.post(alice.ws("/projects"), json=_project())
    assert r.status_code == 201, r.text
    project = r.json()
    assert project["board"] == {"number": 1, "node_id": "PVT_acme_1"}
    assert project["org"] == {"id": 800, "login": "acme"}
    pid = project["id"]
    assert alice.get(alice.ws(f"/projects/{pid}")).json()["repo_ids"] == [8001]

    r = alice.patch(
        alice.ws(f"/projects/{pid}"),
        json={"repo_ids": [8001, 8002], "config": {"scheduler": {"poll_minutes": 15}}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["repo_ids"] == [8001, 8002]
    assert r.json()["config_version"] == 2
    routes = alice.get(alice.ws(f"/projects/{pid}/routing")).json()
    # The patch above replaced the config: review is off again.
    assert "not configured" in routes["flows"]["pr_review"]["reason"]
    assert routes["flows"]["implement"]["route"]["full"]["model"] == "opus"
    assert routes["flows"]["pre_review"] == {
        "route": None,
        "reason": "pre-review disabled (not configured for this project)",
    }
    assert routes["open_circuits"] == []
    r = alice.patch(
        alice.ws(f"/projects/{pid}"),
        json={"status": "paused", "paused_reason": "holiday"},
    )
    assert r.json()["status"] == "paused"

    assert alice.delete(alice.ws(f"/projects/{pid}")).status_code == 204
    assert alice.get(alice.ws(f"/projects/{pid}")).status_code == 404


def test_routing_endpoint_lists_audit(alice):
    config = {
        "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
        "audit": {"floor": "S3"},
        "prompt_appends": {"audit": "Weigh auth first."},
    }
    r = alice.post(alice.ws("/projects"), json=_project(config=config))
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    flows = alice.get(alice.ws(f"/projects/{pid}/routing")).json()["flows"]
    route = flows["audit"]["route"]
    assert route["flow"] == "audit"
    assert route["full"]["provider"] == "claude"
    assert route["full"]["thinking_tokens"] == 10000
    assert route["full"]["max_turns"] == 60
    assert route["cheap"] is None and route["fallbacks"] == []

    r = alice.patch(
        alice.ws(f"/projects/{pid}"), json={"config": {"audit": {"floor": "S9"}}}
    )
    assert r.status_code == 422, r.text
    assert "audit.floor" in r.text


def test_routing_endpoint_lists_issue_authoring(alice):
    # Spec 042 US2 S2.4: listed with its resolved route although it is not a
    # dispatched flow; the default follows the implement provider.
    r = alice.post(alice.ws("/projects"), json=_project())
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    flows = alice.get(alice.ws(f"/projects/{pid}/routing")).json()["flows"]
    route = flows["issue_authoring"]["route"]
    assert route["flow"] == "issue_authoring"
    full = route["full"]
    assert (full["provider"], full["model"], full["backend"]) == ("claude", "fable", "")
    assert full["thinking_tokens"] == 10000 and full["max_turns"] == 160
    assert route["cheap"] is None and route["fallbacks"] == []

    codex = {"agents": {"defaults": {"runtime": "codex"}}}
    r = alice.patch(alice.ws(f"/projects/{pid}"), json={"config": codex})
    assert r.status_code == 200, r.text
    flows = alice.get(alice.ws(f"/projects/{pid}/routing")).json()["flows"]
    full = flows["issue_authoring"]["route"]["full"]
    assert (full["provider"], full["model"], full["effort"]) == (
        "codex",
        "gpt-5.6-sol",
        "high",
    )


def test_routing_endpoint_reports_an_unrunnable_issue_authoring_route(
    alice, monkeypatch
):
    # A stored configuration is read tolerantly: a gemini-only project (refused
    # at save for its retro) shows the reason instead of a route (S2.3).
    r = alice.post(alice.ws("/projects"), json=_project())
    pid = r.json()["id"]
    gemini, _ = projectconfig.parse({"agents": {"defaults": {"runtime": "gemini"}}})
    monkeypatch.setattr(projectconfig, "for_project", lambda project: gemini)
    flows = alice.get(alice.ws(f"/projects/{pid}/routing")).json()["flows"]
    assert flows["issue_authoring"] == {
        "route": None,
        "reason": "issue authoring requires a native Claude or Codex route",
    }


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"repo_ids": [OTHER_REPO["id"]]}, "belong to the project's organisation"),
        ({"repo_ids": [SOLO_REPO["id"]]}, "belong to the project's organisation"),
        ({"control_repo_id": OTHER_REPO["id"]}, "belong to the project's organisation"),
        ({"repo_ids": [999999]}, "belong to the project's organisation"),
        ({"repo_ids": [BARE_REPO["id"]]}, "install all three Autop Apps"),
        ({"board_number": 7}, "is not a Projects board of acme"),
        ({"board_number": 2}, "is closed"),
        ({"slug": "Bad Slug"}, "slug"),
        ({"config": {"github_token": "x"}}, "credentials"),
        ({"config": {"agents": {"implement": "claude"}}}, "unknown"),
        ({"config": {"question_mentions": {"other/x": ["@a"]}}}, "outside"),
        ({"config": {"scheduler": {"engine": "llm"}}}, "deterministic"),
    ],
)
def test_project_rules_reject(alice, over, message):
    r = alice.post(alice.ws("/projects"), json=_project(**over))
    assert r.status_code == 422, r.text
    assert message in r.text
    assert alice.get(alice.ws("/projects")).json() == []


# ── a control repo waiting for coverage (spec 032 US2) ───────────────────────


def test_create_project_with_an_uncovered_control_repo_starts_paused(alice):
    r = alice.post(
        alice.ws("/projects"), json=_project(control_repo_id=BARE_REPO["id"])
    )
    assert r.status_code == 201, r.text
    project = r.json()
    assert project["control_repo_id"] == BARE_REPO["id"]
    assert (project["status"], project["paused_reason"]) == (
        "paused",
        "control_repo_uncovered",
    )
    # A covered control repo starts active, as before.
    r = alice.post(alice.ws("/projects"), json=_project(slug="beta"))
    assert (r.json()["status"], r.json()["paused_reason"]) == ("active", None)


def test_uncovered_product_repo_is_still_refused(alice):
    for over in (
        {"repo_ids": [BARE_REPO["id"]]},
        {"repo_ids": [BARE_REPO["id"]], "control_repo_id": BARE_REPO["id"]},
    ):
        r = alice.post(alice.ws("/projects"), json=_project(**over))
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == (
            "install all three Autop Apps on these repositories first: acme/bare"
        )
    assert alice.get(alice.ws("/projects")).json() == []


def test_an_absent_repo_is_refused_even_as_a_waiting_control_repo(api, alice):
    """FR-003: a repo the re-read listings omitted (`absent_since`) was
    deleted or transferred; it still belongs to the organisation's stored
    rows, but no project binds it, not even paused for coverage."""
    api.db.execute(
        "UPDATE github_repos SET absent_since = clock_timestamp() WHERE id = %s",
        (BARE_REPO["id"],),
    )
    for over in (
        {"control_repo_id": BARE_REPO["id"]},
        {"repo_ids": [API_REPO["id"], BARE_REPO["id"]]},
    ):
        r = alice.post(alice.ws("/projects"), json=_project(**over))
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == (
            "these repositories are no longer in the organisation: acme/bare"
        )
    assert alice.get(alice.ws("/projects")).json() == []
    pid = alice.post(alice.ws("/projects"), json=_project()).json()["id"]
    r = alice.patch(
        alice.ws(f"/projects/{pid}"), json={"control_repo_id": BARE_REPO["id"]}
    )
    assert r.status_code == 422, r.text
    assert "no longer in the organisation" in r.text


def test_resume_while_control_repo_uncovered_is_refused(alice):
    body = _project(control_repo_id=BARE_REPO["id"])
    pid = alice.post(alice.ws("/projects"), json=body).json()["id"]
    r = alice.patch(alice.ws(f"/projects/{pid}"), json={"status": "active"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == (
        "the control repository must be covered by all three Autop Apps first"
    )
    project = alice.get(alice.ws(f"/projects/{pid}")).json()
    assert (project["status"], project["paused_reason"]) == (
        "paused",
        "control_repo_uncovered",
    )


def test_switching_the_control_repo_reapplies_the_coverage_rule(alice):
    pid = alice.post(alice.ws("/projects"), json=_project()).json()["id"]
    r = alice.patch(
        alice.ws(f"/projects/{pid}"), json={"control_repo_id": BARE_REPO["id"]}
    )
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["paused_reason"]) == (
        "paused",
        "control_repo_uncovered",
    )
    r = alice.patch(
        alice.ws(f"/projects/{pid}"), json={"control_repo_id": CTL_REPO["id"]}
    )
    assert (r.json()["status"], r.json()["paused_reason"]) == ("active", None)
    # A manual pause is not lifted by a switch to a covered control repo.
    alice.patch(
        alice.ws(f"/projects/{pid}"),
        json={"status": "paused", "paused_reason": "holiday"},
    )
    alice.patch(alice.ws(f"/projects/{pid}"), json={"control_repo_id": BARE_REPO["id"]})
    r = alice.patch(
        alice.ws(f"/projects/{pid}"), json={"control_repo_id": CTL_REPO["id"]}
    )
    assert (r.json()["status"], r.json()["paused_reason"]) == ("paused", "holiday")


def test_the_plane_s_pause_reasons_are_reserved(alice):
    """A tenant's pause is never mistaken for one the coverage or ownership
    rule lifts by itself."""
    pid = alice.post(alice.ws("/projects"), json=_project()).json()["id"]
    for reason in ("control_repo_uncovered", "ownership_lost"):
        r = alice.patch(
            alice.ws(f"/projects/{pid}"),
            json={"status": "paused", "paused_reason": reason},
        )
        assert r.status_code == 422, r.text
        assert "reserved" in r.json()["detail"]
    assert alice.get(alice.ws(f"/projects/{pid}")).json()["status"] == "active"
    # Nor can a tenant's pause replace the plane's reason.
    body = _project(slug="beta", control_repo_id=BARE_REPO["id"])
    waiting = alice.post(alice.ws("/projects"), json=body).json()["id"]
    r = alice.patch(
        alice.ws(f"/projects/{waiting}"),
        json={"status": "paused", "paused_reason": "holiday"},
    )
    assert r.status_code == 422, r.text
    project = alice.get(alice.ws(f"/projects/{waiting}")).json()
    assert project["paused_reason"] == "control_repo_uncovered"


def test_board_of_another_org_is_rejected(alice, api):
    """`other`'s board #1 exists, but a project in acme cannot name it: the
    board lookup is rooted at the project's organisation."""
    api.fake.boards.pop(("acme", 1))
    r = alice.post(alice.ws("/projects"), json=_project())
    assert r.status_code == 422


def test_personal_account_cannot_be_used_as_an_org(alice):
    r = alice.post(alice.ws("/projects"), json=_project(org_id=SOLO["id"]))
    assert r.status_code == 404  # never linked, so not in this workspace


def test_non_owner_is_refused_and_recorded(alice, api):
    api.fake.set_role("acme", "alice", "member")
    r = alice.post(alice.ws("/projects"), json=_project())
    assert r.status_code == 422
    assert "owner of acme" in r.text
    assert alice.get(alice.ws("/orgs/800")).json()["role"] == "member"


def test_concurrent_creates_with_one_slug_admit_one(alice):
    def create(_):
        return alice.post(alice.ws("/projects"), json=_project()).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(create, range(8)))
    assert sorted(codes) == [201] + [409] * 7


def test_ownership_loss_pauses_and_restoration_resumes(alice, api):
    """US1-4: a tenant who stops owning the org has its projects paused."""
    pid = alice.post(alice.ws("/projects"), json=_project()).json()["id"]
    api.fake.set_role("acme", "alice", "member")
    api.webhook(
        "atc",
        "organization",
        {
            "action": "member_removed",
            "organization": {"id": 800, "login": "acme"},
            "membership": {"user": {"id": 42, "login": "alice"}},
        },
    )
    project = alice.get(alice.ws(f"/projects/{pid}")).json()
    assert (project["status"], project["paused_reason"]) == ("paused", "ownership_lost")
    # The tenant cannot simply resume it.
    r = alice.patch(alice.ws(f"/projects/{pid}"), json={"status": "active"})
    assert r.status_code == 422
    api.fake.set_role("acme", "alice", "admin")
    assert alice.post(alice.ws("/orgs/800/verify")).json()["role"] == "admin"
    assert alice.get(alice.ws(f"/projects/{pid}")).json()["status"] == "active"


def test_unlinking_an_org_with_projects_conflicts(alice):
    alice.post(alice.ws("/projects"), json=_project())
    assert alice.delete(alice.ws("/orgs/800")).status_code == 409
    assert alice.delete(alice.ws("/orgs/801")).status_code == 204


def test_github_outage_fails_closed_without_detail(alice, api):
    api.fake.down = True
    api.app.state.services.apps["atc"].forget(8110)
    r = alice.post(alice.ws("/projects"), json=_project())
    assert r.status_code == 502
    assert r.json() == {"detail": "GitHub is unavailable"}
    api.fake.down = False
    assert alice.get(alice.ws("/projects")).json() == []


# ── cross-tenant isolation (US1-5, FR-007) ───────────────────────────────────


def test_every_foreign_id_is_a_404_and_audited(alice, api):
    pid = alice.post(alice.ws("/projects"), json=_project()).json()["id"]
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    victim = alice.workspace_id
    probes = [
        ("GET", f"/api/v1/workspaces/{victim}"),
        ("GET", f"/api/v1/workspaces/{victim}/orgs"),
        ("GET", f"/api/v1/workspaces/{victim}/projects/{pid}"),
        ("PATCH", f"/api/v1/workspaces/{victim}"),
        ("DELETE", f"/api/v1/workspaces/{victim}/projects/{pid}"),
        # Her own workspace, alice's ids:
        ("GET", mallory.ws(f"/projects/{pid}")),
        ("PATCH", mallory.ws(f"/projects/{pid}")),
        ("DELETE", mallory.ws(f"/projects/{pid}")),
        ("GET", mallory.ws("/orgs/800")),
        ("GET", mallory.ws("/orgs/800/repos")),
        ("POST", mallory.ws("/orgs/800/verify")),
        ("DELETE", mallory.ws("/orgs/800")),
        ("GET", "/api/v1/workspaces/not-a-uuid"),
    ]
    for method, path in probes:
        body = {"name": "pwned"} if method == "PATCH" else None
        r = mallory.client.request(method, path, json=body, headers=mallory.headers)
        assert r.status_code == 404, (method, path, r.status_code)
        assert r.json() == {"detail": "not found"}
    # She cannot create a project on alice's org either.
    r = mallory.post(mallory.ws("/projects"), json=_project())
    assert r.status_code == 404
    # Alice's project is intact, and every probe was audited.
    assert alice.get(alice.ws(f"/projects/{pid}")).json()["name"] == "Alpha"
    with api.db.transaction() as conn:
        audited = conn.execute(
            "SELECT count(*) AS n FROM audit_log a JOIN tenants t ON t.id = a.tenant_id "
            "WHERE t.login = 'mallory' AND a.action = 'not_found'"
        ).fetchone()["n"]
    assert audited == len(probes) + 1


def test_a_second_owner_of_the_same_org_gets_an_independent_workspace(alice, api):
    """Two tenants may own one org; each links it into its own workspace and
    neither sees the other's projects."""
    alice.post(alice.ws("/projects"), json=_project())
    api.fake.add_user("bob", 43)
    api.fake.set_role("acme", "bob", "admin")
    bob = api.sign_in("bob")
    assert [o["login"] for o in bob.get(bob.ws("/orgs")).json()] == ["acme"]
    assert bob.get(bob.ws("/projects")).json() == []
    r = bob.post(bob.ws("/projects"), json=_project())
    assert r.status_code == 201  # same slug, other workspace


# ── sweep history (control spec 024, US2) ────────────────────────────────────


def test_sweep_read_bounded_and_old_routes_unchanged(alice, api, monkeypatch):
    """S2.4: the workspace read is one bounded query whatever the project
    count, rejects an out-of-range limit, and the project history read and
    Sweep now keep their contracts."""
    pids = [
        alice.post(alice.ws("/projects"), json=_project(slug=s)).json()["id"]
        for s in ("alpha", "beta", "gamma")
    ]
    t0 = dt.datetime(2026, 10, 1, tzinfo=dt.UTC)
    for i in range(30):
        api.db.execute(
            "INSERT INTO sweep_runs (id, workspace_id, project_id, payload, "
            "started_at, finished_at) VALUES (gen_random_uuid(), %s, %s, %s, %s, %s)",
            (alice.workspace_id, pids[i % 3], Jsonb({"n": i}), t0, t0),
        )
        t0 += dt.timedelta(minutes=1)

    statements: list[str] = []
    real = sweeps.history

    class Counting:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, params=None):
            statements.append(sql)
            return self.conn.execute(sql, params)

    monkeypatch.setattr(
        sweeps, "history", lambda conn, *a, **kw: real(Counting(conn), *a, **kw)
    )
    rows = alice.get(alice.ws("/sweeps?limit=7")).json()
    assert [r["report"]["n"] for r in rows] == list(range(29, 22, -1))
    assert len(statements) == 1 and "LIMIT" in statements[0]
    assert len(alice.get(alice.ws("/sweeps")).json()) == 30  # default 100
    with api.db.transaction() as conn:
        assert len(real(conn, alice.workspace_id, limit=10_000)) == 30  # clamped

    for bad in ("0", "-1", "501", "x"):
        r = alice.get(alice.ws(f"/sweeps?limit={bad}"))
        assert r.status_code == 422, (bad, r.status_code)

    # The project history read: same shape (no project_id), latest 20.
    old = alice.get(alice.ws(f"/projects/{pids[0]}/sweeps")).json()
    assert len(old) == 10
    assert set(old[0]) == {"id", "report", "started_at", "finished_at"}
    assert [r["report"]["n"] for r in old] == list(range(27, -1, -3))
    assert alice.get(alice.ws("/projects/not-a-uuid/sweeps")).status_code == 404
    # Sweep now still only schedules: no sweep row is written by the request.
    r = alice.post(alice.ws(f"/projects/{pids[1]}/sweep"))
    assert (r.status_code, r.json()) == (202, {"requested": True})
    assert len(alice.get(alice.ws("/sweeps?limit=500")).json()) == 30


# ── pull-request snapshots (control spec 037, US3) ───────────────────────────

T0 = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)


def _snapshot(api, workspace_id, repo_id, number, minute, **over):
    payload = {
        "title": f"PR {number}",
        "head": "a" * 40,
        "base": "main",
        "decision": "merge",
        "reasons": [],
    } | over
    api.db.execute(
        "INSERT INTO pr_snapshots (workspace_id, repo_id, pr_number, payload, "
        "captured_at) VALUES (%s, %s, %s, %s, %s)",
        (
            workspace_id,
            repo_id,
            number,
            Jsonb(payload),
            T0 + dt.timedelta(minutes=minute),
        ),
    )


def _merge_ctx(api, workspace_id, project_id):
    """What `targetmerge._record` / `_forget` read from an action context."""
    return SimpleNamespace(
        svc=SimpleNamespace(database=lambda: api.db),
        action=SimpleNamespace(workspace_id=workspace_id, project_id=project_id),
    )


def test_project_pulls_lists_the_projects_snapshots_newest_first(alice, api):
    """S3.1, S3.4: only the project's rows of this workspace (its repos and
    its control repo), newest first, with the merge pass's recorded strings
    unmodified; a merged PR is gone."""
    pid = alice.post(alice.ws("/projects"), json=_project()).json()["id"]
    beta = alice.post(alice.ws("/projects"), json=_project(slug="beta")).json()["id"]
    api.db.execute(
        "UPDATE project_repos SET repo_id = %s WHERE project_id = %s",
        (BARE_REPO["id"], beta),
    )
    api.db.execute(
        "UPDATE projects SET control_repo_id = %s WHERE id = %s",
        (BARE_REPO["id"], beta),
    )
    api.fake.add_user("bob", 43)
    api.fake.set_role("acme", "bob", "admin")
    bob = api.sign_in("bob")

    ctx = _merge_ctx(api, alice.workspace_id, pid)
    reasons = ["checks-pending:Autop / ci-fix", "human-not-approved-current-head:x"]
    waiting = {
        "number": 7,
        "title": "Fix <b>it</b> & ship",
        "headRefOid": "b" * 40,
        "baseRefName": "epic/037",
    }
    targetmerge._record(ctx, API_REPO["id"], waiting, "wait", reasons)
    api.db.execute(
        "UPDATE pr_snapshots SET captured_at = %s WHERE pr_number = 7",
        (T0 + dt.timedelta(minutes=5),),
    )
    targetmerge._record(ctx, CTL_REPO["id"], {"number": 9}, "merge", [])
    targetmerge._forget(ctx, CTL_REPO["id"], 9)  # merged
    _snapshot(
        api, alice.workspace_id, CTL_REPO["id"], 3, 10, decision="already-armed"
    )  # the control repo
    _snapshot(api, alice.workspace_id, BARE_REPO["id"], 4, 20)  # beta's repo
    _snapshot(api, bob.workspace_id, API_REPO["id"], 5, 30)  # other workspace

    r = alice.get(alice.ws(f"/projects/{pid}/pulls"))
    assert r.status_code == 200, r.text
    assert r.json() == {
        "pulls": [
            {
                "repo": "acme/control",
                "number": 3,
                "url": f"{WEB}/acme/control/pull/3",
                "title": "PR 3",
                "head": "a" * 40,
                "base": "main",
                "decision": "already-armed",
                "reasons": [],
                "captured_at": "2026-09-01T00:10:00+00:00",
            },
            {
                "repo": "acme/api",
                "number": 7,
                "url": f"{WEB}/acme/api/pull/7",
                "title": "Fix <b>it</b> & ship",
                "head": "b" * 40,
                "base": "epic/037",
                "decision": "wait",
                "reasons": reasons,
                "captured_at": "2026-09-01T00:05:00+00:00",
            },
        ],
        "truncated": False,
    }
    # The other project and workspace see their own rows only.
    beta_rows = alice.get(alice.ws(f"/projects/{beta}/pulls")).json()["pulls"]
    assert [(p["repo"], p["number"]) for p in beta_rows] == [("acme/bare", 4)]
    bob_pid = bob.post(bob.ws("/projects"), json=_project()).json()["id"]
    bob_rows = bob.get(bob.ws(f"/projects/{bob_pid}/pulls")).json()["pulls"]
    assert [(p["repo"], p["number"]) for p in bob_rows] == [("acme/api", 5)]


def test_project_pulls_truncates_at_100(alice, api):
    """S3.2: the newest 100 and `truncated` only when more exist."""
    pid = alice.post(alice.ws("/projects"), json=_project()).json()["id"]
    for n in range(1, 101):
        _snapshot(api, alice.workspace_id, API_REPO["id"], n, n)
    body = alice.get(alice.ws(f"/projects/{pid}/pulls")).json()
    assert (len(body["pulls"]), body["truncated"]) == (100, False)
    _snapshot(api, alice.workspace_id, API_REPO["id"], 101, 101)
    body = alice.get(alice.ws(f"/projects/{pid}/pulls")).json()
    assert body["truncated"] is True
    assert [p["number"] for p in body["pulls"]] == list(range(101, 1, -1))


def test_delete_tenant_requires_confirmation(alice, api):
    r = alice.delete("/api/v1/me", json={"confirm_login": "nope"})
    assert r.status_code == 422
    assert (
        alice.delete("/api/v1/me", json={"confirm_login": "alice"}).status_code == 204
    )
    assert alice.get("/api/v1/me").status_code == 401


def test_readyz_checks_the_real_database(api):
    assert api.anon.get("/readyz").json()["status"] == "ready"
    api.db.execute(
        "INSERT INTO schema_migrations (version, name, checksum) VALUES (99, 'x', 'y')"
    )
    try:
        r = api.anon.get("/readyz")
        assert r.status_code == 503
        assert r.json() == {"status": "not_ready", "reason": "schema revision mismatch"}
    finally:
        api.db.execute("DELETE FROM schema_migrations WHERE version = 99")


# ── plane-side control repository creation (spec 032 US3) ────────────────────

CREATE = "/orgs/800/control-repo"


def _creates(api) -> int:
    return api.fake.requests.count(("POST", "/orgs/acme/repos"))


def _stored(api, full_name: str) -> tuple[int, int]:
    with api.db.transaction() as conn:
        repos = conn.execute(
            "SELECT count(*) AS n FROM github_repos WHERE full_name = %s",
            (full_name,),
        ).fetchone()["n"]
        audits = conn.execute(
            "SELECT count(*) AS n FROM audit_log WHERE action = 'control_repo_created'"
        ).fetchone()["n"]
    return repos, audits


@pytest.mark.parametrize("auto_add", [False, True])
def test_control_repo_creation_records_the_repo_and_reports_coverage(
    creator, api, auto_add
):
    api.fake.auto_add_created = auto_add
    assert creator.post(creator.ws(CREATE), json={"slug": "Bad"}).status_code == 422
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 201, r.text
    repo = r.json()
    assert set(repo) == {
        "id",
        "full_name",
        "private",
        "archived",
        "coverage",
        "covered",
    }
    assert (repo["full_name"], repo["private"], repo["archived"]) == (
        "acme/alpha-autopilot",
        True,
        False,
    )
    # Coverage is the re-read installation list, not an assumption.
    assert repo["coverage"] == {"atc": auto_add, "coder": False, "reviewer": False}
    assert repo["covered"] is False
    assert [x["full_name"] for x in api.fake.org_repos["acme"]] == [
        "acme/alpha-autopilot"
    ]
    [sent] = api.fake.repo_creates
    assert (sent["name"], sent["private"], sent["auto_init"]) == (
        "alpha-autopilot",
        True,
        True,
    )
    # One fresh token narrowed to the creation permissions, on acme's ATC.
    narrowed = [m for m in api.fake.minted if m.get("permissions")]
    assert narrowed == [{"installation_id": 8150, "permissions": CREATE_PERMISSIONS}]
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT account_id, private, default_branch FROM github_repos "
            "WHERE id = %s",
            (repo["id"],),
        ).fetchone()
        audit = conn.execute(
            "SELECT workspace_id, detail FROM audit_log "
            "WHERE action = 'control_repo_created'"
        ).fetchall()
    assert (row["account_id"], row["private"], row["default_branch"]) == (
        800,
        True,
        "main",
    )
    assert [(str(a["workspace_id"]), a["detail"]) for a in audit] == [
        (
            creator.workspace_id,
            {"org": "acme", "repo": "acme/alpha-autopilot", "repo_id": repo["id"]},
        )
    ]
    listed = {
        x["full_name"]: x for x in creator.get(creator.ws("/orgs/800/repos")).json()
    }
    assert listed["acme/alpha-autopilot"]["coverage"]["atc"] is auto_add
    assert listed["acme/api"]["covered"] is True  # the re-sync kept the rest


def test_control_repo_creation_without_the_permission_names_the_acceptance_step(
    alice, api
):
    r = alice.post(alice.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 422
    assert r.json() == {
        "detail": "accept Autop ATC's updated permissions on acme first"
    }
    assert _creates(api) == 0
    assert _stored(api, "acme/alpha-autopilot") == (0, 0)


def test_control_repo_creation_by_a_non_owner_is_refused(creator, api):
    api.fake.set_role("acme", "alice", "member")
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 422
    assert "owner of acme" in r.text
    assert creator.get(creator.ws("/orgs/800")).json()["role"] == "member"
    assert _creates(api) == 0


def test_control_repo_creation_conflicts_on_an_existing_name(creator, api):
    api.fake.org_repos["acme"] = [{"id": 8999, "full_name": "acme/alpha-autopilot"}]
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 409
    assert "acme/alpha-autopilot" in r.json()["detail"]
    assert _stored(api, "acme/alpha-autopilot") == (0, 0)


def test_control_repo_creation_github_error_stores_nothing(creator, api, caplog):
    caplog.set_level(logging.WARNING, logger="atc")
    api.fake.fail_repo_create = 500
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 502
    assert r.json() == {"detail": "GitHub is unavailable"}
    api.fake.fail_repo_create = 403
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert (r.status_code, r.json()) == (502, {"detail": "GitHub request failed"})
    assert _stored(api, "acme/alpha-autopilot") == (0, 0)
    failures = [m.getMessage() for m in caplog.records if "GitHub" in m.getMessage()]
    assert failures == [
        "GitHub failure: GitHub returned 500 for POST /orgs/{org}/repos",
        "GitHub failure: GitHub returned 403 for POST /orgs/{org}/repos",
    ]


def test_control_repo_creation_survives_a_failed_coverage_reread(
    creator, api, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING, logger="atc")
    api.fake.auto_add_created = True

    def down(*_args, **_kwargs):
        raise GitHubUnavailable(503, "GET /installation/repositories")

    monkeypatch.setattr(queries, "installation_repositories", down)
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    # Created on GitHub, so recorded with its audit; the stored coverage is
    # not current, so a fixed failure says so instead of claiming it (FR-011).
    assert r.status_code == 502, r.text
    assert r.json() == {
        "detail": "acme/alpha-autopilot was created, but GitHub did not confirm "
        "its coverage; refresh the organisation's repositories"
    }
    assert _stored(api, "acme/alpha-autopilot") == (1, 1)
    assert "coverage re-read failed: GitHub returned 503 for GET " in caplog.text
    listed = {
        x["full_name"]: x["covered"]
        for x in creator.get(creator.ws("/orgs/800/repos")).json()
    }
    assert listed["acme/api"] is True  # nothing replaced
    # A retry names the existing repository and records nothing twice.
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 409
    assert _stored(api, "acme/alpha-autopilot") == (1, 1)


def test_control_repo_coverage_reread_never_overwrites_a_newer_webhook(
    creator, api, monkeypatch
):
    """A coverage change committed between the re-read and its recording wins
    over the older list: the list is read again, so the addition, the removal
    and the created repository's own coverage all survive (FR-011)."""
    api.fake.auto_add_created = True
    added = {"id": 8004, "full_name": "acme/web", "private": True}
    reread = queries.installation_repositories
    reads = []

    def racing(*args, **kwargs):
        listed = reread(*args, **kwargs)
        reads.append([x["id"] for x in listed])
        if len(reads) == 1:
            # GitHub changes the selection and announces it meanwhile.
            inst = api.fake.installations[8150]
            inst.repos = [x for x in inst.repos if x["id"] != 8002] + [added]
            r = api.webhook(
                "atc",
                "installation_repositories",
                {
                    "action": "added",
                    "installation": {
                        "id": 8150,
                        "account": ACME,
                        "repository_selection": "selected",
                    },
                    "repositories_added": [added],
                    "repositories_removed": [CTL_REPO],
                },
            )
            assert r.json() == {"outcome": "applied"}
        return listed

    monkeypatch.setattr(queries, "installation_repositories", racing)
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 201, r.text
    created = r.json()["id"]
    assert r.json()["coverage"] == {"atc": True, "coder": False, "reviewer": False}
    assert len(reads) == 2
    assert created in reads[0]  # the superseded list had it too
    with api.db.transaction() as conn:
        ids = {
            row["repo_id"]
            for row in conn.execute(
                "SELECT repo_id FROM installation_repos WHERE installation_id = 8150"
            ).fetchall()
        }
    assert 8004 in ids  # the newer addition
    assert 8002 not in ids  # the newer removal
    assert ids == {8001, 8003, 8004, created}


def test_control_repo_coverage_rereads_are_bounded(creator, api, monkeypatch):
    """Every re-read superseded: at most `COVERAGE_REREADS` lists are read,
    coverage stays as the webhooks stored it, and the answer is a fixed
    retryable failure instead of that unconfirmed coverage (FR-011)."""
    api.fake.auto_add_created = True
    reread = queries.installation_repositories
    reads = []

    def racing(*args, **kwargs):
        reads.append(1)
        listed = reread(*args, **kwargs)
        with api.db.transaction() as conn:
            conn.execute(
                "UPDATE app_installations SET updated_at = clock_timestamp() "
                "WHERE installation_id = 8150"
            )
        return listed

    monkeypatch.setattr(queries, "installation_repositories", racing)
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 503, r.text
    assert r.json() == {
        "detail": "acme/alpha-autopilot was created, but GitHub did not confirm "
        "its coverage; refresh the organisation's repositories"
    }
    assert len(reads) == COVERAGE_REREADS
    assert _stored(api, "acme/alpha-autopilot") == (1, 1)


def test_control_repo_coverage_reread_never_undoes_a_transfer(
    creator, api, monkeypatch
):
    """Constitution I: a repository is transferred to another organisation
    while the re-read lists it, and that delivery is handled before the list
    is recorded. A transfer changes no installation row, so only the
    repository fence keeps the stale list from moving it back."""
    api.fake.auto_add_created = True
    reread = queries.installation_repositories
    reads = []

    def racing(*args, **kwargs):
        listed = reread(*args, **kwargs)
        reads.append([x["id"] for x in listed])
        inst = api.fake.installations[8150]
        inst.repos = [x for x in inst.repos if x["id"] != API_REPO["id"]]
        r = api.webhook(
            "atc",
            "repository",
            {
                "action": "transferred",
                "repository": {**API_REPO, "full_name": "other/api", "owner": OTHER},
                "installation": {"id": 8150},
            },
        )
        assert r.status_code == 200, r.text
        return listed

    monkeypatch.setattr(queries, "installation_repositories", racing)
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 201, r.text
    assert len(reads) == 1  # not superseded: the fence alone decided
    assert API_REPO["id"] in reads[0]  # the stale list still named it
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT account_id, full_name FROM github_repos WHERE id = %s",
            (API_REPO["id"],),
        ).fetchone()
        linked = conn.execute(
            "SELECT 1 FROM installation_repos "
            "WHERE installation_id = 8150 AND repo_id = %s",
            (API_REPO["id"],),
        ).fetchall()
    assert (row["account_id"], row["full_name"]) == (OTHER["id"], "other/api")
    assert linked == []


def _repos_changed(api, app: str, installation_id: int, added, removed) -> None:
    r = api.webhook(
        app,
        "installation_repositories",
        {
            "action": "added" if added else "removed",
            "installation": {
                "id": installation_id,
                "account": ACME,
                "repository_selection": "selected",
            },
            "repositories_added": added,
            "repositories_removed": removed,
        },
    )
    assert r.json() == {"outcome": "applied"}, r.text


def test_control_repo_coverage_reread_resumes_a_project_its_lost_delivery_held(
    creator, api, monkeypatch
):
    """Spec 032 US2: GitHub re-added a waiting project's control repository
    to Autop ATC and the delivery was lost. The creation's re-read lists it,
    so it completes the coverage and resumes the project in the same
    transaction, and the resumed project is prepared once that commits."""
    _repos_changed(api, "atc", 8150, [], [BARE_REPO])  # 8110 was reinstalled
    for app, installation_id in (("coder", 8101), ("reviewer", 8102)):
        _repos_changed(api, app, installation_id, [BARE_REPO], [])
    r = creator.post(
        creator.ws("/projects"), json=_project(control_repo_id=BARE_REPO["id"])
    )
    assert r.status_code == 201, r.text
    project = r.json()
    assert (project["status"], project["paused_reason"]) == (
        "paused",
        "control_repo_uncovered",
    )
    # GitHub re-adds it to Autop ATC; the plane never hears.
    api.fake.installations[8150].repos.append(BARE_REPO)
    planned = []
    monkeypatch.setattr(prepare, "plan_resumed", lambda _svc, c: planned.append(c))
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 201, r.text
    resumed = creator.get(creator.ws(f"/projects/{project['id']}")).json()
    assert (resumed["status"], resumed["paused_reason"]) == ("active", None)
    assert planned == [
        [
            {
                "project_id": project["id"],
                "control_repo_id": BARE_REPO["id"],
                "workspace_id": creator.workspace_id,
                "status": "active",
            }
        ]
    ]
    with api.db.transaction() as conn:
        audit = conn.execute(
            "SELECT detail FROM audit_log "
            "WHERE action = 'project_resumed_control_covered'"
        ).fetchall()
    assert [a["detail"]["project_id"] for a in audit] == [project["id"]]


def test_control_repo_creation_never_logs_the_token(creator, api, caplog):
    caplog.set_level(logging.DEBUG)
    r = creator.post(creator.ws(CREATE), json={"slug": "alpha"})
    assert r.status_code == 201, r.text
    tokens = [
        t
        for t, perms in api.fake.token_permissions.items()
        if perms == CREATE_PERMISSIONS
    ]
    assert len(tokens) == 1
    assert tokens[0] not in caplog.text
    assert tokens[0] not in r.text
    assert "control repository created: acme/alpha-autopilot" in caplog.text


def test_org_listing_reports_can_create_control_repo(alice, api):
    def listing() -> dict[str, bool]:
        orgs = alice.get(alice.ws("/orgs")).json()
        for org in orgs:
            assert "permissions" not in org
            assert all(
                "permissions" not in (i or {}) for i in org["installations"].values()
            )
        return {o["login"]: o["can_create_control_repo"] for o in orgs}

    assert listing() == {"acme": False, "other": False}
    perms = {"administration": "write", "metadata": "read"}
    api.install("atc", 8150, ACME, [API_REPO], permissions=perms)
    assert listing() == {"acme": True, "other": False}
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET status = 'suspended' "
            "WHERE installation_id = 8150"
        )
    assert listing() == {"acme": False, "other": False}


def test_control_repo_creation_in_a_foreign_workspace_is_404(creator, api):
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    for path in (mallory.ws(CREATE), creator.ws(CREATE)):
        r = mallory.post(path, json={"slug": "alpha"})
        assert r.status_code == 404, path
        assert r.json() == {"detail": "not found"}
    assert _creates(api) == 0


@pytest.mark.parametrize("omit", [False, True])
def test_create_project_saves_complete_starter_config(alice, api, omit):
    from atc.projectconfig.starter import new_config

    body = _project(config={})
    if omit:
        del body["config"]
    response = alice.post(alice.ws("/projects"), json=body)
    assert response.status_code == 201, response.text
    project = response.json()
    expected = new_config(api.app.state.services.settings.apps["coder"])
    assert project["config"] == expected
    saved = alice.get(alice.ws(f"/projects/{project['id']}"))
    assert saved.json()["config"] == expected


def test_create_project_preserves_explicit_config(alice):
    config = {"scheduler": {"poll_minutes": 0}, "apply_suggestions": True}
    response = alice.post(alice.ws("/projects"), json=_project(config=config))
    assert response.status_code == 201, response.text
    assert response.json()["config"] == config


def test_read_repos_create_and_patch_are_project_bound_and_atomic(alice):
    valid = {"read_repos": {"acme/api": ["acme/control"]}}
    response = alice.post(alice.ws("/projects"), json=_project(config=valid))
    assert response.status_code == 201, response.text
    project = response.json()
    stored = project["config"]

    bad_create = alice.post(
        alice.ws("/projects"),
        json=_project(slug="bad", config={"read_repos": {"acme/api": ["acme/bare"]}}),
    )
    assert bad_create.status_code == 422
    assert "acme/bare is not a repository of this project" in bad_create.text
    assert [item["id"] for item in alice.get(alice.ws("/projects")).json()] == [
        project["id"]
    ]

    url = alice.ws(f"/projects/{project['id']}")
    bad_patch = alice.patch(
        url, json={"config": {"read_repos": {"acme/api": ["acme/bare"]}}}
    )
    assert bad_patch.status_code == 422
    assert "acme/bare is not a repository of this project" in bad_patch.text
    assert alice.get(url).json()["config"] == stored


def test_project_payload_carries_the_effective_scheduler(alice, api):
    store = WorkspaceStore(api.db, alice.workspace_id)
    configs = {
        "manual": {"scheduler": {"poll_minutes": 0}},
        "scheduled": {"scheduler": {"poll_minutes": 15, "max_agents": 2}},
        "legacy": {"scheduler": {"poll_minutes": "soon"}},
    }
    expected = {
        "manual": {"poll_minutes": 0, "max_agents": 1},
        "scheduled": {"poll_minutes": 15, "max_agents": 2},
        "legacy": {"poll_minutes": 0, "max_agents": 1},
    }
    projects = {}
    for slug, config in configs.items():
        projects[slug] = store.create_project(
            name=slug.title(),
            slug=slug,
            account_id=ACME["id"],
            board_number=1,
            board_node_id="PVT_acme_1",
            control_repo_id=CTL_REPO["id"],
            repo_ids=[API_REPO["id"]],
            config=config,
        )

    listed = {p["slug"]: p for p in alice.get(alice.ws("/projects")).json()}
    assert set(listed) == set(configs)
    for slug, project in projects.items():
        assert listed[slug]["scheduler"] == expected[slug]
        assert listed[slug]["config"] == configs[slug]
        fetched = alice.get(alice.ws(f"/projects/{project.id}")).json()
        assert fetched["scheduler"] == expected[slug]
        assert fetched["config"] == configs[slug]


def test_project_limits_round_trip_and_payload(alice):
    response = alice.post(alice.ws("/projects"), json=_project())
    assert response.status_code == 201, response.text
    project = response.json()
    defaults = {
        "fix_attempts": 2,
        "pre_review_rounds": 6,
        "epic_finding_rounds": 10,
        "pre_review_attempts": 2,
        "review_attempts": 2,
        "reviewer_rounds": 2,
    }
    assert project["limits"] == defaults
    assert (
        alice.get(alice.ws(f"/projects/{project['id']}")).json()["limits"] == defaults
    )

    limits = {
        "fix_attempts": 3,
        "pre_review_rounds": 8,
        "epic_finding_rounds": 20,
        "pre_review_attempts": 4,
        "review_attempts": 5,
        "reviewer_rounds": 6,
    }
    config = dict(project["config"]) | {"limits": limits}
    url = alice.ws(f"/projects/{project['id']}")
    patched = alice.patch(url, json={"config": config})
    assert patched.status_code == 200, patched.text
    assert patched.json()["config"] == config
    assert patched.json()["limits"] == limits
    assert alice.get(url).json()["limits"] == limits
    listed = {item["id"]: item for item in alice.get(alice.ws("/projects")).json()}
    assert listed[project["id"]]["limits"] == limits

    config["limits"] = {"epic_finding_rounds": 50}
    accepted = alice.patch(url, json={"config": config})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["limits"] == defaults | {"epic_finding_rounds": 50}


@pytest.mark.parametrize(
    ("limits", "problem"),
    [
        ({"fix_attempts": 0}, "limits.fix_attempts"),
        ({"pre_review_rounds": True}, "limits.pre_review_rounds"),
        ({"epic_finding_rounds": "ten"}, "limits.epic_finding_rounds"),
        ({"epic_finding_rounds": 51}, "limits.epic_finding_rounds"),
        ({"retries": 4}, "limits keys 'retries' unknown"),
        ("3", "limits must be an object"),
        (None, "limits must be an object"),
        ({"pre_review_rounds": None}, "limits.pre_review_rounds"),
    ],
)
def test_project_limits_problems_answer_422(alice, limits, problem):
    project = alice.post(alice.ws("/projects"), json=_project()).json()
    config = dict(project["config"]) | {"limits": limits}
    response = alice.patch(
        alice.ws(f"/projects/{project['id']}"), json={"config": config}
    )
    assert response.status_code == 422, response.text
    assert problem in response.json()["detail"]


def test_project_attempt_limits_round_trip_and_payload(alice):
    project = alice.post(alice.ws("/projects"), json=_project()).json()
    limits = {
        "pre_review_attempts": 3,
        "review_attempts": 4,
        "reviewer_rounds": 5,
    }
    config = dict(project["config"]) | {"limits": limits}
    url = alice.ws(f"/projects/{project['id']}")

    patched = alice.patch(url, json={"config": config})

    assert patched.status_code == 200, patched.text
    assert patched.json()["config"] == config
    expected = {
        "fix_attempts": 2,
        "pre_review_rounds": 6,
        "epic_finding_rounds": 10,
        **limits,
    }
    assert patched.json()["limits"] == expected
    assert alice.get(url).json()["limits"] == expected
    listed = {item["id"]: item for item in alice.get(alice.ws("/projects")).json()}
    assert listed[project["id"]]["limits"] == expected


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (key, value)
        for key in ("pre_review_attempts", "review_attempts", "reviewer_rounds")
        for value in (0, True, "three", 51, None)
    ],
)
def test_project_attempt_limits_problems_answer_422(alice, key, value):
    project = alice.post(alice.ws("/projects"), json=_project()).json()
    config = dict(project["config"]) | {"limits": {key: value}}

    response = alice.patch(
        alice.ws(f"/projects/{project['id']}"), json={"config": config}
    )

    assert response.status_code == 422, response.text
    assert f"limits.{key} must be an integer 1-50" in response.json()["detail"]


def test_project_review_feedback_round_trip_and_payload(alice):
    project = alice.post(alice.ws("/projects"), json=_project()).json()
    defaults = {"humans": "write", "bots": {}, "max_rounds_per_head": 2}
    assert project["feedback"] == defaults
    feedback = {
        "humans": "any",
        "bots": {
            "*": [
                "Copilot-Pull-Request-Reviewer[bot]",
                "copilot-pull-request-reviewer[bot]",
            ],
            "acme/api": ["coderabbitai[bot]"],
        },
        "max_rounds_per_head": 3,
    }
    config = dict(project["config"]) | {"review": {"feedback": feedback}}
    url = alice.ws(f"/projects/{project['id']}")
    patched = alice.patch(url, json={"config": config})
    assert patched.status_code == 200, patched.text
    assert patched.json()["config"] == config
    assert patched.json()["feedback"] == feedback
    assert alice.get(url).json()["feedback"] == feedback
    listed = {item["id"]: item for item in alice.get(alice.ws("/projects")).json()}
    assert listed[project["id"]]["feedback"] == feedback


@pytest.mark.parametrize(
    ("feedback", "problem"),
    [
        ("any", "review.feedback must be an object"),
        ({"humans": "all"}, "review.feedback.humans"),
        ({"humans": 1}, "review.feedback.humans"),
        ({"bots": ["x[bot]"]}, "review.feedback.bots"),
        ({"bots": {"*": "x[bot]"}}, "review.feedback.bots['*']"),
        ({"bots": {"*": ["copilot"]}}, "review.feedback.bots['*']"),
        ({"bots": {"*": ["*"]}}, "review.feedback.bots['*']"),
        ({"bots": {"other/app": ["x[bot]"]}}, "outside"),
        ({"max_rounds_per_head": 0}, "max_rounds_per_head"),
        ({"max_rounds_per_head": 11}, "max_rounds_per_head"),
        ({"max_rounds_per_head": True}, "max_rounds_per_head"),
        ({"reply_threads": True}, "keys 'reply_threads' unknown"),
    ],
)
def test_project_review_feedback_problems_answer_422(alice, feedback, problem):
    project = alice.post(alice.ws("/projects"), json=_project()).json()
    config = dict(project["config"]) | {"review": {"feedback": feedback}}
    response = alice.patch(
        alice.ws(f"/projects/{project['id']}"), json={"config": config}
    )
    assert response.status_code == 422, response.text
    assert problem in response.json()["detail"]


@pytest.mark.parametrize("kind", ["omitted", "empty", "partial", "explicit"])
def test_create_project_defaults_poll_minutes_to_five(alice, api, kind):
    from atc.projectconfig.starter import new_config

    body = _project(slug=f"cadence-{kind}")
    if kind == "omitted":
        del body["config"]
        expected = new_config(api.app.state.services.settings.apps["coder"])
    elif kind == "empty":
        body["config"] = {}
        expected = new_config(api.app.state.services.settings.apps["coder"])
    elif kind == "partial":
        body["config"] = {"apply_suggestions": True}
        expected = {
            "apply_suggestions": True,
            "scheduler": {"poll_minutes": 5},
        }
    else:
        body["config"] = {
            "scheduler": {"poll_minutes": 0},
            "apply_suggestions": True,
        }
        expected = body["config"]

    response = alice.post(alice.ws("/projects"), json=body)
    assert response.status_code == 201, response.text
    assert response.json()["config"] == expected
    assert response.json()["scheduler"]["poll_minutes"] == (
        0 if kind == "explicit" else 5
    )


def test_an_existing_config_without_poll_minutes_stays_manual_only(alice, api):
    config = {"apply_suggestions": True}
    project = WorkspaceStore(api.db, alice.workspace_id).create_project(
        name="Legacy",
        slug="legacy",
        account_id=ACME["id"],
        board_number=1,
        board_node_id="PVT_acme_1",
        control_repo_id=CTL_REPO["id"],
        repo_ids=[API_REPO["id"]],
        config=config,
    )
    url = alice.ws(f"/projects/{project.id}")

    fetched = alice.get(url).json()
    assert fetched["config"] == config
    assert fetched["scheduler"]["poll_minutes"] == 0
    patched = alice.patch(url, json={"name": "Legacy renamed"})
    assert patched.status_code == 200, patched.text
    assert patched.json()["config"] == config
    assert patched.json()["scheduler"]["poll_minutes"] == 0
    requested = alice.post(f"{url}/sweep")
    assert requested.status_code == 202, requested.text
    assert scheduler.sweep_due(api.app.state.services)["state"] == "succeeded"
    swept = alice.get(url).json()
    assert swept["config"] == config
    assert swept["scheduler"]["poll_minutes"] == 0


def test_sweep_now_refuses_a_paused_project_without_writing_state(alice, api):
    project = alice.post(alice.ws("/projects"), json=_project()).json()
    url = alice.ws(f"/projects/{project['id']}")
    assert alice.patch(url, json={"status": "paused"}).status_code == 200

    response = alice.post(f"{url}/sweep")
    assert response.status_code == 422
    assert response.json()["detail"] == "the project is paused"
    with api.db.transaction() as conn:
        state = conn.execute(
            "SELECT payload FROM project_runtime_state "
            "WHERE workspace_id = %s AND project_id = %s AND state_key = 'sweep'",
            (alice.workspace_id, project["id"]),
        ).fetchone()
    assert state is None
