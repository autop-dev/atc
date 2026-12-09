"""Proposal validation, confirm and discard planning (control spec 042 US4,
S4.1 to S4.3, FR-021 to FR-028, FR-062). The rules are unit-tested on the
pure validator; confirm and discard run against the store, the outbox and
the fake GitHub serving the pinned spec at its sha."""

from __future__ import annotations

import copy
import dataclasses
import json
import threading
import time
from types import SimpleNamespace

import pytest

from atc.db import Conflict, NotFound, Rejected
from atc.flows import authoring_filing, authoring_validate, setup_plan
from atc.flows.authoring_validate import validate
from atc.store.authoring import AuthoringStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.world import World

SHA = "b" * 40
PATH = "specs/042-issue-authoring-chat/spec.md"
SPEC = {"repo": "acme/control", "sha": SHA, "path": PATH}
SPEC_TEXT = (
    '# Spec\n\n<a id="user-story-1"></a>\n## US1\n\n'
    '<a id="user-story-2"></a>\n## US2\n\n<a id="user-story-3"></a>\n'
)
BUDGET = "## Size budget\n- Changed production code: upper bound <= {n}\n"
HUMAN_EVIDENCE = """## Human intervention
- Action: Workspace owner accepts the vendor invitation.
- Why automation cannot: Acceptance requires the owner's interactive identity.
- Evidence: Vendor setup instructions require the invited owner to accept.
- Resume when: The vendor reports the workspace membership as active.
"""


def _story(index: int, repo: str = "acme/app", **over) -> dict:
    n = over.pop("size", 120)
    item = {
        "index": index,
        "kind": "story",
        "repo": repo,
        "title": f"Story {index}",
        "body": f"## Problem\nwork {index}\n\n" + BUDGET.format(n=n),
        "priority": "P2",
        "spec_anchor": "user-story-2",
        "parent": 0,
        "blocked_by": [],
        "size_upper_bound": n,
        "verification_minutes": 5,
    }
    return {**item, **over}


def _proposal() -> dict:
    return {
        "items": [
            {
                "index": 0,
                "kind": "epic",
                "repo": "acme/app",
                "title": "Epic: chat",
                "body": "## Problem\nthe epic\n",
                "priority": "P1",
                "spec_anchor": "user-story-1",
                "integration_branch": "epic/042-issue-authoring-chat",
            },
            _story(1, blocked_by=[2, "acme/app#100"]),
            _story(2, "acme/control", priority="P1"),
            {
                **_story(3, priority="P3", spec_anchor="user-story-3"),
                "kind": "standalone",
                "parent": None,
                "blocked_by": [1],
            },
        ]
    }


def _check(proposal, spec=SPEC, text=SPEC_TEXT) -> list[str]:
    return validate(
        proposal,
        project_repos={"acme/app"},
        control="acme/control",
        org="acme",
        spec=spec,
        spec_text=text,
    )


def _sized_body(size: int, *, human: bool = False) -> str:
    suffix = "\n\n" + BUDGET.format(n=120)
    if human:
        suffix += "\n" + HUMAN_EVIDENCE
    padding = size - len(suffix.encode())
    assert padding >= 0
    return "x" * padding + suffix


# ── S4.1: validation ─────────────────────────────────────────────────────────


def test_a_well_formed_proposal_passes():
    assert _check(_proposal()) == []


def test_story_body_ceiling_is_4096_bytes():
    assert authoring_validate.STORY_BODY_MAX == 4096
    proposal = _proposal()
    proposal["items"][1]["body"] = _sized_body(4096)
    assert _check(proposal) == []
    proposal["items"][1]["body"] = _sized_body(4097)
    assert _check(proposal) == ["items[1]: body_too_large"]


def test_standalone_and_human_items_share_the_story_ceiling():
    for index, human in ((3, False), (1, True), (3, True)):
        proposal = _proposal()
        proposal["items"][index]["human"] = human
        proposal["items"][index]["body"] = _sized_body(4096, human=human)
        assert _check(proposal) == []
        proposal["items"][index]["body"] = _sized_body(4097, human=human)
        assert f"items[{index}]: body_too_large" in _check(proposal)


def test_epic_body_ceiling_is_6144_bytes():
    assert authoring_validate.EPIC_BODY_MAX == 6144
    proposal = _proposal()
    proposal["items"][0]["body"] = _sized_body(6144)
    assert _check(proposal) == []
    proposal["items"][0]["body"] = _sized_body(6145)
    assert _check(proposal) == ["items[0]: body_too_large"]


def test_unknown_kind_still_gets_the_story_ceiling():
    proposal = _proposal()
    proposal["items"][3]["kind"] = "unknown"
    proposal["items"][3]["body"] = _sized_body(4096)
    assert _check(proposal) == ["items[3]: unknown_kind"]
    proposal["items"][3]["body"] = _sized_body(4097)
    assert _check(proposal) == [
        "items[3]: unknown_kind",
        "items[3]: body_too_large",
    ]


def _set(i, key, value):
    def edit(p):
        if value is _DROP:
            p["items"][i].pop(key, None)
        else:
            p["items"][i][key] = value

    return edit


_DROP = object()


def _body(i, text):
    return _set(i, "body", text)


def _children(n):
    def edit(p):
        p["items"] = [p["items"][0], *(_story(i + 1) for i in range(n))]

    return edit


