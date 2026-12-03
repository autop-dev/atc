"""Board provisioning (spec 033 US2, US4): `atc.github.boardadmin`,
`POST /api/v1/workspaces/{ws}/orgs/{org_id}/boards` and a project's
`GET …/board/health` and `POST …/board/repair`."""

from __future__ import annotations

import concurrent.futures
import re
import time

import pytest

from atc.api import v1_board
from atc.github import boardadmin
from atc.github.board import BoardError
from tests.conftest import requires_db

ACME = {"id": 800, "login": "acme", "type": "Organization"}
API_REPO = {"id": 8001, "full_name": "acme/api", "private": True}
CTL_REPO = {"id": 8002, "full_name": "acme/control", "private": True}
STATUS = ("Todo", "In Progress", "Ready for Review", "Blocked", "Done")
PRIORITY = ("P0", "P1", "P2", "P3")
ADDED = ["Status: +Ready for Review, +Blocked", "Priority: created P0, P1, P2, P3"]


def _options(names, prefix="O"):
    return [
        {"id": f"{prefix}_{n}", "name": n, "color": "GRAY", "description": ""}
        for n in names
    ]


def _fields(status=STATUS, priority=PRIORITY, closed=False):
    return {
        "project_id": "PVT_1",
        "title": "Alpha",
        "url": "https://github.test/orgs/acme/projects/1",
        "closed": closed,
        "status": {"id": "F_S", "options": _options(status)} if status else None,
        "priority": {"id": "F_P", "options": _options(priority)} if priority else None,
    }


def test_health_and_repair_plan_on_fixtures():
    ready = _fields()
    assert boardadmin.health(ready) == {
        "ready": True,
        "closed": False,
        "fields": {
            "Status": {"present": True, "missing": []},
            "Priority": {"present": True, "missing": []},
        },
    }
    assert boardadmin.plan_repair(ready) == []
    assert boardadmin.health(_fields(closed=True))["ready"] is False

    # Missing options and an absent Priority: extend Status (existing ids
    # first, in their order, own colour/description), then create Priority.
    custom = _fields(status=("Todo", "todo", "In Progress", "Done"), priority=None)
    custom["status"]["options"][0] |= {"color": "PINK", "description": "mine"}
    report = boardadmin.health(custom)
    assert report["ready"] is False
    assert report["fields"]["Status"] == {
        "present": True,
        "missing": ["Ready for Review", "Blocked"],
    }
    assert report["fields"]["Priority"] == {"present": False, "missing": list(PRIORITY)}
    plan = boardadmin.plan_repair(custom)
    assert [step[0] for step in plan] == ["extend", "create"]
    _, name, field_id, options = plan[0]
    assert (name, field_id) == ("Status", "F_S")
    assert options[:4] == custom["status"]["options"]  # nothing renamed or dropped
    assert options[0] == {
        "id": "O_Todo",
        "name": "Todo",
        "color": "PINK",
        "description": "mine",
    }
    assert options[4:] == [
        {"name": "Ready for Review", "color": "YELLOW", "description": ""},
        {"name": "Blocked", "color": "RED", "description": ""},
    ]
    assert plan[1] == ("create", "Priority", list(PRIORITY))

    # No Status field at all: created with the five names.
    assert boardadmin.plan_repair(_fields(status=None)) == [
        ("create", "Status", list(STATUS))
    ]
    # An option that could not be resent exactly is never planned around.
    with pytest.raises(BoardError, match="malformed option"):
        boardadmin._field({"id": "F_S", "options": [{"id": "O_1", "name": "Todo"}]})
    # Nor is a field read without its options: no ids to resend.
    for node in ({"id": "F_S"}, {"id": "F_S", "options": None}):
        with pytest.raises(BoardError, match="options not read"):
            boardadmin._field(node)


