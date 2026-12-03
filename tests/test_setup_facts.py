"""A project's setup facts (spec 044 US1, contracts/setup-facts.md):
`atc.flows.setup_facts.collect` and `GET …/projects/{id}/setup-facts`."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from atc.flows import setup_facts
from atc.protocol import PROTOCOL_MAX
from tests.conftest import requires_db
from tests.fakegithub import WEB
from tests.runnerworld import _runner

ACME = {"id": 870, "login": "acme", "type": "Organization"}
API_REPO = {"id": 8701, "full_name": "acme/api", "private": True}
WEB_REPO = {"id": 8702, "full_name": "acme/web", "private": False}
CTL_REPO = {"id": 8703, "full_name": "acme/control", "private": True}
NAMES = list(setup_facts.LABEL_NAMES)
DETAIL = "HTTP 401 Unauthorized for sk-canary-detail"
CONFIG = {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}}


def _project(alice, repo_ids, control=CTL_REPO["id"]):
    r = alice.post(
        alice.ws("/projects"),
        json={
            "name": "Alpha",
            "slug": "alpha",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": control,
            "repo_ids": repo_ids,
            "config": CONFIG,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


@pytest.fixture
def world(api):
    """alice's project over acme/api (covered) and acme/web (uncovered after
    creation), acme/control with `AGENTS.md` and no `.specify/`, a board
    whose Status lacks `Blocked`, acme/api lacking two labels."""
    fake = api.fake
    fake.add_user("alice", 42)
    fake.set_role("acme", "alice", "admin")
    fake.add_board("acme", 1, "PVT_acme_1")
    api.install_all(8700, ACME, [API_REPO, WEB_REPO, CTL_REPO])
    alice = api.sign_in("alice")
    project = _project(alice, [API_REPO["id"], WEB_REPO["id"]])
    fake.set_board_fields(
        "acme", 1, status=["Todo", "In Progress", "Ready for Review", "Done"]
    )
    fake.trees[("acme/control", "main")] = [
        "AGENTS.md",
        "profile/api.md",
        "profile/nested/x.md",
        "specs/001-x/spec.md",
    ]
    fake.trees[("acme/api", "main")] = ["AGENTS.md", "CLAUDE.md", "src/main.py"]
    fake.trees[("acme/web", "main")] = ["README.md"]
    fake.labels["acme/api"] = {
        n: {"name": n} for n in NAMES if n not in ("P0", "retro-proposal")
    }
    fake.labels["acme/web"] = {n: {"name": n} for n in NAMES}
    return api, alice, project


def _facts(alice, project):
    r = alice.get(alice.ws(f"/projects/{project}/setup-facts"))
    assert r.status_code == 200, r.text
    return r


def _calls(fake, since: int) -> list[tuple[str, str]]:
    """GitHub reads after `since`, token mints excluded (they are auth)."""
    return [
        (m, p) for m, p in fake.requests[since:] if not p.endswith("/access_tokens")
    ]


def _runners(api, alice):
    """One online runner serving the project (claude login failed, with a
    detail that must never leave the plane) and one draining runner that
    lacks acme/web."""
    info, mini = _runner(api, alice, "mini")
    r = mini.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/api", "acme/web", "acme/control"],
        runtimes_ready=["claude", "codex"],
        runtime_auth={
            "claude": {
                "state": "failed",
                "checked_at": "2026-10-09T08:00:00Z",
                "detail": DETAIL,
            }
        },
    )
    assert r.status_code == 200, r.text
    other, slow = _runner(api, alice, "slow")
    r = slow.register(
        protocol_max=PROTOCOL_MAX, repos_ready=["acme/api", "acme/control"]
    )
    assert r.status_code == 200, r.text
    r = alice.post(alice.ws(f"/runners/{other['id']}/drain"), json={"drain": True})
    assert r.status_code == 200, r.text
    _pending, _client = _runner(api, alice, "fresh")  # never registered
    return info["id"], other["id"]


@requires_db
def test_facts_carry_the_contract_shape(world):
    """S1.1: every fact of contracts/setup-facts.md for the fixture."""
    api, alice, project = world
    mini, slow = _runners(api, alice)
    with api.db.transaction() as conn:
        # acme/web left the installations' listing: covered by nothing; the
        # Coder App was uninstalled (two installations remain).
        conn.execute(
            "UPDATE github_repos SET absent_since = now() WHERE id = %s",
            (WEB_REPO["id"],),
        )
        conn.execute(
            "UPDATE app_installations SET status = 'deleted' WHERE app = 'coder'"
        )
    body = _facts(alice, project).json()

    assert body["facts"] == 1 and body["read_at"]
    assert body["project"] == {
        "id": project,
        "name": "Alpha",
        "slug": "alpha",
        "status": "active",
        "paused_reason": None,
    }
    assert body["org"] == {"id": 870, "login": "acme", "owner": True}
    assert body["installations"]["coder"] is None
    assert body["installations"]["atc"] == {
        "installation_id": 8700,
        "status": "active",
        "repository_selection": "selected",
    }
    assert body["installations"]["reviewer"]["installation_id"] == 8702
    assert body["board"] == {
        "number": 1,
        "title": api.fake.boards[("acme", 1)]["title"],
        "url": f"{WEB}/orgs/acme/projects/1",
        "closed": False,
        "ready": False,
        "fields": {
            "Status": {"present": True, "missing": ["Blocked"]},
            "Priority": {"present": True, "missing": []},
        },
    }
    assert body["control_repo"] == {
        "id": CTL_REPO["id"],
        "full_name": "acme/control",
        "default_branch": "main",
        "private": True,
        "coverage": {"atc": True, "coder": False, "reviewer": True},
        "covered": False,
        "files": {
            "AGENTS.md": True,
            "CLAUDE.md": False,
            "specs/README.md": False,
            ".specify/memory/constitution.md": False,
            ".specify/scripts/bash/create-new-feature.sh": False,
        },
        "profiles": ["api"],
        "error": None,
    }
    api_repo, web_repo = body["repos"]
    assert api_repo == {
        "id": API_REPO["id"],
        "full_name": "acme/api",
        "default_branch": "main",
        "private": True,
        "archived": False,
        "coverage": {"atc": True, "coder": False, "reviewer": True},
        "covered": False,
        "files": {"AGENTS.md": True, "CLAUDE.md": True},
        "labels": {"missing": ["P0", "retro-proposal"], "unchecked": False},
        "profile": True,
        "error": None,
    }
    assert web_repo["coverage"] == {"atc": False, "coder": False, "reviewer": False}
    assert web_repo["files"] == {"AGENTS.md": False, "CLAUDE.md": False}
    assert web_repo["labels"] == {"missing": [], "unchecked": False}
    assert (web_repo["private"], web_repo["profile"]) == (False, False)
    assert body["labels_required"] == NAMES and len(setup_facts.SETUP_LABELS) == 11

    runners = {r["name"]: r for r in body["runners"]}
    assert set(runners) == {"mini", "slow", "fresh"}
    assert runners["mini"] == {
        "id": mini,
        "name": "mini",
        "status": "online",
        "protocol": runners["mini"]["protocol"],
        "runtimes": ["codex"],  # a failed login is not claimable (spec 029)
        "login": {"claude": "failed", "codex": "unreported"},
        "serves_project": True,
    }
    assert runners["slow"]["id"] == slow
    assert (runners["slow"]["status"], runners["slow"]["serves_project"]) == (
        "draining",
        False,
    )
    assert runners["fresh"]["status"] == "pending"

    routes = body["routes"]
    assert set(routes) == set(setup_facts.ROUTED_FLOWS)
    assert "issue_authoring" in routes
    assert routes["pr_review"]["ok"] is True
    assert routes["pr_review"]["provider"] == "claude"
    assert routes["pr_review"]["reason"] is None
    # Spec 042 now provides the default strong authoring route.
    authoring = routes["issue_authoring"]
    assert authoring["ok"] is True
    assert authoring["provider"] == "claude"
    assert authoring["reason"] is None
    for route in routes.values():
        assert set(route) == {"ok", "provider", "model", "reason"}
    assert body["scaffold"] == {
        "ref": setup_facts.SETUP_SCAFFOLD_REF,
        "version": setup_facts.SETUP_SCAFFOLD_VERSION,
    }


@requires_db
def test_the_github_calls_stay_within_the_bound(world):
    """S1.2: one board read, one control tree, per repository one tree and
    one labels read; nothing else is read from GitHub."""
    api, alice, project = world
    fake = api.fake
    since = len(fake.requests)
    _facts(alice, project)
    calls = _calls(fake, since)
    assert len(calls) == 2 + 2 * 2
    assert sorted(calls) == sorted(
        [
            ("POST", "/graphql"),
            ("GET", "/repos/acme/control/git/trees/main"),
            ("GET", "/repos/acme/api/git/trees/main"),
            ("POST", "/graphql"),
            ("GET", "/repos/acme/web/git/trees/main"),
            ("POST", "/graphql"),
        ]
    )


@requires_db
def test_repositories_past_the_cap_are_unchecked_without_a_call(api):
    """S1.2: 41 product repositories → the last (by name) `unchecked`."""
    fake = api.fake
    fake.add_user("alice", 42)
    fake.set_role("acme", "alice", "admin")
    fake.add_board("acme", 1, "PVT_acme_1")
    repos = [
        {"id": 8800 + i, "full_name": f"acme/r{i:02d}", "private": True}
        for i in range(41)
    ]
    api.install_all(8700, ACME, [*repos, CTL_REPO])
    alice = api.sign_in("alice")
    project = _project(alice, [r["id"] for r in repos])
    for r in repos:
        fake.trees[(r["full_name"], "main")] = ["AGENTS.md"]
    fake.trees[("acme/control", "main")] = []
    since = len(fake.requests)
    body = _facts(alice, project).json()
    calls = _calls(fake, since)
    assert len(calls) == 2 + 2 * 40
    assert not any("acme/r40" in path for _m, path in calls)
    last = body["repos"][-1]
    assert last["full_name"] == "acme/r40"
    assert last["files"] is None
    assert last["labels"] == {"missing": None, "unchecked": True}
    assert last["error"] == "unchecked"
    assert body["repos"][39]["error"] is None
    assert body["repos"][39]["labels"]["missing"] == NAMES


@requires_db
def test_a_failed_read_is_one_word_and_the_rest_is_returned(world):
    """S1.3: a 404 repository, a 403 repository, a 403 board, an outage."""
    api, alice, project = world
    fake = api.fake
    fake.tree_errors["acme/web"] = 404
    fake.tree_errors["acme/api"] = 403
    fake.fail_board_reads = 1  # FORBIDDEN: Autop ATC cannot read the board
    since = len(fake.requests)
    body = _facts(alice, project).json()
    assert len(_calls(fake, since)) <= 2 + 2 * 2
    api_repo, web_repo = body["repos"]
    assert (api_repo["files"], api_repo["labels"], api_repo["error"]) == (
        None,
        None,
        "unreadable",
    )
    assert (web_repo["files"], web_repo["labels"], web_repo["error"]) == (
        None,
        None,
        "not_found",
    )
    assert body["board"] == {"number": 1, "error": "unreadable"}
    assert body["control_repo"]["files"]["AGENTS.md"] is True
    assert body["org"]["login"] == "acme" and body["routes"]

    # A board that is not the project's (another node id) is never read as it.
    fake.boards[("acme", 1)]["id"] = "PVT_other"
    fake.field_sets.pop(("acme", 1))
    assert _facts(alice, project).json()["board"] == {"number": 1, "error": "not_found"}

    # An outage: every GitHub fact is `unavailable`, the plane's facts stay.
    fake.boards[("acme", 1)]["id"] = "PVT_acme_1"
    fake.down = True
    since = len(fake.requests)
    body = _facts(alice, project).json()
    assert len(_calls(fake, since)) <= 2 + 2 * 2
    assert body["board"] == {"number": 1, "error": "unavailable"}
    assert body["control_repo"]["error"] == "unavailable"
    assert body["control_repo"]["profiles"] is None
    assert [r["error"] for r in body["repos"]] == ["unavailable", "unavailable"]
    assert body["installations"]["atc"]["installation_id"] == 8700
    for r in body["repos"]:
        assert r["profile"] is None

    # Nothing minted yet and GitHub down: no read is tried past the mint.
    api.app.state.services.apps["atc"].forget(8700)
    since = len(fake.requests)
    body = _facts(alice, project).json()
    assert len(fake.requests) - since == 1  # the one failed mint
    assert body["board"]["error"] == "unavailable"


@requires_db
def test_no_secret_reaches_the_facts(world):
    """S1.4: no token, login detail, configuration value or authenticated
    URL; login states are the four words."""
    api, alice, project = world
    _runners(api, alice)
    r = _facts(alice, project)
    text = r.text
    body = r.json()
    assert api.fake.inst_tokens
    for token in api.fake.inst_tokens:
        assert token not in text
    for secret in (DETAIL, "sk-canary-detail", "checked_at", "x-access-token", "@"):
        assert secret not in text
    assert "config" not in body["project"] and 'pr_review": {"runtime' not in text
    for runner in body["runners"]:
        assert set(runner["login"].values()) <= {
            "ok",
            "failed",
            "inconclusive",
            "unreported",
        }
    assert json.loads(text) == body


@requires_db
def test_the_route_is_workspace_scoped(world):
    """S1.5: 200 for a member; 404 for another workspace's member and for an
    unknown project; 401 signed out."""
    api, alice, project = world
    assert _facts(alice, project).status_code == 200
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    path = f"/api/v1/workspaces/{alice.workspace_id}/projects/{project}/setup-facts"
    assert mallory.get(path).status_code == 404
    own = mallory.get(mallory.ws(f"/projects/{project}/setup-facts"))
    assert own.status_code == 404
    unknown = alice.get(alice.ws(f"/projects/{uuid.uuid4()}/setup-facts"))
    assert unknown.status_code == 404
    assert api.anon.get(path).status_code == 401


@requires_db
def test_required_labels_past_the_first_hundred_are_found(world):
    """S1.1 (FR-002): every required label is looked up by name, so a
    repository holding hundreds of labels reports only what it lacks."""
    api, alice, project = world
    fake = api.fake
    many = {f"area/{i:03d}": {"name": f"area/{i:03d}"} for i in range(250)}
    fake.labels["acme/web"] = many | {n: {"name": n} for n in NAMES}
    fake.labels["acme/api"] = many | {n: {"name": n} for n in NAMES if n != "P0"}
    since = len(fake.requests)
    body = _facts(alice, project).json()
    assert len(_calls(fake, since)) == 2 + 2 * 2
    api_repo, web_repo = body["repos"]
    assert api_repo["labels"] == {"missing": ["P0"], "unchecked": False}
    assert web_repo["labels"] == {"missing": [], "unchecked": False}


@requires_db
def test_a_project_repository_gone_from_the_organisation_is_not_found(world):
    """S1.1 (FR-001): a project repository transferred out of the
    organisation stays in the facts, by id only, as `not_found`."""
    api, alice, project = world
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO github_accounts (id, login, type) "
            "VALUES (871, 'elsewhere', 'Organization')"
        )
        conn.execute(
            "UPDATE github_repos SET account_id = 871, full_name = 'elsewhere/web' "
            "WHERE id = %s",
            (WEB_REPO["id"],),
        )
    since = len(api.fake.requests)
    r = _facts(alice, project)
    calls = _calls(api.fake, since)
    assert len(calls) == 2 + 2 * 1
    assert "elsewhere" not in r.text
    api_repo, web_repo = r.json()["repos"]
    assert api_repo["full_name"] == "acme/api" and api_repo["error"] is None
    assert web_repo == {
        "id": WEB_REPO["id"],
        "full_name": None,
        "default_branch": None,
        "private": None,
        "coverage": {"atc": False, "coder": False, "reviewer": False},
        "covered": False,
        "archived": None,
        "profile": None,
        "files": None,
        "labels": None,
        "error": "not_found",
    }


def _truncated(paths: list[str]) -> httpx.Response:
    tree = [{"path": p, "type": "blob"} for p in paths]
    return httpx.Response(200, json={"sha": "t", "tree": tree, "truncated": True})


@requires_db
def test_a_truncated_tree_is_unreadable_not_absent(world):
    """S1.3 (FR-001): a listing GitHub cut short proves no file or profile
    absent; the repository is `unreadable` and the rest is returned."""
    api, alice, project = world
    fake = api.fake
    fake.tree_errors["acme/control"] = _truncated(["AGENTS.md", "profile/api.md"])
    fake.tree_errors["acme/web"] = _truncated(["README.md"])
    body = _facts(alice, project).json()
    control = body["control_repo"]
    assert (control["files"], control["profiles"], control["error"]) == (
        None,
        None,
        "unreadable",
    )
    api_repo, web_repo = body["repos"]
    assert (web_repo["files"], web_repo["labels"], web_repo["error"]) == (
        None,
        None,
        "unreadable",
    )
    assert api_repo["error"] is None and api_repo["profile"] is None
    assert api_repo["labels"]["missing"] == ["P0", "retro-proposal"]
    assert body["board"]["fields"]["Status"]["missing"] == ["Blocked"]


@requires_db
def test_an_unparseable_answer_is_unreadable_and_the_rest_is_returned(world):
    """S1.3 (FR-004): a non-JSON tree or labels answer, a JSON answer
    without `tree` and labels data without a repository are each one
    `unreadable` word, never a failed collection or an empty listing."""
    api, alice, project = world
    fake = api.fake
    html = httpx.Response(200, text="<html>unicorn</html>")
    fake.tree_errors["acme/api"] = html
    fake.tree_errors["acme/control"] = httpx.Response(200, json={"sha": "t"})
    fake.label_errors["acme/web"] = httpx.Response(200, text="not json")
    body = _facts(alice, project).json()
    assert body["control_repo"]["error"] == "unreadable"
    assert body["control_repo"]["files"] is None
    api_repo, web_repo = body["repos"]
    assert (api_repo["files"], api_repo["error"]) == (None, "unreadable")
    assert (web_repo["labels"], web_repo["error"]) == (None, "unreadable")
    assert body["board"]["fields"]["Priority"] == {"present": True, "missing": []}
    assert body["routes"]["pr_review"]["ok"] is True
    assert body["installations"]["atc"]["installation_id"] == 8700

    fake.tree_errors.clear()
    fake.label_errors["acme/web"] = httpx.Response(200, json={"data": {}})
    fake.label_errors["acme/api"] = httpx.Response(200, json=[1, 2])
    body = _facts(alice, project).json()
    assert [r["error"] for r in body["repos"]] == ["unreadable", "unreadable"]
    assert body["control_repo"]["files"]["AGENTS.md"] is True


@requires_db
def test_an_incomplete_answer_is_unreadable_not_absent(world):
    """S1.3 (FR-004): a tree entry without `path` or `type`, a listing with
    no `truncated` flag and labels data omitting a requested alias prove
    nothing absent; each is `unreadable`, never a missing file or label."""
    api, alice, project = world
    fake = api.fake
    no_path = [{"type": "blob"}, {"path": "README.md", "type": "blob"}]
    fake.tree_errors["acme/control"] = httpx.Response(
        200, json={"sha": "t", "tree": no_path, "truncated": False}
    )
    no_type = [{"path": "AGENTS.md"}]
    fake.tree_errors["acme/api"] = httpx.Response(
        200, json={"sha": "t", "tree": no_type, "truncated": False}
    )
    whole = [{"path": "README.md", "type": "blob"}]
    fake.tree_errors["acme/web"] = httpx.Response(200, json={"sha": "t", "tree": whole})
    body = _facts(alice, project).json()
    control = body["control_repo"]
    assert (control["files"], control["profiles"], control["error"]) == (
        None,
        None,
        "unreadable",
    )
    for repo in body["repos"]:
        assert (repo["files"], repo["labels"], repo["error"]) == (
            None,
            None,
            "unreadable",
        )

    fake.tree_errors.clear()
    fake.label_errors["acme/web"] = httpx.Response(
        200, json={"data": {"repository": {}}}
    )
    body = _facts(alice, project).json()
    api_repo, web_repo = body["repos"]
    assert (web_repo["labels"], web_repo["error"]) == (None, "unreadable")
    assert api_repo["error"] is None
    assert api_repo["labels"]["missing"] == ["P0", "retro-proposal"]
    assert body["control_repo"]["files"]["AGENTS.md"] is True
