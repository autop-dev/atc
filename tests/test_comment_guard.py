"""Current authority and source fencing for unified comments (spec 074 US3)."""

from __future__ import annotations

import concurrent.futures
import dataclasses

import httpx
import pytest

from atc.flows import (
    comment_guard,
    comment_intake,
    credential_recovery,
    human_followup_gate,
    implementation_hold,
)
from atc.flows.outcomes import MAX_HUMAN_REVIEW_ATTEMPTS
from atc.github import pulls
from atc.github.client import GitHubError
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.world import APP, MOVED, REVIEW_ON, SHA, World

pytestmark = requires_db

STAMP = "2026-11-13T12:00:00Z"


@pytest.fixture
def guarded(api):
    world = World(api, REVIEW_ON)
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    return world, project


def _invocation(api, *, number=7, source_id=501, pr=False, body="@autop code"):
    target = {"number": number, "state": "open", "labels": [{"name": "P1"}]}
    if pr:
        target["pull_request"] = {}
    comment = {
        "id": source_id,
        "body": body,
        "html_url": f"https://github.test/acme/app/issues/{number}#issuecomment-{source_id}",
        "created_at": STAMP,
        "updated_at": STAMP,
        "user": {"login": "bob", "type": "User"},
    }
    invocation = comment_intake.normalize(
        "issue_comment",
        "created",
        {"issue": target, "comment": comment},
    )
    assert invocation is not None
    api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
        **comment,
        "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
    }
    return invocation


def _validate(api, project, invocation, **kwargs):
    return comment_guard.validate(
        api.app.state.services,
        project,
        APP["id"],
        invocation.source_identity,
        **kwargs,
    )


def _authorized(result):
    return bool(result.permitted_actions) and result.reason is None


