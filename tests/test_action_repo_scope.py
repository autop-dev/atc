"""Cross-repository action effects with GitHub enforcing minted token scopes.

Only persistence is stubbed here; requests, App token minting and handlers run
against the HTTP fake. The full filing/outbox path also has PostgreSQL coverage.
"""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from atc import (
    actions,
    authoring_actions,
    epic_finding_task,
    human_followup_task,
    orphans,
)
from atc.db import Rejected
from atc.flows import (
    declared_gates,
    epic_routing,
    gatedecl,
    implementation_hold,
    targetmerge,
)
from atc.github import issues, refs, repo_auth
from atc.github.apps import GitHubApps
from atc.github.client import GitHubClient, GitHubError, GitHubRefused
from atc.store import actions as outbox
from tests import harness
from tests.fakegithub import API, PRIVATE_KEYS, WEB, FakeGitHub
from tests.world import ACME, APP, CONTROL, SHA

PARENT_REPO = {
    "id": 8803,
    "full_name": "acme/parent",
    "private": True,
    "node_id": "R_parent",
}


@pytest.fixture
def scoped(monkeypatch):
    fake = FakeGitHub()
    fake.enforce_repository_scope = True
    fake.add_installation(8810, "atc", ACME, [APP, CONTROL])
    gh = GitHubClient(api_url=API, web_url=WEB, transport=fake.transport())
    apps = GitHubApps.from_settings(
        harness.settings(None).apps, gh, private_keys=PRIVATE_KEYS
    )

    def execute(_sql, params):
        repo, account = params
        row = next(
            (r for r in (APP, CONTROL) if r["full_name"].lower() == repo.lower()), None
        )
        return SimpleNamespace(fetchone=lambda: row if account == ACME["id"] else None)

    db = SimpleNamespace(
        transaction=lambda: nullcontext(SimpleNamespace(execute=execute))
    )
    svc = SimpleNamespace(github=gh, apps=apps, database=lambda: db)
    action = outbox.Action(
        id=1,
        workspace_id="workspace",
        project_id="project",
        job_id=None,
        kind="label",
        repo_id=APP["id"],
        number=7,
        payload={},
        attempts=1,
        result={},
        reconcile=False,
    )
    ctx = object.__new__(actions._Context)
    ctx.svc, ctx.action, ctx.repo = svc, action, APP["full_name"]
    ctx.account_id, ctx.control_repo_id = ACME["id"], CONTROL["id"]
    ctx.installation = SimpleNamespace(installation_id=8810)
    ctx.bot = "autop-atc[bot]"
    monkeypatch.setattr(actions, "_Context", lambda *_: ctx)
    monkeypatch.setattr(outbox, "claim_current", lambda *_a, **_k: True)
    finish = Mock()
    monkeypatch.setattr(outbox, "finish", finish)
    for repo, number in (("acme/app", 7), ("acme/control", 1), ("acme/control", 8)):
        fake.issues[repo, number] = {
            "id": 9000 + number,
            "number": number,
            "body": "",
            "state": "open",
            "labels": [],
            "user": {"login": ctx.bot},
        }
    yield SimpleNamespace(fake=fake, ctx=ctx, action=action, finish=finish)
    gh.close()


