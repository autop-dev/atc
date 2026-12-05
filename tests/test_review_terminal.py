"""The head-scoped PR-review terminal tuple also stops the reviewer bot's
feedback rounds (core c6248f2, #430): at webhook intake and at the job gate a
trusted-reviewer `address_review` on the unchanged (or unreadable) head is
suppressed; a new head re-arms; a human's PR comment or review clears the
tuple but never the operator-owned `needs-human` hold."""

from __future__ import annotations

import json

import pytest

from atc.api import runner_v1
from atc.flows import review_context as rc
from atc.github import pulls
from tests.conftest import requires_db
from tests.world import APP, SHA, World

pytestmark = requires_db

MOVED = "e" * 40
BASE = "0" * 40
OLD_MERGE_BASE = "b" * 40
NEW_MERGE_BASE = "c" * 40
REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
TERMINAL = "prreview-terminal:acme/app#12"
BLOCKING = "- BLOCKING: fix the bug"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def world(api):
    # The conventional branch binds issue #7; parent confirmation reads it.
    api.fake.issues[("acme/app", 7)] = {"number": 7, "state": "open", "body": ""}
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7")
    api.fake.reviews[("acme/app", 12)] = [
        {
            "id": 77,
            "body": BLOCKING,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    ]
    return World(api)


def _terminal(api, world, head=SHA, **extra):
    evidence = {"head": head, **extra}
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence) "
        "VALUES (%s, %s, %s, 0, %s)",
        (world.workspace_id, world.project, TERMINAL, json.dumps(evidence)),
    )


def _row(api, key: str) -> bool:
    with api.db.transaction() as conn:
        found = conn.execute(
            "SELECT 1 FROM retry_state WHERE state_key = %s", (key,)
        ).fetchone()
    return found is not None


def _tuple(api) -> bool:
    return _row(api, TERMINAL)


def _terminal_evidence(api) -> dict:
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT evidence FROM retry_state WHERE state_key = %s", (TERMINAL,)
        ).fetchone()
    return dict(row["evidence"]) if row else {}


def _jobs(api, kind="address_review"):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT state, note, packet FROM jobs WHERE kind = %s ORDER BY created_at",
            (kind,),
        ).fetchall()
    return [dict(r) for r in rows]


def _send(api, event, payload, sender=None):
    body = {
        "repository": REPO,
        "sender": sender or {"login": "bob", "type": "User"},
        **payload,
    }
    r = api.webhook("atc", event, body)
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


def _pr(sha=SHA, labels=("autop",), base="main"):
    return {
        "number": 12,
        "state": "open",
        "draft": False,
        "labels": [{"name": n} for n in labels],
        "head": {"sha": sha, "ref": "feat/issue-7", "repo": {"full_name": "acme/app"}},
        "base": {"ref": base},
    }


def _bot_review(sha=SHA):
    return {
        "action": "submitted",
        "review": {
            "id": 77,
            "state": "changes_requested",
            "body": BLOCKING,
            "user": {"login": "autop-reviewer[bot]", "type": "Bot"},
        },
        "pull_request": _pr(sha),
    }


# ── intake ───────────────────────────────────────────────────────────────────


def test_bot_feedback_on_the_terminal_head_is_suppressed_at_intake(world, api):
    _terminal(api, world)
    _send(api, "pull_request_review", _bot_review())
    assert _jobs(api) == []
    assert _tuple(api)


def test_a_new_head_re_arms_bot_feedback(world, api):
    _terminal(api, world)
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    _send(api, "pull_request_review", _bot_review(MOVED))
    (job,) = _jobs(api)
    assert job["state"] == "queued" and job["packet"]["source"] == "bot"
    assert not _tuple(api)


def test_an_unreadable_head_cannot_re_arm(world, api):
    _terminal(api, world)
    del api.fake.pulls[("acme/app", 12)]
    _send(api, "pull_request_review", _bot_review(MOVED))
    assert _jobs(api) == []
    assert _tuple(api)


def test_a_human_comment_clears_the_tuple_but_keeps_needs_human(world, api):
    _terminal(api, world)
    labels = [{"name": "autop"}, {"name": "needs-human"}]
    api.fake.pulls[("acme/app", 12)]["labels"] = labels
    comment = {
        "action": "created",
        "issue": {
            "number": 12,
            "pull_request": {},
            "labels": labels,
            "state": "open",
        },
        "comment": {
            "id": 90,
            "body": "looked at it, the loop is fine to resume",
            "user": {"login": "bob", "type": "User"},
            "author_association": "MEMBER",
        },
    }
    _send(api, "issue_comment", comment)
    assert not _tuple(api)
    assert _jobs(api) == []  # the needs-human hold still stops the round
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]
    assert not any(w["what"] == "unlabel" for w in world.writes())