RULES = [
    (_set(1, "repo", "evil/app"), "items[1]: repo_outside_project"),
    (_set(1, "repo", "acme/other"), "items[1]: repo_outside_project"),
    (_set(1, "priority", "P4"), "items[1]: bad_priority"),
    (_set(1, "kind", "task"), "items[1]: unknown_kind"),
    (_set(1, "title", ""), "items[1]: bad_title"),
    (_set(1, "title", "x" * 201), "items[1]: bad_title"),
    (_set(1, "title", "two\nlines"), "items[1]: bad_title"),
    (_body(1, "x" * (60 * 1024 + 1)), "items[1]: body_too_large"),
    (_body(1, "## Problem\nno budget\n"), "items[1]: size_budget_missing"),
    (_set(1, "size_upper_bound", 90), "items[1]: size_budget_missing"),
    (_body(1, BUDGET.format(n=301)), "items[1]: size_budget_missing"),
    # The whole stated number, never a numeric prefix of it.
    *(
        (
            lambda p, n=n: p["items"][1].update(
                body=BUDGET.format(n=n), size_upper_bound=300
            ),
            "items[1]: size_budget_missing",
        )
        for n in ("300.5", "300,5", "300k", "300_1", "3e2", "x300", "")
    ),
    (
        lambda p: p["items"][1].update(body=BUDGET.format(n=301), size_upper_bound=301),
        "items[1]: size_over_300",
    ),
    (_children(1), "items[0]: epic_children_count"),
    # The 2-100 limit is per epic, not a cap on the proposal.
    (_children(101), "items[0]: epic_children_count"),
    (_set(1, "parent", 3), "items[1]: parent_not_epic"),
    (_set(1, "parent", [0, 0]), "items[1]: parent_not_epic"),
    (_set(3, "parent", 0), "items[3]: parent_not_epic"),
    (_set(1, "blocked_by", [9]), "items[1]: blocked_by_unknown"),
    (_set(1, "blocked_by", ["other/app#3"]), "items[1]: blocked_by_unknown"),
    (_set(1, "blocked_by", ["acme/app"]), "items[1]: blocked_by_unknown"),
    (_set(2, "blocked_by", [3]), "items[1]: blocked_by_cycle"),
    (_set(2, "blocked_by", [2]), "items[2]: blocked_by_cycle"),
    (_set(1, "spec_anchor", "user-story-9"), "items[1]: anchor_missing"),
    (_set(1, "spec_anchor", _DROP), "items[1]: anchor_missing"),
    (_set(1, "human", "yes"), "items[1]: invalid_json"),
    (_set(1, "index", 7), "items[1]: invalid_json"),
    (_set(0, "integration_branch", "epic/other"), "items[0]: bad_integration_branch"),
    (_set(0, "integration_branch", "epic/043-x"), "items[0]: bad_integration_branch"),
    (_body(1, "token ghp_" + "a" * 36), "items[1]: redaction_would_alter"),
    # Every string of an item, not only its title and body.
    (
        _set(1, "blocked_by", [f"acme/ghp_{'a' * 36}#1"]),
        "items[1]: redaction_would_alter",
    ),
    (_set(1, "notes", {"k": ["ghp_" + "a" * 36]}), "items[1]: redaction_would_alter"),
    (lambda p: p.update(summary="ghp_" + "a" * 36), "redaction_would_alter"),
    # A bound past int()'s digit limit is unreadable, not a crash.
    (_body(1, BUDGET.format(n="9" * 5000)), "items[1]: size_budget_missing"),
    (_set(1, "index", True), "items[1]: invalid_json"),
    (lambda p: p.update(items=[]), "invalid_json"),
]


@pytest.mark.parametrize(("edit", "error"), RULES)
def test_each_broken_rule_is_reported_by_item_index_and_name(edit, error):
    proposal = copy.deepcopy(_proposal())
    edit(proposal)
    assert error in _check(proposal)


@pytest.mark.parametrize(
    ("spec", "text", "error"),
    [
        ({**SPEC, "repo": "acme/app"}, SPEC_TEXT, "spec_repo"),
        ({"sha": SHA, "path": PATH}, SPEC_TEXT, "spec_repo"),
        ({**SPEC, "sha": "B" * 40}, SPEC_TEXT, "spec_sha"),
        ({**SPEC, "sha": "b" * 39}, SPEC_TEXT, "spec_sha"),
        ({**SPEC, "path": "docs/042/spec.md"}, SPEC_TEXT, "spec_path"),
        ({**SPEC, "path": "specs/042/plan.md"}, SPEC_TEXT, "spec_path"),
        (SPEC, None, "spec_missing"),
    ],
)
def test_a_bad_spec_pin_is_reported(spec, text, error):
    assert error in _check(_proposal(), spec, text)


def test_a_spec_numbered_past_999_passes_with_its_own_branch():
    # spec-kit keeps counting past 999; the branch must still equal the
    # pinned feature directory.
    path = "specs/2030-issue-authoring-chat/spec.md"
    proposal = _proposal()
    proposal["items"][0]["integration_branch"] = "epic/2030-issue-authoring-chat"
    assert _check(proposal, {**SPEC, "path": path}) == []
    proposal["items"][0]["integration_branch"] = "epic/2031-issue-authoring-chat"
    assert _check(proposal, {**SPEC, "path": path}) == [
        "items[0]: bad_integration_branch"
    ]


def _no_spec() -> dict:
    proposal = _proposal()
    for item in proposal["items"]:
        item.pop("spec_anchor")
    return proposal


def test_the_no_spec_fallback_passes_without_a_spec():
    assert _check(_no_spec(), None, None) == []


def test_the_no_spec_fallback_fails_when_one_item_has_an_anchor():
    proposal = _no_spec()
    proposal["items"][2]["spec_anchor"] = "user-story-2"
    assert _check(proposal, None, None) == ["items[2]: spec_missing"]


def _epic(index: int, stories: int) -> list[dict]:
    epic = {**_proposal()["items"][0], "index": index}
    return [epic, *(_story(index + 1 + i, parent=index) for i in range(stories))]


