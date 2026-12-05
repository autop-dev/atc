"""An epic's native parent and branch are binding at dispatch and merge."""

import types

import pytest

from atc.db import Rejected
from atc.flows import epic_routing, implement, targetmerge
from atc.github import repo_auth
from atc.github.client import GitHubError
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.test_sweep import SCHEDULED, issue, jobs, run_sweep
from tests.world import APP, CONTROL, SHA, World

pytestmark = requires_db
BRANCH = "epic/004-job-detail-insight"
OLD = "b" * 40
RECEIVER = {"automerge": {"target": [{"base": "epic/*"}]}}
NATIVE = {"automerge": {"target": [{"base": "epic/*", "arm_github_automerge": True}]}}


@pytest.fixture
def family(api):
    world = World(api, SCHEDULED)
    child = issue(7, "autop", "P1", body=f"Integration branch: {BRANCH}")
    parent = issue(50, "epic", body=f"Integration branch: {BRANCH}")
    parent["repository_url"] = "https://api.github.com/repos/acme/control"
    api.fake.issues[("acme/app", 7)] = child
    api.fake.issues[("acme/control", 50)] = parent
    api.fake.parents[("acme/app", 7)] = parent
    api.fake.branches.add(("acme/app", BRANCH))
    return world, child, parent


def build(family, **kwargs):
    world, _, _ = family
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    return implement.build_job(svc, project, APP["id"], 7, "P1", **kwargs)


@pytest.mark.parametrize(
    "kwargs", [{}, {"direct": True}, {"epic": "acme/control#50"}, {"base": BRANCH}]
)
def test_every_dispatch_entry_resolves_cross_repo_epic(family, kwargs):
    job = build(family, **kwargs)
    assert job.packet["base"] == BRANCH
    assert job.packet["epic"] == "acme/control#50"


def test_cross_repo_epic_resolves_under_enforced_repository_scope(family):
    family[0].api.fake.enforce_repository_scope = True
    job = build(family)
    assert (job.packet["base"], job.packet["epic"]) == (
        BRANCH,
        "acme/control#50",
    )


def test_sweep_supplies_epic_base_to_claimed_job(family):
    world, _, _ = family
    world.api.fake.add_card("acme", 1, "acme/app", 7)
    run_sweep(world)
    (job,) = jobs(world.api, "implement")
    assert job["packet"]["base"] == BRANCH
    assert job["packet"]["epic"] == "acme/control#50"


@pytest.mark.parametrize(
    "body",
    [
        "",
        "Integration branch: main",
        "Integration branch: epic/a\nIntegration branch: epic/b",
        "Integration branch: epic/../main",
        "Integration branch: epic/a.lock",
        "Integration branch: epic/a//b",
        "Integration branch: `epic/a",
        "Integration branch: epic/",
    ],
)
def test_missing_ambiguous_or_invalid_parent_branch_never_defaults_to_main(
    family, body
):
    family[2]["body"] = body
    with pytest.raises(Rejected):
        build(family)


@pytest.mark.parametrize(
    "override", [{"base": "main"}, {"base": "epic/other"}, {"epic": "acme/control#99"}]
)
def test_caller_cannot_override_native_epic(family, override):
    with pytest.raises(Rejected):
        build(family, **override)


def test_child_mirror_cannot_disagree_with_parent(family):
    family[1]["body"] = "Integration branch: epic/other"
    with pytest.raises(Rejected):
        build(family)


def test_missing_child_branch_never_uses_parent_repo_branch_or_main(family):
    fake = family[0].api.fake
    fake.branches.clear()
    fake.branches.add(("acme/control", BRANCH))
    with pytest.raises(Rejected):
        build(family)


