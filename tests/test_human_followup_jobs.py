"""Control spec 023 US2: one versioned post-release analysis job per epic
release set.

The sweep against the fake GitHub queues one `epic_human_followups` job
(a single-repository epic's too, once its finalize reported the release PR)
with the frozen source bundle once every release PR is open or merged (one
of each here), never a second on a later sweep; a missing member defers the
analysis without holding the release, and a closed epic whose last release
PR appears (or whose refused, failed or temporarily incomplete replacement
set later builds) still gets its analysis; the job is unclaimable below
`HUMAN_FOLLOWUPS` while the release PR is reviewed, merged by the sweep and
the epic closed as before.
"""

from __future__ import annotations

import pytest

from atc import projectconfig, protocol, routing
from atc.flows import human_followup_jobs as hf
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.test_deploy_gate import _approve
from tests.test_epic_release import BRANCH, _done, _epic, _merged
from tests.test_epic_release import _rows as _finalizes
from tests.test_sweep import SCHEDULED, fast_poll, issue, jobs, run_sweep  # noqa: F401
from tests.world import APP, CONTROL, SHA, World, run

TWO = "Integration repositories: `acme/control`, `acme/app`."
EPIC = ("acme/control", 1)


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


def _analyses(api) -> list[dict]:
    with api.db.transaction() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT id, idempotency_key, repo_id, target, state, runtime, "
                "packet FROM jobs WHERE kind = %s ORDER BY created_at",
                (hf.KIND,),
            ).fetchall()
        ]


def _merge(fake, repo: str, number: int) -> None:
    """A merged release PR, as the release flow and the exact read see it."""
    if (repo, number) not in fake.pulls:
        fake.add_pull(repo, number, sha=SHA, ref=BRANCH)
    _merged(fake, repo, number)
    fake.pulls[(repo, number)]["merged_at"] = "2026-10-07T00:00:00Z"


def _two_members(fake) -> None:
    _epic(fake, TWO, merged_in=("acme/control", "acme/app"))
    fake.branches.update({("acme/app", BRANCH), ("acme/control", BRANCH)})
    fake.comments[EPIC] = [
        {
            "id": 501,
            "user": {"login": "example-user"},
            "body": "Rotate DNS after release.",
        }
    ]


SINGLE = ("acme/app", 50)


def _single_finalized(world, api) -> None:
    """acme/app#50: a single-repository epic (its one child merged into the
    branch there). The sweep dispatches its `epic_finalize`, which reports
    its release PR #41 (`Closes #50`)."""
    fake = api.fake
    fake.issues[SINGLE] = issue(50, "epic", body=f"Integration branch: `{BRANCH}`")
    fake.issues[("acme/app", 51)] = issue(51, "P1", state="closed")
    fake.subs[SINGLE] = [{"number": 51, "state": "closed"}]
    fake.branches.add(("acme/app", BRANCH))
    fake.add_card("acme", 1, "acme/app", 50, status="In Progress")
    fake.comments[SINGLE] = [
        {"id": 601, "user": {"login": "example-user"}, "body": "Tag v2 after release."}
    ]
    run_sweep(world)
    claimed = world.runner.claim().json()["job"]
    assert claimed["kind"] == "epic_finalize" and claimed["target"] == "acme/app#50"
    assert "epic_repo_id" not in claimed["packet"]  # never the coordinated flow
    pull = fake.add_pull("acme/app", 41, sha=SHA, ref=BRANCH, draft=True, labels=())
    pull["closes"] = [50]
    world.report(claimed, {"run": run(True), "pr": 41, "issue": 50})
    world.run_actions()
    assert _analyses(api) == []


@requires_db
def test_single_repo_release_queues_one_analysis(world, api):
    fake = api.fake
    _single_finalized(world, api)
    run_sweep(world)
    run_sweep(world)
    (job,) = _analyses(api)
    assert job["state"] == "queued" and job["target"] == "acme/app#50"
    assert job["repo_id"] is None
    assert job["packet"]["min_protocol"] == protocol.HUMAN_FOLLOWUPS
    bundle = job["packet"]["bundle"]
    assert bundle["epic"] == "acme/app#50" and bundle["branch"] == BRANCH
    assert [
        (r["repo"], r["number"], r["base"], r["state"]) for r in bundle["releases"]
    ] == [("acme/app", 41, "main", "OPEN")]
    ids = {s["id"] for s in bundle["sources"]}
    assert {"issue:acme/app#50:comment:601", "pr:acme/app#41:body"} <= ids
    # The release PR merges and its `Closes #50` closes the epic: the same
    # release set, so later sweeps queue nothing new.
    _merge(fake, "acme/app", 41)
    fake.issues[SINGLE]["state"] = "closed"
    run_sweep(world)
    run_sweep(world)
    assert [j["id"] for j in _analyses(api)] == [job["id"]]
    assert len(jobs(api, "epic_finalize")) == 1


