"""Declared spec inputs on the runner protocol (control spec 005 US1).

A job whose pinned feature declares inputs (`inputs.json`) is offered only to
a claim negotiated at `protocol.SPEC_INPUTS`; a legacy four-document job stays
claimable by every runner. Split from `test_runner_protocol.py` for size.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.protocol import PROTOCOL_MAX
from tests.conftest import requires_db
from tests.runnerworld import API_REPO, _job_state, _runner

pytestmark = requires_db


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def test_the_range_keeps_every_earlier_feature_gate():
    from atc import protocol

    # Spec 027 raised the floor to 16, spec 023 took 17, spec 029 18 and
    # spec 035 19 (the project_audit kind), spec 045 22 (the
    # review_arbitration kind; 20 and 21 are spec 028's) and spec 042 the
    # ceiling to 23 (the interactive claim slot); the features keep
    # their minimums. Main released 10 (draft-first, C15) and 11
    # (cross-repository epic release, spec 012) first, so declared inputs
    # take 12. Spec 044 took 25 (setup_turn), spec 060 took 26 (epic findings),
    # spec 071 took 28 (additive epic context fields), spec 074 took 29
    # (comment_interpret), spec 077 took 30 (optional pre-review coverage),
    # spec 078 took 31 (direct epic story packets), pinned review specs took
    # 32, spec 079 took 33 (read-only sibling repositories), and specs 086/087
    # took 34 (optional Autop-blocker outcome evidence and runner tool reports),
    # spec 098 took 35 (release-ready blockers), spec 099 took 36 (optional
    # authoring item assignees, not gated), spec 101 took 37
    # (provider-independent pre-review effort and built-in review contract),
    # C101 took 38 (optional pre_review_follows, not gated), and spec 106
    # took 39 (the solo runner profile and repository directory).
    assert (protocol.PROTOCOL_MIN, protocol.PROTOCOL_MAX) == (16, 39)
    assert protocol.EPIC_DIRECT == 31
    assert protocol.REVIEW_SPEC == 32
    assert protocol.READ_REPOS == 33
    assert protocol.AUTOP_BLOCKERS == 34
    assert (protocol.RECOVER, protocol.REAP, protocol.CODEX_RETRO) == (4, 5, 7)
    assert (protocol.SERVICE_INFO, protocol.LOCAL_PRE_REVIEW) == (8, 9)
    assert (protocol.DRAFT_FIRST, protocol.CROSS_REPO_EPIC) == (10, 11)
    assert protocol.SPEC_INPUTS == 12
    assert protocol.negotiate(1, 15) is None and protocol.negotiate(1, 16) == 16
    assert protocol.negotiate(1, 18) == 18 and protocol.negotiate(1, 20) == 20
    assert protocol.negotiate(1, 22) == 22 and protocol.negotiate(1, 24) == 24
    assert protocol.negotiate(1, 25) == 25 and protocol.negotiate(1, 26) == 26
    assert protocol.negotiate(1, 27) == 27
    assert protocol.negotiate(1, 28) == 28
    assert protocol.negotiate(1, 30) == 30
    assert protocol.negotiate(1, 31) == 31
    assert protocol.negotiate(1, 32) == 32
    assert protocol.negotiate(1, 34) == 34
    assert protocol.negotiate(1, 35) == 35
    assert protocol.negotiate(1, 36) == 36
    assert protocol.negotiate(1, 37) == 37


_SPEC_SHA = "e" * 40


def _implement_with_spec(api, who, project, issue, feature, manifest_files):
    """An implement job pinned to `feature`; `manifest_files` (path → bytes)
    makes it declare inputs, None leaves the legacy four documents."""
    import hashlib
    import json

    fake = api.fake
    spec_line = f"Spec: acme/control@{_SPEC_SHA}:{feature}/spec.md#user-story-1"
    fake.issues[("acme/api", issue)] = {"number": issue, "body": spec_line}
    fake.files[("acme/control", _SPEC_SHA, f"{feature}/spec.md")] = (
        "### User Story 1\nDo it.\n"
    )
    if manifest_files is not None:
        files = [
            {"path": path, "sha256": hashlib.sha256(raw).hexdigest()}
            for path, raw in manifest_files.items()
        ]
        fake.files[("acme/control", _SPEC_SHA, f"{feature}/inputs.json")] = json.dumps(
            {"version": 1, "files": files}
        ).encode()
        for path, raw in manifest_files.items():
            fake.files[("acme/control", _SPEC_SHA, f"{feature}/{path}")] = raw
    r = who.post(
        who.ws(f"/projects/{project}/jobs"),
        json={"kind": "implement", "repo_id": API_REPO["id"], "issue": issue},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _claude_runner(api, who, name, protocol_max):
    _info, runner = _runner(api, who, name)
    r = runner.register(
        protocol_max=protocol_max,
        # Both project repos ready, so no prepare_repo job is planned for it.
        repos_ready=["acme/api", "acme/control"],
        runtimes_ready=["claude"],
    )
    assert r.status_code == 200, r.text
    return runner


def test_declared_input_jobs_require_protocol_12(runner_world):
    """Old runner / new plane: refused at the floor (16, spec 027), never
    offered. New runner: claimed with the declared inputs in `spec.files`."""
    api, alice, project = runner_world
    job = _implement_with_spec(
        api, alice, project, 7, "specs/005-x", {"inputs/tower.svg": b"<svg/>\n"}
    )
    for n, old in enumerate((1, 6, 8, 9, 10, 11)):
        _info, runner = _runner(api, alice, f"old{n}")
        assert runner.register(protocol_max=old).status_code == 426, old
    assert _job_state(alice, job["id"]) == "queued"
    new = _claude_runner(api, alice, "new", PROTOCOL_MAX)
    claimed = new.claim(protocol_max=PROTOCOL_MAX).json()["job"]
    assert claimed["job_id"] == job["id"] and claimed["protocol"] == PROTOCOL_MAX
    spec = claimed["packet"]["spec"]
    assert spec["files"]["inputs/tower.svg"] == "<svg/>\n"
    assert claimed["packet"]["min_protocol"] == 12


@pytest.mark.parametrize("runner_max", [PROTOCOL_MAX])
def test_legacy_four_document_jobs_stay_claimable_by_every_runner(
    runner_world, runner_max
):
    api, alice, project = runner_world
    # Creation now stores explicit review routes. Exercise an existing legacy
    # project here: no review means no draft-first feature gate in its packet.
    response = alice.patch(alice.ws(f"/projects/{project}"), json={"config": {}})
    assert response.status_code == 200, response.text
    job = _implement_with_spec(api, alice, project, 8, "specs/004-y", None)
    runner = _claude_runner(api, alice, f"r{runner_max}", runner_max)
    claimed = runner.claim(protocol_max=runner_max).json()["job"]
    assert claimed["job_id"] == job["id"]
    assert claimed["protocol"] == runner_max
    packet = claimed["packet"]
    assert "min_protocol" not in packet
    assert set(packet["spec"]["files"]) == {
        "spec.md",
        "plan.md",
        "tasks.md",
        "constitution.md",
    }
