# ruff: noqa: F811
"""The pinned spec on the pre-review and PR repair jobs (control C39, atc#54).

`pre_review`, `ci_fix`, `conflict_fix`, `address_review`, `apply_suggestion`
and `address_issue_comment` ship the worked issue's `spec` — implement's
object, declared inputs included — read from the control repo at the issue's
current pin, and require at least `protocol.REPAIR_SPEC`. Pre-review also
requires `protocol.PRE_REVIEW_BUILTIN`, even without a pinned spec.
"""

from __future__ import annotations

import pytest

from atc import protocol
from atc.flows.implement import CONSTITUTION_PATH
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.test_implement_jobs import (  # noqa: F401
    APP,
    CONTRACT,
    FEATURE,
    SHA,
    SPEC_LINE,
    SVG,
    _manifest,
    _packet,
    _pinned,
    _sha,
    alice,
    fast_poll,
)

pytestmark = requires_db

PR_SHA = "a" * 40
NEW_SHA = "e" * 40
KINDS = [
    "pre_review",
    "ci_fix",
    "conflict_fix",
    "address_review",
    "apply_suggestion",
    "address_issue_comment",
]


@pytest.fixture(autouse=True)
def _red_heads(api):
    """C51: a ci_fix is built only for a red (or unreadable) head rollup."""
    api.fake.default_conclusion = "FAILURE"


@pytest.fixture
def world(api, alice):
    """Issue 7 pinned with declared inputs; draft PR 12 closes it; a human
    review, a suggestion and an issue comment exist to address."""
    who, project = alice
    response = who.patch(
        who.ws(f"/projects/{project}"),
        json={
            "config": {
                "agents": {
                    "flows": {"pre_review": {"runtime": "codex", "model": "sol"}}
                }
            }
        },
    )
    assert response.status_code == 200, response.text
    fake = api.fake
    _pinned(
        api,
        _manifest(
            ("inputs/tower.svg", _sha(SVG)), ("contracts/content.md", _sha(CONTRACT))
        ),
        [("inputs/tower.svg", SVG), ("contracts/content.md", CONTRACT)],
    )
    fake.issues[("acme/app", 7)] |= {"labels": [], "state": "open"}
    # The same paths at another commit, or in the product repo, are never read.
    fake.files[("acme/control", "d" * 40, f"{FEATURE}/inputs/tower.svg")] = b"x"
    fake.files[("acme/app", SHA, f"{FEATURE}/inputs/tower.svg")] = b"x"
    fake.add_pull(
        "acme/app", 12, sha=PR_SHA, ref="feat/x", body="Closes #7", draft=True
    )
    fake.reviews[("acme/app", 12)] = [
        {
            "id": 504,
            "user": {"login": "bob"},
            "state": "CHANGES_REQUESTED",
            "body": "Match contracts/content.md.",
            "submitted_at": "2026-01-01T00:00:00Z",
        }
    ]
    fake.review_comments[("acme/app", 88)] = {
        "id": 88,
        "pull_request_url": "https://api.github.test/repos/acme/app/pulls/12",
        "path": "a.py",
        "line": 2,
        "side": "RIGHT",
        "body": "```suggestion\nTWO\n```",
    }
    fake.issue_comment_by_id[("acme/app", 99)] = {
        "id": 99,
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
        "user": {"login": "carol"},
        "body": "Why async?",
    }
    return who, project


BODIES = {
    "pre_review": {"pr": 12},
    "ci_fix": {"pr": 12},
    "conflict_fix": {"pr": 12},
    "address_review": {"pr": 12, "review_id": 504},
    "apply_suggestion": {"pr": 12, "comment_id": 88},
    "address_issue_comment": {"issue": 7, "comment_id": 99},
}


def _create(who, project, kind, **over):
    return who.post(
        who.ws(f"/projects/{project}/jobs"),
        json={"kind": kind, "repo_id": APP["id"], **BODIES[kind], **over},
    )


def _row(api, job_id):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT packet FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()


def _built(api, who, project, kind):
    response = _create(who, project, kind)
    assert response.status_code == 201, response.text
    return _row(api, response.json()["id"])["packet"]


def _contents_reads(api) -> list[str]:
    return [p for _, p in api.fake.requests if "/contents/" in p]


def _pinned_reads(api, sha: str, paths: set[str]) -> None:
    """Every contents read hit the control repo at `sha`, and each of
    `paths` was read there."""
    reads = api.fake.content_reads
    assert reads
    for repo, ref, path in reads:
        assert (repo, ref) == ("acme/control", sha), (repo, ref, path)
    assert {path for _, _, path in reads} >= paths


DOCUMENTS = {
    f"{FEATURE}/spec.md",
    f"{FEATURE}/plan.md",
    f"{FEATURE}/tasks.md",
    CONSTITUTION_PATH,
}