@pytest.mark.parametrize("declared", [False, True])
def test_merge_execution_keeps_every_token_mint_repository_scoped(
    scoped, monkeypatch, declared
):
    w = scoped
    w.action = w.ctx.action = replace(w.action, kind="merge_consider")
    w.ctx.config = {"automerge": {"target": [{"base": "main"}]}}
    w.fake.add_pull(w.ctx.repo, w.action.number, sha=SHA, draft=True)
    if declared:
        w.fake.files[w.ctx.repo, "main", gatedecl.PATH] = (
            'version = 1\n[[gate]]\nname = "lint"\nrun = "lint"\n'
            '[[gate]]\nname = "coverage"\nrun = "pytest"\n'
            'where = "ci"\nci_check = "coverage"\n'
        )
    # No epic parent or persisted holds; retain the real executor, merge
    # policy, declaration helpers and HTTP requests, including token minting.
    monkeypatch.setattr(epic_routing, "_parents", lambda *_: [])
    for name in (
        "_deploy_gate_pending",
        "_findings_gate_pending",
        "_release_order_pending",
    ):
        monkeypatch.setattr(targetmerge, name, lambda *_: False)
    monkeypatch.setattr(declared_gates, "clear_passed_hold", lambda *_: False)
    monkeypatch.setattr(targetmerge, "_record", Mock())

    assert actions.execute(w.ctx.svc, w.action) == "done"
    decision = w.finish.call_args.kwargs["result"]["decision"]
    assert decision.startswith("wait:") and "draft" in decision
    assert ("declared-check-missing:coverage" in decision) == declared
    assert w.fake.content_reads == [(w.ctx.repo, "main", gatedecl.PATH)]
    assert w.fake.minted == [{"installation_id": 8810, "repository_ids": [APP["id"]]}]
    assert w.fake.writes == []


def test_authoring_links_use_both_relationship_repositories(scoped, monkeypatch):
    w = scoped
    a = replace(
        w.action,
        kind="authoring_link",
        payload={"parent": 0, "blocked_by": ["acme/control#8"]},
    )
    w.action = w.ctx.action = a
    session = SimpleNamespace(filing={"items": {"0": {"issue": "acme/control#1"}}})
    monkeypatch.setitem(
        actions.HANDLERS,
        a.kind,
        lambda ctx, a: {
            "links": authoring_actions._links(ctx, a, session, ctx.repo, 7)
        },
    )
    # Single-repo reads still cannot access a different repository.
    with pytest.raises(GitHubError):
        issues.issue(w.ctx.svc.github, w.ctx.token, "acme/control", 1)
    assert actions.execute(w.ctx.svc, a) == "done"
    assert w.fake.subs["acme/control", 1] == [{"id": 9007}]
    assert w.fake.dependencies["acme/app", 7] == [{"id": 9008}]
    assert {tuple(m["repository_ids"]) for m in w.fake.minted} == {
        (APP["id"],),
        (CONTROL["id"],),
        tuple(sorted((APP["id"], CONTROL["id"]))),
    }
    assert [(w["what"], w["repo"]) for w in w.fake.writes] == [
        ("sub_issue", "acme/control"),
        ("blocked_by", "acme/app"),
    ]


@pytest.mark.parametrize("mutation", [refs.add_sub_issue, issues.add_blocked_by])
@pytest.mark.parametrize("scope", ["acme/app", "acme/control"])
def test_relationship_mutations_require_access_to_both_issues(scoped, mutation, scope):
    w = scoped
    token = w.ctx.token_for_repo(scope)
    with pytest.raises(GitHubError) as exc:
        mutation(w.ctx.svc.github, token, "acme/control", 1, 9007)
    assert exc.value.status == 404
    assert w.fake.writes == []
    assert not w.fake.subs.get(("acme/control", 1))
    assert not w.fake.dependencies.get(("acme/control", 1))


@pytest.mark.parametrize("mutation", [refs.add_sub_issue, issues.add_blocked_by])
def test_relationship_within_one_repository_uses_one_repository_scope(scoped, mutation):
    w = scoped
    token = w.ctx.token_for_repos("acme/control", "ACME/CONTROL")
    mutation(w.ctx.svc.github, token, "acme/control", 1, 9008)
    assert len(w.fake.writes) == 1
    assert w.fake.minted == [
        {"installation_id": 8810, "repository_ids": [CONTROL["id"]]}
    ]


@pytest.mark.parametrize("repo", ["other/private", "acme/unknown"])
@pytest.mark.parametrize("foreign_first", [False, True])
def test_relationship_scope_validates_every_repository_before_minting(
    scoped, repo, foreign_first
):
    repositories = (repo, "acme/app") if foreign_first else ("acme/app", repo)
    with pytest.raises(GitHubRefused):
        scoped.ctx.token_for_repos(*repositories)
    assert scoped.fake.minted == []
    assert scoped.fake.requests == []