def test_several_epics_of_up_to_100_stories_each_pass():
    items = _epic(0, 50) + _epic(51, 50)
    assert len(items) == 102
    assert _check({"items": items}) == []
    items = _epic(0, 100) + _epic(101, 2)
    assert _check({"items": items}) == []


def test_only_the_oversized_epic_of_several_is_reported():
    items = _epic(0, 2) + _epic(3, 101)
    assert _check({"items": items}) == ["items[3]: epic_children_count"]


def test_a_story_without_a_parent_passes():
    proposal = _proposal()
    proposal["items"].append(_story(4, parent=None))
    assert _check(proposal) == []
    proposal["items"][4].pop("parent")
    assert _check(proposal) == []


def test_a_size_bound_ending_a_sentence_is_read():
    proposal = _proposal()
    proposal["items"][1]["body"] = "## Size budget\nupper bound <= 0120.\n"
    assert _check(proposal) == []


def test_a_numbered_line_inside_the_size_budget_is_not_a_heading():
    proposal = _proposal()
    proposal["items"][1]["body"] = "## Size budget\n#42 baseline\nupper bound <= 120\n"
    proposal["items"][1]["blocked_by"] = None
    assert _check(proposal) == []


def test_the_skills_own_size_budget_wording_is_read():
    proposal = _proposal()
    proposal["items"][1]["body"] = (
        "## Size budget\n- Changed production code: 160-240 lines; "
        "upper bound 240 <=300 across all repos.\n\n## Spec\nx\n"
    )
    proposal["items"][1]["size_upper_bound"] = 240
    assert _check(proposal) == []


def test_a_size_budget_written_with_crlf_endings_is_read():
    proposal = _proposal()
    proposal["items"][1]["body"] = (
        "## Problem\r\nwork 1\r\n\r\n## Size budget\r\n"
        "- Changed production code: upper bound <= 120\r\n\r\n## Spec\r\nx\r\n"
    )
    assert _check(proposal) == []


# ── S4.2, S4.3: confirm and discard ──────────────────────────────────────────

# Every test below needs the disposable database; the rules above do not.


@pytest.fixture
def chat(api):
    """(world, services, store, project, account) with the spec served."""
    w = World(api)
    db = api.db
    project = WorkspaceStore(db, w.workspace_id).project(w.project)
    store = AuthoringStore(db, w.workspace_id)
    with db.transaction() as conn:
        account = str(
            conn.execute(
                "SELECT tenant_id FROM workspaces WHERE id = %s", (w.workspace_id,)
            ).fetchone()["tenant_id"]
        )
    api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    return w, api.app.state.services, store, project, account


def _proposed(chat, proposal=None, spec=SPEC):
    w, _, store, project, account = chat
    session = store.create(project.id, account)
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE authoring_sessions SET state = 'proposed', spec = %s::jsonb, "
            "proposal = %s::jsonb WHERE id = %s",
            (
                json.dumps(spec) if spec else None,
                json.dumps(proposal or _proposal()),
                session.id,
            ),
        )
    return store.get(session.id)


def _planned(w) -> list[tuple[str, str, dict]]:
    return [(a["kind"], a["dedup_key"], a["payload"]) for a in w.actions()]


def _direct_plan() -> dict:
    proposal = _proposal()
    proposal["items"] = [
        {**proposal["items"][0], "repo": "acme/api"},
        _story(1, "acme/api"),
        _story(2, "acme/api"),
        _story(3, "acme/docs"),
    ]
    return proposal


def _filing_plan(proposal: dict):
    session = SimpleNamespace(
        id="direct-plan",
        proposal=proposal,
        spec=SPEC,
        spec_pin=f"acme/control@{SHA}:{PATH}",
        branch="authoring/direct-plan",
    )
    return authoring_filing.plan_filing(session, {}, set())


def test_single_story_blocking_a_multi_story_repository_is_direct():
    proposal = _direct_plan()
    proposal["items"][1]["blocked_by"] = [3]
    actions = _filing_plan(proposal)
    branches = [a.payload["repo"] for a in actions if a.kind == "authoring_branch"]
    assert branches == ["acme/api"]
    bodies = {
        a.payload["index"]: a.payload["body"]
        for a in actions
        if a.kind == "authoring_issue"
    }
    assert "Integration branch: epic/042-issue-authoring-chat" in bodies[0]
    assert "Direct repositories: acme/docs" in bodies[0]
    assert bodies[0].index("Integration branch:") < bodies[0].index(
        "Direct repositories:"
    )
    assert "Integration branch:" not in bodies[3]
    assert all("Integration branch:" in bodies[i] for i in (1, 2))


def test_blocking_single_story_repositories_are_all_direct():
    proposal = _direct_plan()
    proposal["items"].pop(2)
    proposal["items"][2]["index"] = 2
    proposal["items"][2]["blocked_by"] = [1]
    actions = _filing_plan(proposal)
    branches = [a.payload["repo"] for a in actions if a.kind == "authoring_branch"]
    assert branches == []
    epic = next(a.payload for a in actions if a.dedup.endswith(":0:issue"))
    assert "Direct repositories: acme/api, acme/docs" in epic["body"]
    stories = [
        a.payload["body"]
        for a in actions
        if a.kind == "authoring_issue" and a.payload["index"] in (1, 2)
    ]
    assert len(stories) == 2
    assert all("Integration branch:" not in body for body in stories)


def test_an_all_direct_plan_creates_no_branch():
    proposal = _direct_plan()
    proposal["items"].pop(2)
    proposal["items"][2]["index"] = 2
    actions = _filing_plan(proposal)
    assert not [a for a in actions if a.kind == "authoring_branch"]
    epic = next(a.payload for a in actions if a.dedup.endswith(":0:issue"))
    assert "Integration branch: epic/042-issue-authoring-chat" in epic["body"]
    assert "Direct repositories: acme/api, acme/docs" in epic["body"]