@pytest.mark.parametrize("kind", KINDS)
def test_a_followup_ships_the_implement_spec_with_declared_inputs(api, world, kind):
    who, project = world
    implement_spec = _packet(api, who, project)[1]["packet"]["spec"]
    api.fake.requests.clear()
    api.fake.content_reads.clear()
    packet = _built(api, who, project, kind)
    assert packet["spec"] == implement_spec
    files = packet["spec"]["files"]
    assert set(files) == {
        "spec.md",
        "plan.md",
        "tasks.md",
        "constitution.md",
        "inputs.json",
        "inputs/tower.svg",
        "contracts/content.md",
    }
    assert files["inputs/tower.svg"].encode() == SVG
    assert files["contracts/content.md"].encode() == CONTRACT
    assert packet["spec"]["ref_line"] == SPEC_LINE
    expected_protocol = (
        protocol.PRE_REVIEW_BUILTIN if kind == "pre_review" else protocol.REPAIR_SPEC
    )
    assert packet["min_protocol"] == expected_protocol
    # Each document and declared input, read in the control repo at the pin.
    _pinned_reads(
        api,
        SHA,
        DOCUMENTS
        | {
            f"{FEATURE}/inputs.json",
            f"{FEATURE}/inputs/tower.svg",
            f"{FEATURE}/contracts/content.md",
        },
    )
    # No token or credential rides in the packet.
    assert "ghs_" not in str(packet)


def test_the_pin_is_read_when_each_job_is_built(api, world):
    who, project = world
    first = _built(api, who, project, "ci_fix")
    assert first["spec"]["files"]["spec.md"].startswith("### User Story 2")
    new_line = f"Spec: acme/control@{NEW_SHA}:{FEATURE}/spec.md#user-story-2"
    api.fake.issues[("acme/app", 7)]["body"] = new_line
    api.fake.files[("acme/control", NEW_SHA, f"{FEATURE}/spec.md")] = (
        "### User Story 2 — Re-pinned\nRedraw it.\n"
    )
    api.fake.content_reads.clear()
    # The ci_fix ended: a live one would hold the branch from a conflict_fix.
    api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE kind = 'ci_fix'")
    second = _built(api, who, project, "conflict_fix")
    _pinned_reads(api, NEW_SHA, DOCUMENTS)
    assert second["spec"]["ref_line"] == new_line
    assert "Re-pinned" in second["spec"]["story_text"]
    # The new pin declares no inputs: the four documents, still gated.
    assert "inputs.json" not in second["spec"]["files"]
    assert second["min_protocol"] == protocol.REPAIR_SPEC


@pytest.mark.parametrize("kind", KINDS)
def test_an_old_control_repo_name_builds_every_followup(api, world, kind):
    who, project = world
    old_line = f"Spec: old-owner/control@{SHA}:{FEATURE}/spec.md#user-story-2"
    api.fake.issues[("acme/app", 7)]["body"] = old_line
    api.fake.repo_moved["old-owner/control"] = 8402
    api.fake.requests.clear()
    api.fake.content_reads.clear()
    packet = _built(api, who, project, kind)
    assert packet["spec"]["ref_line"] == SPEC_LINE
    assert api.fake.requests.count(("GET", "/repos/old-owner/control")) == 1
    assert not any(
        path.startswith("/repos/old-owner/control/contents/")
        for _, path in api.fake.requests
    )
    _pinned_reads(api, SHA, DOCUMENTS)


@pytest.mark.parametrize("kind", KINDS)
def test_a_foreign_repository_refuses_every_followup_with_implements_text(
    api, world, kind
):
    who, project = world
    body = f"Spec: stranger/specs@{SHA}:{FEATURE}/spec.md#user-story-2"
    api.fake.issues[("acme/app", 7)]["body"] = body
    api.fake.repo_moved["stranger/specs"] = 9999
    spec_error = _packet(api, who, project)[1]["packet"]["spec_error"]
    assert spec_error == (
        "the Spec: line names a repository that is not this project's control repo"
    )
    api.fake.requests.clear()
    response = _create(who, project, kind)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == spec_error
    assert api.fake.requests.count(("GET", "/repos/stranger/specs")) == 1
    assert not any(
        path.startswith("/repos/stranger/specs/contents/")
        for _, path in api.fake.requests
    )


def test_the_reviewer_anchor_accepts_a_short_pin(api, world):
    who, project = world
    api.fake.issues[("acme/app", 7)]["body"] = (
        f"Spec: @{SHA}:{FEATURE}/spec.md#user-story-2"
    )
    packet = _built(api, who, project, "pre_review")
    assert packet["spec"]["ref_line"] == SPEC_LINE
    anchor = "\n".join(packet["anchors"])
    assert f"Source: {SPEC_LINE}" in anchor
    assert "User Story 2" in anchor