class _Answers:
    """A GraphQL client answering canned `data`, recording each call."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[str] = []

    def graphql(self, query, variables, *, bearer, what):
        self.calls.append(what)
        return self.answers.pop(0)


def test_a_field_read_without_options_writes_nothing():
    node = {"id": "PVT_1", "title": "Alpha", "url": "u", "closed": False}
    client = _Answers(
        {
            "organization": {
                "projectV2": node
                | {
                    "fields": {
                        "nodes": [{"id": "F_S", "name": "Status"}],
                        "pageInfo": {"hasNextPage": False},
                    }
                }
            }
        }
    )
    with pytest.raises(BoardError, match="options not read"):
        boardadmin.ensure_fields(client, "t", "acme", 1)
    assert client.calls == ["organization.projectV2 fields"]  # no mutation


@pytest.mark.parametrize(
    "connection",
    [
        {},
        {"nodes": [], "pageInfo": {"hasNextPage": True}},
        {"nodes": [], "pageInfo": {}},
        {"nodes": [None], "pageInfo": {"hasNextPage": False}},
    ],
)
def test_incomplete_field_listing_writes_nothing(connection):
    client = _Answers(
        {
            "organization": {
                "projectV2": {
                    "id": "PVT_1",
                    "fields": connection,
                }
            }
        }
    )
    with pytest.raises(BoardError, match="complete field list not read"):
        boardadmin.ensure_fields(client, "t", "acme", 1)
    assert client.calls == ["organization.projectV2 fields"]


def test_an_unconfirmed_field_write_is_a_failure():
    plan = [
        ("extend", "Status", "F_S", _options(("Todo",))),
        ("create", "Priority", list(PRIORITY)),
    ]
    for hollow in (
        {},
        {"updateProjectV2Field": {"projectV2Field": None}},
        {"updateProjectV2Field": {"projectV2Field": {}}},
        {"updateProjectV2Field": {"projectV2Field": {"id": "F_OTHER"}}},
    ):
        created = {"createProjectV2Field": {"projectV2Field": {"id": "F_P"}}}
        with pytest.raises(boardadmin.RepairError) as exc:
            boardadmin.apply_repair(_Answers(hollow, created), "t", "PVT_1", plan)
        assert str(exc.value) == (
            "Status field write failed: updateProjectV2Field answered without the field"
        )
        assert exc.value.added == ["Priority: created P0, P1, P2, P3"]
    for hollow in ({}, {"createProjectV2Field": {"projectV2Field": {}}}):
        with pytest.raises(boardadmin.RepairError, match=r"^Priority field write"):
            boardadmin.apply_repair(_Answers(hollow), "t", "PVT_1", plan[1:])


def test_an_incomplete_created_board_is_refused():
    full = {"id": "PVT_2", "number": 2, "url": "https://g/p/2", "title": "Alpha"}
    answer = {"createProjectV2": {"projectV2": full}}
    assert boardadmin.create_board(_Answers(answer), "t", "O", "Alpha") == full
    for key, made in (
        ("url", " (board #2)"),
        ("title", " (board #2)"),
        ("id", " (board #2)"),
        ("number", ""),
    ):
        answer = {"createProjectV2": {"projectV2": full | {key: None}}}
        message = f"createProjectV2 answered without the board's {key}{made}"
        with pytest.raises(BoardError, match=f"^{re.escape(message)}$"):
            boardadmin.create_board(_Answers(answer), "t", "O", "Alpha")


# ── the create route ────────────────────────────────────────────────────────


@pytest.fixture
def owner(api):
    """alice owns acme, which has the three Apps and one board (#1)."""
    api.fake.add_user("alice", 42)
    api.fake.set_role("acme", "alice", "admin")
    api.fake.add_board("acme", 1, "PVT_acme_1")
    api.install_all(8100, ACME, [API_REPO, CTL_REPO])
    return api.sign_in("alice")


def _create(session, title="Alpha", org_id=ACME["id"]):
    return session.post(session.ws(f"/orgs/{org_id}/boards"), json={"title": title})


def _project_create_detail(session) -> str:
    """`_owned_board`'s refusal, through the project create route."""
    r = session.post(
        session.ws("/projects"),
        json={
            "name": "Alpha",
            "slug": "alpha",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CTL_REPO["id"],
            "repo_ids": [API_REPO["id"]],
            "config": {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}},
        },
    )
    assert r.status_code == 422, r.text
    return r.json()["detail"]


def _tokens(fake) -> list[str]:
    return list(fake.inst_tokens)