def test_epic_finding_links_use_both_repositories(scoped, monkeypatch):
    w = scoped
    task = epic_finding_task
    a = w.ctx.action = replace(
        w.action,
        kind=task.ACTION,
        payload={"epic": "acme/control#1", "fingerprint": "0123456789abcdef"},
        result={"issue": 7, "node_id": "I_7"},
    )
    w.fake.issues["acme/app", 7]["labels"] = [
        {"name": name} for name in ("autop", "bug", "P1")
    ]
    # Use an already-filed issue; only persistence and unrelated board/body
    # steps are stubbed. The handler performs both real relationship requests.
    monkeypatch.setattr(task, "_scope", lambda *_: ("acme/control", 1))
    monkeypatch.setattr(task, "_blocked_line", Mock())
    monkeypatch.setattr(task, "_card", Mock())
    monkeypatch.setattr(outbox, "hold_claim", lambda *_: True)
    monkeypatch.setattr(outbox, "complete", lambda *_: True)
    monkeypatch.setattr(task.epic_findings, "record_filed", Mock())

    assert task.file(w.ctx, a)["issue"] == 7
    assert w.fake.subs["acme/control", 1] == [{"id": 9007}]
    assert w.fake.dependencies["acme/control", 1] == [{"id": 9007}]
    assert {tuple(m["repository_ids"]) for m in w.fake.minted} == {
        (APP["id"],),
        (CONTROL["id"],),
        tuple(sorted((APP["id"], CONTROL["id"]))),
    }
    # A retry reconciles the existing links without another mutation.
    before = list(w.fake.writes)
    assert task.file(w.ctx, a)["issue"] == 7
    assert w.fake.writes == before


@pytest.mark.parametrize("state", ["open", "closed", "unreadable"])
def test_publication_rechecks_private_cross_repo_dependency(scoped, state):
    w = scoped
    w.action.payload.update(hold_issue=7, labels=["autop"])
    w.fake.issues["acme/app", 7]["body"] = "Blocked-by: acme/control#8"
    w.fake.issues["acme/control", 8]["state"] = state
    if state == "unreadable":
        del w.fake.issues["acme/control", 8]
    expected = {"open": "failed", "closed": "done", "unreadable": "pending"}[state]
    assert actions.execute(w.ctx.svc, w.action) == expected
    assert bool(w.fake.writes) == (state == "closed")
    if state == "open":
        assert (
            w.finish.call_args.kwargs["error"]
            == "open implementation dependency acme/control#8"
        )
    if state == "unreadable":
        assert w.finish.call_args.kwargs["error"] == implementation_hold.UNKNOWN
    assert {tuple(m["repository_ids"]) for m in w.fake.minted} == {
        (APP["id"],),
        (CONTROL["id"],),
    }


def test_foreign_dependency_never_mints_or_reads_foreign_repository(scoped):
    w = scoped
    w.action.payload.update(hold_issue=7, labels=["autop"])
    w.fake.issues["acme/app", 7]["body"] = "Blocked-by: other/private#8"
    assert actions.execute(w.ctx.svc, w.action) == "pending"
    assert w.fake.writes == []
    assert w.fake.minted == [{"installation_id": 8810, "repository_ids": [APP["id"]]}]


@pytest.mark.parametrize("repo", ["other/private", "acme/unknown"])
def test_repository_token_resolution_fails_closed(scoped, repo):
    with pytest.raises(GitHubRefused):
        scoped.ctx.token_for_repo(repo)
    assert scoped.fake.minted == []
    assert scoped.fake.requests == []


def test_orphan_search_can_reuse_another_repository_task(scoped, monkeypatch):
    monkeypatch.setattr(
        orphans, "_project_repos", lambda _ctx: ["acme/app", "acme/control"]
    )
    scoped.fake.issues["acme/control", 8].update(
        body="<!-- task -->", labels=[{"name": "human-task"}]
    )
    assert orphans._find_task(scoped.ctx, "<!-- task -->") == {
        "repo": "acme/control",
        "number": 8,
        "id": 9008,
    }