def test_comment_current_authority(guarded, api):
    """S3.1/FR-005: capabilities come from live target policy, never input."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    invocation = _invocation(api)

    result = _validate(api, project, invocation, template="code")

    assert _authorized(result)
    assert result.permitted_actions == ("code", "explain")
    assert result.source.target_kind == "issue"
    assert (result.source.number, result.target_head) == (7, None)
    attached = comment_intake.attach_validation(invocation, result)
    assert attached.validation is result

    # An unknown/model-invented template cannot add an authority bit.
    invented = _validate(api, project, invocation, template="merge_and_deploy")
    assert not _authorized(invented)
    assert invented.permitted_actions == ()
    assert invented.reason == "unsupported_request"
    wrong_target = _validate(api, project, invocation, template="review_fix_review")
    assert not _authorized(wrong_target)
    assert wrong_target.reason == "unsupported_request"
    with pytest.raises(ValueError, match="different comment source"):
        comment_intake.attach_validation(
            dataclasses.replace(invocation, source_id=999), result
        )


def test_parent_hold_in_another_repository_refuses_the_comment_request(guarded, api):
    _world, project = guarded
    fake = api.fake
    fake.enforce_repository_scope = True
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    parent = {
        "number": 40,
        "state": "open",
        "body": "Integration branch: epic/x",
        "labels": [{"name": "human-task"}],
        "repository_url": "https://api.github.test/repos/acme/control",
    }
    fake.issues[("acme/control", 40)] = parent
    fake.parents[("acme/app", 7)] = parent
    result = _validate(api, project, _invocation(api), template="code")
    assert result.reason == "policy_hold"


def test_hidden_parent_refuses_the_comment_request_as_unverified(guarded, api):
    _world, project = guarded
    fake = api.fake
    fake.enforce_repository_scope = True
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    fake.parents[("acme/app", 7)] = {
        "number": 40,
        "repository_url": "https://api.github.test/repos/other/private",
    }
    result = _validate(api, project, _invocation(api), template="code")
    assert result.reason == "source_unavailable"


def test_pull_request_target_skips_native_parent_read(guarded, api):
    _world, project = guarded
    api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    invocation = _invocation(api, number=12, source_id=604, pr=True)

    result = _validate(api, project, invocation, template="review")

    assert _authorized(result)
    assert (result.review_target, result.target_head) == (12, SHA)
    assert ("GET", "/repos/acme/app/issues/12/parent") not in api.fake.requests


def test_non_source_404_is_policy_unavailable(guarded, api, monkeypatch):
    _world, project = guarded
    api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    invocation = _invocation(api, number=12, source_id=605, pr=True)

    def missing_pull(*_args, **_kwargs):
        raise GitHubError(404, "pull unavailable")

    monkeypatch.setattr(pulls, "pull", missing_pull)

    result = _validate(api, project, invocation, template="review")

    assert (_authorized(result), result.superseded, result.reason) == (
        False,
        False,
        "policy_unavailable",
    )


def test_deleted_source_is_superseded(guarded, api):
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "labels": [],
    }
    invocation = _invocation(api, source_id=606)
    del api.fake.issue_comment_by_id[(APP["full_name"], 606)]

    result = _validate(api, project, invocation, template="code")

    assert (_authorized(result), result.superseded, result.reason) == (
        False,
        True,
        "source_unavailable",
    )


@pytest.mark.parametrize("pr", [False, True])
@pytest.mark.parametrize("status", [403, 404, 503])
def test_unreadable_dependencies_are_policy_unavailable(
    guarded, api, monkeypatch, pr, status
):
    _world, project = guarded
    if pr:
        api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    else:
        api.fake.issues[(APP["full_name"], 12)] = {
            "number": 12,
            "state": "open",
            "labels": [],
        }
    invocation = _invocation(api, number=12, pr=pr)
    monkeypatch.setattr(
        api.fake, "_dependencies", lambda *_args: httpx.Response(status)
    )

    result = _validate(api, project, invocation, template="code")

    assert (result.permitted_actions, result.superseded, result.reason) == (
        (),
        False,
        "policy_unavailable",
    )
    assert (
        "GET",
        "/repos/acme/app/issues/12/dependencies/blocked_by",
    ) in api.fake.requests


def test_comment_policy_refusal(guarded, api, monkeypatch):
    """S3.2/FR-005/FR-007: every uncertain or held decision fails closed."""
    world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    invocation = _invocation(api)

    api.fake.permissions[(APP["full_name"], "bob")] = "none"
    revoked = _validate(api, project, invocation, template="code")
    assert (_authorized(revoked), revoked.reason) == (False, "access_denied")

    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    api.fake.issues[(APP["full_name"], 7)]["labels"] = [{"name": "needs-human"}]
    held = _validate(api, project, invocation, template="code")
    assert (_authorized(held), held.reason) == (False, "policy_hold")

    api.fake.issues[(APP["full_name"], 7)]["labels"] = [{"name": "P1"}]
    live = api.fake.issue_comment_by_id[(APP["full_name"], 501)]
    live["issue_url"] = "https://api.github.test/repos/acme/app/issues/99"
    foreign = _validate(api, project, invocation, template="code")
    assert not _authorized(foreign)
    assert foreign.permitted_actions == ()

    live["issue_url"] = "https://api.github.test/repos/acme/app/issues/7"
    monkeypatch.setattr(
        implementation_hold,
        "check",
        lambda *_args, **_kwargs: implementation_hold.UNKNOWN,
    )
    unreadable = _validate(api, project, invocation, template="code")
    assert (_authorized(unreadable), unreadable.reason) == (False, "policy_unavailable")

    # Concurrent revocations remain read-only and never expose tenant internals.
    api.fake.permissions[(APP["full_name"], "bob")] = "none"
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        raced = list(
            pool.map(
                lambda _n: _validate(api, project, invocation, template="code"),
                range(4),
            )
        )
    assert all(not _authorized(result) for result in raced)
    rendered = repr([dataclasses.asdict(result) for result in raced])
    assert world.workspace_id not in rendered
    assert str(world.project) not in rendered
    assert "runtime" not in rendered
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
        assert (
            conn.execute("SELECT count(*) AS n FROM plane_actions").fetchone()["n"] == 0
        )
    assert api.fake.writes == []


def test_pr_code_refuses_exhausted_repair_cap(guarded, api):
    """S3.2/FR-007: unified PR coding cannot bypass the repair cap."""
    world, project = guarded
    api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    invocation = _invocation(api, number=12, source_id=602, pr=True)
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
            "VALUES (%s, %s, 'review-human:acme/app#12', %s)",
            (world.workspace_id, world.project, MAX_HUMAN_REVIEW_ATTEMPTS),
        )

    refused = _validate(api, project, invocation, template="code")

    assert (_authorized(refused), refused.reason) == (False, "policy_refused")


def test_mention_review_offer_uses_configured_reviewer_rounds(api):
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "limits": {"reviewer_rounds": 3},
        },
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    reviews = [
        {
            "user": {"login": "autop-reviewer[bot]"},
            "state": "CHANGES_REQUESTED",
            "body": body,
            "submitted_at": f"2026-01-0{day}T00:00:00Z",
        }
        for day, body in ((1, "x"), (2, "y"))
    ]
    api.fake.reviews[(APP["full_name"], 12)] = reviews
    direct = _invocation(api, number=12, source_id=612, pr=True, body="@autop review")

    offered = _validate(api, project, direct)
    assert "review" in offered.permitted_actions
    reviews.append(
        {
            "user": {"login": "autop-reviewer[bot]"},
            "state": "CHANGES_REQUESTED",
            "body": "z",
            "submitted_at": "2026-01-03T00:00:00Z",
        }
    )
    capped = _validate(api, project, direct)
    assert "review" not in capped.permitted_actions

    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    pull["closes"] = [7]
    linked = _invocation(api, source_id=613, body="@autop review")
    refused = _validate(api, project, linked, template="review")
    assert (_authorized(refused), refused.reason) == (False, "policy_refused")


@pytest.mark.parametrize("hold", ["human_followup", "credential_recovery"])
def test_linked_review_refuses_target_record_holds(guarded, api, monkeypatch, hold):
    """S3.2/FR-007: a linked PR's durable holds gate review authority."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    pull["closes"] = [7]
    invocation = _invocation(api, body="@autop review")
    monkeypatch.setattr(
        human_followup_gate,
        "holds",
        lambda _conn, _ws, _project, ref: (
            hold == "human_followup" and ref == "acme/app#12"
        ),
    )
    monkeypatch.setattr(
        credential_recovery,
        "pending",
        lambda _conn, _ws, _project, _repo, number: (
            {"sha": SHA} if hold == "credential_recovery" and number == 12 else {}
        ),
    )

    refused = _validate(api, project, invocation, template="review")

    assert (_authorized(refused), refused.reason) == (False, "policy_refused")
    assert refused.review_target is None