@requires_db
def test_create_board_writes_board_then_fields(owner, api):
    fake = api.fake
    r = _create(owner)
    assert r.status_code == 201, r.text
    assert r.json() == {
        "number": 2,
        "node_id": "PVT_acme_2",
        "url": "https://github.test/orgs/acme/projects/2",
        "title": "Alpha",
        "added": ADDED,
        "error": None,
    }
    ops = [w["op"] for w in fake.graphql_writes]
    assert ops == ["createProjectV2", "updateProjectV2Field", "createProjectV2Field"]
    create, update, field = fake.graphql_writes
    assert create["ownerId"] == "O_acme" and create["title"] == "Alpha"
    # The three existing options keep their ids and order; two names appended.
    sent = update["options"]
    assert [o.get("id") for o in sent] == [
        fake._option_id("status", n) for n in ("Todo", "In Progress", "Done")
    ] + [None, None]
    assert [o["name"] for o in sent] == [
        "Todo",
        "In Progress",
        "Done",
        "Ready for Review",
        "Blocked",
    ]
    assert all({"name", "color", "description"} <= set(o) for o in sent)
    assert field["projectId"] == "PVT_acme_2" and field["name"] == "Priority"
    assert [o["name"] for o in field["options"]] == list(PRIORITY)
    # The board now has every option Autop needs; no token in the response.
    board = fake.field_sets[("acme", 2)]
    assert [o["name"] for o in board["status"]["options"]] == [
        "Todo",
        "In Progress",
        "Done",
        "Ready for Review",
        "Blocked",
    ]
    assert [o["name"] for o in board["priority"]["options"]] == list(PRIORITY)
    assert not any(token in r.text for token in _tokens(fake))


@requires_db
def test_create_board_refuses_non_owner_and_missing_installation(owner, api):
    fake = api.fake
    fake.set_role("acme", "alice", "member")
    r = _create(owner)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "you must be an owner of acme"
    assert r.json()["detail"] == _project_create_detail(owner)
    assert fake.graphql_writes == []

    fake.set_role("acme", "alice", "admin")
    api.webhook(
        "atc",
        "installation",
        {"action": "suspend", "installation": {"id": 8100, "account": ACME}},
    )
    r = _create(owner)
    assert r.status_code == 422, r.text
    detail = "install the Autop ATC App on this organisation first"
    assert r.json()["detail"] == detail
    assert _project_create_detail(owner) == detail
    assert fake.graphql_writes == []

    # A title outside 1 to 100 characters is refused before anything else.
    for title in ("", "   ", "x" * 101):
        assert _create(owner, title=title).status_code == 422
    assert fake.graphql_writes == []


@requires_db
def test_create_board_reports_a_failed_field_mutation(owner, api):
    fake = api.fake
    fake.fail_board_writes.add("create_field")
    r = _create(owner)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["number"], body["node_id"]) == (2, "PVT_acme_2")
    assert body["added"] == ADDED[:1]
    assert body["error"].startswith("Priority field write failed")
    assert "createProjectV2Field Priority" in body["error"]
    ops = [w["op"] for w in fake.graphql_writes]
    assert ops == ["createProjectV2", "updateProjectV2Field"]
    assert fake.field_sets[("acme", 2)]["priority"] is None  # left as it is

    # Health reports the gap, and the repair completes it.
    fake.fail_board_writes.clear()
    svc = api.app.state.services
    token = svc.apps["atc"].installation_token(8100).token
    f = boardadmin.fields(svc.github, token, "acme", 2)
    assert boardadmin.health(f)["fields"]["Priority"] == {
        "present": False,
        "missing": list(PRIORITY),
    }
    assert boardadmin.ensure_fields(svc.github, token, "acme", 2) == ADDED[1:]
    f = boardadmin.fields(svc.github, token, "acme", 2)
    assert boardadmin.health(f)["ready"] is True


@requires_db
def test_a_failed_status_extend_still_creates_priority(owner, api):
    api.fake.fail_board_writes.add("update_field")
    body = _create(owner).json()
    assert body["added"] == ADDED[1:]
    assert body["error"].startswith("Status field write failed")
    ops = [w["op"] for w in api.fake.graphql_writes]
    assert ops == ["createProjectV2", "createProjectV2Field"]