@pytest.mark.parametrize("repo", ["outside/app", "acme/unconfigured"])
def test_parent_outside_project_is_not_followed(family, repo):
    family[2]["repository_url"] = f"https://api.github.com/repos/{repo}"
    with pytest.raises(Rejected):
        build(family)
    assert not any(f"/repos/{repo}/" in path for _, path in family[0].api.fake.requests)


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_parent_lookup_failure_refuses_job(family, monkeypatch, status):
    gh = family[0].api.app.state.services.github
    original = gh.request

    def request(method, path, **kwargs):
        if path.endswith("/parent"):
            raise GitHubError(status, "parent lookup")
        return original(method, path, **kwargs)

    monkeypatch.setattr(gh, "request", request)
    with pytest.raises((Rejected, GitHubError)):
        build(family)


def test_stale_epic_hint_with_missing_native_parent_refuses_job(family):
    family[0].api.fake.parents.clear()
    with pytest.raises(Rejected):
        build(family, epic="acme/control#50")


def test_nested_parent_resolves_root_and_cycle_refuses(family):
    fake = family[0].api.fake
    middle = issue(8, body="middle")
    fake.parents[("acme/app", 7)] = middle
    fake.parents[("acme/app", 8)] = family[2]
    assert build(family).packet["base"] == BRANCH
    fake.parents[("acme/control", 50)] = middle
    with pytest.raises(Rejected):
        build(family)


def test_standalone_issue_keeps_default_and_explicit_base(family):
    family[0].api.fake.parents.clear()
    family[1]["body"] = "A standalone task"
    assert build(family).packet["base"] is None
    assert build(family, base="develop").packet["base"] == "develop"


def test_exact_sha_recovery_preserves_epic_base(family):
    job = build(
        family, recover={"sha": SHA, "branch": "feat/issue-7", "runner_id": "r"}
    )
    assert job.packet["base"] == BRANCH
    assert job.packet["recover"]["sha"] == SHA


@pytest.fixture
def merge_context(family, monkeypatch):
    world, _, _ = family
    ctx = types.SimpleNamespace(
        svc=world.api.app.state.services,
        action=types.SimpleNamespace(
            workspace_id=world.workspace_id, project_id=world.project
        ),
        config={
            "automerge": {
                "target": [
                    {"base": "main", "arm_github_automerge": True},
                    {"base": "epic/*", "arm_github_automerge": True},
                ]
            }
        },
        token=world.api.app.state.services.apps["atc"].installation_token(8810).token,
        installation=types.SimpleNamespace(installation_id=8810),
        permissions={},
    )
    monkeypatch.setattr(targetmerge, "_orphaned_statuses", lambda *a, **k: [])
    for name in (
        "_resume_withheld_review",
        "_request_designated_human",
        "_deploy_gate_pending",
    ):
        monkeypatch.setattr(targetmerge, name, lambda *a, **k: False)
    return ctx


@pytest.mark.parametrize("base", ["main", "epic/other"])
@pytest.mark.parametrize("state", ["CLEAN", "BLOCKED"])
def test_wrong_base_child_is_neither_merged_nor_armed(
    family, merge_context, base, state
):
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=base)
    p.update(body="Closes #7", merge_state=state)
    result = targetmerge.consider(merge_context, APP["id"], "acme/app", 21)
    assert result.startswith("wait:epic-base"), result
    assert not [w for w in fake.writes if w["what"] in {"merge", "auto_merge"}]
    assert not p.get("merged") and p.get("autoMergeRequest") is None


def test_correct_epic_base_can_merge(family, merge_context):
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=BRANCH)
    p.update(body="Closes #7", merge_state="CLEAN")
    result = targetmerge.consider(merge_context, APP["id"], "acme/app", 21)
    assert result == "merged"
    merge = next(w for w in fake.writes if w["what"] == "merge")
    assert merge["body"]["sha"] == SHA


def test_cross_repo_child_pr_base_is_checked_under_enforced_scope(
    family, merge_context
):
    fake = family[0].api.fake
    fake.enforce_repository_scope = True
    merge_context.token_for_repo = lambda repo: repo_auth.token_for_repo(
        merge_context.svc, 8810, repo
    )
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base="main")
    p["body"] = "Closes #7"
    assert epic_routing.check_pr(merge_context, "acme/app", p) == (
        "epic-base: child PR must target its parent's integration branch"
    )
    p["baseRefName"] = BRANCH
    assert epic_routing.check_pr(merge_context, "acme/app", p) == ""


