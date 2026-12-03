"""Control spec 023 US4: the plane settle of a post-release follow-up
analysis.

The US2 sweep queues the analysis over a two-repository release; a runner at
`HUMAN_FOLLOWUPS` claims it and reports. Valid proposals plan one
workspace-scoped `file_epic_human_followup` action per stable identity in the
terminal transaction; an explicit `[]` is a complete analysis; a foreign,
uncited or malformed report is rejected whole; an absent or failed report is
retried within the attempt cap and then signalled once on the epic, with no
`needs-human` and no release hold.
"""

from __future__ import annotations

import pytest

from atc import protocol
from atc.flows import human_followup_jobs as hf
from atc.flows import human_followup_results as hr
from tests.conftest import requires_db
from tests.test_human_followup_jobs import EPIC, _analyses, _merge, _two_members
from tests.test_sweep import SCHEDULED, fast_poll, run_sweep  # noqa: F401
from tests.world import SHA, World, run

BRANCH_PR = ("acme/control", 35)
TAG = "Create the v1.0 tag once both PRs merge."
LIVE = "Then run the live smoke test against api.acme.dev."
DNS = "Rotate DNS after release."


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


def _queued(world, api) -> dict:
    """The queued analysis over acme/app#34 (merged) and acme/control#35."""
    from tests.test_epic_release import BRANCH

    fake = api.fake
    _two_members(fake)
    _merge(fake, "acme/app", 34)
    fake.pulls[("acme/app", 34)]["body"] = f"Release notes.\n{TAG}\n{LIVE}"
    fake.add_pull(*BRANCH_PR, sha=SHA, ref=BRANCH, base="main")
    run_sweep(world)
    (job,) = _analyses(api)
    world.runner.register(
        protocol_max=protocol.HUMAN_FOLLOWUPS,
        repos_ready=["acme/app"],
        runtimes_ready=["claude"],
    )
    # Only the analysis is left to claim (a review, a clone).
    with api.db.transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'succeeded' WHERE kind <> %s", (hf.KIND,))
    return job | {"id": str(job["id"])}


def _claim(world) -> dict:
    claimed = world.runner.claim(protocol_max=protocol.HUMAN_FOLLOWUPS).json()["job"]
    assert claimed and claimed["kind"] == hf.KIND, claimed
    return claimed


def _proposal(**over) -> dict:
    return {
        "title": "Create the v1.0 release tag",
        "steps": "Tag the merged main of acme/app as v1.0 and push the tag.",
        "repo": "acme/app",
        "source_id": "pr:acme/app#34:body",
        "quote": TAG,
    } | over


def _report(job: dict, proposals: list, **over) -> dict:
    digest = job["packet"]["bundle"]["digest"]
    base = {"proposals": proposals, "empty": not proposals, "digest": digest}
    return {"run": run(True, result="")} | base | over


def _filings(world) -> list[dict]:
    return [a for a in world.actions() if a["kind"] == hr.ACTION]


def _labels(api) -> list[str]:
    return [label["name"] for label in api.fake.issues[EPIC].get("labels") or []]


def _signals(api) -> list[dict]:
    return [c for c in api.fake.comments.get(EPIC, []) if hr.SIGNAL in c["body"]]


