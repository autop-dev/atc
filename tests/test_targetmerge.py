"""Base-ref declaration reads and hand-off in the target merge pass."""

import pytest

from atc.flows import ci_rerun, declared_gates, gatedecl, targetmerge
from atc.github import issues, pulls
from atc.github.client import GitHubError, GitHubUnavailable
from atc.store import counters
from tests.conftest import requires_db
from tests.test_epic_routing import BRANCH, family, merge_context  # noqa: F401
from tests.test_targetmerge_orphans import approve, ctx, rollup  # noqa: F401
from tests.world import APP, SHA

pytestmark = requires_db
PR = 21
REPO = "acme/app"
DECLARATION = """\
version = 1
[[gate]]
name = "lint"
run = "ruff check ."
[[gate]]
name = "functions"
run = "pytest tests/functions"
where = "ci"
ci_check = "Functions tests"
"""


@pytest.mark.parametrize("answer", [GitHubError(503, "detail"), {}])
def test_detail_none_on_failed_or_malformed_answer(monkeypatch, answer):
    def detail_graph(*_args):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(pulls, "detail_graph", detail_graph)
    assert targetmerge.detail(object(), "token", REPO, PR) is None


def test_detail_marks_failed_timeline(monkeypatch):
    monkeypatch.setattr(
        pulls,
        "detail_graph",
        lambda *_args: {
            "repository": {
                "defaultBranchRef": {"name": "main"},
                "pullRequest": {},
            }
        },
    )
    monkeypatch.setattr(pulls, "changed_files", lambda *_args: [])

    def failed_timeline(*_args):
        raise GitHubError(503, "timeline")

    monkeypatch.setattr(issues, "timeline", failed_timeline)
    detail = targetmerge.detail(object(), "token", REPO, PR)
    assert detail["requestedReviewers"] == []
    assert detail["unsupportedHistoricalReviewRequest"] is True
    assert detail["needsHumanRemovedBy"] == ""


def _ready(family_fixture, context):
    world = family_fixture[0]
    rollup(world)
    approve(context, world)
    return world


def _consider(context):
    return targetmerge.consider(context, APP["id"], REPO, PR)


def _declared_actions(world):
    return [
        action
        for action in world.actions()
        if action["dedup_key"].startswith("declared-gate:")
    ]


def _grant_actions_read(world) -> None:
    world.api.fake.installations[8810].permissions["actions"] = "read"
    world.api.db.execute(
        "UPDATE app_installations SET permissions = "
        "permissions || '{\"actions\": \"read\"}'::jsonb WHERE app = 'atc'"
    )


def _expire_grace(world, head: str = SHA) -> None:
    world.api.db.execute(
        "UPDATE retry_state SET cooldown_until = CURRENT_TIMESTAMP - "
        "INTERVAL '1 second' WHERE workspace_id = %s AND scope = %s "
        "AND state_key = %s AND evidence->>'head' = %s",
        (
            world.workspace_id,
            str(world.project),
            declared_gates.state_key(REPO, PR),
            head,
        ),
    )