def test_hidden_parent_is_never_standalone_at_dispatch_or_merge(family, merge_context):
    fake = family[0].api.fake
    fake.enforce_repository_scope = True
    family[2]["repository_url"] = "https://api.github.test/repos/other/private"
    with pytest.raises(Rejected, match="parent not readable"):
        build(family)
    merge_context.token_for_repo = lambda repo: repo_auth.token_for_repo(
        merge_context.svc, 8810, repo
    )
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base="main")
    p.update(body="Closes #7", merge_state="CLEAN")
    assert epic_routing.check_pr(merge_context, "acme/app", p) == (
        "epic-base: parent repository outside project"
    )
    assert not epic_routing.unchanged_pr(merge_context, "acme/app", p)
    result = targetmerge.consider(merge_context, APP["id"], "acme/app", 21)
    assert result.startswith("wait:epic-base")
    assert not [w for w in fake.writes if w["what"] in {"merge", "auto_merge"}]


def test_standalone_issue_routes_as_before_under_enforced_scope(family):
    fake = family[0].api.fake
    fake.enforce_repository_scope = True
    fake.parents.clear()
    family[1]["body"] = "Standalone"
    job = build(family)
    assert job.packet["base"] is None and job.packet["epic"] is None


def test_relationship_mint_failure_fails_closed(family, merge_context, monkeypatch):
    fake = family[0].api.fake
    fake.enforce_repository_scope = True
    merge_context.token_for_repo = lambda repo: repo_auth.token_for_repo(
        merge_context.svc, 8810, repo
    )

    def fail(*_args, **_kwargs):
        raise GitHubError(403, "relationship mint")

    monkeypatch.setattr(repo_auth, "relationship_token", fail)
    with pytest.raises(Rejected, match="could not verify the holds"):
        build(family)
    pr = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base="main")
    pr["body"] = "Closes #7"
    assert epic_routing.check_pr(merge_context, "acme/app", pr) == (
        "epic-base: lookup unavailable"
    )


def test_every_mint_of_dispatch_is_repository_scoped(family):
    fake = family[0].api.fake
    fake.enforce_repository_scope = True
    fake.minted.clear()
    build(family)
    assert fake.minted
    assert all(mint.get("repository_ids") for mint in fake.minted)
    relationship = [mint for mint in fake.minted if mint.get("permissions")]
    assert relationship == [
        {
            "installation_id": 8810,
            "repository_ids": sorted([APP["id"], CONTROL["id"]]),
            "permissions": {"issues": "read"},
        }
    ]


@pytest.mark.parametrize("receiver_owned", [False, True])
def test_pr_retargeted_after_evaluation_cannot_merge(
    family, merge_context, monkeypatch, receiver_owned
):
    if receiver_owned:
        merge_context.config = {"automerge": {"target": [{"base": "epic/*"}]}}
        monkeypatch.setattr(targetmerge.mp, "evaluate", lambda *a, **k: ("merge", []))
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=BRANCH)
    p.update(body="Closes #7", merge_state="CLEAN")
    original = targetmerge.detail

    def detail(*args):
        snapshot = original(*args)
        p["base"]["ref"] = "main"
        return snapshot

    monkeypatch.setattr(targetmerge, "detail", detail)
    result = targetmerge.consider(merge_context, APP["id"], "acme/app", 21)
    assert result != "merged"
    assert not p.get("merged")


def test_parent_changed_after_initial_guard_prevents_arming(
    family, merge_context, monkeypatch
):
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=BRANCH)
    p.update(body="Closes #7", merge_state="BLOCKED")

    def change_parent(*args):
        # This runs after consider's initial parent check, before _arm.
        family[2]["body"] = "Integration branch: epic/changed"
        return False

    monkeypatch.setattr(targetmerge, "_deploy_gate_pending", change_parent)
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21).startswith(
        "wait:epic-base"
    )
    assert not p.get("merged") and p.get("autoMergeRequest") is None


