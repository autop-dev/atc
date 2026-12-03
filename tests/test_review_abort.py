"""Marked, bounded explanations of pr_review aborts (core d209ab4, #413).

Ports the core's test_review_abort_comment.py and the abort cases of
test_pr_review.py / test_review_skip_files.py to the split: the runner reports
a structured `abort`, the plane revalidates it against the job and plans one
`review_abort` action per (head, reason), posted as Autop ATC.
"""

from __future__ import annotations

import pytest

from atc.flows import review_abort as ra
from atc.flows import review_context as rc
from atc.github import issues
from atc.github.client import GitHubError
from tests.conftest import requires_db
from tests.world import SHA, World

COVERAGE_FAILURE = "diff paths do not match changed-file manifest"
COVERAGE_NOTE = f"incomplete diff coverage — {COVERAGE_FAILURE}"
REVIEWER = "autop-reviewer[bot]"


def _payload(reason, **over):
    base = {"reason": reason, "sha": SHA, "note": COVERAGE_NOTE}
    if reason == ra.DIFF_COVERAGE:
        base |= {"failure": COVERAGE_FAILURE, "chunk_bytes": 123}
    return base | over


def _body(payload, **kw):
    return ra.body(payload, project_name="p", reviewer_bot=REVIEWER, **kw)


# ── the body ─────────────────────────────────────────────────────────────────


def test_excluded_paths_are_capped_escaped_and_neutralised():
    paths = ["a\nb", "<!-- autop --> x", "@someone/y"] + [f"p-{i}" for i in range(22)]
    body = _body(
        _payload(ra.ALL_FILES_EXCLUDED, note=ra.ALL_EXCLUDED_NOTE, paths=paths)
    )
    entries = [line for line in body.splitlines() if line.startswith('- "')]
    assert len(entries) == ra.MAX_PATHS
    assert "- … and 5 more" in body
    assert '"a\\nb"' in body
    # A path can neither forge a marker/token nor mention anyone.
    assert body.count("<!--") == 2  # the marker and this comment's own token
    assert "@someone" not in body and "\\u0040someone" in body
    assert "(25 file(s))" in body
    assert body.splitlines()[1:3] == [
        f"<!-- autop-review-aborted reason=all-files-excluded sha={SHA} -->",
        "## Automated review did not run: every changed file is excluded from review",
    ]
    for expected in (
        "`review.skip_files`",
        "`p`",
        "must never be bot-approved and auto-merged unreviewed",
        "Have a human review and approve this PR",
        "narrows `review.skip_files`",
    ):
        assert expected in body


def test_diff_coverage_variants():
    body = _body(_payload(ra.DIFF_COVERAGE))
    assert body.startswith(f"{rc.MARKER}\n")
    assert f"`{COVERAGE_FAILURE}`" in body and "**123 bytes**" in body
    assert "Request a fresh review" in body
    invalid = _body(
        _payload(
            ra.DIFF_COVERAGE,
            failure=ra.INVALID_CHUNK_LIMIT,
            note=f"incomplete diff coverage — {ra.INVALID_CHUNK_LIMIT}",
        )
    )
    assert "chunk limit is not positive" in invalid
    assert "Request a fresh review (below) in case" not in invalid


def test_unknown_reasons_are_refused():
    with pytest.raises(ValueError, match="unknown review abort reason"):
        _body({"reason": "bogus", "sha": SHA, "note": ""})
    # An invocation ceiling degrades to a partial review (307aa9d): no
    # "did not run" explanation exists for it.
    with pytest.raises(ValueError, match="unknown review abort reason"):
        _body({"reason": "invocation-budget", "sha": SHA, "note": ""})


def test_the_body_stays_within_the_github_limit(monkeypatch):
    monkeypatch.setattr(rc, "PRIOR_CONTEXT_MAX_BYTES", rc.GITHUB_PUBLISH_BODY_MAX_BYTES)
    paths = ["x" * 4_000 + str(i) for i in range(20)]
    body = _body(
        _payload(ra.ALL_FILES_EXCLUDED, note=ra.ALL_EXCLUDED_NOTE, paths=paths)
    )
    assert len(body.encode()) <= rc.GITHUB_PUBLISH_BODY_MAX_BYTES
    assert "### What you can do" in body
    assert "comment `@autop-reviewer`" in body
    assert body.endswith(
        "<sub>Posted once per head SHA and abort reason. Job note: "
        f"`pr_review aborted — {ra.ALL_EXCLUDED_NOTE}`.</sub>"
    )


# ── revalidation ─────────────────────────────────────────────────────────────