def test_linked_review_revalidates_target_head(guarded, api):
    """S3.3/FR-008: issue review intent is bound to its linked PR head."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    pull["closes"] = [7]
    invocation = _invocation(api, body="@autop review")

    current = _validate(api, project, invocation, template="review", expected_head=SHA)
    assert _authorized(current)
    assert (current.review_target, current.target_head) == (12, SHA)

    pull["head"]["sha"] = MOVED
    moved = _validate(api, project, invocation, template="review", expected_head=SHA)
    assert (_authorized(moved), moved.superseded, moved.reason) == (
        False,
        True,
        "target_head_changed",
    )


def test_linked_review_revalidates_target_identity_at_same_head(guarded, api):
    """S3.3/FR-005: linked review revalidation keeps the selected PR."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    original = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    original["closes"] = [7]
    invocation = _invocation(api, body="@autop review")
    selected = _validate(api, project, invocation, template="review")
    assert (selected.review_target, selected.target_head) == (12, SHA)

    original["closes"] = []
    replacement = api.fake.add_pull(APP["full_name"], 13, sha=SHA)
    replacement["closes"] = [7]
    switched = _validate(
        api,
        project,
        invocation,
        template="review",
        expected_head=selected.target_head,
        expected_review_target=selected.review_target,
    )

    assert (_authorized(switched), switched.superseded, switched.reason) == (
        False,
        True,
        "target_changed",
    )


def test_linked_review_supersedes_removed_binding(guarded, api):
    """S3.3/FR-008: a removed selected link invalidates every capability."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    pull["closes"] = [7]
    invocation = _invocation(api, body="@autop review")
    selected = _validate(api, project, invocation, template="review")

    pull["closes"] = []
    removed = _validate(
        api,
        project,
        invocation,
        expected_head=selected.target_head,
        expected_review_target=selected.review_target,
    )

    assert removed.permitted_actions == ()
    assert (removed.superseded, removed.reason) == (True, "target_changed")


def test_linked_review_refuses_unreadable_binding(guarded, api):
    """S3.3/FR-008: an unreadable selected link fails closed without superseding."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    pull["closes"] = [7]
    invocation = _invocation(api, body="@autop review")
    selected = _validate(api, project, invocation, template="review")

    api.fake.partial_link_reads = 1
    unreadable = _validate(
        api,
        project,
        invocation,
        expected_head=selected.target_head,
        expected_review_target=selected.review_target,
    )

    assert unreadable.permitted_actions == ()
    assert (unreadable.superseded, unreadable.reason) == (
        False,
        "policy_unavailable",
    )