@pytest.mark.parametrize("hold", ["human-task"])
def test_parent_human_holds_survive_dispatch_and_merge(family, merge_context, hold):
    family[2]["labels"].append({"name": hold})
    with pytest.raises(Rejected, match="hold"):
        build(family)
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=BRANCH)
    p["body"] = "Closes #7"
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21).startswith(
        "wait:epic-base"
    )
    assert not p.get("merged")


@pytest.mark.parametrize("mutation", ["head", "body", "parent", "draft", "closed"])
def test_changes_after_evaluation_prevent_arming(
    family, merge_context, monkeypatch, mutation
):
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=BRANCH)
    p.update(body="Closes #7", merge_state="BLOCKED")
    original = targetmerge.detail

    def detail(*args):
        snapshot = original(*args)
        if mutation == "head":
            p["head"]["sha"] = "b" * 40
        elif mutation == "body":
            p["body"] = "Closes #8"
        elif mutation == "parent":
            family[2]["body"] = "Integration branch: epic/changed"
        elif mutation == "draft":
            p["draft"] = True
        else:
            p["state"] = "closed"
        return snapshot

    monkeypatch.setattr(targetmerge, "detail", detail)
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21).startswith(
        "wait:epic-base"
    )
    assert not p.get("merged") and p.get("autoMergeRequest") is None


def test_changing_closing_keyword_cannot_hide_head_issue_parent(family, merge_context):
    fake = family[0].api.fake
    fake.issues[("acme/app", 8)] = issue(8)
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base="main")
    p["body"] = "Closes #8"
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21).startswith(
        "wait:epic-base"
    )
    assert not p.get("merged")


def test_cross_repo_closing_reference_is_checked(family, merge_context):
    fake = family[0].api.fake
    child = issue(8)
    fake.issues[("acme/control", 8)] = child
    fake.parents[("acme/control", 8)] = family[2]
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="fix/paired", base="main")
    p["body"] = "Closes acme/control#8"
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21).startswith(
        "wait:epic-base"
    )
    assert not p.get("merged")


@pytest.mark.parametrize(
    "base,state,expected", [(BRANCH, "BLOCKED", "armed"), ("main", "CLEAN", "merged")]
)
def test_correct_child_and_standalone_keep_existing_merge_policy(
    family, merge_context, base, state, expected
):
    fake = family[0].api.fake
    if base == "main":
        fake.parents.clear()
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=base)
    p.update(body="Closes #7", merge_state=state)
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == expected


def test_final_epic_release_may_target_main(family, merge_context):
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref=BRANCH, base="main")
    p["body"] = "Closes acme/control#50"
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == "merged"


@pytest.mark.parametrize(
    "parent",
    [
        [],
        {"number": True},
        {"number": -1},
        {"number": 50, "repository_url": {}},
        {"number": 50, "repository_url": "https://evil.test/not-a-repo"},
    ],
)
def test_malformed_native_parent_is_refused(family, monkeypatch, parent):
    gh = family[0].api.app.state.services.github
    request = gh.request

    def malformed(method, path, **kw):
        if path.endswith("/parent"):
            return types.SimpleNamespace(json=lambda: parent)
        return request(method, path, **kw)

    monkeypatch.setattr(gh, "request", malformed)
    with pytest.raises(Rejected):
        build(family)


def test_parent_depth_limit_is_fail_closed(family):
    fake = family[0].api.fake
    for n in range(7, 12):
        fake.parents[("acme/app", n)] = issue(
            n + 1, body=f"Integration branch: {BRANCH}"
        )
    with pytest.raises(Rejected, match="depth"):
        build(family)


@pytest.mark.parametrize("base", ["main", BRANCH])
def test_parent_outage_prevents_merge_and_native_arming(
    family, merge_context, monkeypatch, base
):
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base=base)
    p["body"] = "Closes #7"
    gh = merge_context.svc.github
    original = gh.request

    def request(method, path, **kw):
        if path.endswith("/parent"):
            raise GitHubError(503, "parent unavailable")
        return original(method, path, **kw)

    monkeypatch.setattr(gh, "request", request)
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21).startswith(
        "wait:epic-base"
    )
    assert not p.get("merged") and p.get("autoMergeRequest") is None