@requires_db
def test_valid_proposals_plan_durable_actions(world, api):
    job = _queued(world, api)
    claimed = _claim(world)
    live = _proposal(
        title="Run the live smoke test",
        steps="Run the smoke suite against api.acme.dev after the release.",
        quote=LIVE,
    )
    r = world.report(claimed, _report(job, [_proposal(), live]))
    assert r.status_code == 200, r.text
    assert world.state(job["id"])["state"] == "succeeded"
    one, two = _filings(world)
    # Workspace- and project-scoped, one group per identity, planned with
    # the terminal state.
    for a in (one, two):
        assert str(a["workspace_id"]) == world.workspace_id
        assert str(a["project_id"]) == world.project
        assert str(a["job_id"]) == job["id"] and a["group_key"] == a["dedup_key"]
        assert a["repo_id"] == 8801 and a["number"] is None
        assert (
            a["dedup_key"]
            == f"human-followup:{world.project}:{a['payload']['identity']}"
        )
        assert a["payload"]["epic"] == "acme/control#1"
        assert a["payload"]["digest"] == job["packet"]["bundle"]["digest"]
        assert a["payload"]["releases"] == [
            {"repo": "acme/app", "number": 34, "base": "main"},
            {"repo": "acme/control", "number": 35, "base": "main"},
        ]
    assert [a["payload"]["quote"] for a in (one, two)] == [TAG, LIVE]
    assert one["payload"]["identity"] == hr.identity(
        "acme/control#1", "acme/app", _proposal()["title"], _proposal()["steps"]
    )
    assert one["payload"]["identity"] != two["payload"]["identity"]
    # A repeat sweep queues no second analysis and plans nothing more.
    run_sweep(world)
    run_sweep(world)
    assert [str(j["id"]) for j in _analyses(api)] == [job["id"]]
    assert len(_filings(world)) == 2
    assert _signals(api) == [] and "needs-human" not in _labels(api)


@requires_db
def test_empty_analysis_is_terminal(world, api):
    job = _queued(world, api)
    r = world.report(_claim(world), _report(job, []))
    assert r.status_code == 200, r.text
    state = world.state(job["id"])
    assert state["state"] == "succeeded" and state["note"].startswith("0 ")
    digest = job["packet"]["bundle"]["digest"]
    with api.db.transaction() as conn:
        (row,) = conn.execute(
            "SELECT workspace_id, evidence FROM retry_state WHERE scope = %s "
            "AND state_key = %s",
            (world.project, f"{hr.RESULT}acme/control#1:{digest}"),
        ).fetchall()
    assert str(row["workspace_id"]) == world.workspace_id
    assert row["evidence"] == {"job": job["id"], "complete": True, "identities": []}
    run_sweep(world)
    run_sweep(world)
    assert [(str(j["id"]), j["state"]) for j in _analyses(api)] == [
        (job["id"], "succeeded")
    ]
    assert _filings(world) == [] and _signals(api) == []
    assert "needs-human" not in _labels(api)


def _bundle() -> dict:
    return {
        "epic": "acme/control#1",
        "digest": "sha256:x",
        "releases": [{"repo": "acme/app", "number": 34, "base": "main"}],
        "sources": [
            {"id": "pr:acme/app#34:body", "text": f"{TAG}\n{LIVE}"},
            {"id": "issue:acme/control#1:comment:501", "text": DNS},
        ],
    }


REPOS = {
    "acme/app": (8801, "acme/app"),
    "acme/control": (8802, "acme/control"),
    "acme/other": (8803, "acme/other"),
}


def _detail(*proposals, **over) -> dict:
    items = list(proposals)
    return {"proposals": items, "empty": not items, "digest": "sha256:x"} | over


@pytest.mark.parametrize(
    "bad",
    [
        _detail(_proposal(repo="acme/other")),  # covered, but not in the release
        _detail(_proposal(repo="evil/app")),  # foreign
        _detail(_proposal(source_id="pr:acme/app#99:body")),  # unknown source
        _detail(_proposal(quote="Delete the production database.")),  # absent
        _detail(_proposal(source_id="issue:acme/control#1:comment:501")),  # elsewhere
        _detail(_proposal(title="x" * 121)),
        _detail(_proposal(steps="")),
        _detail(_proposal(extra="field")),
        _detail({k: v for k, v in _proposal().items() if k != "quote"}),
        _detail(_proposal(title=7)),
        _detail("not an object"),
        _detail(*[_proposal(title=f"Tag {n}") for n in range(11)]),
        _detail(_proposal(), empty=True),
        _detail(empty=False),
        _detail(_proposal(), digest="sha256:other"),
        {"empty": True, "digest": "sha256:x"},
        {"proposals": {"title": "x"}, "empty": False, "digest": "sha256:x"},
    ],
)
def test_invalid_reports_are_rejected_whole(bad):
    with pytest.raises(hr.Invalid):
        hr.validate(_bundle(), bad, REPOS)