def test_disagreeing_direct_or_mirror_lines_are_refused():
    proposal = _direct_plan()
    proposal["items"][0]["body"] += "\nDirect repositories: acme/docs\n"
    actions = _filing_plan(proposal)
    epic = next(a.payload for a in actions if a.dedup.endswith(":0:issue"))
    assert epic["body"].count("Direct repositories:") == 1

    proposal = _direct_plan()
    proposal["items"][0]["body"] += "\nDirect repositories: acme/api\n"
    with pytest.raises(Rejected, match="body line 'Direct repositories' disagrees"):
        _filing_plan(proposal)

    proposal = _direct_plan()
    proposal["items"][3]["body"] += "\nIntegration branch: epic/042-x\n"
    with pytest.raises(Rejected, match="body line 'Integration branch' disagrees"):
        _filing_plan(proposal)


def test_a_disagreeing_line_names_the_value_the_item_expects():
    proposal = _direct_plan()
    epic = proposal["items"][0]["integration_branch"]
    # Bold markup is the form the chat agent wrote in session 822600ad.
    proposal["items"][1]["body"] += "\n**Integration branch:** `epic/x`\n"
    with pytest.raises(Rejected) as wrong:
        _filing_plan(proposal)
    assert f"expected Integration branch: {epic}, or omit it" in str(wrong.value)

    proposal = _direct_plan()
    line = f"\nIntegration branch: {epic}\n"
    proposal["items"][0]["body"] += line + line
    with pytest.raises(Rejected, match=r"stated \d+ times; keep one"):
        _filing_plan(proposal)


@requires_db
def test_filing_rejects_a_body_the_blocked_by_lines_push_over_the_ceiling(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][1]["body"] = _sized_body(4090)
    proposal["items"][1]["blocked_by"] = ["acme/app#1234567890"]
    session = _proposed(chat, proposal)
    with pytest.raises(Rejected, match=r"items\[1\]: body_too_large"):
        authoring_filing.confirm(svc, store, session, project, account)
    assert store.get(session.id).state == "proposed"
    assert not w.actions()


@requires_db
def test_confirm_plans_every_write_in_order_and_moves_to_filing(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    before = len(w.api.fake.requests)
    done = authoring_filing.confirm(svc, store, session, project, account)
    assert (done.state, done.confirmed_by) == ("filing", account)
    sid = session.id
    planned = _planned(w)
    assert [(k, d) for k, d, _ in planned] == [
        ("authoring_issue", f"authoring:{sid}:0:issue"),
        ("authoring_issue", f"authoring:{sid}:2:issue"),  # P1 first
        ("authoring_issue", f"authoring:{sid}:1:issue"),
        ("authoring_issue", f"authoring:{sid}:3:issue"),
        # Links follow every issue: a blocker filed later still exists.
        ("authoring_link", f"authoring:{sid}:2:link"),
        ("authoring_link", f"authoring:{sid}:1:link"),
        ("authoring_link", f"authoring:{sid}:3:link"),
        ("authoring_merge", f"authoring:{sid}:merge"),
    ]
    assert {a["group_key"] for a in w.actions()} == {f"authoring:{sid}"}
    epic = planned[0][2]
    story = next(p for _, d, p in planned if d.endswith(":1:issue"))
    assert epic["labels"] == ["autop", "epic", "P1"]
    assert epic["board"] == {"status": "Todo", "priority": "P1"}
    pin = f"acme/control@{SHA}:{PATH}"
    assert "Integration branch: epic/042-issue-authoring-chat" in epic["body"]
    assert f"Spec: {pin}#user-story-1" in epic["body"]
    assert epic["body"].endswith(f"Autop-authoring: {sid}/0")
    assert story["labels"] == ["autop", "P2"]
    assert "Direct repositories: acme/app, acme/control" in epic["body"]
    assert "Integration branch:" not in story["body"]
    assert f"Spec: {pin}#user-story-2" in story["body"]
    assert "Blocked-by: acme/app#100" in story["body"]
    assert "Integration branch:" not in planned[1][2]["body"]
    story_link = next(p for _, d, p in planned if d.endswith(":1:link"))
    assert story_link["parent"] == 0
    assert story_link["blocked_by"] == [2, "acme/app#100"]
    assert planned[-1][2]["branch"] == f"authoring/{sid}"
    assert ("acme/control", SHA, PATH) in w.api.fake.content_reads
    after = w.api.fake.requests[before:]
    assert [m for m, u in after if m != "GET" and "access_tokens" not in u] == []
    with w.api.db.transaction() as conn:
        audit = conn.execute(
            "SELECT action FROM audit_log WHERE action = 'authoring.filing'"
        ).fetchall()
    assert len(audit) == 1


@requires_db
def test_confirm_assigns_the_creator_not_the_confirmer(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    with w.api.db.transaction() as conn:
        bob = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (99174, 'bob') "
            "RETURNING id"
        ).fetchone()["id"]
        conn.execute(
            "UPDATE authoring_sessions SET confirmed_by = %s WHERE id = %s",
            (bob, session.id),
        )
    authoring_filing.confirm(svc, store, store.get(session.id), project, account)
    issues = [p for kind, _, p in _planned(w) if kind == "authoring_issue"]
    assert issues and {tuple(item["assignees"]) for item in issues} == {("alice",)}


@requires_db
def test_confirm_falls_back_to_the_confirmer_without_a_creator(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    with w.api.db.transaction() as conn:
        bob = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (99175, 'bob') "
            "RETURNING id"
        ).fetchone()["id"]
        conn.execute(
            "UPDATE authoring_sessions SET created_by = NULL, confirmed_by = %s "
            "WHERE id = %s",
            (bob, session.id),
        )
    authoring_filing.confirm(svc, store, store.get(session.id), project, account)
    issues = [p for kind, _, p in _planned(w) if kind == "authoring_issue"]
    assert issues and {tuple(item["assignees"]) for item in issues} == {("bob",)}


@requires_db
def test_confirm_merges_setting_and_filer(chat):
    w, svc, store, project, account = chat
    project = dataclasses.replace(
        project, config={"issue_assignees": ["filer", "Alice", "carol"]}
    )
    authoring_filing.confirm(svc, store, _proposed(chat), project, account)
    issues = [p for kind, _, p in _planned(w) if kind == "authoring_issue"]
    assert issues and {tuple(item["assignees"]) for item in issues} == {
        ("alice", "carol")
    }


@requires_db
def test_item_assignees_override_the_setting(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][0]["assignees"] = ["@bob"]
    proposal["items"][1]["assignees"] = []
    project = dataclasses.replace(project, config={"issue_assignees": ["carol"]})
    authoring_filing.confirm(svc, store, _proposed(chat, proposal), project, account)
    issues = {p["index"]: p for kind, _, p in _planned(w) if kind == "authoring_issue"}
    assert issues[0]["assignees"] == ["bob"]
    assert issues[1]["assignees"] == []
    assert issues[2]["assignees"] == ["carol"]


@requires_db
@pytest.mark.parametrize("login", ["filer", "@filer"])
def test_item_assignee_named_filer_is_a_literal_login(chat, login):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][0]["assignees"] = [login]
    authoring_filing.confirm(svc, store, _proposed(chat, proposal), project, account)
    issues = {p["index"]: p for kind, _, p in _planned(w) if kind == "authoring_issue"}
    assert issues[0]["assignees"] == ["filer"]