def test_receiver_owned_merge_path_also_requires_epic_base(
    family, merge_context, monkeypatch
):
    merge_context.config = {"automerge": {"target": [{"base": "main"}]}}
    monkeypatch.setattr(targetmerge.mp, "evaluate", lambda *a, **k: ("merge", []))
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base="main")
    p["body"] = "Closes #7"
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21).startswith(
        "wait:epic-base"
    )
    assert not p.get("merged")


# ── configured epic-child merging (control spec 009, US1) ────────────────────


def bot(ctx) -> str:
    return f"{ctx.svc.apps['reviewer'].slug}[bot]"


def approve(fake, login, sha=SHA, number=21):
    reviews = fake.reviews.setdefault(("acme/app", number), [])
    reviews.append(
        {
            "id": 900 + len(reviews),
            "state": "APPROVED",
            "body": "",
            "commit_id": sha,
            "user": {"login": login},
        }
    )


def child_pr(family, base=BRANCH, merge_state="CLEAN"):
    p = family[0].api.fake.add_pull(
        "acme/app", 21, sha=SHA, ref="feat/issue-7", base=base
    )
    p.update(body="Closes #7", merge_state=merge_state)
    return p


@pytest.mark.parametrize(
    ("routing", "expected"),
    [("integration", BRANCH), ("direct", "main"), ("parentless", "main")],
)
def test_expected_base_matches_check_pr(family, merge_context, routing, expected):
    pr = {
        "number": 21,
        "body": "Closes #7",
        "headRefOid": SHA,
        "headRefName": "feat/issue-7",
        "baseRefName": expected,
    }
    if routing == "direct":
        family[2]["body"] += "\nDirect repositories: acme/app"
    elif routing == "parentless":
        family[0].api.fake.parents.clear()
    merge_context._epic_parent_cache = {}

    assert epic_routing.expected_base(merge_context, "acme/app", pr) == expected
    assert epic_routing.check_pr(merge_context, "acme/app", pr) == ""


def label_epic(family, labelled: bool) -> None:
    if labelled:
        family[2]["labels"].append({"name": "epic-automerge"})


def mutations(fake) -> list[str]:
    return [w["what"] for w in fake.writes if w["what"] in {"merge", "auto_merge"}]


def snapshot(family) -> dict:
    with family[0].api.db.transaction() as conn:
        return conn.execute(
            "SELECT payload FROM pr_snapshots WHERE pr_number = 21"
        ).fetchone()["payload"]


def queued(ctx, number=21) -> str:
    """Execute an `epic_automerge` action queued before its producer retired."""
    ctx.repo = "acme/app"
    action = types.SimpleNamespace(
        number=number, repo_id=APP["id"], payload={"base": BRANCH, "issues": [7]}
    )
    return targetmerge.epic_automerge_action(ctx, action)["decision"]


@pytest.mark.parametrize("labelled", [False, True])
def test_epic_child_merge_ignores_consent_label(family, merge_context, labelled):
    merge_context.config = RECEIVER
    label_epic(family, labelled)
    fake = family[0].api.fake
    child_pr(family)
    approve(fake, bot(merge_context))
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == "merged"
    (merge,) = [w for w in fake.writes if w["what"] == "merge"]
    assert merge["body"] == {"merge_method": "squash", "sha": SHA}
    assert mutations(fake) == ["merge"]


@pytest.mark.parametrize("labelled", [False, True])
def test_epic_child_keeps_configured_human_approval(family, merge_context, labelled):
    merge_context.config = {
        "automerge": {
            "target": [
                {
                    "base": "epic/*",
                    "human_reviewer_approve_needed": True,
                    "human_reviewer": "@carol",
                }
            ]
        }
    }
    label_epic(family, labelled)
    fake = family[0].api.fake
    child_pr(family)
    approve(fake, bot(merge_context))
    waiting = "wait:human-not-approved-current-head:carol"
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == waiting
    approve(fake, "carol", sha=OLD)  # an older head's approval
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == waiting
    assert mutations(fake) == []
    approve(fake, "carol")
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == "merged"
    assert mutations(fake) == ["merge"]


