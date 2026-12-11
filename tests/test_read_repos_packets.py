from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from atc import projectconfig, protocol
from atc.db import Rejected
from atc.flows import (
    arbitration,
    audit,
    authoring,
    epic,
    implement,
    issue_mention,
    pr_jobs,
    read_repos,
    review,
)
from atc.github.client import GitHubError
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.test_sweep import issue
from tests.world import APP, World

pytestmark = requires_db

LIB = {
    "id": 8803,
    "full_name": "acme/lib",
    "private": True,
    "default_branch": "trunk",
}
CONFIG = {
    "agents": {
        "flows": {
            "pr_review": {"runtime": "claude"},
            "pre_review": {"runtime": "codex", "model": "gpt-5.6-terra"},
        }
    },
    "read_repos": {"acme/app": ["acme/lib"]},
}


def _context(api):
    world = World(api, CONFIG, extra_repos=(LIB,))
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    config = projectconfig.for_project(project)
    installation = implement._atc_installation(
        api.app.state.services, project.account_id
    )
    token = api.app.state.services.apps["atc"].installation_token(installation).token
    return world, project, config, token


def test_epic_branch_is_frozen_when_present_and_defaulted_when_absent(api):
    world, project, config, token = _context(api)
    svc = api.app.state.services
    world.api.fake.branches.add(("acme/lib", "epic/x"))
    assert read_repos.for_packet(svc, project, config, "acme/app", "epic/x", token) == [
        {"repo": "acme/lib", "id": LIB["id"], "ref": "epic/x"}
    ]
    world.api.fake.branches.discard(("acme/lib", "epic/x"))
    expected = [{"repo": "acme/lib", "id": LIB["id"], "ref": "trunk"}]
    assert (
        read_repos.for_packet(svc, project, config, "acme/app", "epic/x", token)
        == expected
    )
    assert (
        read_repos.for_packet(svc, project, config, "acme/app", "main", token)
        == expected
    )


def test_branch_lookup_error_fails_closed_and_removed_target_is_filtered(api):
    world, project, config, token = _context(api)
    svc = api.app.state.services
    api.fake.down = True
    with pytest.raises(GitHubError):
        read_repos.for_packet(svc, project, config, "acme/app", "epic/x", token)
    api.fake.down = False
    response = world.who.patch(
        world.who.ws(f"/projects/{world.project}"), json={"repo_ids": [APP["id"]]}
    )
    assert response.status_code == 200, response.text
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    assert read_repos.for_packet(svc, project, config, "acme/app", "main", token) == []


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, text="not json"), httpx.Response(200, json={})],
)
def test_unreadable_epic_branch_lookup_fails_closed(api, monkeypatch, response):
    _world, project, config, token = _context(api)
    svc = api.app.state.services
    monkeypatch.setattr(svc.github, "request", lambda *_args, **_kwargs: response)

    with pytest.raises(Rejected, match="branch lookup unavailable"):
        read_repos.for_packet(svc, project, config, "acme/app", "epic/x", token)


def test_apply_is_absent_when_empty_and_combines_protocol_gates():
    packet = {"min_protocol": protocol.EPIC_DIRECT}
    read_repos.apply(packet, [])
    assert packet == {"min_protocol": protocol.EPIC_DIRECT}
    entries = [{"repo": "acme/lib", "id": LIB["id"], "ref": "trunk"}]
    read_repos.apply(packet, entries)
    assert packet["read_repos"] == entries
    assert packet["min_protocol"] == protocol.READ_REPOS


def test_every_declared_agent_builder_carries_the_frozen_read_set(api):
    _world, project, _config, _token = _context(api)
    fake = api.fake
    svc = api.app.state.services
    fake.issues[("acme/app", 7)] = issue(7, body="Implement it")
    fake.issue_comment_by_id[("acme/app", 70)] = {
        "id": 70,
        "body": "@autop-coder implement it",
        "user": {"login": "alice", "type": "User"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
    }
    fake.add_pull("acme/app", 12, sha="a" * 40, draft=True)
    fake.issue_comment_by_id[("acme/app", 120)] = {
        "id": 120,
        "body": "Please fix this",
        "user": {"login": "alice", "type": "User"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    fake.default_conclusion = "FAILURE"
    fake.issues[("acme/app", 50)] = issue(50, "epic", body="Integration branch: epic/x")
    fake.branches.add(("acme/app", "epic/x"))

    jobs = [
        implement.build_job(svc, project, APP["id"], 7, "P1"),
        issue_mention._build_job(svc, project, APP["id"], 7, 70, priority="P1"),
        pr_jobs.build_ci_fix_job(svc, project, APP["id"], 12),
        pr_jobs.build_conflict_fix_job(svc, project, APP["id"], 12),
        pr_jobs.build_address_review_job(
            svc,
            project,
            APP["id"],
            12,
            comment_id=120,
            source="human",
        ),
        review.build_pr_review_job(svc, project, APP["id"], 12),
        review.build_pre_review_job(svc, project, APP["id"], 12),
        epic.build_epic_finalize_job(svc, project, APP["id"], 50, branch="epic/x"),
    ]
    for job in jobs:
        assert job.packet["read_repos"][0]["repo"] == "acme/lib"
        expected = (
            protocol.PRE_REVIEW_BUILTIN
            if job.kind == "pre_review"
            else protocol.READ_REPOS
        )
        assert job.packet["min_protocol"] == expected


def test_packet_matches_mixed_case_config_source(api):
    config = {
        "read_repos": {"AcMe/ApP": ["aCmE/LiB"]},
    }
    world = World(api, config, extra_repos=(LIB,))
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.issues[("acme/app", 7)] = issue(7, body="Implement it")

    job = implement.build_job(api.app.state.services, project, APP["id"], 7, "P1")

    assert job.packet["read_repos"] == [
        {"repo": "acme/lib", "id": LIB["id"], "ref": "trunk"}
    ]
    assert job.packet["min_protocol"] == protocol.READ_REPOS


def test_excluded_builders_omit_read_repos_and_keep_protocol_gates(api, monkeypatch):
    world, project, config, _token = _context(api)
    svc = api.app.state.services
    assert config.read_repos_for("acme/app") == ["acme/lib"]

    audit_job = audit.build_job(svc, project, trigger="person")

    head = "b" * 40
    api.fake.add_pull("acme/app", 12, sha=head, labels=())
    monkeypatch.setattr(
        arbitration, "_decline", lambda *_args, **_kwargs: ("Because.", "reply")
    )
    arbitration_job = arbitration.build_job(
        svc,
        project,
        APP["id"],
        12,
        head_sha=head,
        stage="pre_review",
        findings="- [BLOCKING] app.py:1: missing guard",
    )

    session = SimpleNamespace(
        id="session",
        workspace_id=world.workspace_id,
        project_id=project.id,
        model=None,
        messages=(),
        runner_id=None,
        provider_session=None,
        branch="authoring/session",
        proposal=None,
        state="open",
    )
    authoring_job = authoring.build_turn_job(svc, session, project, person_seq=1)

    for job, expected_protocol in (
        (audit_job, audit.MIN_PROTOCOL),
        (arbitration_job, protocol.REVIEW_ARBITRATION),
        (authoring_job, authoring.MIN_PROTOCOL),
    ):
        assert "read_repos" not in job.packet
        assert job.packet["min_protocol"] == expected_protocol