@requires_db
def test_single_repo_release_merged_before_a_sweep_still_queues(world, api):
    fake = api.fake
    _single_finalized(world, api)
    # The release PR merges and closes the epic before any sweep sees it
    # open: the set the finalize recorded is still read for the closed epic.
    _merge(fake, "acme/app", 41)
    fake.issues[SINGLE]["state"] = "closed"
    run_sweep(world)
    run_sweep(world)
    (job,) = _analyses(api)
    assert job["state"] == "queued" and job["target"] == "acme/app#50"
    assert [
        (r["repo"], r["number"], r["base"], r["state"])
        for r in job["packet"]["bundle"]["releases"]
    ] == [("acme/app", 41, "main", "MERGED")]


def test_the_key_names_the_release_set_not_its_heads():
    from types import SimpleNamespace

    project = SimpleNamespace(id="p1")
    one = [
        {"repo": "acme/app", "pr": 34, "base": "main", "head": "a" * 40},
        {"repo": "acme/control", "pr": 35, "base": "main"},
    ]
    moved = [{**one[1]}, {**one[0], "head": "b" * 40}]
    assert hf.key(project, "acme/control#1", one) == hf.key(
        project, "ACME/control#1", moved
    )
    other = [{**one[0]}, {**one[1], "pr": 36}]
    assert hf.key(project, "acme/control#1", one) != hf.key(
        project, "acme/control#1", other
    )


def test_the_route_is_an_isolated_claude_or_codex_analyst():
    route = routing.flow_route(projectconfig.parse({})[0], hf.KIND)
    assert route["flow"] == hf.KIND and route["full"]["provider"] == "claude"
    assert route["cheap"] is None and route["fallbacks"] == []
    codex = {"agents": {"flows": {hf.KIND: {"runtime": "codex", "max_turns": 9}}}}
    cfg, problems = projectconfig.parse(codex)
    assert problems == []
    route = routing.flow_route(cfg, hf.KIND)
    assert route["full"]["provider"] == "codex" and route["full"]["max_turns"] == 9


@requires_db
def test_complete_release_queues_one_analysis(world, api):
    fake = api.fake
    _two_members(fake)
    _merge(fake, "acme/app", 34)
    fake.add_pull("acme/control", 35, sha=SHA, ref=BRANCH, base="main")
    run_sweep(world)
    run_sweep(world)
    (job,) = _analyses(api)
    assert job["state"] == "queued" and job["target"] == "acme/control#1"
    assert job["repo_id"] is None and job["runtime"] == "claude"
    packet = job["packet"]
    assert packet["min_protocol"] == protocol.HUMAN_FOLLOWUPS == 17
    assert packet["route"]["flow"] == hf.KIND and packet["route"]["fallbacks"] == []
    bundle = packet["bundle"]
    assert bundle["epic"] == "acme/control#1" and bundle["branch"] == BRANCH
    assert bundle["digest"].startswith("sha256:")
    assert [
        (r["repo"], r["number"], r["base"], r["state"]) for r in bundle["releases"]
    ] == [("acme/app", 34, "main", "MERGED"), ("acme/control", 35, "main", "OPEN")]
    ids = {s["id"] for s in bundle["sources"]}
    assert "issue:acme/control#1:comment:501" in ids
    assert {"pr:acme/app#34:body", "pr:acme/control#35:body"} <= ids
    # A push to the open release PR after capture creates nothing new.
    fake.pulls[("acme/control", 35)]["head"]["sha"] = "c" * 40
    run_sweep(world)
    assert [j["id"] for j in _analyses(api)] == [job["id"]]
    # A finished analysis is never queued again by a later sweep.
    with api.db.transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'succeeded' WHERE id = %s", (job["id"],))
    run_sweep(world)
    assert [(j["id"], j["state"]) for j in _analyses(api)] == [(job["id"], "succeeded")]