@pytest.mark.parametrize("review_sha", [None, OLD])
def test_epic_child_requires_current_head_bot_approval(
    family, merge_context, review_sha
):
    merge_context.config = RECEIVER
    fake = family[0].api.fake
    child_pr(family)
    if review_sha:
        approve(fake, bot(merge_context), sha=review_sha)
    result = targetmerge.consider(merge_context, APP["id"], "acme/app", 21)
    assert result == "wait:approver-not-approved-current-head"
    assert snapshot(family)["reasons"] == ["approver-not-approved-current-head"]
    assert mutations(fake) == []


def _hold(fake, p):
    p["labels"].append({"name": "needs-human"})


def _requested(fake, p):
    fake.timelines[("acme/app", 21)] = [
        {"event": "review_requested", "requested_reviewer": {"login": "dave"}}
    ]


def _restricted(fake, p):
    fake.pull_files[("acme/app", 21)] = ["deploy/compose.yml"]


def _rollup(conclusion):
    def apply(fake, p):
        fake.rollups[("acme/app", 21)] = (
            [
                {
                    "__typename": "CheckRun",
                    "name": "ci",
                    "status": "COMPLETED",
                    "conclusion": conclusion,
                }
            ]
            if conclusion
            else []
        )

    return apply


def _field(name, value):
    return lambda fake, p: p.update({name: value})


def test_restricted_epic_child_merges_without_a_human_request(family, merge_context):
    """C28: restricted paths into an epic branch are gated on the epic's
    release PR; the child neither requests nor waits for a human."""
    merge_context.config = {
        "automerge": {"target": [{"base": "epic/*", "human_reviewer": "carol"}]}
    }
    fake = family[0].api.fake
    child_pr(family)
    fake.pull_files[("acme/app", 21)] = ["deploy/compose.yml"]
    approve(fake, bot(merge_context))
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == "merged"
    assert not [w for w in fake.writes if w["what"] == "requested_reviewers"]


@pytest.mark.parametrize(
    "guard,reason",
    [
        (_hold, "hold-label:needs-human"),
        (_requested, "human-not-approved-current-head:dave"),
        (_rollup("FAILURE"), "checks-failing"),
        (_rollup(None), "no-checks"),
        (_field("mergeable", "CONFLICTING"), "conflicting"),
        (_field("mergeable", "UNKNOWN"), "mergeability-unknown"),
        (_field("merge_state", "BEHIND"), "behind"),
        (_field("merge_state", "BLOCKED"), "merge-state-not-safe:blocked"),
    ],
    ids=[
        "hold",
        "requested-review",
        "checks-failing",
        "checks-absent",
        "conflicting",
        "mergeability-unknown",
        "behind",
        "unsafe-merge-state",
    ],
)
def test_epic_child_keeps_receiver_owned_merge_guards(
    family, merge_context, guard, reason
):
    merge_context.config = {
        "automerge": {"target": [{"base": "epic/*", "human_reviewer": "carol"}]}
    }
    fake = family[0].api.fake
    p = child_pr(family)
    approve(fake, bot(merge_context))
    guard(fake, p)
    result = targetmerge.consider(merge_context, APP["id"], "acme/app", 21)
    assert result.split(":", 1)[0] in {"wait", "refuse"}, result
    assert reason in snapshot(family)["reasons"], result
    assert mutations(fake) == [] and not p.get("merged")