@requires_db
def test_an_unconfirmed_field_write_is_reported_with_the_board(owner, api):
    api.fake.hollow_board_writes.add("create_field")
    body = _create(owner).json()
    assert (body["number"], body["node_id"]) == (2, "PVT_acme_2")
    assert body["added"] == ADDED[:1]
    assert body["error"] == (
        "Priority field write failed: createProjectV2Field answered without the field"
    )


@requires_db
def test_a_hollow_board_create_is_refused(owner, api):
    api.fake.hollow_board_writes.add("create_board")
    r = _create(owner)
    assert r.status_code == 422, r.text
    assert r.json()["detail"].startswith("createProjectV2 answered without")
    assert api.fake.graphql_writes == []


@requires_db
def test_create_board_writes_one_audit_row(owner, api):
    assert _create(owner).status_code == 201
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT workspace_id::text AS ws, tenant_id, detail FROM audit_log "
            "WHERE action = 'board.create'"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["ws"] == owner.workspace_id
    assert rows[0]["tenant_id"] is not None
    assert rows[0]["detail"] == {
        "org": "acme",
        "number": 2,
        "added": ADDED,
        "error": None,
    }
    assert not any(token in str(rows[0]) for token in _tokens(api.fake))


@requires_db
def test_create_board_in_a_foreign_workspace_is_404(owner, api):
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    for path in (
        f"/api/v1/workspaces/{owner.workspace_id}/orgs/{ACME['id']}/boards",
        mallory.ws(f"/orgs/{ACME['id']}/boards"),  # her own workspace, alice's org
    ):
        r = mallory.post(path, json={"title": "pwned"})
        assert r.status_code == 404, (path, r.text)
        assert r.json() == {"detail": "not found"}
    assert api.fake.graphql_writes == []
    assert ("acme", 2) not in api.fake.boards


# ── a project's board health and repair (US4) ───────────────────────────────

BOARD = {
    "number": 1,
    "title": "acme #1",
    "url": "https://github.test/orgs/acme/projects/1",
}
STATUS_ID = "PVTSSF_PVT_acme_1_status"


