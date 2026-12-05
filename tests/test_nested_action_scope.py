# ruff: noqa: F811
"""FR-004: execute nested action paths with enforced private repository scopes."""

import datetime as dt
import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from atc import actions
from atc.flows import (
    audit,
    comment_coordinator,
    comment_guard,
    comment_intake,
    comment_pr,
    comment_recovery,
    credential_recovery,
    declared_gates,
    followups,
    implement,
    review_wait,
    setup_actions,
    targetmerge,
)
from atc.github import repo_auth
from atc.github.client import GitHubRefused
from atc.store import intake
from tests.fakegithub import API, SCAFFOLD_FILES, SCAFFOLD_REF
from tests.test_action_repo_scope import scoped  # noqa: F401
from tests.world import ACME, APP, CONTROL, REVIEW_ON, SHA

FEATURE = "specs/001-scoped"
INPUT = "private specification input\n"


@pytest.fixture
def nested(scoped, monkeypatch):
    w = scoped
    workspace_id = "1977845e-e341-4f7f-898e-8c32d221ccca"
    project_id = "551e0d65-de14-436a-bcd0-9bd8fae6e111"
    w.action = w.ctx.action = replace(
        w.action, workspace_id=workspace_id, project_id=project_id
    )
    w.project = SimpleNamespace(
        id=project_id,
        workspace_id=workspace_id,
        account_id=ACME["id"],
        org_login="acme",
        repo_ids=(APP["id"],),
        control_repo_id=CONTROL["id"],
        status="active",
        config=REVIEW_ON,
        slug="p",
    )
    w.jobs = []
    w.rows = {}

    def execute(sql, params=()):
        row, rows = None, []
        if "FROM github_repos" in sql:
            if "JOIN app_installations" in sql:
                inst, name = params
                row = next(
                    (
                        r
                        for r in (APP, CONTROL)
                        if r["full_name"].lower() == name.lower() and inst == 8810
                    ),
                    None,
                )
            elif "id = ANY" in sql:
                rows = [{**r, "default_branch": "main"} for r in (APP, CONTROL)]
            elif "lower(full_name)" in sql:
                name, account = params
                row = next(
                    (
                        r
                        for r in (APP, CONTROL)
                        if r["full_name"] == name and account == ACME["id"]
                    ),
                    None,
                )
            else:
                row = next((r for r in (APP, CONTROL) if r["id"] == params[0]), None)
        elif "SELECT job_id FROM review_posts" in sql:
            row = {"job_id": "withheld"}
        elif sql in w.rows:
            row = w.rows[sql]
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows)

    db = SimpleNamespace(
        transaction=lambda: nullcontext(SimpleNamespace(execute=execute))
    )
    w.ctx.svc.database = lambda: db
    monkeypatch.setattr(
        intake,
        "live_installation",
        lambda *_: SimpleNamespace(installation_id=8810, status="active"),
    )
    monkeypatch.setattr(
        intake,
        "covering_installation",
        lambda _c, app, _r: 8810 if app == "atc" else 8811,
    )
    for app, inst in (("coder", 8811), ("reviewer", 8812)):
        w.fake.add_installation(inst, app, ACME, [APP, CONTROL])
    monkeypatch.setattr(actions.WorkspaceStore, "project", lambda *_: w.project)
    monkeypatch.setattr(credential_recovery, "pending", lambda *_: None)
    monkeypatch.setattr(implement, "recovery_state", lambda *_: {})

    def create(_conn, _svc, _project, job, **_kwargs):
        w.jobs.append(job)
        return job

    monkeypatch.setattr(followups, "create_in", create)
    w.fake.issues["acme/app", 7]["body"] = (
        f"Spec: acme/control@{SHA}:{FEATURE}/spec.md#user-story-1"
    )
    for name, text in {
        "spec.md": "### User Story 1 - Scoped\nFR-004: private repository access.\n",
        "plan.md": "Plan",
        "tasks.md": "Tasks",
        "inputs/input.txt": INPUT,
        "inputs.json": json.dumps(
            {
                "version": 1,
                "files": [
                    {
                        "path": "inputs/input.txt",
                        "sha256": hashlib.sha256(INPUT.encode()).hexdigest(),
                    }
                ],
            }
        ),
    }.items():
        w.fake.files["acme/control", SHA, f"{FEATURE}/{name}"] = text
    w.fake.files["acme/control", SHA, implement.CONSTITUTION_PATH] = "Constitution"
    w.fake.add_pull("acme/app", 12, sha=SHA, body="Closes #7", ref="feat/issue-7")

    # Assert each call, including calls served from the App's token cache.
    def strict_mint(mint):
        def scoped_mint(installation_id, **kwargs):
            ids = tuple(kwargs.get("repository_ids") or ())
            if kwargs.get("permissions") == {"issues": "read"}:
                assert ids == tuple(sorted((APP["id"], CONTROL["id"])))
            else:
                assert len(ids) == 1
            return mint(installation_id, **kwargs)

        return scoped_mint

    for app in w.ctx.svc.apps.names():
        client = w.ctx.svc.apps[app]
        monkeypatch.setattr(
            client, "installation_token", strict_mint(client.installation_token)
        )
    w.headers = []
    w.ctx.svc.github._http.event_hooks["request"] = [
        lambda request: w.headers.append(
            (request.url.path, request.headers.get("authorization"))
        )
    ]
    return w