@requires_db
def test_partial_release_waits_then_queues_after_close(world, api):
    fake = api.fake
    _two_members(fake)
    _merge(fake, "acme/app", 34)
    # acme/control has its branch but no release PR yet.
    report = run_sweep(world)
    run_sweep(world)
    assert _analyses(api) == []
    assert (
        "acme/control#1: follow-up analysis waits for every release PR"
        in (report["notes"])
    )
    # The release itself is not held: the missing member gets its finalize.
    assert [r["repo_id"] for r in _finalizes(api)] == [CONTROL["id"]]
    _done(api)
    # A person closes the epic early; its last release PR then appears and
    # merges. The release flow never sees a closed epic again, but the
    # follow-up pass still reads the card's waiting release set.
    fake.issues[EPIC]["state"] = "closed"
    run_sweep(world)
    assert _analyses(api) == []
    _merge(fake, "acme/control", 35)
    run_sweep(world)
    run_sweep(world)
    (job,) = _analyses(api)
    assert job["state"] == "queued"
    assert [
        (r["repo"], r["number"], r["state"])
        for r in job["packet"]["bundle"]["releases"]
    ] == [("acme/app", 34, "MERGED"), ("acme/control", 35, "MERGED")]


@requires_db
def test_a_refused_replacement_set_is_retried_after_close(world, api):
    fake = api.fake
    _two_members(fake)
    _merge(fake, "acme/app", 34)
    fake.add_pull("acme/control", 35, sha=SHA, ref=BRANCH, base="main")
    run_sweep(world)
    (first,) = _analyses(api)
    # The open release PR is replaced while the bundle is refused (more than
    # 100 epic comments): the new set stays pending beside the first job.
    notes = fake.comments[EPIC]
    fake.comments[EPIC] = [
        {"id": 1000 + i, "user": {"login": "example-user"}, "body": f"note {i}"}
        for i in range(101)
    ]
    fake.pulls[("acme/control", 35)]["state"] = "closed"
    fake.add_pull("acme/control", 36, sha=SHA, ref=BRANCH, base="main")
    run_sweep(world)
    assert [j["id"] for j in _analyses(api)] == [first["id"]]
    # The epic closes before the refusal clears; the retry still reads it.
    fake.issues[EPIC]["state"] = "closed"
    run_sweep(world)
    assert [j["id"] for j in _analyses(api)] == [first["id"]]
    fake.comments[EPIC] = notes
    run_sweep(world)
    run_sweep(world)
    old, new = _analyses(api)
    assert old["id"] == first["id"] and new["state"] == "queued"
    assert [(r["repo"], r["number"]) for r in new["packet"]["bundle"]["releases"]] == [
        ("acme/app", 34),
        ("acme/control", 36),
    ]


@requires_db
def test_a_wrong_base_release_pr_defers_the_analysis(world, api):
    fake = api.fake
    _two_members(fake)
    _merge(fake, "acme/app", 34)
    # The release PR targets a branch the finalize flow never authorized:
    # its own base is not the expected one, so nothing is queued.
    fake.add_pull("acme/control", 35, sha=SHA, ref=BRANCH, base="develop")
    report = run_sweep(world)
    run_sweep(world)
    assert _analyses(api) == []
    assert (
        "acme/control#1: release PR acme/control#35 targets `develop`, not the "
        "authorized `main`" in report["notes"]
    )
    # Once `develop` is the repository's recorded default branch it is the
    # authorized target, and the analysis is queued against it.
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE github_repos SET default_branch = 'develop' WHERE id = %s",
            (CONTROL["id"],),
        )
    run_sweep(world)
    (job,) = _analyses(api)
    assert [(r["repo"], r["base"]) for r in job["packet"]["bundle"]["releases"]] == [
        ("acme/app", "main"),
        ("acme/control", "develop"),
    ]


@requires_db
def test_a_missing_replacement_after_an_analysis_is_retried_after_close(world, api):
    fake = api.fake
    _two_members(fake)
    _merge(fake, "acme/app", 34)
    fake.add_pull("acme/control", 35, sha=SHA, ref=BRANCH, base="main")
    run_sweep(world)
    (first,) = _analyses(api)
    # The open release PR is closed with no replacement yet: the partial set
    # stays pending beside the first job instead of being dropped.
    fake.pulls[("acme/control", 35)]["state"] = "closed"
    report = run_sweep(world)
    assert (
        "acme/control#1: follow-up analysis waits for every release PR"
        in (report["notes"])
    )
    assert [j["id"] for j in _analyses(api)] == [first["id"]]
    # The epic closes before the replacement appears; the retry still reads
    # the set and the new complete set gets its own analysis.
    fake.issues[EPIC]["state"] = "closed"
    run_sweep(world)
    assert [j["id"] for j in _analyses(api)] == [first["id"]]
    _merge(fake, "acme/control", 36)
    run_sweep(world)
    run_sweep(world)
    old, new = _analyses(api)
    assert old["id"] == first["id"] and new["state"] == "queued"
    assert [(r["repo"], r["number"]) for r in new["packet"]["bundle"]["releases"]] == [
        ("acme/app", 34),
        ("acme/control", 36),
    ]
    # The new set's record is no longer pending: later sweeps add nothing.
    with api.db.transaction() as conn:
        (row,) = conn.execute(
            "SELECT evidence FROM retry_state WHERE state_key LIKE 'human-followups:%'"
        ).fetchall()
    assert "pending" not in row["evidence"] and row["evidence"]["job"] == str(new["id"])
    run_sweep(world)
    assert [j["id"] for j in _analyses(api)] == [first["id"], new["id"]]