def test_an_app_without_a_bot_suffix_neither_clears_nor_triggers(world, api):
    _terminal(api, world)
    comment = {
        "action": "created",
        "issue": {"number": 12, "pull_request": {}, "labels": [], "state": "open"},
        "comment": {
            "id": 91,
            "body": "automated note",
            "user": {"login": "some-app", "type": "Bot"},
            "author_association": "NONE",
        },
    }
    _send(api, "issue_comment", comment)
    assert _tuple(api) and _jobs(api) == []


# ── the gate ─────────────────────────────────────────────────────────────────


def test_the_gate_suppresses_a_bot_round_on_the_terminal_head(world, api):
    _terminal(api, world)
    stopped = world.create("address_review", pr=12, review_id=77)
    assert (stopped["state"], stopped["note"]) == (
        "skipped",
        "needs-human on unchanged review head",
    )
    # The feedback is consumed: a replay of the same review never runs it.
    assert _row(api, "review-consumed:acme/app#12:77")
    assert world.runner.claim().json()["job"] is None


def test_the_gate_re_arms_on_a_moved_head(world, api):
    _terminal(api, world, head=MOVED)
    created = world.create("address_review", pr=12, review_id=77)
    assert created["state"] == "queued"
    assert not _tuple(api)


def test_the_gate_leaves_human_rounds_alone(world, api):
    _terminal(api, world)
    api.fake.reviews[("acme/app", 12)] = [
        {
            "id": 70,
            "body": "please rename",
            "state": "CHANGES_REQUESTED",
            "user": {"login": "bob"},
        }
    ]
    assert world.create("address_review", pr=12, review_id=70)["state"] == "queued"


# ── effective-diff re-arm ─────────────────────────────────────────────────────


def _set_merge_base(api, merge_base: str, *, base_sha: str = BASE) -> None:
    api.fake.pulls[("acme/app", 12)]["base"]["sha"] = base_sha
    api.fake.compares[("acme/app", base_sha, SHA)] = {
        "merge_base_commit": {"sha": merge_base}
    }


def test_new_merge_base_rearms_once(world, api):
    _set_merge_base(api, OLD_MERGE_BASE)
    api.fake.reviews[("acme/app", 12)].append(
        {
            "id": 78,
            "body": BLOCKING,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    )

    _send(api, "pull_request", {"action": "opened", "pull_request": _pr()})
    assert _terminal_evidence(api) == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": OLD_MERGE_BASE,
    }

    _set_merge_base(api, NEW_MERGE_BASE)
    event = {"action": "reopened", "pull_request": _pr()}
    _send(api, "pull_request", event)
    assert [job["state"] for job in _jobs(api, "pr_review")] == [
        "needs_human",
        "queued",
    ]
    assert not _tuple(api)
    assert {"name": "needs-human"} not in api.fake.pulls[("acme/app", 12)]["labels"]

    api.fake.reviews[("acme/app", 12)].append(
        {
            "id": 79,
            "body": BLOCKING,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    )
    _send(api, "pull_request", event)
    assert _terminal_evidence(api) == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": NEW_MERGE_BASE,
    }
    assert [job["state"] for job in _jobs(api, "pr_review")] == [
        "needs_human",
        "queued",
        "needs_human",
    ]

    _send(api, "pull_request", event)
    assert len(_jobs(api, "pr_review")) == 3