def test_followup_recovery_finds_task_from_epic_repository_context(scoped):
    w = scoped
    w.ctx.action = replace(w.action, repo_id=CONTROL["id"])
    w.ctx.repo = CONTROL["full_name"]
    identity = "a" * 32
    issue = w.fake.issues["acme/app", 7]
    issue["body"] = human_followup_task.marker(identity)

    assert human_followup_task.find(w.ctx, "acme/app", identity) == issue
    assert w.fake.minted == [{"installation_id": 8810, "repository_ids": [APP["id"]]}]
    assert w.fake.writes == []


def _relationship(scoped):
    return repo_auth.relationship_token(
        scoped.ctx.svc, 8810, [APP["id"], CONTROL["id"]]
    )


def test_cross_repository_parent_is_hidden_from_a_single_repository_token(scoped):
    scoped.fake.parents["acme/app", 7] = {
        "number": 1,
        "repository_url": f"{API}/repos/acme/control",
        "body": "Epic",
    }
    with pytest.raises(Rejected, match="native parent exists but cannot be read"):
        epic_routing.root_parent(
            scoped.ctx.svc.github,
            scoped.ctx.token_for_repo,
            "acme/app",
            7,
            {"acme/app", "acme/control"},
        )


def test_epic_ancestry_resolves_a_nested_cross_repository_root(scoped):
    scoped.fake.installations[8810].repos.append(PARENT_REPO)
    scoped.fake.parents["acme/app", 7] = {
        "number": 1,
        "repository_url": f"{API}/repos/acme/parent",
        "body": "Epic",
    }
    scoped.fake.parents["acme/parent", 1] = {
        "number": 8,
        "repository_url": f"{API}/repos/acme/control",
        "body": "Root epic",
    }
    root = epic_routing.root_parent(
        scoped.ctx.svc.github,
        scoped.ctx.token_for_repo,
        "acme/app",
        7,
        {"acme/app", "acme/parent", "acme/control"},
        relations=repo_auth.relationship_token(
            scoped.ctx.svc,
            8810,
            [APP["id"], PARENT_REPO["id"], CONTROL["id"]],
        ),
    )
    assert root["ref"] == "acme/control#8"


def test_relationship_credential_is_project_scoped_read_only_and_parent_only(scoped):
    scoped.fake.parents["acme/app", 7] = {
        "number": 1,
        "repository_url": f"{API}/repos/acme/control",
    }
    relations = _relationship(scoped)
    epic_routing.root_parent(
        scoped.ctx.svc.github,
        scoped.ctx.token_for_repo,
        "acme/app",
        7,
        {"acme/app", "acme/control"},
        relations=relations,
    )
    mint = next(m for m in scoped.fake.minted if m.get("permissions"))
    assert mint == {
        "installation_id": 8810,
        "repository_ids": sorted([APP["id"], CONTROL["id"]]),
        "permissions": {"issues": "read"},
    }
    used = [
        (path, bearer)
        for _, path, bearer in scoped.fake.request_bearers
        if bearer == relations
    ]
    assert used and all(path.endswith("/parent") for path, _ in used)


def test_expected_base_without_repository_tokens_reuses_caller_token(
    scoped, monkeypatch
):
    branch = "epic/cross-repo"
    scoped.fake.parents["acme/app", 7] = {
        "number": 1,
        "repository_url": f"{API}/repos/acme/control",
        "body": f"Integration branch: {branch}",
    }
    token = (
        scoped.ctx.svc.apps["atc"]
        .installation_token(8810, repository_ids=[APP["id"], CONTROL["id"]])
        .token
    )
    scoped.fake.minted.clear()
    project = SimpleNamespace(
        workspace_id="workspace",
        id="project",
        account_id=ACME["id"],
        repo_ids=(APP["id"],),
        control_repo_id=CONTROL["id"],
    )
    monkeypatch.setattr(
        "atc.store.WorkspaceStore",
        lambda *_: SimpleNamespace(project=lambda _project_id: project),
    )
    monkeypatch.setattr(
        epic_routing,
        "project_repos",
        lambda *_: {"acme/app", "acme/control"},
    )
    ctx = SimpleNamespace(svc=scoped.ctx.svc, project=project, token=token)
    pr = {
        "number": 21,
        "body": "Closes #7",
        "headRefOid": SHA,
        "headRefName": "feat/issue-7",
    }

    assert epic_routing.expected_base(ctx, "acme/app", pr) == branch
    assert scoped.fake.minted == []
    parent_reads = [
        bearer
        for _, path, bearer in scoped.fake.request_bearers
        if path.endswith("/parent")
    ]
    assert parent_reads and set(parent_reads) == {token}