def test_declaration_read_at_base_not_head(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.files[(REPO, "feat/x", gatedecl.PATH)] = "version = 1\n"

    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    assert [read for read in fake.content_reads if read[2] == gatedecl.PATH] == [
        (REPO, "main", gatedecl.PATH)
    ]
    assert not [write for write in fake.writes if write["what"] == "merge"]


def test_epic_child_merges_without_its_bases_declared_ci_checks(
    family,  # noqa: F811
    merge_context,  # noqa: F811
):
    # C56: an epic branch inherits main's declaration but runs no CI, so its
    # children must not wait on a declared check that never runs there.
    fake = family[0].api.fake
    fake.files[(REPO, BRANCH, gatedecl.PATH)] = DECLARATION
    pull = fake.add_pull(REPO, PR, sha=SHA, ref="feat/issue-7", base=BRANCH)
    pull.update(body="Closes #7", merge_state="CLEAN")

    assert _consider(merge_context) == "merged"
    assert not [read for read in fake.content_reads if read[2] == gatedecl.PATH]
    assert _declared_actions(family[0]) == []


def test_native_automerge_waits_for_declared_check(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    ctx.config = {
        "automerge": {"target": [{"base": "main", "arm_github_automerge": True}]}
    }
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION

    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    assert not [
        write for write in fake.writes if write["what"] in {"merge", "auto_merge"}
    ]


@pytest.mark.parametrize(
    ("rollup", "result"),
    [
        (None, "wait:declared-check-missing:Functions tests"),
        (
            [
                {
                    "__typename": "CheckRun",
                    "name": "Functions tests",
                    "status": "IN_PROGRESS",
                    "conclusion": None,
                }
            ],
            "wait:checks-pending:Functions tests",
        ),
    ],
    ids=("missing", "pending"),
)
def test_receiver_policy_disarms_previous_native_automerge_for_declared_gate(
    family,  # noqa: F811
    ctx,  # noqa: F811
    rollup,
    result,
):
    world = _ready(family, ctx)
    fake = world.api.fake
    pull = fake.pulls[(REPO, PR)]
    pull["autoMergeRequest"] = {"enabledAt": "before-policy-change"}
    ctx.config = {
        "automerge": {"target": [{"base": "main", "arm_github_automerge": False}]}
    }
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    if rollup is not None:
        fake.rollups[(REPO, PR)] = rollup

    assert _consider(ctx) == result
    assert pull.get("autoMergeRequest") is None
    assert [write["what"] for write in fake.writes] == ["disable_auto_merge"]


def test_receiver_policy_disarms_after_declared_check_passes_before_head_changes(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    pull = fake.pulls[(REPO, PR)]
    pull["autoMergeRequest"] = {"enabledAt": "before-policy-change"}
    pull["merge_state"] = "BLOCKED"
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [
        {
            "__typename": "CheckRun",
            "name": "Functions tests",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]

    assert _consider(ctx) == "wait:merge-state-not-safe:blocked"
    assert pull.get("autoMergeRequest") is None

    moved = "b" * 40
    pull["head"]["sha"] = moved
    pull["merge_state"] = "CLEAN"
    fake.reviews[(REPO, PR)][0]["commit_id"] = moved
    fake.rollups[(REPO, PR)] = [
        {
            "__typename": "CheckRun",
            "name": "another check",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]

    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    assert pull.get("autoMergeRequest") is None
    assert [write["what"] for write in fake.writes] == ["disable_auto_merge"]


def test_declared_check_never_grants_persistent_native_automerge(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    pull = fake.pulls[(REPO, PR)]
    pull["merge_state"] = "BLOCKED"
    ctx.config = {
        "automerge": {"target": [{"base": "main", "arm_github_automerge": True}]}
    }
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [
        {
            "__typename": "CheckRun",
            "name": "Functions tests",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]

    assert _consider(ctx) == "wait:merge-state-not-safe:blocked"
    assert pull.get("autoMergeRequest") is None

    pull["head"]["sha"] = "b" * 40
    fake.rollups[(REPO, PR)] = []
    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    assert pull.get("autoMergeRequest") is None
    assert fake.writes == []


def test_declared_check_merge_is_fenced_to_the_evaluated_head(
    family,  # noqa: F811
    ctx,  # noqa: F811
    monkeypatch,
):
    world = _ready(family, ctx)
    fake = world.api.fake
    pull = fake.pulls[(REPO, PR)]
    ctx.config = {
        "automerge": {"target": [{"base": "main", "arm_github_automerge": True}]}
    }
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [
        {
            "__typename": "CheckRun",
            "name": "Functions tests",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]
    original = pulls.merge_squash

    def move_head_before_merge(client, token, repo, number, sha):
        pull["head"]["sha"] = "b" * 40
        return original(client, token, repo, number, sha)

    monkeypatch.setattr(pulls, "merge_squash", move_head_before_merge)

    assert _consider(ctx) == "arm-failed:409"
    assert not pull.get("merged")
    assert pull.get("autoMergeRequest") is None
    assert not [
        write for write in fake.writes if write["what"] in {"merge", "auto_merge"}
    ]


def test_merge_refusal_reaches_same_handler(family, ctx, monkeypatch):  # noqa: F811
    world = _ready(family, ctx)
    calls = []

    def refused(*args):
        calls.append(args)
        raise GitHubError(409, "merge")

    monkeypatch.setattr(pulls, "merge_squash", refused)

    assert _consider(ctx) == "merge-failed:409"
    assert calls == [(ctx.svc.github, ctx.token, REPO, PR, SHA)]
    assert not [write for write in world.api.fake.writes if write["what"] == "merge"]
    with world.api.db.transaction() as conn:
        snapshot = conn.execute(
            "SELECT payload FROM pr_snapshots WHERE workspace_id = %s "
            "AND repo_id = %s AND pr_number = %s",
            (world.workspace_id, APP["id"], PR),
        ).fetchone()["payload"]
    assert snapshot["decision"] == "merge-failed"
    assert snapshot["reasons"] == ["merge-command-failed:409"]


def test_missing_declared_check_escalates_once_per_head(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    world.api.fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION

    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    assert _declared_actions(world) == []
    _grant_actions_read(world)
    _expire_grace(world)
    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    (action,) = _declared_actions(world)
    assert action["dedup_key"] == f"declared-gate:{REPO}#{PR}:{SHA}"
    assert action["payload"] == {
        "entity": "pr",
        "policy_id": "declared-ci-gate-missing",
        "reason": (
            "declared CI gate `functions` (check `Functions tests`) never ran on "
            f"`{SHA[:12]}`; the base branch's `{gatedecl.PATH}` holds this PR "
            "until it passes"
        ),
        "designated_reviewer": True,
        "head": SHA,
        "ci_check": "Functions tests",
    }

    world.run_actions()
    comments = world.api.fake.comments[(REPO, PR)]
    assert len(comments) == 1 and "declared CI gate `functions`" in comments[0]["body"]
    labels = {label["name"] for label in world.api.fake.pulls[(REPO, PR)]["labels"]}
    assert "needs-human" in labels
    assert _consider(ctx).startswith("wait:hold-label:needs-human")
    assert len(_declared_actions(world)) == 1


def test_draft_with_skipped_declared_check_is_not_escalated(family, ctx):  # noqa: F811
    """A draft head's CI jobs report SKIPPED; that is the draft waiting, not a
    gate that never ran. The same head escalates once it is ready."""
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.pulls[(REPO, PR)]["draft"] = True
    fake.rollups[(REPO, PR)] = [
        {
            "__typename": "CheckRun",
            "name": "Functions tests",
            "status": "COMPLETED",
            "conclusion": "SKIPPED",
        }
    ]

    outcome = _consider(ctx)

    assert outcome.startswith("wait:") and "draft" in outcome
    assert _declared_actions(world) == []
    world.run_actions()
    labels = {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]}
    assert "needs-human" not in labels

    fake.pulls[(REPO, PR)]["draft"] = False
    assert "declared-check-missing:Functions tests" in _consider(ctx)
    assert _declared_actions(world) == []
    _grant_actions_read(world)
    _expire_grace(world)
    assert "declared-check-missing:Functions tests" in _consider(ctx)
    assert len(_declared_actions(world)) == 1


def _run(conclusion: str) -> dict:
    return {
        "__typename": "CheckRun",
        "name": "Functions tests",
        "status": "COMPLETED",
        "conclusion": conclusion,
    }


def _cancelled(run_id: int = 700, job_id: int = 800) -> dict:
    return {
        "__typename": "CheckRun",
        "databaseId": job_id,
        "name": "Functions tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "detailsUrl": (f"https://github.com/{REPO}/actions/runs/{run_id}/job/{job_id}"),
    }


def _grant_actions_write(world) -> None:
    world.api.fake.installations[8810].permissions["actions"] = "write"
    world.api.db.execute(
        "UPDATE app_installations SET permissions = "
        "permissions || '{\"actions\": \"write\"}'::jsonb WHERE app = 'atc'"
    )


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_missing_declared_check_waits_for_active_head_run(
    family,  # noqa: F811
    ctx,  # noqa: F811
    status,
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION

    assert "declared-check-missing" in _consider(ctx)
    _grant_actions_read(world)
    _expire_grace(world)
    run = fake.add_workflow_run(REPO, 700, SHA, status, None)

    assert "declared-check-missing" in _consider(ctx)
    assert _declared_actions(world) == []

    run.update(status="completed", conclusion="success")
    assert "declared-check-missing" in _consider(ctx)
    assert len(_declared_actions(world)) == 1


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_active_run_on_another_head_does_not_suppress_handoff(
    family,  # noqa: F811
    ctx,  # noqa: F811
    status,
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION

    assert "declared-check-missing" in _consider(ctx)
    _grant_actions_read(world)
    _expire_grace(world)
    fake.add_workflow_run(REPO, 700, "b" * 40, status, None)

    assert "declared-check-missing" in _consider(ctx)
    assert len(_declared_actions(world)) == 1


def test_passed_declared_check_clears_only_its_same_head_hold(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    _grant_actions_read(world)

    assert "declared-check-missing" in _consider(ctx)
    _expire_grace(world)
    assert "declared-check-missing" in _consider(ctx)
    world.run_actions()
    assert "needs-human" in {
        label["name"] for label in fake.pulls[(REPO, PR)]["labels"]
    }

    fake.rollups[(REPO, PR)] = [_run("SUCCESS")]
    assert _consider(ctx) == "wait:declared-ci-gate-hold-clearing"
    assert _consider(ctx) == "wait:declared-ci-gate-hold-clearing"
    world.run_actions()

    world.api.db.execute(
        "UPDATE plane_actions SET state = 'pending' WHERE kind = 'comment_once' "
        "AND dedup_key LIKE 'declared-gate-cleared-comment:%'"
    )
    world.run_actions()

    labels = {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]}
    assert "needs-human" not in labels
    clearing = [
        comment
        for comment in fake.comments[(REPO, PR)]
        if "Autop is clearing its missing-gate hold" in comment["body"]
    ]
    assert len(clearing) == 1
    assert _consider(ctx) == "merged"


@pytest.mark.parametrize("after_planning", [False, True])
def test_passed_check_preserves_reapplied_human_hold(
    family,  # noqa: F811
    ctx,  # noqa: F811
    after_planning,
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    _grant_actions_read(world)

    assert "declared-check-missing" in _consider(ctx)
    _expire_grace(world)
    assert "declared-check-missing" in _consider(ctx)
    world.run_actions()
    original = fake.timelines[(REPO, PR)][-1]
    assert original["actor"]["login"] == "autop-atc[bot]"
    assert _declared_actions(world)[0]["result"]["label_event_id"] == original["id"]

    fake.rollups[(REPO, PR)] = [_run("SUCCESS")]
    if after_planning:
        assert _consider(ctx) == "wait:declared-ci-gate-hold-clearing"

    # The label set is unchanged, but a person replaced ATC's application.
    fake.timelines[(REPO, PR)].extend(
        {
            "id": original["id"] + offset,
            "event": transition,
            "label": {"name": "needs-human"},
            "actor": {"login": "alice", "type": "User"},
        }
        for offset, transition in enumerate(["unlabeled", "labeled"], start=1)
    )
    if not after_planning:
        assert _consider(ctx).startswith("wait:hold-label:needs-human")

    world.run_actions()
    assert _consider(ctx).startswith("wait:hold-label:needs-human")
    world.run_actions()

    assert "needs-human" in {
        label["name"] for label in fake.pulls[(REPO, PR)]["labels"]
    }
    assert world.writes("unlabel") == []
    assert world.writes("merge") == []
    assert (
        len(
            [
                comment
                for comment in fake.comments[(REPO, PR)]
                if "Autop is clearing its missing-gate hold" in comment["body"]
            ]
        )
        == 1
    )
    with world.api.db.transaction() as conn:
        row = conn.execute(
            "SELECT status FROM escalations WHERE workspace_id = %s "
            "AND project_id = %s AND scope = %s AND reason = %s",
            (
                world.workspace_id,
                world.project,
                f"pr:{REPO}#{PR}",
                declared_gates.POLICY,
            ),
        ).fetchone()
    assert row["status"] == "resolved"


def test_passed_check_does_not_clear_another_heads_hold(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    _grant_actions_read(world)

    assert "declared-check-missing" in _consider(ctx)
    _expire_grace(world)
    assert "declared-check-missing" in _consider(ctx)
    world.run_actions()

    fake.rollups[(REPO, PR)] = [_run("SUCCESS")]
    assert _consider(ctx) == "wait:declared-ci-gate-hold-clearing"
    moved = "b" * 40
    fake.pulls[(REPO, PR)]["head"]["sha"] = moved
    fake.reviews[(REPO, PR)][0]["commit_id"] = moved
    world.run_actions()

    labels = {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]}
    assert "needs-human" in labels
    assert _consider(ctx).startswith("wait:hold-label:needs-human")


def test_passed_check_leaves_another_policy_hold_untouched(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    _grant_actions_read(world)

    assert "declared-check-missing" in _consider(ctx)
    _expire_grace(world)
    assert "declared-check-missing" in _consider(ctx)
    world.run_actions()
    fake.rollups[(REPO, PR)] = [_run("SUCCESS")]
    assert _consider(ctx) == "wait:declared-ci-gate-hold-clearing"

    world.api.db.execute(
        "INSERT INTO escalations (workspace_id, project_id, scope, reason, "
        "status, evidence) VALUES (%s, %s, %s, %s, 'open', '{}'::jsonb)",
        (
            world.workspace_id,
            world.project,
            f"pr:{REPO}#{PR}",
            "another-policy",
        ),
    )

    world.run_actions()

    labels = {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]}
    assert "needs-human" in labels
    assert _consider(ctx).startswith("wait:hold-label:needs-human")
    with world.api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT reason, status FROM escalations WHERE workspace_id = %s "
            "AND project_id = %s AND scope = %s ORDER BY reason",
            (world.workspace_id, world.project, f"pr:{REPO}#{PR}"),
        ).fetchall()
    assert [(row["reason"], row["status"]) for row in rows] == [
        ("another-policy", "open"),
        ("declared-ci-gate-missing", "resolved"),
    ]


def test_passed_check_leaves_a_human_hold_untouched(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.pulls[(REPO, PR)]["labels"].append({"name": "needs-human"})
    fake.rollups[(REPO, PR)] = [_run("SUCCESS")]

    assert _consider(ctx).startswith("wait:hold-label:needs-human")
    world.run_actions()

    assert {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]} >= {
        "needs-human"
    }
    assert world.writes("unlabel") == []
    assert world.writes("merge") == []
    assert not [
        comment
        for comment in fake.comments.get((REPO, PR), [])
        if "Autop is clearing its missing-gate hold" in comment["body"]
    ]


def test_passed_check_clears_automated_hold_but_keeps_human_hold(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    _grant_actions_read(world)

    assert "declared-check-missing" in _consider(ctx)
    _expire_grace(world)
    assert "declared-check-missing" in _consider(ctx)
    fake.pulls[(REPO, PR)]["labels"].append({"name": "needs-human"})
    world.run_actions()

    fake.rollups[(REPO, PR)] = [_run("SUCCESS")]
    assert _consider(ctx).startswith("wait:hold-label:needs-human")
    world.run_actions()

    assert {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]} >= {
        "needs-human"
    }
    assert (
        len(
            [
                comment
                for comment in fake.comments[(REPO, PR)]
                if "Autop is clearing its missing-gate hold" in comment["body"]
            ]
        )
        == 1
    )
    with world.api.db.transaction() as conn:
        row = conn.execute(
            "SELECT status FROM escalations WHERE workspace_id = %s "
            "AND project_id = %s AND scope = %s AND reason = %s",
            (
                world.workspace_id,
                world.project,
                f"pr:{REPO}#{PR}",
                declared_gates.POLICY,
            ),
        ).fetchone()
    assert row["status"] == "resolved"


def test_cancelled_declared_check_waits_for_another_pending_context(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    _grant_actions_write(world)
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    cancelled = _cancelled()
    fake.rollups[(REPO, PR)] = [
        cancelled,
        {
            "__typename": "CheckRun",
            "name": "another check",
            "status": "IN_PROGRESS",
            "conclusion": None,
        },
    ]
    fake.add_workflow_run(REPO, 700, SHA, "completed", "cancelled")

    assert "declared-check-missing" in _consider(ctx)
    assert not [
        action for action in world.actions() if action["kind"] == ci_rerun.ACTION
    ]
    assert _declared_actions(world) == []

    fake.rollups[(REPO, PR)] = [cancelled]
    assert "declared-check-missing" in _consider(ctx)
    assert len([a for a in world.actions() if a["kind"] == ci_rerun.ACTION]) == 1


def test_cancelled_declared_check_reruns_its_workflow_once(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    _grant_actions_write(world)
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [_cancelled()]
    fake.add_workflow_run(REPO, 700, SHA, "completed", "cancelled")

    # Cancellation remains a failing check until the rerun passes; the
    # refusal blocks merging, while the outbox independently retries CI.
    assert _consider(ctx) == (
        "refuse:checks-failing,declared-check-missing:Functions tests"
    )
    assert _declared_actions(world) == []
    world.run_actions()

    assert [w["number"] for w in world.writes("rerun_workflow")] == [700]
    labels = {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]}
    assert "needs-human" not in labels

    # A stale repeat of the original cancelled check keeps waiting and cannot
    # schedule or hand off a second time while GitHub exposes the rerun.
    assert _consider(ctx) == (
        "refuse:checks-failing,declared-check-missing:Functions tests"
    )
    world.run_actions()
    assert [w["number"] for w in world.writes("rerun_workflow")] == [700]
    assert _declared_actions(world) == []

    fake.workflow_runs[(REPO, 700)].update(status="completed", conclusion="success")
    fake.rollups[(REPO, PR)] = [_run("SUCCESS")]
    assert _consider(ctx) == "merged"


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_cancelled_declared_check_reruns_its_terminal_workflow(
    family,  # noqa: F811
    ctx,  # noqa: F811
    conclusion,
):
    world = _ready(family, ctx)
    fake = world.api.fake
    _grant_actions_write(world)
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [_cancelled()]
    run = fake.add_workflow_run(REPO, 700, SHA, "completed", conclusion)

    assert _consider(ctx) == (
        "refuse:checks-failing,declared-check-missing:Functions tests"
    )
    world.run_actions()

    assert [w["number"] for w in world.writes("rerun_workflow")] == [700]
    assert run["status"] == "queued"


def test_second_declared_check_cancellation_hands_off(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    _grant_actions_write(world)
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [_cancelled()]
    run = fake.add_workflow_run(REPO, 700, SHA, "completed", "cancelled")

    assert "declared-check-missing" in _consider(ctx)
    world.run_actions()
    # The ordinary green-rerun delivery clears the live sequence. The durable
    # action record still prevents another automatic request on this head.
    with world.api.db.transaction() as conn:
        counters.reset(
            conn,
            world.workspace_id,
            world.project,
            ci_rerun.key(REPO, PR),
        )
    run.update(status="completed", conclusion="cancelled")
    fake.rollups[(REPO, PR)] = [_cancelled(job_id=801)]

    assert "declared-check-missing" in _consider(ctx)
    (action,) = _declared_actions(world)
    assert "was cancelled" in action["payload"]["reason"]
    world.run_actions()

    assert [w["number"] for w in world.writes("rerun_workflow")] == [700]
    labels = {label["name"] for label in fake.pulls[(REPO, PR)]["labels"]}
    assert "needs-human" in labels


def test_cancelled_declared_check_without_rerun_permission_hands_off(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [_cancelled()]
    fake.add_workflow_run(REPO, 700, SHA, "completed", "cancelled")

    assert "declared-check-missing" in _consider(ctx)
    (action,) = _declared_actions(world)
    assert "was cancelled" in action["payload"]["reason"]
    assert not [a for a in world.actions() if a["kind"] == ci_rerun.ACTION]


def test_draft_cancelled_declared_check_does_not_rerun_or_handoff(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    _grant_actions_write(world)
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.pulls[(REPO, PR)]["draft"] = True
    fake.rollups[(REPO, PR)] = [_cancelled()]
    fake.add_workflow_run(REPO, 700, SHA, "completed", "cancelled")

    outcome = _consider(ctx)

    assert outcome == (
        "refuse:draft,checks-failing,declared-check-missing:Functions tests"
    )
    assert _declared_actions(world) == []
    assert not [a for a in world.actions() if a["kind"] == ci_rerun.ACTION]


def test_a_draft_time_skip_beside_a_passed_declared_check_does_not_hold(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    """The head was a draft (run SKIPPED) and then made ready (run SUCCESS):
    both runs stay on the commit, and only the one that executed counts."""
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [_run("SKIPPED"), _run("SUCCESS")]

    assert "declared-check-missing" not in _consider(ctx)
    assert _declared_actions(world) == []


def test_a_failed_declared_check_beside_a_skip_still_holds(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [_run("SKIPPED"), _run("FAILURE")]

    assert "declared-check-missing:Functions tests" in _consider(ctx)


def test_a_declared_check_that_only_skipped_is_still_missing(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    fake.rollups[(REPO, PR)] = [_run("SKIPPED")]

    assert "declared-check-missing:Functions tests" in _consider(ctx)


def test_missing_declared_check_escalates_for_heads_sharing_prefix(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    second_head = SHA[:12] + "b" * 28

    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    _grant_actions_read(world)
    _expire_grace(world)
    assert _consider(ctx) == "wait:declared-check-missing:Functions tests"
    fake.pulls[(REPO, PR)]["head"]["sha"] = second_head
    assert _consider(ctx).startswith("wait:")
    assert len(_declared_actions(world)) == 1
    _expire_grace(world, second_head)
    assert _consider(ctx).startswith("wait:")

    assert [action["dedup_key"] for action in _declared_actions(world)] == [
        f"declared-gate:{REPO}#{PR}:{SHA}",
        f"declared-gate:{REPO}#{PR}:{second_head}",
    ]
    assert all(
        f"never ran on `{SHA[:12]}`" in action["payload"]["reason"]
        for action in _declared_actions(world)
    )


def test_unavailable_declaration_read_fails_closed(family, ctx):  # noqa: F811
    world = _ready(family, ctx)
    world.api.fake.file_errors[(REPO, "main", gatedecl.PATH)] = 503

    with pytest.raises(GitHubUnavailable):
        _consider(ctx)
    assert not [write for write in world.api.fake.writes if write["what"] == "merge"]
    assert _declared_actions(world) == []


def test_unavailable_declaration_read_disarms_native_automerge(
    family,  # noqa: F811
    ctx,  # noqa: F811
):
    world = _ready(family, ctx)
    fake = world.api.fake
    pull = fake.pulls[(REPO, PR)]
    pull["autoMergeRequest"] = {"enabledAt": "before"}
    ctx.config = {
        "automerge": {"target": [{"base": "main", "arm_github_automerge": True}]}
    }
    fake.file_errors[(REPO, "main", gatedecl.PATH)] = 503

    with pytest.raises(GitHubUnavailable):
        _consider(ctx)

    assert pull.get("autoMergeRequest") is None
    assert [write["what"] for write in fake.writes] == ["disable_auto_merge"]


def test_disarm_unavailable_propagates(family, ctx, monkeypatch):  # noqa: F811
    world = _ready(family, ctx)
    fake = world.api.fake
    pull = fake.pulls[(REPO, PR)]
    pull["autoMergeRequest"] = {"enabledAt": "before"}
    ctx.config = {
        "automerge": {"target": [{"base": "main", "arm_github_automerge": True}]}
    }
    fake.files[(REPO, "main", gatedecl.PATH)] = DECLARATION
    calls = []

    def unavailable(*args):
        calls.append(args)
        raise GitHubUnavailable(503, "disablePullRequestAutoMerge")

    monkeypatch.setattr(pulls, "disable_auto_merge", unavailable)

    with pytest.raises(GitHubUnavailable):
        _consider(ctx)
    assert calls == [(ctx.svc.github, ctx.token, pull["node_id"])]
    assert fake.writes == []