@pytest.mark.parametrize(
    "config,approved,merge_state,decision,writes",
    [
        ({}, True, "CLEAN", "disabled", []),
        (
            {"automerge": {"target": [{"base": "main"}]}},
            True,
            "CLEAN",
            "wait:no-target-rule",
            [],
        ),
        (
            RECEIVER,
            False,
            "CLEAN",
            "wait:approver-not-approved-current-head",
            [],
        ),
        (RECEIVER, True, "CLEAN", "merged", ["merge"]),
        (NATIVE, False, "BLOCKED", "armed", ["auto_merge"]),
        (NATIVE, False, "CLEAN", "merged", ["merge"]),
    ],
    ids=[
        "disabled",
        "nonmatching",
        "receiver-unapproved",
        "receiver-approved",
        "native-arms",
        "native-clean-merges",
    ],
)
def test_queued_epic_action_uses_current_target_config(
    family, merge_context, config, approved, merge_state, decision, writes
):
    merge_context.config = config
    fake = family[0].api.fake
    p = child_pr(family, merge_state=merge_state)
    if approved:
        approve(fake, bot(merge_context))
    # No `epic-automerge` label and no required-review ruleset: neither is
    # consulted any more; the current target rule alone decides.
    assert queued(merge_context) == decision
    assert mutations(fake) == writes
    assert bool(p.get("autoMergeRequest")) == (writes == ["auto_merge"])
    assert not fake.comments.get(("acme/app", 21))
    assert not any("/rules/branches/" in path for _, path in fake.requests)


def _retarget(base):
    return lambda family, monkeypatch, p: p["base"].update(ref=base)


def _parent_unreadable(family, monkeypatch, p):
    gh = family[0].api.app.state.services.github
    original = gh.request

    def request(method, path, **kw):
        if path.endswith("/parent"):
            raise GitHubError(503, "parent unavailable")
        return original(method, path, **kw)

    monkeypatch.setattr(gh, "request", request)


def _parent_outside(family, monkeypatch, p):
    family[2]["repository_url"] = "https://api.github.com/repos/outside/app"


def _changed_before_mutation(family, monkeypatch, p):
    original = targetmerge.detail

    def detail(*args):
        snapshot = original(*args)
        p["base"]["ref"] = "main"
        return snapshot

    monkeypatch.setattr(targetmerge, "detail", detail)


@pytest.mark.parametrize("entry", ["consider", "queued"])
@pytest.mark.parametrize("mode", ["receiver", "native"])
@pytest.mark.parametrize(
    "case",
    [
        _retarget("main"),
        _retarget("epic/other"),
        _parent_unreadable,
        _parent_outside,
        _changed_before_mutation,
    ],
    ids=[
        "base-main",
        "base-other-epic",
        "parent-unreadable",
        "parent-outside-project",
        "changed-before-mutation",
    ],
)
def test_epic_merge_entrypoints_preserve_routing_guards(
    family, merge_context, monkeypatch, entry, mode, case
):
    merge_context.config = RECEIVER if mode == "receiver" else NATIVE
    fake = family[0].api.fake
    p = child_pr(family, merge_state="CLEAN" if mode == "receiver" else "BLOCKED")
    approve(fake, bot(merge_context))
    case(family, monkeypatch, p)
    if entry == "consider":
        result = targetmerge.consider(merge_context, APP["id"], "acme/app", 21)
    else:
        result = queued(merge_context)
    assert result.startswith("wait:epic-base"), result
    assert mutations(fake) == []
    assert not p.get("merged") and p.get("autoMergeRequest") is None


@pytest.mark.parametrize("labelled", [False, True])
def test_epic_release_keeps_finalize_human_requirement(family, merge_context, labelled):
    merge_context.config = {
        "automerge": {
            "target": [{"base": "main"}, {"base": "epic/*"}],
            "epic_finalize": {
                "base": "main",
                "head": "epic/*",
                "human_reviewer_approve_needed": True,
                "human_reviewer": "carol",
            },
        }
    }
    label_epic(family, labelled)
    fake = family[0].api.fake
    p = fake.add_pull("acme/app", 21, sha=SHA, ref=BRANCH, base="main")
    p["body"] = "Closes acme/control#50"
    approve(fake, bot(merge_context))
    waiting = "wait:human-not-approved-current-head:carol"
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == waiting
    approve(fake, "carol", sha=OLD)
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == waiting
    assert mutations(fake) == [] and not p.get("merged")
    approve(fake, "carol")
    assert targetmerge.consider(merge_context, APP["id"], "acme/app", 21) == "merged"