def _scopes(w, *ids):
    assert w.fake.minted
    scopes = {tuple(m.get("repository_ids") or ()) for m in w.fake.minted}
    singles = {(i,) for i in ids}
    assert singles.issubset(scopes)
    assert scopes - singles <= {tuple(sorted((APP["id"], CONTROL["id"])))}


def _run(w, kind, payload, number=12):
    w.action = w.ctx.action = replace(
        w.action, kind=kind, payload=payload, number=number
    )
    return actions.execute(w.ctx.svc, w.action)


@pytest.mark.parametrize("clear_wait", [False, True])
@pytest.mark.parametrize("kind", ["implement", "pr_review"])
def test_enqueue_builds_with_private_spec_and_inputs(
    nested, monkeypatch, clear_wait, kind
):
    w = nested
    # The historic name must resolve to the authorized control repository id.
    w.fake.repo_moved["acme/old-control"] = CONTROL["id"]
    w.fake.issues["acme/app", 7]["body"] = w.fake.issues["acme/app", 7]["body"].replace(
        "acme/control@", "acme/old-control@"
    )
    payload = {
        "kind": kind,
        "repo_id": APP["id"],
        "number": 7 if kind == "implement" else 12,
    }
    if clear_wait:
        payload.update(
            clear_review_wait=True, review_wait_dependency=1, review_wait_generation=2
        )
        for name in ("matches_now", "matches_in", "clear_if_matches_in"):
            monkeypatch.setattr(review_wait, name, lambda *_: True)
    assert _run(w, "enqueue", payload) == "done"
    (job,) = w.jobs
    assert job.kind == kind and job.packet["spec"]["files"]["inputs/input.txt"] == INPUT
    _scopes(w, APP["id"], CONTROL["id"])


@pytest.mark.parametrize("kind", ["merge_consider", "epic_automerge"])
def test_merge_resumes_withheld_review_with_scoped_builder(nested, monkeypatch, kind):
    w = nested
    w.ctx.config = {"automerge": {"target": [{"base": "main"}], "epic": {}}}
    w.fake.pulls["acme/app", 12]["labels"] = [{"name": "autop"}]
    w.fake.timelines["acme/app", 12] = [
        {
            "event": "unlabeled",
            "label": {"name": "needs-human"},
            "actor": {"login": "alice"},
        }
    ]
    w.fake.permissions["acme/app", "alice"] = "write"
    for name in (
        "_deploy_gate_pending",
        "_findings_gate_pending",
        "_release_order_pending",
    ):
        monkeypatch.setattr(targetmerge, name, lambda *_: False)
    monkeypatch.setattr(declared_gates, "clear_passed_hold", lambda *_: False)
    monkeypatch.setattr(targetmerge, "_record", Mock())
    assert _run(w, kind, {}) == "done"
    (job,) = w.jobs
    assert job.kind == "pr_review" and job.packet["forced"]
    assert job.packet["spec"]["files"]["inputs/input.txt"] == INPUT
    _scopes(w, APP["id"], CONTROL["id"])