@requires_db
@pytest.mark.parametrize(
    "bad",
    [
        "bob",
        [7],
        ["acme/team"],
        ["bad login!"],
        ["bob-"],
        ["bob--smith"],
        [f"user-{i}" for i in range(11)],
    ],
)
def test_bad_item_assignees_are_rejected_before_filing(chat, bad):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][1]["assignees"] = bad
    session = _proposed(chat, proposal)
    with pytest.raises(Rejected, match=r"items\[1\]: bad_assignee"):
        authoring_filing.confirm(svc, store, session, project, account)
    assert store.get(session.id).state == "proposed"
    assert not w.actions()


@requires_db
def test_setup_confirm_plans_no_assignees(chat):
    w, svc, store, project, account = chat
    session = store.create(project.id, account, kind="setup")
    proposal = {
        "plan": 1,
        "writes": [
            {"index": 0, "kind": "labels", "repo": "acme/app"},
        ],
        "scaffold": {"ref": "b" * 40, "version": 1},
        "discarded": False,
        "validation": [],
    }
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE authoring_sessions SET state = 'proposed', proposal = %s::jsonb "
            "WHERE id = %s",
            (json.dumps(proposal), session.id),
        )
    setup_plan.confirm(svc, store, store.get(session.id), project, account)
    assert w.actions() and all("assignees" not in row["payload"] for row in w.actions())


@requires_db
def test_p1_stories_are_filed_first_even_after_an_earlier_p0(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][1]["priority"] = "P0"
    proposal["items"].insert(3, _story(3, priority="P1"))
    proposal["items"][4]["index"] = 4
    proposal["items"][4]["blocked_by"] = [1]
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    issues = [d for k, d, _ in _planned(w) if k == "authoring_issue"]
    sid = session.id
    assert issues == [f"authoring:{sid}:{i}:issue" for i in (0, 2, 3, 1, 4)]


@requires_db
def test_an_assembled_payload_redaction_would_alter_is_never_planned(chat):
    session = _proposed(chat)
    session.proposal["items"][1]["blocked_by"] = [f"acme/ghp_{'a' * 36}#1"]
    with pytest.raises(Rejected, match=r"items\[1\]: redaction_would_alter"):
        authoring_filing.plan_filing(session, {}, set())


@requires_db
def test_a_second_confirm_plans_only_items_without_an_issue(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    authoring_filing.confirm(svc, store, session, project, account)
    sid = session.id
    # The epic was filed, then item 2's issue failed and skipped the rest.
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'skipped', attempts = 0, "
            "last_error = 'an earlier action of this group failed'"
        )
        conn.execute(
            "UPDATE plane_actions SET state = 'done', attempts = 1, last_error = NULL "
            "WHERE dedup_key = ANY(%s)",
            ([f"authoring:{sid}:0:issue"],),
        )
        conn.execute(
            "UPDATE plane_actions SET state = 'failed', attempts = 6, "
            "last_error = 'boom' WHERE dedup_key = %s",
            (f"authoring:{sid}:2:issue",),
        )
    before = {a["dedup_key"]: a for a in w.actions()}
    store.record_filing(sid, {0: {"issue": "acme/app#1"}, 2: {"error": "x"}})
    again = authoring_filing.confirm(svc, store, store.get(sid), project, account)
    assert again.state == "filing"
    rows = {a["dedup_key"]: a for a in w.actions()}
    assert rows.keys() == before.keys()  # nothing planned twice
    assert rows[f"authoring:{sid}:0:issue"] == before[f"authoring:{sid}:0:issue"]
    rearmed = sorted(
        (a for a in rows.values() if a["state"] == "pending"), key=lambda a: a["seq"]
    )
    # The rest re-armed in S4.2 order, after every row planned before.
    assert [a["dedup_key"] for a in rearmed] == [
        f"authoring:{sid}:2:issue",
        f"authoring:{sid}:1:issue",
        f"authoring:{sid}:3:issue",
        f"authoring:{sid}:2:link",
        f"authoring:{sid}:1:link",
        f"authoring:{sid}:3:link",
        f"authoring:{sid}:merge",
    ]
    assert rearmed[0]["seq"] > max(a["seq"] for a in before.values())
    assert all(a["last_error"] is None for a in rearmed)
    # The failed issue may have reached GitHub: its next claim reconciles.
    assert [a["attempts"] for a in rearmed] == [1, 0, 0, 0, 0, 0, 0]