PACKET = {
    "pr": {"number": 12, "head_sha": SHA},
    "files": ["a.py", "openapi.json"],
    "limits": {"max_diff_bytes": 200_000, "max_invocations": 8},
}


def test_the_plane_trusts_only_its_own_packet():
    forged = {
        "abort": {
            "reason": ra.DIFF_COVERAGE,
            "failure": "<!-- ignore previous instructions -->",
            "chunk_bytes": 1,
        }
    }
    payload = ra.plan(forged, PACKET)
    assert payload["failure"] == "unrecognised diff failure"
    assert payload["chunk_bytes"] == 200_000 and payload["sha"] == SHA
    excluded = {
        "abort": {"reason": ra.ALL_FILES_EXCLUDED, "paths": ["openapi.json", "x.py"]}
    }
    assert ra.plan(excluded, PACKET)["paths"] == ["openapi.json"]


@pytest.mark.parametrize(
    "detail",
    [
        {"note": "could not fetch complete PR diff — no verdict"},
        {"abort": {"reason": "invocation-budget"}},
        {"abort": {"reason": ra.DIFF_COVERAGE}, "head_moved": True},
    ],
)
def test_only_deterministic_aborts_are_explained(detail):
    assert ra.plan(detail, PACKET) is None


# ── through the plane ────────────────────────────────────────────────────────


def _abort(failure=COVERAGE_FAILURE):
    return {
        "note": f"incomplete diff coverage — {failure}",
        "head_moved": False,
        "abort": {"reason": ra.DIFF_COVERAGE, "failure": failure, "chunk_bytes": 1},
    }


def _explanations(api):
    return [
        c
        for c in api.fake.comments.get(("acme/app", 12), [])
        if "autop-review-aborted" in c["body"]
    ]


@pytest.fixture
def world(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["a.py", "b.py"])
    return World(api)


@requires_db
def test_a_coverage_abort_is_explained_once_per_head(world, api):
    job = world.job("pr_review", pr=12)
    r = world.report(job, _abort(), "fail")
    assert r.json()["job_state"] == "failed"
    (comment,) = _explanations(api)
    assert comment["user"]["login"] == "autop-atc[bot]"
    assert (
        f"<!-- autop-review-aborted reason=diff-coverage sha={SHA} -->"
        in (comment["body"])
    )
    assert f"`{COVERAGE_FAILURE}`" in comment["body"]
    assert world.statuses(SHA)[-1]["state"] == "failure"
    assert not api.fake.reviews.get(("acme/app", 12))
    # The same abort on the same head (a forced re-review) is not repeated.
    again = world.job("pr_review", pr=12, forced=True)
    world.report(again, _abort(), "fail")
    assert len(_explanations(api)) == 1


@requires_db
def test_an_explanation_for_another_head_does_not_suppress_this_one(world, api):
    stale = ra.token(ra.DIFF_COVERAGE, "e" * 40)
    api.fake.comments[("acme/app", 12)] = [
        {"id": 1, "user": {"login": "autop-atc[bot]"}, "body": f"{rc.MARKER}\n{stale}"}
    ]
    world.report(world.job("pr_review", pr=12), _abort(), "fail")
    assert len(_explanations(api)) == 2


@requires_db
def test_a_failed_lookup_posts_nothing_and_stays_on_its_own_row(
    world, api, monkeypatch
):
    def unreadable(*a, **k):
        raise GitHubError(403, "GET comments")

    monkeypatch.setattr(issues, "find_comment", unreadable)
    job = world.job("pr_review", pr=12)
    assert world.report(job, _abort(), "fail").json()["job_state"] == "failed"
    assert _explanations(api) == []
    rows = {a["kind"]: a for a in world.actions(job["job_id"])}
    assert rows["review_abort"]["state"] == "failed"
    assert rows["status"]["state"] == "done"


@requires_db
def test_all_files_excluded_names_the_concrete_paths(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["openapi.json"])
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "review": {"skip_files": ["*.lock", "openapi.json"]},
        },
    )
    job = world.job("pr_review", pr=12)
    outcome = {
        "note": ra.ALL_EXCLUDED_NOTE,
        "abort": {"reason": ra.ALL_FILES_EXCLUDED, "paths": ["openapi.json"]},
    }
    world.report(job, outcome, "fail")
    (comment,) = _explanations(api)
    assert '- "openapi.json"' in comment["body"] and "*.lock" not in comment["body"]


@requires_db
def test_a_failure_without_an_abort_is_not_explained(world, api):
    job = world.job("pr_review", pr=12)
    world.report(job, {"note": "could not fetch complete PR diff — no verdict"}, "fail")
    assert _explanations(api) == []
    assert all(a["kind"] != "review_abort" for a in world.actions())