def test_setup_execution_reads_public_scaffold_without_tenant_credentials(
    nested, monkeypatch
):
    w = nested
    monkeypatch.setattr(setup_actions, "SETUP_SCAFFOLD_REF", SCAFFOLD_REF)
    monkeypatch.setattr(setup_actions, "_record", Mock())
    w.fake.branch_heads["acme/app", "main"] = SHA
    assert (
        _run(
            w,
            "setup_pr",
            {
                "repo_id": APP["id"],
                "session_id": "scope",
                "bootstrap": True,
                "files": [],
                "pr": {"title": "Bootstrap", "body": "Scaffold"},
            },
        )
        == "done"
    )
    assert w.finish.call_args.kwargs["result"]["pr"].startswith("acme/app#")
    public = [
        (path, auth)
        for path, auth in w.headers
        if path.startswith("/repos/autop-dev/skills/")
    ]
    assert len(public) == len(SCAFFOLD_FILES) + 2  # manifest, tree, copied files
    assert all(auth is None for _, auth in public)
    _scopes(w, APP["id"])


def test_followup_bundle_reads_epic_spec_and_release_repositories(nested):
    w = nested
    w.fake.issues["acme/control", 1]["body"] = w.fake.issues["acme/app", 7]["body"]
    w.fake.add_pull("acme/app", 20, sha=SHA, ref="epic/scoped", body="Release app")
    w.fake.add_pull(
        "acme/control", 21, sha=SHA, ref="epic/scoped", body="Release control"
    )
    assert (
        _run(
            w,
            "enqueue",
            {
                "kind": "epic_human_followups",
                "epic_repo": "acme/control",
                "number": 1,
                "branch": "epic/scoped",
                "releases": [
                    {"repo": "acme/app", "pr": 20, "base": "main"},
                    {"repo": "acme/control", "pr": 21, "base": "main"},
                ],
            },
        )
        == "done"
    )
    (job,) = w.jobs
    assert len(job.packet["bundle"]["releases"]) == 2
    assert job.packet["bundle"]["spec"]
    _scopes(w, APP["id"], CONTROL["id"])


def test_audit_enqueue_uses_control_repository_credential(nested, monkeypatch):
    w = nested
    monkeypatch.setattr(audit, "_refuse_earlier", lambda *_: None)
    monkeypatch.setattr(
        audit,
        "_owned_repos",
        lambda *_: {r["id"]: {**r, "default_branch": "main"} for r in (APP, CONTROL)},
    )
    monkeypatch.setattr(audit, "ready_runner", lambda *_: SimpleNamespace(id="runner"))
    w.fake.files["acme/control", "main", "profile/app.md"] = "---\nrelease: main\n---\n"
    assert _run(w, "enqueue", {"kind": "project_audit", "trigger": "manual"}) == "done"
    (job,) = w.jobs
    assert job.packet["profiles"] == {"app": "release: main"}
    _scopes(w, CONTROL["id"])


@pytest.mark.parametrize("repo", ["other/private", "acme/unknown"])
def test_nested_repository_resolution_refuses_unknown_or_foreign(nested, repo):
    with pytest.raises(GitHubRefused):
        repo_auth.token_for_repo(nested.ctx.svc, 8810, repo)
    assert nested.fake.minted == []