def test_canonical_duplicates_collapse():
    spaced = _proposal(title="  Create the   v1.0 RELEASE tag ", quote="v1.0 tag")
    dns = _proposal(
        title="Rotate DNS",
        steps="Point api.acme.dev at the new VM.",
        repo="ACME/control",
        source_id="issue:acme/control#1:comment:501",
        quote=DNS,
    )
    found = hr.validate(
        _bundle(), _detail(_proposal(), spaced, dns, _proposal()), REPOS
    )
    assert [(p["repo"], p["quote"]) for p in found] == [
        ("acme/app", TAG),
        ("acme/control", DNS),
    ]
    assert found[1]["repo_id"] == 8802
    assert hr.validate(_bundle(), _detail(), REPOS) == []


@requires_db
def test_invalid_proposals_rejected_and_duplicates_collapsed(world, api):
    job = _queued(world, api)
    # One valid proposal beside a foreign one: nothing is planned.
    bad = [_proposal(), _proposal(title="Elsewhere", repo="evil/app")]
    r = world.report(_claim(world), _report(job, bad))
    assert r.status_code == 200, r.text
    state = world.state(job["id"])
    assert state["state"] == "failed" and "outside the release" in state["note"]
    assert _filings(world) == []
    (signal,) = _signals(api)
    assert "release is not held" in signal["body"]
    assert "needs-human" not in _labels(api)


@requires_db
def test_duplicate_actions_plan_one_filing(world, api):
    job = _queued(world, api)
    twice = [_proposal(), _proposal(title="create the v1.0  release tag")]
    r = world.report(_claim(world), _report(job, twice))
    assert r.status_code == 200, r.text
    assert world.state(job["id"])["state"] == "succeeded"
    (only,) = _filings(world)
    assert only["payload"]["title"] == _proposal()["title"]


@requires_db
def test_missing_result_is_visible_failure(world, api):
    job = _queued(world, api)
    # A succeeded report without proposals is never an empty analysis.
    with api.db.transaction() as conn:
        conn.execute("UPDATE jobs SET max_attempts = 3 WHERE id = %s", (job["id"],))
    failure = {"run": run(False), "note": "analyst response was not valid JSON"}
    for _ in range(2):  # retried within the attempt cap, no signal yet
        r = world.report(
            _claim(world), failure, "fail", retryable=True, effect_free=True
        )
        assert r.status_code == 200 and r.json()["job_state"] == "queued", r.text
        assert _signals(api) == []
    r = world.report(_claim(world), failure, "fail", retryable=True, effect_free=True)
    assert r.status_code == 200, r.text
    state = world.state(job["id"])
    assert state["state"] == "failed" and "not valid JSON" in state["note"]
    assert _filings(world) == []
    (signal,) = _signals(api)
    assert signal["body"].startswith("<!-- autop -->")
    assert "acme/app#34" in signal["body"] and "acme/control#35" in signal["body"]
    # Nonblocking: no needs-human, no second analysis, and the release flow
    # still reviews and closes as before (US2 `test_analysis_queue_does_not_
    # hold_release`); repeat sweeps post no second signal.
    assert "needs-human" not in _labels(api)
    run_sweep(world)
    run_sweep(world)
    assert [(str(j["id"]), j["state"]) for j in _analyses(api)] == [
        (job["id"], "failed")
    ]
    assert len(_signals(api)) == 1
    assert "needs-human" not in _labels(api)


@requires_db
def test_succeeded_report_without_proposals_is_not_empty(world, api):
    job = _queued(world, api)
    r = world.report(_claim(world), {"run": run(True)})
    assert r.status_code == 200, r.text
    state = world.state(job["id"])
    assert state["state"] == "failed" and "report rejected" in state["note"]
    assert _filings(world) == [] and len(_signals(api)) == 1
