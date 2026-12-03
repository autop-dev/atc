"""`atc/tenancy.py`: every path of the organisation ownership checks (S1.3
tenancy-paths).

The API and webhook suites exercise tenancy end to end against PostgreSQL and
the fake GitHub; these tests pin each decision of the module itself with
in-memory collaborators, so its 100% line and branch floor
(`coverage-floors.json`) does not hinge on which integration scenario happens
to reach a branch. The 2026-10-03 coverage run left these unrun: the
`_atc_installation` refusal, the lost-ownership pause, and sign-in candidate
filtering.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
from types import SimpleNamespace

import pytest

from atc import tenancy
from atc.db import Conflict, Rejected
from atc.github import queries
from atc.store import coverage, intake
from atc.store.records import Installation, Org

WORKSPACE = "6b3f0a52-6f5a-4c4e-9a43-2f1c7f1f9e10"
ACME = {"id": 500, "login": "acme", "type": "Organization"}
GLOBEX = {"id": 501, "login": "globex", "type": "Organization"}


def _installation(installation_id: int, account_id: int, **over) -> Installation:
    fields = {
        "installation_id": installation_id,
        "app": "atc",
        "account_id": account_id,
        "account_login": "acme",
        "account_type": "Organization",
        "repository_selection": "all",
        "status": "active",
        "status_reason": None,
    }
    return Installation(**{**fields, **over})


class FakeDatabase:
    @contextlib.contextmanager
    def transaction(self):
        yield "conn"


class FakeWorkspace:
    """The slice of `WorkspaceStore` tenancy uses, recording every write."""

    def __init__(self, world: World, workspace_id: str = WORKSPACE):
        assert workspace_id == WORKSPACE
        self.linked = world.linked
        self.writes = world.writes

    def orgs(self) -> list[Org]:
        return [self.org(account_id) for account_id in self.linked]

    def org(self, account_id: int) -> Org:
        login = {ACME["id"]: "acme", GLOBEX["id"]: "globex"}[account_id]
        return Org(account_id, login, self.linked[account_id], dt.datetime.now(), {})

    def link_org(self, account_id: int, role: str) -> None:
        self.linked[account_id] = role
        self.writes.append(("link_org", account_id, role))

    def set_org_role(self, account_id: int, role: str) -> list[dict]:
        self.linked[account_id] = role
        self.writes.append(("set_org_role", account_id, role))
        return []  # no project's coverage changed


@dataclasses.dataclass
class World:
    """Installations the plane knows and the roles GitHub would answer."""

    live: dict[int, Installation] = dataclasses.field(default_factory=dict)
    by_id: dict[int, Installation] = dataclasses.field(default_factory=dict)
    roles: dict[str, str | Exception] = dataclasses.field(default_factory=dict)
    linked: dict[int, str] = dataclasses.field(default_factory=dict)
    writes: list[tuple] = dataclasses.field(default_factory=list)
    role_reads: list[tuple] = dataclasses.field(default_factory=list)


@pytest.fixture
def world(monkeypatch):
    w = World()

    def live_installation(conn, app, account_id):
        assert (conn, app) == ("conn", "atc")
        return w.live.get(account_id)

    def installation(conn, installation_id):
        assert conn == "conn"
        return w.by_id.get(installation_id)

    def org_role(apps, client, installation_id, org_login, user_login):
        w.role_reads.append((installation_id, org_login, user_login))
        role = w.roles[org_login]
        if isinstance(role, Exception):
            raise role
        return role

    monkeypatch.setattr(intake, "live_installation", live_installation)
    monkeypatch.setattr(intake, "installation", installation)
    monkeypatch.setattr(queries, "org_role", org_role)
    monkeypatch.setattr(
        tenancy,
        "WorkspaceStore",
        lambda db, workspace_id: FakeWorkspace(w, workspace_id),
    )
    return w


@pytest.fixture
def svc():
    db = FakeDatabase()
    return SimpleNamespace(database=lambda: db, apps="apps", github="github")


# ── verified_role / _atc_installation ────────────────────────────────────────


def test_verified_role_reads_github_through_the_atc_installation(world, svc):
    world.live[500] = _installation(9001, 500)
    world.roles["acme"] = "admin"
    assert tenancy.verified_role(svc, 500, "acme", "octo") == "admin"
    assert world.role_reads == [(9001, "acme", "octo")]


@pytest.mark.parametrize("live", [None, _installation(9001, 500, status="suspended")])
def test_verified_role_refuses_without_an_active_atc_installation(world, svc, live):
    """tenancy.py `_atc_installation`: no live, active ATC App → Rejected, and
    GitHub is never asked."""
    if live is not None:
        world.live[500] = live
    with pytest.raises(Rejected, match="install the Autop ATC App"):
        tenancy.verified_role(svc, 500, "acme", "octo")
    assert world.role_reads == []


# ── refresh_linked_org ───────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["admin", "member"])
def test_refresh_linked_org_records_the_live_role(world, svc, role):
    world.live[500] = _installation(9001, 500)
    world.linked[500] = "admin"
    world.roles["acme"] = role
    ws = FakeWorkspace(world)
    assert tenancy.refresh_linked_org(svc, ws, 500, "octo") == role
    assert world.writes == [("set_org_role", 500, role)]


# ── live app discovery ──────────────────────────────────────────────────────


def test_live_org_installations_excludes_foreign_and_personal_accounts(
    svc, monkeypatch
):
    def read(apps, client, app, login):
        assert login == "acme"
        accounts = {
            "atc": ACME,
            "coder": GLOBEX,
            "reviewer": {"id": 500, "login": "acme", "type": "User"},
        }
        return {"id": 10, "account": accounts[app]}

    monkeypatch.setattr(queries, "org_installation", read)
    assert tenancy.live_org_installations(svc, 500, "acme") == {
        "atc": {"id": 10, "account": ACME},
        "coder": None,
        "reviewer": None,
    }


@pytest.mark.parametrize("case", ["changed", "invalid_selection"])
def test_installation_sync_refuses_stale_or_malformed_github_facts(monkeypatch, case):
    class Conn:
        def __init__(self, rows):
            self.rows = rows

        def execute(self, statement, params):
            assert params == (500,)
            return self

        def fetchall(self):
            return self.rows

    class Database:
        def __init__(self):
            self.reads = 0

        @contextlib.contextmanager
        def transaction(self):
            self.reads += 1
            rows = [{"app": "atc", "installation_id": 10, "updated_at": 1}]
            if case == "changed" and self.reads == 2:
                rows[0]["updated_at"] = 2
            yield Conn(rows)

    db = Database()
    svc = SimpleNamespace(database=lambda: db, apps="apps", github="github")
    monkeypatch.setattr(coverage, "serialize", lambda conn, account_id: None)
    monkeypatch.setattr(queries, "installation_repositories", lambda *args: [])
    records = {
        app: {"id": 10 + index, "account": ACME, "repository_selection": "all"}
        for index, app in enumerate(("atc", "coder", "reviewer"))
    }
    if case == "invalid_selection":
        records["atc"]["repository_selection"] = "unknown"
    with pytest.raises(Conflict if case == "changed" else Rejected):
        tenancy.sync_org_installations(svc, 500, records)