@requires_db
def test_a_second_confirm_rearms_the_links_of_items_already_filed(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    authoring_filing.confirm(svc, store, session, project, account)
    sid = session.id
    # Every issue and branch was created, then item 2's link failed and
    # skipped the rest: each item has its issue but is not linked yet.
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'done', attempts = 1 "
            "WHERE kind IN ('authoring_issue', 'authoring_branch')"
        )
        conn.execute(
            "UPDATE plane_actions SET state = 'skipped', attempts = 0, "
            "last_error = 'an earlier action of this group failed' "
            "WHERE kind IN ('authoring_link', 'authoring_merge')"
        )
        conn.execute(
            "UPDATE plane_actions SET state = 'failed', attempts = 6, "
            "last_error = 'boom' WHERE dedup_key = %s",
            (f"authoring:{sid}:2:link",),
        )
    before = {a["dedup_key"]: a for a in w.actions()}
    store.record_filing(sid, {i: {"issue": f"acme/app#{i + 1}"} for i in range(4)})
    authoring_filing.confirm(svc, store, store.get(sid), project, account)
    rows = {a["dedup_key"]: a for a in w.actions()}
    assert rows.keys() == before.keys()  # nothing planned twice
    rearmed = sorted(
        (a for a in rows.values() if a["state"] == "pending"), key=lambda a: a["seq"]
    )
    assert [a["dedup_key"] for a in rearmed] == [
        f"authoring:{sid}:2:link",
        f"authoring:{sid}:1:link",
        f"authoring:{sid}:3:link",
        f"authoring:{sid}:merge",
    ]
    assert [a["attempts"] for a in rearmed] == [1, 0, 0, 0]
    done = [k for k, a in rows.items() if a["state"] == "done"]
    assert all(rows[k] == before[k] for k in done)  # a done step never repeats


@requires_db
def test_a_stale_second_confirm_keeps_the_first_confirmer(chat):
    """Two confirmations read the same `proposed` session: the one whose
    transaction commits second must not overwrite the confirmer recorded by
    the first, though its own read still shows none."""
    w, svc, store, project, account = chat
    session = _proposed(chat)
    with w.api.db.transaction() as conn:
        first = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (99173, 'bob') "
            "RETURNING id"
        ).fetchone()["id"]
        # The concurrent first confirm committed meanwhile.
        conn.execute(
            "UPDATE authoring_sessions SET state = 'filing', confirmed_by = %s "
            "WHERE id = %s",
            (first, session.id),
        )
    assert session.confirmed_by is None
    second = authoring_filing.confirm(svc, store, session, project, account)
    assert second.confirmed_by == str(first)
    assert store.get(session.id).confirmed_by == str(first)


@requires_db
def test_an_epics_own_blockers_get_a_link_and_a_backticked_line_is_kept(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][0]["blocked_by"] = [3, "acme/app#7"]
    proposal["items"][0]["body"] += f"\nIntegration branch: `{_BRANCH_LINE[20:]}`\n"
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    planned = _planned(w)
    link = next(p for _, d, p in planned if d.endswith(":0:link"))
    assert link["blocked_by"] == [3, "acme/app#7"]
    epic = next(p for _, d, p in planned if d.endswith(":0:issue"))
    assert epic["blockers"] == [3]
    body = epic["body"]
    assert body.count("Integration branch") == 1 and "Blocked-by: acme/app#7" in body
    # FR-022: S4.2 order whatever the blockers; 3's line is the link's.
    issues = [d for k, d, _ in planned if k == "authoring_issue"]
    assert issues == [f"authoring:{session.id}:{i}:issue" for i in (0, 2, 1, 3)]


@requires_db
def test_a_later_index_blocker_keeps_the_s42_order(chat):
    """FR-022: a P1 story blocked by a P2 story is still planned first (P1
    stories first), with the blocker on its payload for the line its link
    step writes once both issues exist (FR-023)."""
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][1]["blocked_by"] = ["acme/app#100"]
    proposal["items"][2]["blocked_by"] = [1]
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    planned = _planned(w)
    issues = [d for k, d, _ in planned if k == "authoring_issue"]
    assert issues == [f"authoring:{session.id}:{i}:issue" for i in (0, 2, 1, 3)]
    story2 = next(p for _, d, p in planned if d.endswith(":2:issue"))
    assert story2["blockers"] == [1]
    assert "Blocked-by: acme/" not in story2["body"]