def test_pre_review_reads_the_issue_the_pr_closes_over_the_named_one(api, world):
    """The PR's closing issue wins over the issue `_published` names; the
    named issue serves only a PR that closes none."""
    from atc.flows import followups
    from atc.store import WorkspaceStore

    who, project = world
    api.fake.issues[("acme/app", 8)] = {
        "number": 8,
        "body": "Unpinned.",
        "labels": [],
        "state": "open",
    }
    record = WorkspaceStore(api.db, who.workspace_id).project(project)
    svc = api.app.state.services
    api.fake.content_reads.clear()
    closing = followups.build(
        svc,
        record,
        {"kind": "pre_review", "repo_id": APP["id"], "number": 12, "issue": 8},
    )
    assert closing.packet["spec"]["ref_line"] == SPEC_LINE
    assert closing.packet["min_protocol"] == protocol.PRE_REVIEW_BUILTIN
    _pinned_reads(api, SHA, DOCUMENTS)
    api.fake.add_pull(
        "acme/app", 15, sha=PR_SHA, ref="feat/y", body="Closes #8", draft=True
    )
    unpinned = followups.build(
        svc,
        record,
        {"kind": "pre_review", "repo_id": APP["id"], "number": 15, "issue": 7},
    )
    assert "spec" not in unpinned.packet
    assert unpinned.packet["min_protocol"] == protocol.PRE_REVIEW_BUILTIN
    api.fake.add_pull("acme/app", 17, sha=PR_SHA, ref="feat/w", body="", draft=True)
    named = followups.build(
        svc,
        record,
        {"kind": "pre_review", "repo_id": APP["id"], "number": 17, "issue": 7},
    )
    assert named.packet["spec"]["ref_line"] == SPEC_LINE
    assert named.packet["min_protocol"] == protocol.PRE_REVIEW_BUILTIN
    unnamed = followups.build(
        svc, record, {"kind": "pre_review", "repo_id": APP["id"], "number": 17}
    )
    assert "spec" not in unnamed.packet
    assert unnamed.packet["min_protocol"] == protocol.PRE_REVIEW_BUILTIN


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (SPEC_LINE, "inputs.json"),
    ],
)
def test_a_spec_error_refuses_the_followup_with_implements_text(
    api, world, kind, body, reason
):
    who, project = world
    api.fake.issues[("acme/app", 7)]["body"] = body
    api.fake.files[("acme/control", SHA, f"{FEATURE}/inputs.json")] = b"not json"
    spec_error = _packet(api, who, project)[1]["packet"]["spec_error"]
    assert reason in spec_error
    api.fake.requests.clear()
    response = _create(who, project, kind)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == spec_error
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM jobs WHERE kind = %s", (kind,)
            ).fetchone()["n"]
            == 0
        )


@pytest.mark.parametrize("kind", KINDS)
def test_an_unpinned_issue_builds_the_followup_as_before(api, world, kind):
    who, project = world
    api.fake.issues[("acme/app", 7)]["body"] = "Plain issue, no pin."
    packet = _built(api, who, project, kind)
    assert "spec" not in packet or packet["spec"] is None
    if kind == "pre_review":
        assert packet["min_protocol"] == protocol.PRE_REVIEW_BUILTIN
    else:
        assert "min_protocol" not in packet
    assert not any(
        p.startswith("/repos/acme/control/contents/") for p in _contents_reads(api)
    )


def test_a_pr_without_a_closing_reference_uses_its_issue_branch(api, world):
    who, project = world
    api.fake.add_pull("acme/app", 13, sha=PR_SHA, ref="feat/issue-7", body="")
    response = _create(who, project, "ci_fix", pr=13)
    assert response.status_code == 201, response.text
    packet = _row(api, response.json()["id"])["packet"]
    assert packet["spec"]["ref_line"] == SPEC_LINE


def test_a_pr_closing_no_issue_ships_no_spec(api, world):
    who, project = world
    api.fake.add_pull("acme/app", 14, sha=PR_SHA, ref="feat/x", body="Tidy.")
    response = _create(who, project, "ci_fix", pr=14)
    assert response.status_code == 201, response.text
    packet = _row(api, response.json()["id"])["packet"]
    assert "spec" not in packet and "min_protocol" not in packet


def test_only_a_runner_that_stages_the_spec_claims_the_repair(api, world):
    who, project = world
    job = _create(who, project, "ci_fix").json()
    info = who.post(who.ws("/runners"), json={"name": "mini"}).json()
    runner = RunnerClient(api, info["enrollment_token"])
    runner.register(
        protocol_max=protocol.PROTOCOL_MAX,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude"],
    )
    old = protocol.REPAIR_SPEC - 1
    assert runner.claim(protocol_max=old).status_code == 426  # the floor, 16
    claimed = runner.claim(protocol_max=protocol.PROTOCOL_MAX).json()["job"]
    assert claimed["job_id"] == job["id"]
    assert claimed["packet"]["spec"]["ref_line"] == SPEC_LINE


def test_a_closing_reference_to_a_pull_request_ships_no_spec(api, world):
    """`Closes #N` naming another PR never stages that PR's quoted pin."""
    who, project = world
    api.fake.issues[("acme/app", 20)] = {
        "number": 20,
        "body": SPEC_LINE,
        "pull_request": {},
    }
    api.fake.add_pull("acme/app", 16, sha=PR_SHA, ref="feat/z", body="Fixes #20")
    response = _create(who, project, "ci_fix", pr=16)
    assert response.status_code == 201, response.text
    packet = _row(api, response.json()["id"])["packet"]
    assert "spec" not in packet and "min_protocol" not in packet