@pytest.mark.parametrize("changed_basis", ["merge_base", "base_ref"])
def test_rearm_survives_changed_files_failure(world, api, monkeypatch, changed_basis):
    """FR-011: a refused build must not spend the changed diff's one review."""
    _set_merge_base(api, OLD_MERGE_BASE)
    api.fake.reviews[("acme/app", 12)].append(
        {
            "id": 78,
            "body": BLOCKING,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    )
    _send(api, "pull_request", {"action": "opened", "pull_request": _pr()})
    original = _terminal_evidence(api)
    assert original == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": OLD_MERGE_BASE,
    }

    base_ref = "main"
    if changed_basis == "merge_base":
        _set_merge_base(api, NEW_MERGE_BASE)
    else:
        base_ref = "epic/082-review-dependency-wait"
        api.fake.pulls[("acme/app", 12)]["base"]["ref"] = base_ref
    event = {"action": "reopened", "pull_request": _pr(base=base_ref)}
    if changed_basis == "base_ref":
        event.update(action="edited", changes={"base": {"ref": {"from": "main"}}})
    with monkeypatch.context() as patch:
        patch.setattr(pulls, "changed_files", lambda *a, **k: None)
        _send(api, "pull_request", event)

    assert _terminal_evidence(api) == original
    assert [job["state"] for job in _jobs(api, "pr_review")] == ["needs_human"]

    _send(api, "pull_request", event)
    stopped, queued = _jobs(api, "pr_review")
    assert (stopped["state"], queued["state"]) == ("needs_human", "queued")
    assert queued["packet"]["files"] == ["app.py"]
    assert queued["packet"]["forced"] is False
    assert not _tuple(api)

    event = {"action": "reopened", "pull_request": _pr(base=base_ref)}
    _send(api, "pull_request", event)
    assert _terminal_evidence(api) == {
        **original,
        changed_basis: NEW_MERGE_BASE if changed_basis == "merge_base" else base_ref,
    }
    _send(api, "pull_request", event)
    assert [job["state"] for job in _jobs(api, "pr_review")] == [
        "needs_human",
        "queued",
        "needs_human",
    ]


@pytest.mark.parametrize("base", ["epic/082-review-dependency-wait", "sync/dependency"])
def test_edited_base_rearms_only_after_epic_base_guard(world, api, base):
    expected = "epic/082-review-dependency-wait"
    _terminal(api, world, base_ref="main", merge_base=OLD_MERGE_BASE)
    _set_merge_base(api, OLD_MERGE_BASE)
    api.fake.parents[("acme/app", 7)] = {
        "number": 50,
        "body": f"Integration branch: {expected}",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.com/repos/acme/control",
    }
    api.fake.add_pull("acme/app", 81, sha="d" * 40, ref="sync/dependency")
    pull = api.fake.pulls[("acme/app", 12)]
    pull["body"] = "Closes #7"
    pull["base"]["ref"] = base
    pull["labels"].append({"name": "needs-human"})
    event = {
        "action": "edited",
        "changes": {"base": {"ref": {"from": "main"}}},
        "pull_request": pull,
    }

    _send(api, "pull_request", event)

    if base != expected:
        assert _jobs(api, "pr_review") == []
        assert _tuple(api)
        assert _row(api, "prreview-wait:acme/app#12")
        return

    (job,) = _jobs(api, "pr_review")
    assert job["state"] == "queued"
    assert job["packet"]["forced"] is False
    assert not _tuple(api)
    assert {"name": "needs-human"} not in pull["labels"]

    _send(api, "pull_request", event)
    assert len(_jobs(api, "pr_review")) == 1


def test_new_merge_base_preserves_an_independent_hold(world, api, monkeypatch):
    monkeypatch.setattr(rc, "HOLD_LABELS", ("needs-human", "human-task"))
    _terminal(api, world, base_ref="main", merge_base=OLD_MERGE_BASE)
    _set_merge_base(api, NEW_MERGE_BASE)
    labels = ("autop", "needs-human", "human-task")
    api.fake.pulls[("acme/app", 12)]["labels"] = [{"name": label} for label in labels]

    _send(
        api,
        "pull_request",
        {"action": "reopened", "pull_request": _pr(labels=labels)},
    )

    assert _jobs(api, "pr_review") == []
    assert {"name": "needs-human"} not in api.fake.pulls[("acme/app", 12)]["labels"]
    assert {"name": "human-task"} in api.fake.pulls[("acme/app", 12)]["labels"]


def test_refusal_compare_recovery_establishes_basis_without_rearming(world, api):
    _set_merge_base(api, OLD_MERGE_BASE)
    del api.fake.compares[("acme/app", BASE, SHA)]
    api.fake.reviews[("acme/app", 12)].append(
        {
            "id": 78,
            "body": BLOCKING,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    )
    event = {"action": "opened", "pull_request": _pr()}

    _send(api, "pull_request", event)
    assert _terminal_evidence(api) == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": None,
    }

    _set_merge_base(api, OLD_MERGE_BASE)
    _send(api, "pull_request", event)

    assert [job["state"] for job in _jobs(api, "pr_review")] == ["needs_human"]
    assert _terminal_evidence(api) == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": OLD_MERGE_BASE,
    }

    _send(api, "pull_request", event)
    assert [job["state"] for job in _jobs(api, "pr_review")] == ["needs_human"]