@requires_db
def test_a_story_without_a_parent_is_filed_like_a_standalone_item(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][2]["body"] += (
        "\n"
        + """## Human intervention
- Action: Workspace owner accepts the vendor invitation.
- Why automation cannot: Acceptance requires the owner's interactive identity.
- Evidence: Vendor setup instructions require the invited owner to accept.
- Resume when: The vendor reports the workspace membership as active.
"""
    )
    proposal["items"][2]["human"] = True  # no epic branch in acme/control
    proposal["items"].append(_story(4, "acme/control", parent=None, blocked_by=[1]))
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    planned = _planned(w)
    sid = session.id
    issues = [d for k, d, _ in planned if k == "authoring_issue"]
    assert issues == [f"authoring:{sid}:{i}:issue" for i in (0, 2, 1, 3, 4)]
    branches = [d for k, d, _ in planned if k == "authoring_branch"]
    assert branches == []
    story = next(p for _, d, p in planned if d.endswith(":4:issue"))
    assert story["labels"] == ["autop", "P2"]
    assert "Integration branch:" not in story["body"]
    assert f"Spec: acme/control@{SHA}:{PATH}#user-story-2" in story["body"]
    link = next(p for _, d, p in planned if d.endswith(":4:link"))
    assert (link["parent"], link["blocked_by"]) == (None, [1])


@requires_db
def test_a_human_item_is_labelled_and_gets_no_branch(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][2]["body"] += (
        "\n"
        + """## Human intervention
- Action: Workspace owner accepts the vendor invitation.
- Why automation cannot: Acceptance requires the owner's interactive identity.
- Evidence: Vendor setup instructions require the invited owner to accept.
- Resume when: The vendor reports the workspace membership as active.
"""
    )
    proposal["items"][2]["human"] = True
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    planned = _planned(w)
    branches = [d for k, d, _ in planned if k == "authoring_branch"]
    assert branches == []
    human = next(p for k, d, p in planned if d.endswith(":2:issue"))
    assert human["labels"] == ["autop", "P1", "human-task"]
    assert "Integration branch:" not in human["body"]


@requires_db
def test_the_no_spec_fallback_confirms_without_a_spec_or_merge(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat, _no_spec(), spec=None)
    authoring_filing.confirm(svc, store, session, project, account)
    planned = _planned(w)
    assert planned and all(k != "authoring_merge" for k, _, _ in planned)
    assert all("Spec:" not in p.get("body", "") for _, _, p in planned)


_BRANCH_LINE = "Integration branch: epic/042-issue-authoring-chat"


@requires_db
@pytest.mark.parametrize(
    ("item", "line", "match"),
    [
        (1, "Integration branch: epic/999-other", "Integration branch"),
        (1, "> integration branch: epic/999-other", "Integration branch"),
        (1, f"{_BRANCH_LINE}\n{_BRANCH_LINE}", "Integration branch"),
        (3, _BRANCH_LINE, "Integration branch"),  # a standalone item has none
        (1, f"Spec: acme/control@{'c' * 40}:{PATH}#user-story-2", "Spec"),
        (1, "Autop-authoring: other/1", "marker"),
        (1, "blocked by: other/x#1", "Blocked-by"),  # not in blocked_by
        (1, "intro\u2028Integration branch: epic/999-other", "line break"),
    ],
)
def test_confirm_refuses_a_body_line_that_disagrees_with_its_item(
    chat, item, line, match
):
    w, svc, store, project, account = chat
    proposal = _proposal()
    proposal["items"][item]["body"] += f"\n{line}\n"
    session = _proposed(chat, proposal)
    with pytest.raises(Rejected, match=match):
        authoring_filing.confirm(svc, store, session, project, account)
    assert store.get(session.id).state == "proposed" and not w.actions()


@requires_db
def test_a_body_that_already_names_its_lines_keeps_them_once(chat):
    w, svc, store, project, account = chat
    proposal = _proposal()
    pin = f"acme/control@{SHA}:{PATH}#user-story-2"
    proposal["items"][1]["body"] += f"\r\nSpec: {pin}\r\nBlocked-by: acme/app#100\r\n"
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    body = next(p for _, d, p in _planned(w) if d.endswith(":1:issue"))["body"]
    assert body.count("Spec:") == 1 and body.count("Blocked-by:") == 1
    assert body.count("Autop-authoring:") == 1


@requires_db
def test_a_foreign_spec_pin_is_refused_without_reading_it(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat, spec={**SPEC, "repo": "acme/app"})
    with pytest.raises(Rejected, match="spec_repo"):
        authoring_filing.confirm(svc, store, session, project, account)
    assert ("acme/app", SHA, PATH) not in w.api.fake.content_reads


@requires_db
def test_confirm_refuses_a_proposal_the_spec_no_longer_backs(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    w.api.fake.files[("acme/control", SHA, PATH)] = "# Spec without anchors\n"
    with pytest.raises(Rejected, match="anchor_missing"):
        authoring_filing.confirm(svc, store, session, project, account)
    assert store.get(session.id).state == "proposed" and not w.actions()


@requires_db
def test_confirm_and_discard_refuse_other_states(chat):
    w, svc, store, project, account = chat
    session = store.create(project.id, account)
    with pytest.raises(Conflict):
        authoring_filing.confirm(svc, store, session, project, account)
    with pytest.raises(Conflict):
        authoring_filing.discard(svc, store, session, account)
    assert not w.actions()


@requires_db
def test_discard_reopens_marks_the_proposal_and_deletes_the_branch(chat):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    done = authoring_filing.discard(svc, store, session, account)
    assert (done.state, done.spec) == ("open", None)
    assert done.proposal["discarded"] is True
    assert done.proposal["items"] == _proposal()["items"]
    assert [(m.role, m.content) for m in done.messages] == [
        ("plane", "proposal discarded")
    ]
    planned = _planned(w)
    assert [k for k, _, _ in planned] == ["authoring_branch_delete"]
    assert planned[0][2]["repo"] == "acme/control"
    assert planned[0][2]["branch"] == f"authoring/{session.id}"
    assert planned[0][2]["sha"] == SHA
    with pytest.raises(Conflict):
        authoring_filing.confirm(svc, store, done, project, account)


@requires_db
def test_delete_busy_authoring_refused(chat):
    w, svc, store, project, account = chat

    pending_merge = _proposed(chat)
    authoring_filing.confirm(svc, store, pending_merge, project, account)
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE authoring_sessions SET state = 'filed' WHERE id = %s",
            (pending_merge.id,),
        )
        conn.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP + INTERVAL '1 day' "
            "WHERE group_key = %s",
            (f"authoring:{pending_merge.id}",),
        )
    with pytest.raises(Conflict, match="finish or stop"):
        store.delete(project.id, pending_merge.id, account)

    pending_cleanup = _proposed(chat)
    authoring_filing.discard(svc, store, pending_cleanup, account)
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'running', "
            "not_before = CURRENT_TIMESTAMP - INTERVAL '1 day' "
            "WHERE group_key = %s",
            (f"authoring:{pending_cleanup.id}",),
        )
    with pytest.raises(Conflict, match="finish or stop"):
        store.delete(project.id, pending_cleanup.id, account)

    terminal_failure = _proposed(chat)
    authoring_filing.confirm(svc, store, terminal_failure, project, account)
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'failed' WHERE group_key = %s",
            (f"authoring:{terminal_failure.id}",),
        )
    with pytest.raises(Conflict, match="finish or stop"):
        store.delete(project.id, terminal_failure.id, account)
    assert store.get(terminal_failure.id).state == "filing"