@pytest.fixture
def project(owner, api):
    """alice's project on acme's board #1 (ready until a test changes it)."""
    r = owner.post(
        owner.ws("/projects"),
        json={
            "name": "Alpha",
            "slug": "alpha",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CTL_REPO["id"],
            "repo_ids": [API_REPO["id"]],
            "config": {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _health(session, project_id):
    return session.get(session.ws(f"/projects/{project_id}/board/health"))


def _repair(session, project_id):
    return session.post(session.ws(f"/projects/{project_id}/board/repair"))


def _repair_rows(api) -> list[dict]:
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT workspace_id::text AS ws, tenant_id, detail FROM audit_log "
            "WHERE action = 'board.repair'"
        ).fetchall()


def _hand_made(fake) -> None:
    """Status lacks Ready for Review and Blocked; no Priority field."""
    fake.set_board_fields(
        "acme", 1, status=["Todo", "In Progress", "Done"], priority=[]
    )


@requires_db
def test_health_of_a_ready_board(owner, project, api):
    r = _health(owner, project)
    assert r.status_code == 200, r.text
    assert r.json() == BOARD | {
        "ready": True,
        "closed": False,
        "fields": {
            "Status": {"present": True, "missing": []},
            "Priority": {"present": True, "missing": []},
        },
    }
    assert api.fake.graphql_writes == []
    assert not any(token in r.text for token in _tokens(api.fake))


@requires_db
def test_health_lists_missing_options_and_fields(owner, project, api):
    _hand_made(api.fake)
    r = _health(owner, project)
    assert r.status_code == 200, r.text
    assert r.json() == BOARD | {
        "ready": False,
        "closed": False,
        "fields": {
            "Status": {"present": True, "missing": ["Ready for Review", "Blocked"]},
            "Priority": {"present": False, "missing": list(PRIORITY)},
        },
    }
    # A closed board is reported, never ready, and still read.
    api.fake.boards[("acme", 1)]["closed"] = True
    body = _health(owner, project).json()
    assert (body["closed"], body["ready"]) == (True, False)
    assert api.fake.graphql_writes == []


@requires_db
def test_repair_extends_status_and_creates_priority_only(owner, project, api):
    fake = api.fake
    _hand_made(fake)
    r = _repair(owner, project)
    assert r.status_code == 200, r.text
    assert r.json() == {"added": ADDED}
    ops = [w["op"] for w in fake.graphql_writes]
    assert ops == ["updateProjectV2Field", "createProjectV2Field"]  # nothing else
    update, create = fake.graphql_writes
    # Status once: its options with their ids, in order, then the two names.
    assert update["fieldId"] == STATUS_ID
    assert [o.get("id") for o in update["options"]] == [
        fake._option_id("status", n) for n in ("Todo", "In Progress", "Done")
    ] + [None, None]
    assert [o["name"] for o in update["options"]] == [
        "Todo",
        "In Progress",
        "Done",
        "Ready for Review",
        "Blocked",
    ]
    assert create["projectId"] == "PVT_acme_1" and create["name"] == "Priority"
    assert [o["name"] for o in create["options"]] == list(PRIORITY)
    assert not any(token in r.text for token in _tokens(fake))
    # The next health read (the fake updated) reports nothing missing.
    assert _health(owner, project).json()["ready"] is True


@requires_db
def test_repair_of_a_ready_board_sends_nothing(owner, project, api):
    r = _repair(owner, project)
    assert r.status_code == 200, r.text
    assert r.json() == {"added": [], "note": "nothing to repair"}
    assert api.fake.graphql_writes == []
    assert _repair_rows(api) == []


@requires_db
def test_health_and_repair_without_a_status_field(owner, project, api):
    fake = api.fake
    fake.set_board_fields("acme", 1, status=[])
    fields = _health(owner, project).json()["fields"]
    assert fields == {
        "Status": {"present": False, "missing": list(STATUS)},
        "Priority": {"present": True, "missing": []},
    }
    r = _repair(owner, project)
    assert r.status_code == 200, r.text
    assert r.json() == {"added": [f"Status: created {', '.join(STATUS)}"]}
    assert [w["op"] for w in fake.graphql_writes] == ["createProjectV2Field"]
    create = fake.graphql_writes[0]
    assert create["name"] == "Status"
    assert [o["name"] for o in create["options"]] == list(STATUS)
    assert all("id" not in o for o in create["options"])


@requires_db
def test_repair_writes_one_audit_row(owner, project, api):
    _hand_made(api.fake)
    assert _repair(owner, project).status_code == 200
    assert _repair(owner, project).json()["added"] == []  # now ready: no row
    rows = _repair_rows(api)
    assert len(rows) == 1
    assert rows[0]["ws"] == owner.workspace_id
    assert rows[0]["tenant_id"] is not None
    assert rows[0]["detail"] == {
        "org": "acme",
        "number": 1,
        "board": "PVT_acme_1",
        "added": ADDED,
        "options": {
            "Status": ["Ready for Review", "Blocked"],
            "Priority": list(PRIORITY),
        },
    }
    assert not any(token in str(rows[0]) for token in _tokens(api.fake))


@requires_db
def test_board_routes_in_a_foreign_workspace_are_404(owner, project, api):
    _hand_made(api.fake)
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    alice_ws = f"/api/v1/workspaces/{owner.workspace_id}"
    for base in (
        f"{alice_ws}/projects/{project}/board",
        mallory.ws(f"/projects/{project}/board"),  # her workspace, alice's project
        mallory.ws("/projects/not-a-uuid/board"),
    ):
        for r in (mallory.get(f"{base}/health"), mallory.post(f"{base}/repair")):
            assert r.status_code == 404, (base, r.text)
            assert r.json() == {"detail": "not found"}
    assert api.fake.graphql_writes == []
    assert _repair_rows(api) == []


@requires_db
def test_repair_of_a_closed_board_is_refused(owner, project, api):
    _hand_made(api.fake)
    api.fake.boards[("acme", 1)]["closed"] = True
    r = _repair(owner, project)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "board #1 of acme is closed"
    assert api.fake.graphql_writes == []
    assert _repair_rows(api) == []


@requires_db
def test_board_routes_refuse_an_invisible_board_and_no_installation(
    owner, project, api
):
    fake = api.fake
    board = fake.boards.pop(("acme", 1))  # GraphQL NOT_FOUND for the read
    for r in (_health(owner, project), _repair(owner, project)):
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == (
            "board #1 is not a Projects board of acme that Autop ATC can access"
        )
    # A board of that number that is not the one the project was bound to.
    fake.boards[("acme", 1)] = board | {"id": "PVT_other"}
    for r in (_health(owner, project), _repair(owner, project)):
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == "board #1 of acme is not this project's board"
    fake.boards[("acme", 1)] = board
    api.webhook(
        "atc",
        "installation",
        {"action": "suspend", "installation": {"id": 8100, "account": ACME}},
    )
    for r in (_health(owner, project), _repair(owner, project)):
        assert r.status_code == 422, r.text
        detail = "install the Autop ATC App on this organisation first"
        assert r.json()["detail"] == detail
    assert fake.graphql_writes == []


@requires_db
def test_a_failed_repair_step_is_refused_with_what_was_added(owner, project, api):
    fake = api.fake
    _hand_made(fake)
    fake.fail_board_writes.add("create_field")
    r = _repair(owner, project)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail.startswith("Priority field write failed")
    assert detail.endswith(f"; added: {ADDED[0]}")
    assert [w["op"] for w in fake.graphql_writes] == ["updateProjectV2Field"]
    # What was written is audited, with the failure.
    [row] = _repair_rows(api)
    assert row["detail"]["added"] == ADDED[:1]
    assert row["detail"]["options"] == {"Status": ["Ready for Review", "Blocked"]}
    assert row["detail"]["error"].startswith("Priority field write failed")
    assert not any(token in detail for token in _tokens(fake))


@requires_db
def test_repair_needs_live_ownership_and_health_does_not(owner, project, api):
    _hand_made(api.fake)
    api.fake.set_role("acme", "alice", "member")
    r = _repair(owner, project)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "you must be an owner of acme"
    assert api.fake.graphql_writes == []
    assert _repair_rows(api) == []
    assert _health(owner, project).json()["fields"]["Priority"]["present"] is False


@requires_db
def test_repairs_of_one_board_are_serialised(owner, project, api, monkeypatch):
    """A repair waits for the board's lock before its read, so two repairs
    never plan from the same read and replace each other's new options."""
    fake = api.fake
    _hand_made(fake)
    reads: list[str] = []
    real = fake._board_admin

    def counting(bearer, body):
        if "query BoardFields" in body.get("query", ""):
            reads.append("fields")
        return real(bearer, body)

    monkeypatch.setattr(fake, "_board_admin", counting)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        with api.db.transaction() as conn:  # another repair of the board
            v1_board.lock_board(conn, "PVT_acme_1")
            pending = pool.submit(_repair, owner, project)
            time.sleep(0.5)
            assert not pending.done()
            assert reads == [] and fake.graphql_writes == []
        r = pending.result(timeout=30)
    assert r.status_code == 200, r.text
    assert r.json() == {"added": ADDED}
    assert reads == ["fields"]


@requires_db
def test_a_repair_reading_a_stale_board_writes_nothing(owner, project, api):
    """A read that does not yet show the options a recent repair added is
    refused before any write: replanned, it would resend Status without their
    ids (clearing cards' values) and create Priority again."""
    fake = api.fake
    _hand_made(fake)
    assert _repair(owner, project).json() == {"added": ADDED}
    writes = list(fake.graphql_writes)
    _hand_made(fake)  # the read lags the repair's writes
    r = _repair(owner, project)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == (
        "board #1 of acme does not show its last repair yet (Status: Ready for "
        "Review, Blocked; Priority: P0, P1, P2, P3); try again in a few minutes"
    )
    assert fake.graphql_writes == writes
    assert len(_repair_rows(api)) == 1
    # Once the writes show, the board is ready and nothing is sent.
    fake.set_board_fields("acme", 1)
    assert _repair(owner, project).json() == {"added": [], "note": "nothing to repair"}
    # Past the settle window, options removed since are repaired again.
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE audit_log SET occurred_at = occurred_at - make_interval(secs => %s)"
            " WHERE action = 'board.repair'",
            (v1_board.SETTLE_SECONDS + 1,),
        )
    _hand_made(fake)
    assert _repair(owner, project).json() == {"added": ADDED}
    assert len(_repair_rows(api)) == 2