@pytest.mark.parametrize("failed_read", ["pull", "compare"])
def test_failed_basis_read_preserves_terminal_hold(world, api, failed_read):
    _terminal(api, world, base_ref="main", merge_base=OLD_MERGE_BASE)
    _set_merge_base(api, OLD_MERGE_BASE)
    if failed_read == "pull":
        del api.fake.pulls[("acme/app", 12)]
    else:
        del api.fake.compares[("acme/app", BASE, SHA)]

    _send(api, "pull_request", {"action": "opened", "pull_request": _pr()})

    assert _jobs(api, "pr_review") == []
    assert _terminal_evidence(api) == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": OLD_MERGE_BASE,
    }


@pytest.mark.parametrize(
    "missing_field",
    ["base", "base_ref", "base_sha", "merge_base", "merge_base_sha"],
)
def test_missing_basis_field_preserves_terminal_hold(world, api, missing_field):
    _terminal(api, world, base_ref="main", merge_base=OLD_MERGE_BASE)
    _set_merge_base(api, OLD_MERGE_BASE)
    pull = api.fake.pulls[("acme/app", 12)]
    if missing_field == "base":
        pull.pop("base")
    elif missing_field == "base_ref":
        pull["base"].pop("ref")
    elif missing_field == "base_sha":
        pull["base"].pop("sha")
    elif missing_field == "merge_base":
        api.fake.compares[("acme/app", BASE, SHA)] = {"status": "ahead"}
    else:
        api.fake.compares[("acme/app", BASE, SHA)] = {
            "merge_base_commit": {"message": "missing sha"}
        }

    _send(api, "pull_request", {"action": "opened", "pull_request": _pr()})

    assert _jobs(api, "pr_review") == []
    assert _terminal_evidence(api) == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": OLD_MERGE_BASE,
    }


def test_new_base_ref_rearms(world, api):
    _terminal(api, world, base_ref="main", merge_base=NEW_MERGE_BASE)
    pull = api.fake.pulls[("acme/app", 12)]
    pull["base"].update({"ref": "epic/082-review-dependency-wait", "sha": BASE})
    _set_merge_base(api, NEW_MERGE_BASE)

    _send(
        api,
        "pull_request",
        {
            "action": "opened",
            "pull_request": _pr(base="epic/082-review-dependency-wait"),
        },
    )
    (queued,) = _jobs(api, "pr_review")
    assert queued["state"] == "queued"
    assert not _tuple(api)


def test_real_loop_stops_at_cap_with_todays_comment(world, api):
    _set_merge_base(api, NEW_MERGE_BASE)
    api.fake.reviews[("acme/app", 12)].append(
        {
            "id": 78,
            "body": BLOCKING,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    )

    _send(api, "pull_request", {"action": "opened", "pull_request": _pr()})

    (stopped,) = _jobs(api, "pr_review")
    assert (stopped["state"], stopped["note"]) == (
        "needs_human",
        "review rounds exhausted — needs a human",
    )
    comment = api.fake.comments[("acme/app", 12)][-1]["body"]
    assert "PR-review round policy: the observed count is 2 of 2." in comment
    assert "request a deliberate re-review" in comment
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]
    status = world.statuses()[-1]
    assert (status["context"], status["state"], status["description"]) == (
        "Autop / review",
        "failure",
        "review rounds exhausted — needs a human",
    )
    assert _terminal_evidence(api) == {
        "head": SHA,
        "base_ref": "main",
        "merge_base": NEW_MERGE_BASE,
    }


def test_head_only_record_behaves_as_before(world, api):
    _terminal(api, world)
    _send(api, "pull_request", {"action": "opened", "pull_request": _pr()})
    assert _jobs(api, "pr_review") == []
    assert _terminal_evidence(api) == {"head": SHA}

    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    _send(
        api,
        "pull_request",
        {"action": "reopened", "pull_request": _pr(sha=MOVED)},
    )
    (queued,) = _jobs(api, "pr_review")
    assert queued["state"] == "queued"
    assert not _tuple(api)