def _comment_request(w, monkeypatch):
    body, stamp = "@autop code", dt.datetime(2026, 11, 13, 12, tzinfo=dt.UTC)
    request = {
        "id": "5d1a31e7-4961-4fe8-ad97-bdf34b5c0b88",
        "project_id": w.project.id,
        "repo_id": APP["id"],
        "revision": 1,
        "state": "ready",
        "template": "code",
        "source_surface": "issue_comment",
        "source_id": 801,
        "source_author": "bob",
        "source_digest": hashlib.sha256(body.encode()).hexdigest(),
        "source_updated_at": stamp,
        "source_permalink": f"{API}/comment/801",
        "number": 12,
        "target_kind": "pr",
        "target_head": SHA,
        "steps": [
            {
                "ordinal": 0,
                "action": "code",
                "condition": None,
                "state": "pending",
                "job_id": None,
                "target_number": 12,
                "target_head": SHA,
            }
        ],
    }
    w.fake.issue_comment_by_id["acme/app", 801] = {
        "id": 801,
        "body": body,
        "updated_at": stamp.isoformat(),
        "user": {"login": "bob", "type": "User"},
        "issue_url": f"{API}/repos/acme/app/issues/12",
    }
    w.fake.permissions["acme/app", "bob"] = "write"
    # A private dependency and parent require a second repository credential.
    w.fake.pulls["acme/app", 12]["body"] += "\nBlocked-by: acme/control#8"
    w.fake.issues["acme/control", 8]["state"] = "closed"
    w.fake.parents["acme/app", 12] = {
        "number": 1,
        "repository_url": f"{API}/repos/acme/control",
        "body": "Parent",
        "labels": [],
    }
    monkeypatch.setattr(comment_guard, "_project_policy", lambda *_: None)
    store = SimpleNamespace(
        get=lambda *_: request,
        transition=lambda *_a, **_k: request,
        db=w.ctx.svc.database(),
    )
    for module in (comment_recovery, comment_coordinator, comment_intake, comment_pr):
        monkeypatch.setattr(module, "CommentRequestStore", lambda *_: store)
    return request


def test_request_linked_publication_revalidates_with_scoped_credentials(
    nested, monkeypatch
):
    w = nested
    request = _comment_request(w, monkeypatch)
    assert (
        _run(
            w,
            "comment",
            {"body": "Published", "request_id": request["id"], "request_revision": 1},
        )
        == "done"
    )
    assert w.fake.comments["acme/app", 12][-1]["body"].startswith("Published")
    _scopes(w, APP["id"], CONTROL["id"])


def test_comment_advance_validates_reconstructs_and_dispatches_scoped_job(
    nested, monkeypatch
):
    w = nested
    request = _comment_request(w, monkeypatch)
    # Only persistence is stubbed: keep validation, live invocation reconstruction,
    # coordinator dispatch, the real repair builder and every HTTP operation.
    monkeypatch.setattr(
        comment_coordinator,
        "_apply",
        lambda *_: (SimpleNamespace(dispatch=0, state="running"), 1),
    )
    monkeypatch.setattr(comment_pr, "_bound_request", lambda *_: request)
    monkeypatch.setattr(comment_recovery, "_next", lambda *_: None)
    # link_job records the durable link in production.
    original = comment_pr.CommentRequestStore
    store = original()
    store.link_job = lambda *_: None
    assert (
        _run(w, "comment_advance", {"request_id": request["id"], "revision": 1})
        == "done"
    )
    (job,) = w.jobs
    assert job.kind == "address_review"
    assert job.packet["spec"]["files"]["inputs/input.txt"] == INPUT
    assert w.finish.call_args.kwargs["result"]["state"] == "running"
    _scopes(w, APP["id"], CONTROL["id"])


def test_implement_reads_cross_repo_ancestry_and_sibling_branch(nested):
    w = nested
    w.project.config = {**REVIEW_ON, "read_repos": {"acme/app": ["acme/control"]}}
    w.fake.parents["acme/app", 7] = {
        "number": 1,
        "repository_url": f"{API}/repos/acme/control",
        "body": "Integration branch: epic/scoped",
        "labels": [],
    }
    for repo in ("acme/app", "acme/control"):
        w.fake.branch_heads[repo, "epic/scoped"] = SHA
    assert (
        _run(w, "enqueue", {"kind": "implement", "repo_id": APP["id"], "number": 7})
        == "done"
    )
    (job,) = w.jobs
    assert job.packet["base"] == "epic/scoped"
    assert job.packet["epic"] == "acme/control#1"
    assert job.packet["read_repos"] == [
        {"repo": "acme/control", "id": CONTROL["id"], "ref": "epic/scoped"}
    ]
    assert ("GET", "/repos/acme/control/issues/1/parent") in w.fake.requests
    _scopes(w, APP["id"], CONTROL["id"])