@pytest.mark.parametrize("read", ["unavailable", "incomplete"])
def test_initial_validation_refuses_unreadable_native_links(
    guarded, api, monkeypatch, read
):
    """S3.2/FR-005: unreadable link policy refuses initial authority."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    invocation = _invocation(api)
    if read == "unavailable":
        monkeypatch.setattr(pulls, "native_links", lambda *_args: None)
    else:
        api.fake.partial_link_reads = 1

    refused = _validate(api, project, invocation, template="code")

    assert (_authorized(refused), refused.reason) == (False, "policy_unavailable")
    assert refused.permitted_actions == ()


def test_initial_validation_refuses_linked_pull_without_state(
    guarded, api, monkeypatch
):
    """S3.2/FR-005: an incomplete linked-PR row grants no capability."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    invocation = _invocation(api)
    monkeypatch.setattr(
        pulls,
        "native_links",
        lambda *_args: (
            "I_7",
            [{"repo": APP["full_name"], "number": 12}],
            True,
        ),
    )

    refused = _validate(api, project, invocation, template="code")

    assert (_authorized(refused), refused.reason) == (False, "policy_unavailable")
    assert refused.permitted_actions == ()


def test_initial_validation_refuses_fresh_linked_pull_without_state(
    guarded, api, monkeypatch
):
    """S3.2/FR-005: an incomplete fresh linked-PR read grants no capability."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    pull["closes"] = [7]
    fresh_pull = {**pull}
    fresh_pull.pop("state")
    invocation = _invocation(api)
    monkeypatch.setattr(
        pulls,
        "pull",
        lambda *_args: fresh_pull,
    )

    refused = _validate(api, project, invocation, template="code")

    assert (_authorized(refused), refused.reason) == (False, "policy_unavailable")
    assert refused.permitted_actions == ()


def test_linked_review_refuses_freshly_closed_target(guarded, api, monkeypatch):
    """S3.2/FR-005: the current linked PR response must still be eligible."""
    _world, project = guarded
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [{"name": "P1"}],
    }
    api.fake.add_pull(APP["full_name"], 12, sha=SHA, state="closed")
    invocation = _invocation(api, body="@autop review")
    monkeypatch.setattr(
        pulls,
        "native_links",
        lambda *_args: (
            "I_7",
            [{"repo": APP["full_name"], "number": 12, "state": "OPEN"}],
            True,
        ),
    )

    refused = _validate(
        api,
        project,
        invocation,
        template="review",
        expected_head=SHA,
        expected_review_target=12,
    )

    assert (_authorized(refused), refused.superseded, refused.reason) == (
        False,
        True,
        "target_changed",
    )
    assert refused.review_target is None


def test_direct_pr_refuses_freshly_closed_target(guarded, api, monkeypatch):
    """S3.2/FR-005: direct PR authority requires the fresh pull to be open."""
    _world, project = guarded
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    invocation = _invocation(api, number=12, source_id=603, pr=True)
    monkeypatch.setattr(
        pulls,
        "pull",
        lambda *_args: {**pull, "state": "closed"},
    )

    refused = _validate(api, project, invocation, template="review")

    assert (_authorized(refused), refused.superseded, refused.reason) == (
        False,
        True,
        "target_changed",
    )
    assert refused.permitted_actions == ()


def test_pr_without_readable_head_is_refused(guarded, api):
    """S3.2/FR-005: no PR capability is granted without a usable head."""
    _world, project = guarded
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    pull["head"].pop("sha")
    invocation = _invocation(api, number=12, source_id=603, pr=True)

    refused = _validate(api, project, invocation, template="review")

    assert (_authorized(refused), refused.reason) == (False, "policy_unavailable")
    assert refused.target_head is None


def test_comment_source_revision(guarded, api):
    """S3.3/FR-008: edits, deletion and moved heads supersede stale intent."""
    _world, project = guarded
    api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    invocation = _invocation(api, number=12, source_id=601, pr=True)

    current = _validate(
        api,
        project,
        invocation,
        template="code",
        expected_head=SHA,
    )
    assert _authorized(current) and current.target_head == SHA

    source = api.fake.issue_comment_by_id[(APP["full_name"], 601)]
    source["body"] = "@autop code with edited intent"
    edited = _validate(api, project, invocation, template="code", expected_head=SHA)
    assert (_authorized(edited), edited.superseded, edited.reason) == (
        False,
        True,
        "source_changed",
    )

    source["body"] = "@autop code"
    del api.fake.issue_comment_by_id[(APP["full_name"], 601)]
    deleted = _validate(api, project, invocation, template="code", expected_head=SHA)
    assert not _authorized(deleted) and deleted.superseded

    api.fake.issue_comment_by_id[(APP["full_name"], 601)] = source
    api.fake.add_pull(APP["full_name"], 12, sha=MOVED)
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        moved = list(
            pool.map(
                lambda _n: _validate(
                    api,
                    project,
                    invocation,
                    template="code",
                    expected_head=SHA,
                ),
                range(4),
            )
        )
    assert all(
        not _authorized(result)
        and result.superseded
        and result.reason == "target_head_changed"
        for result in moved
    )
    assert api.fake.writes == []