@requires_db
def test_a_failed_first_build_is_retried_after_close(world, api, monkeypatch):
    fake = api.fake
    _two_members(fake)
    _merge(fake, "acme/app", 34)
    _merge(fake, "acme/control", 35)
    build = hf.context.build_context

    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    # The first complete observation fails while building the job; the
    # release still closes the epic in the same sweep.
    monkeypatch.setattr(hf.context, "build_context", boom)
    report = run_sweep(world)
    assert (
        "acme/control#1: follow-up analysis failed (RuntimeError)" in (report["notes"])
    )
    assert fake.issues[EPIC]["state"] == "closed"
    assert _analyses(api) == []
    # The set was pending before construction: the closed epic gets it.
    monkeypatch.setattr(hf.context, "build_context", build)
    run_sweep(world)
    run_sweep(world)
    (job,) = _analyses(api)
    assert job["state"] == "queued"
    assert [
        (r["repo"], r["number"], r["state"])
        for r in job["packet"]["bundle"]["releases"]
    ] == [("acme/app", 34, "MERGED"), ("acme/control", 35, "MERGED")]


@requires_db
def test_analysis_queue_does_not_hold_release(api):
    fake = api.fake
    world = World(api, {**SCHEDULED, "automerge": {"target": [{"base": "main"}]}})
    _two_members(fake)
    _merge(fake, "acme/control", 35)
    fake.add_pull("acme/app", 34, sha=SHA, ref=BRANCH, base="main")
    report = run_sweep(world)
    (job,) = _analyses(api)
    assert report["epic_releases"] == [
        {
            "epic": "acme/control#1",
            "branch": BRANCH,
            "released": ["acme/control"],
            "pending": ["acme/app"],
        }
    ]
    # The open release PR is reviewed as before: its ready event queues the
    # review, which a runner below the analysis' protocol claims.
    pull = {
        "number": 34,
        "state": "open",
        "draft": False,
        "labels": [{"name": "autop"}],
        "head": {"sha": SHA, "ref": BRANCH, "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main"},
        "body": "",
    }
    r = api.webhook(
        "atc",
        "pull_request",
        {
            "action": "ready_for_review",
            "pull_request": pull,
            "repository": {"id": APP["id"], "full_name": "acme/app"},
            "sender": {"login": "bob", "type": "User"},
        },
    )
    assert r.status_code == 200, r.text
    info = world.who.post(world.who.ws("/runners"), json={"name": "old"}).json()
    old = RunnerClient(api, info["enrollment_token"])
    old_max = protocol.HUMAN_FOLLOWUPS - 1
    r = old.register(
        protocol_max=old_max,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude"],
    )
    assert r.status_code == 200, r.text
    review = old.claim(protocol_max=old_max).json()["job"]
    assert review["kind"] == "pr_review" and review["target"] == "acme/app#34"
    # With the review done and nothing else queued, the old runner never
    # receives the analysis; it stays queued.
    with api.db.transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'succeeded' WHERE kind <> %s", (hf.KIND,))
    assert old.claim(protocol_max=old_max).json().get("job") is None
    assert [j["state"] for j in _analyses(api)] == ["queued"]
    # The reviewer approves: the sweep merges the release PR itself, then
    # closes the epic and moves its card to Done while the unclaimable
    # analysis stays queued, once.
    _approve(api, 34)
    run_sweep(world)
    assert [w["number"] for w in fake.writes if w["what"] == "merge"] == [34]
    _merged(fake, "acme/app", 34)
    run_sweep(world)
    assert fake.issues[EPIC]["state"] == "closed"
    assert fake.card("acme", 1, "acme/control", 1)["status"] == "Done"
    assert [(j["id"], j["state"]) for j in _analyses(api)] == [(job["id"], "queued")]