@requires_db
@pytest.mark.parametrize("operation", ["confirm", "discard"])
def test_delete_authoring_serializes_with_work(chat, operation):
    w, svc, store, project, account = chat
    session = _proposed(chat)
    error: list[Exception] = []

    def start_work() -> None:
        try:
            if operation == "confirm":
                authoring_filing.confirm(svc, store, session, project, account)
            else:
                authoring_filing.discard(svc, store, session, account)
        except Exception as exc:  # noqa: BLE001 - the exact loser is asserted
            error.append(exc)

    with w.api.db.transaction() as deleting:
        store.delete(project.id, session.id, account, conn=deleting)
        thread = threading.Thread(target=start_work)
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive()
    thread.join(10)

    assert len(error) == 1
    assert isinstance(error[0], (NotFound, Conflict))
    assert not [
        action
        for action in w.actions()
        if action["group_key"] == f"authoring:{session.id}"
    ]
    with pytest.raises(NotFound):
        store.get(session.id)

    winner = _proposed(chat)
    if operation == "confirm":
        authoring_filing.confirm(svc, store, winner, project, account)
    else:
        authoring_filing.discard(svc, store, winner, account)
    with pytest.raises(Conflict, match="finish or stop"):
        store.delete(project.id, winner.id, account)


@requires_db
def test_discard_refuses_a_control_repository_transferred_away(chat):
    """Constitution I: a control repository now in another organisation gets
    no branch deletion; the discard is refused and nothing changes."""
    w, svc, store, project, account = chat
    session = _proposed(chat)
    with w.api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO github_accounts (id, login, type) "
            "VALUES (99830, 'bobco', 'Organization') ON CONFLICT (id) DO NOTHING"
        )
        conn.execute(
            "UPDATE github_repos SET account_id = 99830 WHERE id = %s",
            (int(project.control_repo_id),),
        )
    with pytest.raises(Rejected, match="not the organisation's"):
        authoring_filing.discard(svc, store, session, account)
    kept = store.get(session.id)
    assert (kept.state, kept.spec, kept.messages) == ("proposed", SPEC, ())
    assert not w.actions()


def test_human_proposal_requires_intervention_evidence():
    proposal = _proposal()
    proposal["items"][2]["human"] = True
    assert "items[2]: human_intervention_missing" in _check(proposal)
    proposal["items"][2]["body"] += (
        "\n"
        + """## Human intervention
- Action: Workspace owner accepts the vendor invitation.
- Why automation cannot: Acceptance requires the owner's interactive identity.
- Evidence: Vendor setup instructions require the invited owner to accept.
- Resume when: The vendor reports the workspace membership as active.
"""
    )
    assert _check(proposal) == []


@requires_db
@pytest.mark.parametrize("prefix,suffix", [("", ""), ("> SPEC: ", "`")])
def test_confirm_canonicalizes_an_equivalent_github_spec_url(chat, prefix, suffix):
    w, svc, store, project, account = chat
    proposal = _proposal()
    url = f"https://github.com/acme/control/blob/{SHA}/{PATH}#user-story-1"
    line = f"{prefix}`{url}{suffix}" if prefix else f"Spec: {url}"
    proposal["items"][0]["body"] += f"\n{line}\n"
    session = _proposed(chat, proposal)
    authoring_filing.confirm(svc, store, session, project, account)
    body = next(p["body"] for k, d, p in _planned(w) if d.endswith(":0:issue"))
    assert url not in body
    assert f"acme/control@{SHA}:{PATH}#user-story-1" in body


@requires_db
@pytest.mark.parametrize("change", ["sha", "path", "anchor", "repo", "duplicate"])
def test_confirm_rejects_a_different_or_duplicate_github_pin(chat, change):
    w, svc, store, project, account = chat
    values = {
        "repo": "acme/control",
        "sha": SHA,
        "path": PATH,
        "anchor": "user-story-1",
    }
    if change != "duplicate":
        values[change] += "wrong"
    url = "https://github.com/{repo}/blob/{sha}/{path}#{anchor}".format(**values)
    proposal = _proposal()
    proposal["items"][0]["body"] += f"\nSpec: {url}\n" * (
        2 if change == "duplicate" else 1
    )
    session = _proposed(chat, proposal)
    with pytest.raises(Rejected, match="Spec"):
        authoring_filing.confirm(svc, store, session, project, account)
    assert store.get(session.id).state == "proposed"
    assert not w.actions()