def test_hidden_parent_in_a_project_repository_is_refused(scoped):
    issue = {"parent_issue_url": f"{API}/repos/acme/control/issues/1"}
    with pytest.raises(Rejected, match="native parent exists but cannot be read"):
        epic_routing.root_parent(
            scoped.ctx.svc.github,
            scoped.ctx.token_for_repo,
            "acme/app",
            7,
            {"acme/app", "acme/control"},
            relations=_relationship(scoped),
            issue=issue,
        )


def test_hidden_parent_outside_the_project_is_refused(scoped):
    issue = {"parent_issue_url": f"{API}/repos/other/private/issues/1"}
    with pytest.raises(Rejected, match="parent repository outside project"):
        epic_routing.root_parent(
            scoped.ctx.svc.github,
            scoped.ctx.token_for_repo,
            "acme/app",
            7,
            {"acme/app", "acme/control"},
            relations=_relationship(scoped),
            issue=issue,
        )


def test_hidden_second_hop_does_not_shorten_the_chain(scoped):
    scoped.fake.parents["acme/app", 7] = {
        "number": 1,
        "repository_url": f"{API}/repos/acme/control",
        "parent_issue_url": f"{API}/repos/acme/control/issues/8",
    }
    with pytest.raises(Rejected, match="native parent exists but cannot be read"):
        epic_routing.root_parent(
            scoped.ctx.svc.github,
            scoped.ctx.token_for_repo,
            "acme/app",
            7,
            {"acme/app", "acme/control"},
            relations=_relationship(scoped),
        )


def test_issue_without_parent_reference_has_no_parent(scoped):
    assert (
        epic_routing.root_parent(
            scoped.ctx.svc.github,
            scoped.ctx.token_for_repo,
            "acme/app",
            7,
            {"acme/app", "acme/control"},
            relations=_relationship(scoped),
            issue={},
        )
        is None
    )


def test_malformed_parent_reference_is_refused(scoped):
    with pytest.raises(Rejected, match="native parent exists but cannot be read"):
        epic_routing.root_parent(
            scoped.ctx.svc.github,
            scoped.ctx.token_for_repo,
            "acme/app",
            7,
            {"acme/app", "acme/control"},
            relations=_relationship(scoped),
            issue={"parent_issue_url": "not a GitHub issue URL"},
        )


@pytest.mark.parametrize(
    "kind",
    ["authoring_branch", "setup_labels", "status", "audit_file", "rerun_failed_ci"],
)
@pytest.mark.parametrize("segment", ["..", "%2e", "%2E%2e"])
def test_execution_refuses_unsafe_requests_without_retry(
    scoped, monkeypatch, kind, segment
):
    w = scoped
    w.action = w.ctx.action = replace(w.action, kind=kind)

    def unsafe(ctx, _action):
        return ctx.svc.github.request(
            "GET",
            f"/repos/acme/app/{segment}/secret",
            bearer="unused",
            what="GET unsafe action fixture",
        )

    monkeypatch.setitem(actions.HANDLERS, kind, unsafe)
    assert actions.execute(w.ctx.svc, w.action) == "failed"
    assert w.fake.requests == []
    assert w.fake.minted == []
    assert w.finish.call_args.args[2] == "failed"
    assert (
        w.finish.call_args.kwargs["error"]
        == "GitHub request refused for GET unsafe action fixture"
    )
    assert "retry_in" not in w.finish.call_args.kwargs
    assert w.finish.call_args.kwargs["isolated"] == (kind == "audit_file")
    assert bool(w.finish.call_args.kwargs["then"]) == (kind == "rerun_failed_ci")
