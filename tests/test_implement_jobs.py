"""Plane side of `implement`: the packet the runner receives (D33).

The issue body and the pinned spec are read with the ATC App's installation
token; the spec only ever from the project's own control repo (the core's
`fetch_spec_files` guard against an issue-body-supplied repository).
"""

from __future__ import annotations

import httpx
import pytest

from atc.api import runner_v1
from atc.db import Rejected
from tests.conftest import requires_db
from tests.harness import RunnerClient

pytestmark = requires_db

ACME = {"id": 840, "login": "acme", "type": "Organization"}
APP = {"id": 8401, "full_name": "acme/app", "private": True}
CONTROL = {"id": 8402, "full_name": "acme/control", "private": True}
SHA = "c" * 40
SPEC_LINE = f"Spec: acme/control@{SHA}:specs/001-x/spec.md#user-story-2"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def alice(api):
    fake = api.fake
    fake.add_user("alice", 42)
    fake.set_role("acme", "alice", "admin")
    fake.add_board("acme", 1, "PVT_1")
    api.install_all(8410, ACME, [APP, CONTROL])
    who = api.sign_in("alice")
    body = {
        "name": "P",
        "slug": "p",
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": CONTROL["id"],
        "repo_ids": [APP["id"]],
        "config": {
            "question_mentions": {"acme/app": ["@alice"]},
            "prompt_appends": {"implement": "Use uv."},
        },
    }
    project = who.post(who.ws("/projects"), json=body).json()
    return who, project["id"]


def _implement(who, project, issue=7, **extra):
    return who.post(
        who.ws(f"/projects/{project}/jobs"),
        json={
            "kind": "implement",
            "repo_id": APP["id"],
            "issue": issue,
            "priority": "P1",
            **extra,
        },
    )


def _packet(api, who, project, **job):
    r = _implement(who, project, **job)
    assert r.status_code == 201, r.text
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT packet, kind, mutating, runtime, repo_id FROM jobs WHERE id = %s",
            (r.json()["id"],),
        ).fetchone()
    return r.json(), row


def test_packet_carries_issue_route_conventions_and_project_config(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "Do the thing"}
    job, row = _packet(api, who, project)
    assert job["kind"] == "implement" and job["target"] == "acme/app#7"
    packet = row["packet"]
    assert packet["issue"] == {"number": 7, "body": "Do the thing"}
    assert packet["branch"] == "feat/issue-7"
    assert packet["route"]["full"] == {
        "provider": "claude",
        "model": "opus",
        "thinking_tokens": 0,
        "effort": None,
        "max_turns": 140,
        "extra_args": [],
        "profile": "",
        "backend": "",
    }
    assert packet["route"]["timeout_seconds"] == 3600
    assert packet["route"]["cheap"] is None and packet["route"]["fallbacks"] == []
    assert packet["conventions"]["label"] == "autop"
    assert packet["question_mentions"] == ["@alice"]
    assert packet["prompt_append"] == "Use uv."
    assert packet["spec"] is None and packet["spec_error"] == ""
    assert row["mutating"] is True and row["runtime"] == "claude"


@pytest.mark.parametrize("blocker_repo", ["acme/app", "acme/control"])
def test_ready_blocker_gates_the_job_to_protocol_35(
    api, alice, monkeypatch, blocker_repo
):
    from atc import protocol

    who, project = alice
    _labelled(api, "P1")
    api.fake.enforce_repository_scope = True
    api.fake.dependencies[("acme/app", 7)] = [
        {
            "number": 8,
            "state": "open",
            "labels": [{"name": "release-ready"}],
            "repository_url": f"https://api.github.com/repos/{blocker_repo}",
        }
    ]
    dependencies = api.fake._dependencies

    def visible_dependencies(bearer, path, method, request):
        # GitHub omits private sibling blockers outside the token's scope.
        if method == "GET" and api.fake._authorised(bearer, blocker_repo) is None:
            return httpx.Response(200, json=[])
        return dependencies(bearer, path, method, request)

    monkeypatch.setattr(api.fake, "_dependencies", visible_dependencies)

    _, row = _packet(api, who, project)

    assert row["packet"]["min_protocol"] == protocol.READY_BLOCKER == 35


def test_job_without_open_blockers_keeps_its_protocol(api, alice):
    who, project = alice
    _labelled(api, "P1")
    api.fake.dependencies[("acme/app", 7)] = [{"number": 8, "state": "closed"}]

    _, row = _packet(api, who, project)

    assert "min_protocol" not in row["packet"]


def test_blocker_without_state_gates_the_job_to_protocol_35(api, alice):
    from atc import protocol

    who, project = alice
    _labelled(api, "P1")
    api.fake.dependencies[("acme/app", 7)] = [
        {"number": 8, "labels": [{"name": "release-ready"}]}
    ]

    _, row = _packet(api, who, project)

    assert row["packet"]["min_protocol"] == protocol.READY_BLOCKER == 35


@pytest.mark.parametrize("failure", ["github", "json", "non-list"])
def test_unreadable_blockers_gate_the_job_to_protocol_35(
    api, alice, monkeypatch, failure
):
    from atc import protocol
    from atc.github import issues
    from atc.github.client import GitHubError

    who, project = alice
    _labelled(api, "P1")

    def unreadable(*_args, **_kwargs):
        if failure == "github":
            raise GitHubError(503, "native blockers")
        if failure == "json":
            raise ValueError("native blockers")
        return {"not": "a list"}

    monkeypatch.setattr(issues, "blocked_by", unreadable)
    _, row = _packet(api, who, project)

    assert row["packet"]["min_protocol"] == protocol.READY_BLOCKER == 35


def test_a_pinned_spec_is_read_from_the_control_repo_at_the_pinned_sha(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": f"Story\n\n{SPEC_LINE}\n"}
    api.fake.files[("acme/control", SHA, "specs/001-x/spec.md")] = (
        "# Spec\n\n### User Story 2 — Export\nDo export.\n\n### User Story 3\nNo.\n"
    )
    api.fake.files[("acme/control", SHA, "specs/001-x/tasks.md")] = "- T1 [US2]\n"
    _, row = _packet(api, who, project)
    spec = row["packet"]["spec"]
    assert spec["ref_line"] == SPEC_LINE and spec["story"] == 2
    assert spec["story_text"].startswith("### User Story 2 — Export")
    assert "User Story 3" not in spec["story_text"]
    assert spec["files"]["tasks.md"] == "- T1 [US2]\n"
    assert spec["files"]["plan.md"] == "" and spec["files"]["constitution.md"] == ""


@pytest.mark.parametrize("answer", ["different-id", "not-found"])
def test_another_repository_id_or_404_is_refused(api, alice, answer):
    who, project = alice
    evil = f"Spec: attacker/evil@{SHA}:specs/x/spec.md#user-story-1"
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": evil}
    if answer == "different-id":
        api.fake.repo_moved["attacker/evil"] = 9999
    _, row = _packet(api, who, project)
    assert row["packet"]["spec"] is None
    assert row["packet"]["spec_error"] == (
        "the Spec: line names a repository that is not this project's control repo"
    )
    assert api.fake.requests.count(("GET", "/repos/attacker/evil")) == 1
    assert not any(
        path.startswith("/repos/attacker/evil/contents/")
        for _, path in api.fake.requests
    )


def test_a_short_pin_resolves_against_the_control_repo(api, alice):
    who, project = alice
    _pinned(api, None)
    short = f"Spec: @{SHA}:{FEATURE}/spec.md#user-story-2"
    api.fake.issues[("acme/app", 7)]["body"] = short
    _, row = _packet(api, who, project)
    packet = row["packet"]
    assert packet["spec_error"] == ""
    assert packet["spec"]["story"] == 2
    assert packet["spec"]["files"]["spec.md"].startswith("### User Story 2")
    assert set(packet["spec"]["files"]) == {
        "spec.md",
        "plan.md",
        "tasks.md",
        "constitution.md",
    }
    assert packet["spec"]["ref_line"] == SPEC_LINE
    assert ("GET", "/repos/acme/control") not in api.fake.requests


def test_the_current_name_needs_no_repository_read(api, alice):
    who, project = alice
    _pinned(api, None)
    _, row = _packet(api, who, project)
    assert row["packet"]["spec_error"] == ""
    assert ("GET", "/repos/acme/control") not in api.fake.requests


def test_an_old_control_repo_name_resolves_by_id(api, alice):
    who, project = alice
    _pinned(api, None)
    old = f"Spec: old-owner/control@{SHA}:{FEATURE}/spec.md#user-story-2"
    api.fake.issues[("acme/app", 7)]["body"] = old
    api.fake.repo_moved["old-owner/control"] = CONTROL["id"]
    _, row = _packet(api, who, project)
    packet = row["packet"]
    assert packet["spec_error"] == ""
    assert packet["spec"]["ref_line"] == SPEC_LINE
    assert packet["spec"]["files"]["spec.md"].startswith("### User Story 2")
    assert api.fake.requests.count(("GET", "/repos/old-owner/control")) == 1
    assert not any(
        path.startswith("/repos/old-owner/control/contents/")
        for _, path in api.fake.requests
    )
    assert api.fake.content_reads
    assert {repo for repo, _, _ in api.fake.content_reads} == {"acme/control"}


def test_a_refused_repository_read_cannot_verify(api, alice):
    who, project = alice
    old = f"Spec: old-owner/control@{SHA}:{FEATURE}/spec.md#user-story-2"
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": old}
    api.fake.repo_meta_errors["old-owner/control"] = 403
    _, row = _packet(api, who, project)
    assert row["packet"]["spec"] is None
    assert row["packet"]["spec_error"] == (
        "the Spec: line's repository could not be verified (GitHub answered 403)"
    )
    assert not api.fake.content_reads


def test_an_outage_verifying_a_repository_creates_no_job(api, alice):
    who, project = alice
    old = f"Spec: old-owner/control@{SHA}:{FEATURE}/spec.md#user-story-2"
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": old}
    api.fake.repo_meta_errors["old-owner/control"] = 503
    assert _implement(who, project).status_code == 502
    assert _jobs(who) == []


def test_an_unreachable_pinned_spec_is_a_spec_error(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": SPEC_LINE}
    _, row = _packet(api, who, project)
    assert "unreachable" in row["packet"]["spec_error"]


def _jobs(who):
    return who.get(who.ws("/jobs")).json()


def _refusal(who, project, issue=7):
    r = _implement(who, project, issue=issue)
    assert r.status_code == 422, r.text
    assert _jobs(who) == []
    return r.json()["detail"]


def _labelled(api, *labels, number=7, **extra):
    api.fake.issues[("acme/app", number)] = {
        "number": number,
        "body": "Do the thing",
        "labels": [{"name": n} for n in labels],
        **extra,
    }


def _epic(number, *labels, repo="acme/control"):
    return {
        "number": number,
        "state": "open",
        "body": "",
        "labels": [{"name": n} for n in labels],
        "repository_url": f"https://api.github.com/repos/{repo}",
    }


def _build(api, who, project, number=7, **kwargs):
    from atc.flows import implement
    from atc.store import WorkspaceStore

    p = WorkspaceStore(api.db, who.workspace_id).project(project)
    return implement.build_job(
        api.app.state.services,
        p,
        kwargs.pop("repo_id", APP["id"]),
        number,
        "P1",
        **kwargs,
    )


@pytest.mark.parametrize("label", ["needs-human", "human-task", "blocked-on-question"])
def test_build_job_refuses_each_hold_label_and_human_task_epic(api, alice, label):
    """Spec 026 S2.2: every builder path refuses a held issue, naming the hold
    and the action; the labels come from the issue read the builder makes."""
    who, project = alice
    _labelled(api, "P1", label)
    assert _refusal(who, project) == (
        f"#7 carries the {label} label — remove it and return the card to Todo "
        "before re-running"
    )
    # Several holds: the first of needs-human, human-task, blocked-on-question.
    _labelled(api, "blocked-on-question", "human-task", "needs-human")
    before = list(api.fake.requests)
    assert "the needs-human label" in _refusal(who, project)
    reads = [p for _, p in api.fake.requests[len(before) :] if "/issues/7" in p]
    assert reads == ["/repos/acme/app/issues/7"]  # the build's one issue read
    # The root epic (≤ 3 hops up) carries human-task; the issue itself is clear.
    _labelled(api, "P1")
    api.fake.issues[("acme/app", 60)] = _epic(60, "epic", repo="acme/app")
    api.fake.parents[("acme/app", 7)] = _epic(60, "epic", repo="acme/app")
    api.fake.parents[("acme/app", 60)] = _epic(50, "epic", "human-task")
    assert _refusal(who, project) == (
        "#7 belongs to human-task epic acme/control#50 — no new implement run; "
        "to lift the hold, remove the human-task label from acme/control#50 and "
        "return the card to Todo before re-running"
    )


@pytest.mark.parametrize("fault", ["unavailable", "refused", "malformed", "not-json"])
def test_build_job_refuses_when_holds_are_unreadable(api, alice, monkeypatch, fault):
    """Spec 026 S2.3: unknown is not clear — an unreadable issue or parent
    chain refuses, while `intake.human_task_epic`'s walk stays fail-open."""
    from atc.github import reads
    from atc.github.client import GitHubError, GitHubUnavailable

    who, project = alice
    assert _refusal(who, project, issue=404) == (
        "could not verify the holds on #404 (issue unreadable); no new implement run"
    )
    # A label list that cannot be read is not an empty one.
    for labels in ([{}], [{"name": "P1"}, {"name": None}], ["needs-human"], None):
        _labelled(api)
        api.fake.issues[("acme/app", 7)]["labels"] = labels
        assert _refusal(who, project) == (
            "could not verify the holds on #7 (issue unreadable); no new implement run"
        )
    _labelled(api, "P1")
    gh = api.app.state.services.github
    with monkeypatch.context() as m:
        read = gh.request

        def issue_down(method, path, **kw):
            if path == "/repos/acme/app/issues/7":
                raise GitHubUnavailable(503, "issue")
            return read(method, path, **kw)

        m.setattr(gh, "request", issue_down)
        assert _refusal(who, project) == (
            "could not verify the holds on #7 (issue unreadable); no new implement run"
        )
    with monkeypatch.context() as m:
        read = gh.request

        def issue_not_json(method, path, **kw):
            if path == "/repos/acme/app/issues/7":
                return httpx.Response(200, content=b"{not json")
            return read(method, path, **kw)

        m.setattr(gh, "request", issue_not_json)
        assert _refusal(who, project) == (
            "could not verify the holds on #7 (issue unreadable); no new implement run"
        )
        # The exempt exact-SHA recovery still raises, as before.
        with pytest.raises(ValueError):
            _build(
                api,
                who,
                project,
                recover={"sha": "a" * 40, "branch": "feat/issue-7", "runner_id": "r1"},
            )
    if fault == "malformed":
        api.fake.parents[("acme/app", 7)] = {"title": "no number"}
    elif fault == "not-json":
        original = gh.request

        def request(method, path, **kw):
            if path.endswith("/parent"):
                return httpx.Response(200, content=b"{not json")
            return original(method, path, **kw)

        monkeypatch.setattr(gh, "request", request)
    else:
        original = gh.request
        error = (
            GitHubUnavailable(503, "parent")
            if fault == "unavailable"
            else GitHubError(403, "parent")
        )

        def request(method, path, **kw):
            if path.endswith("/parent"):
                raise error
            return original(method, path, **kw)

        monkeypatch.setattr(gh, "request", request)
    assert _refusal(who, project) == (
        "could not verify the holds on #7 (parent lookup failed); no new implement run"
    )
    token = api.app.state.services.apps["atc"].installation_token(8410).token
    assert reads.root_epic(gh, token, "acme/app", 7) is None
    with pytest.raises(GitHubError):
        reads.root_epic(gh, token, "acme/app", 7, strict=True)


@pytest.mark.parametrize("number", [True, 1.5, "50", 0, -3, None])
def test_build_job_refuses_a_parent_with_a_malformed_number(api, alice, number):
    """Spec 026 FR-007: a parent number that is not a positive integer is a
    malformed parent, not issue #1 — the strict walk does not coerce it."""
    from atc.github import reads
    from atc.github.client import GitHubError

    who, project = alice
    _labelled(api, "P1")
    api.fake.parents[("acme/app", 7)] = {**_epic(50, "epic"), "number": number}
    assert _refusal(who, project) == (
        "could not verify the holds on #7 (parent lookup failed); no new implement run"
    )
    gh = api.app.state.services.github
    token = api.app.state.services.apps["atc"].installation_token(8410).token
    with pytest.raises(GitHubError, match="malformed issue parent"):
        reads.root_epic(gh, token, "acme/app", 7, strict=True)


@pytest.mark.parametrize("url", [42, True, ["acme", "app"], {"full_name": "acme/app"}])
def test_build_job_refuses_a_parent_with_a_malformed_repository(api, alice, url):
    """Spec 026 FR-007: a parent whose repository URL is not a string is a
    malformed parent (the holds could not be verified), not a server error."""
    from atc.github import reads
    from atc.github.client import GitHubError

    who, project = alice
    _labelled(api, "P1")
    api.fake.parents[("acme/app", 7)] = {**_epic(50, "epic"), "repository_url": url}
    assert _refusal(who, project) == (
        "could not verify the holds on #7 (parent lookup failed); no new implement run"
    )
    gh = api.app.state.services.github
    token = api.app.state.services.apps["atc"].installation_token(8410).token
    with pytest.raises(GitHubError, match="malformed issue parent"):
        reads.root_epic(gh, token, "acme/app", 7, strict=True)
    assert reads.root_epic(gh, token, "acme/app", 7) is None


@pytest.mark.parametrize(
    "url", ["absent", None, "", "acme", "https://api.github.com/repos//app"]
)
def test_build_job_refuses_a_parent_without_its_repository(
    api, alice, url, monkeypatch
):
    """Spec 026 FR-007: a parent that does not name its repository is not
    guessed to live in the current one — a cross-repository parent's chain
    would then end on a 404 there and read as unheld."""
    import httpx

    from atc.github import reads
    from atc.github.client import GitHubError

    who, project = alice
    _labelled(api, "P1")
    parent = _epic(50, "epic")
    if url == "absent":
        del parent["repository_url"]
    else:
        parent["repository_url"] = url
    api.fake.parents[("acme/control", 50)] = _epic(1, "human-task")
    gh = api.app.state.services.github
    original = gh.request

    def request(method, path, **kw):
        if path == "/repos/acme/app/issues/7/parent":
            return httpx.Response(200, json=parent)
        return original(method, path, **kw)

    monkeypatch.setattr(gh, "request", request)
    assert _refusal(who, project) == (
        "could not verify the holds on #7 (parent lookup failed); no new implement run"
    )
    token = api.app.state.services.apps["atc"].installation_token(8410).token
    with pytest.raises(GitHubError, match="malformed issue parent"):
        reads.root_epic(gh, token, "acme/app", 7, strict=True)


@pytest.mark.parametrize(
    "labels", ["absent", None, "human-task", [{}], [{"name": "epic"}, {"name": ""}]]
)
@pytest.mark.parametrize("hop", ["root", "middle"])
def test_build_job_refuses_when_parent_labels_are_unreadable(
    api, alice, monkeypatch, labels, hop
):
    """Spec 026 FR-007: a parent whose label list is missing or malformed is
    not a parent without `human-task` — at any hop of the walk; the
    fail-open walk of `intake.human_task_epic` still reads it as clear."""
    import httpx

    from atc.github import reads

    who, project = alice
    _labelled(api, "P1")
    api.fake.issues[("acme/app", 60)] = _epic(60, "epic", repo="acme/app")
    middle, root = _epic(60, "epic", repo="acme/app"), _epic(50, "epic")
    broken = root if hop == "root" else middle
    if labels == "absent":
        del broken["labels"]
    else:
        broken["labels"] = labels
    api.fake.parents[("acme/app", 7)] = middle
    api.fake.parents[("acme/app", 60)] = root
    gh = api.app.state.services.github
    if labels == "absent":
        original = gh.request

        def request(method, path, **kw):
            parent = {"/repos/acme/app/issues/7/parent": middle}.get(path)
            parent = parent or {"/repos/acme/app/issues/60/parent": root}.get(path)
            if parent is not None:  # the fake would add an empty list
                return httpx.Response(200, json=parent)
            return original(method, path, **kw)

        monkeypatch.setattr(gh, "request", request)
    assert _refusal(who, project) == (
        "could not verify the holds on #7 (parent lookup failed); no new implement run"
    )
    token = api.app.state.services.apps["atc"].installation_token(8410).token
    assert reads.root_epic(gh, token, "acme/app", 7)["ref"] == "acme/control#50"


def test_build_job_unheld_issue_and_recovery_are_unchanged(api, alice, monkeypatch):
    """Spec 026 S2.4/S2.5: an unheld issue builds the same job whatever its
    other labels; a recovery is exempt; the existing refusals keep their
    place ahead of the hold gate."""
    from atc import protocol
    from atc.flows import credential_recovery

    who, project = alice
    _labelled(api)
    plain = _build(api, who, project)
    _labelled(api, "P1", "autop", "another-hold")
    labelled = _build(api, who, project)
    assert (
        plain.idempotency_key == labelled.idempotency_key == f"implement:{APP['id']}#7"
    )
    assert plain.packet == labelled.packet
    assert "epic_direct" not in plain.packet
    assert set(plain.packet) - {"min_protocol"} == {
        "issue",
        "priority",
        "branch",
        "base",
        "epic",
        "route",
        "prompt_append",
        "question_mentions",
        "spec",
        "spec_error",
        "conventions",
        "owned_branch_heads",
        "resume",
        "timeout_attempt",
        "timeout_durations",
        "timeout_last_gate",
    }
    assert plain.packet["issue"] == {"number": 7, "body": "Do the thing"}
    assert (plain.target, plain.kind, plain.mutating) == (
        "acme/app#7",
        "implement",
        True,
    )
    # The no-agent exact-SHA recovery of a held issue still builds.
    _labelled(api, "needs-human", "human-task", "blocked-on-question")
    recovery = _build(
        api,
        who,
        project,
        recover={"sha": "a" * 40, "branch": "feat/issue-7", "runner_id": "r1"},
    )
    assert recovery.packet["min_protocol"] == protocol.RECOVER
    assert recovery.packet["recover"] == {"sha": "a" * 40, "branch": "feat/issue-7"}
    # Existing refusals come first: repo outside the project, pending
    # recovery, pull-request number.
    with pytest.raises(Rejected, match="one of the project's repositories"):
        _build(api, who, project, repo_id=999999)
    with monkeypatch.context() as m:
        m.setattr(credential_recovery, "pending", lambda *a: {"sha": "a" * 40})
        with pytest.raises(Rejected, match="exact-SHA credential recovery"):
            _build(api, who, project)
    _labelled(api, "needs-human", number=9, pull_request={})
    with pytest.raises(Rejected, match="is a pull request"):
        _build(api, who, project, number=9)


def test_a_pull_request_number_is_refused(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 9)] = {"number": 9, "body": "x", "pull_request": {}}
    assert _implement(who, project, issue=9).status_code == 422


def test_github_outage_creates_no_job(api, alice):
    """Spec 026 FR-007: no token means unread holds — a refusal, not a 502;
    the exempt exact-SHA recovery still raises the outage."""
    from atc.github.client import GitHubUnavailable

    who, project = alice
    api.fake.down = True
    api.app.state.services.apps["atc"].forget(8410)
    assert _refusal(who, project) == (
        "could not verify the holds on #7 (issue unreadable); no new implement run"
    )
    with pytest.raises(GitHubUnavailable):
        _build(
            api,
            who,
            project,
            recover={"sha": "a" * 40, "branch": "feat/issue-7", "runner_id": "r1"},
        )
    api.fake.down = False
    assert who.get(who.ws("/jobs")).json() == []


def test_the_same_issue_is_one_job_until_it_ends(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "x"}
    first = _implement(who, project).json()
    second = _implement(who, project).json()
    assert first["id"] == second["id"]


def test_a_runner_claims_the_implement_job_and_can_get_its_token(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "x"}
    _implement(who, project)
    info = who.post(who.ws("/runners"), json={"name": "mini"}).json()
    runner = RunnerClient(api, info["enrollment_token"])
    runner.register(repos_ready=["acme/app", "acme/control"], runtimes_ready=["claude"])
    packet = runner.claim().json()["job"]
    assert packet["kind"] == "implement" and packet["repo"]["full_name"] == "acme/app"
    assert packet["packet"]["issue"]["number"] == 7
    assert packet["mutating"] is True
    assert runner.lease(packet, "token").status_code == 200


def test_a_runner_without_the_runtime_does_not_get_implement(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "x"}
    _implement(who, project)
    info = who.post(who.ws("/runners"), json={"name": "codexonly"}).json()
    runner = RunnerClient(api, info["enrollment_token"])
    runner.register(repos_ready=["acme/app", "acme/control"], runtimes_ready=["codex"])
    assert runner.claim().json()["job"] is None


def _prior_attempt(api, who, project, key, outcome, *, state="failed"):
    import json
    import uuid

    job_id = str(uuid.uuid4())
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
            "target, priority, state, repo_id) VALUES (%s, %s, %s, %s, 'implement', "
            "'t', 'P1', %s, %s)",
            (job_id, who.workspace_id, project, key, state, APP["id"]),
        )
        conn.execute(
            "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, "
            "state, outcome) VALUES (gen_random_uuid(), %s, %s, 1, 'r', %s, %s)",
            (who.workspace_id, job_id, state, json.dumps(outcome)),
        )


def test_the_packet_carries_what_earlier_attempts_left(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "x"}
    key = f"implement:{APP['id']}#7"
    _prior_attempt(
        api,
        who,
        project,
        f"{key}:terminal:1",
        {
            "branch_owner": "runner",
            "branch_head": "a" * 40,
            "resume_attempts_used": 1,
            "run": {"subtype": "timeout"},
        },
    )
    _, row = _packet(api, who, project)
    packet = row["packet"]
    assert packet["owned_branch_heads"] == ["a" * 40]
    assert packet["resume"] == {"attempts_left": 1, "max_turns": 120}
    assert packet["timeout_attempt"] == 2


def test_a_fresh_issue_has_a_full_budget_and_no_owned_heads(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "x"}
    _, row = _packet(api, who, project)
    assert row["packet"]["owned_branch_heads"] == []
    assert row["packet"]["resume"]["attempts_left"] == 2
    assert row["packet"]["timeout_attempt"] == 1


# ── declared spec inputs (control spec 005, US1) ─────────────────────────────

FEATURE = "specs/001-x"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1"/></svg>\n'
CONTRACT = "# Contract \u2014 tower\r\n\r\nKeep CRLF and \ufeffthis.\n".encode()


def _sha(raw: bytes) -> str:
    import hashlib

    return hashlib.sha256(raw).hexdigest()


def _manifest(*entries, **over) -> bytes:
    import json

    doc = {"version": 1, "files": [{"path": p, "sha256": h} for p, h in entries]}
    return json.dumps(doc | over).encode()


def _pinned(api, manifest: bytes | None, files=()):
    """A pinned story whose feature declares `files` ((path, bytes) pairs)."""
    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": SPEC_LINE}
    fake.files[("acme/control", SHA, f"{FEATURE}/spec.md")] = (
        "### User Story 2 — Tower\nDraw it.\n"
    )
    if manifest is not None:
        fake.files[("acme/control", SHA, f"{FEATURE}/inputs.json")] = manifest
    for path, raw in files:
        fake.files[("acme/control", SHA, f"{FEATURE}/{path}")] = raw


@pytest.mark.parametrize(
    ("suffix", "prepare"),
    [
        (
            f"{SHA}:specs/x/../x/spec.md#user-story-2",
            lambda _api: None,
        ),
        (
            f"{'c' * 39}:{FEATURE}/spec.md#user-story-2",
            lambda _api: None,
        ),
        (
            f"{SHA}:{FEATURE}/spec.md#user-story-2",
            lambda _api: None,
        ),
        (
            f"{SHA}:{FEATURE}/spec.md#user-story-2",
            lambda api: api.fake.files.update(
                {
                    ("acme/control", SHA, f"{FEATURE}/spec.md"): ("### User Story 2\n"),
                    ("acme/control", SHA, f"{FEATURE}/inputs.json"): b"not json",
                }
            ),
        ),
    ],
    ids=["dot-segment", "short-sha", "unreachable", "bad-inputs"],
)
def test_short_pin_validation_messages_are_unchanged(api, alice, suffix, prepare):
    from atc.flows import implement

    _who, _project = alice
    svc = api.app.state.services
    prepare(api)
    full = f"Spec: acme/control@{suffix}"
    short = f"Spec: @{suffix}"
    full_result = implement.resolve_spec(
        svc, 8410, "acme/control", full, control_repo_id=CONTROL["id"], with_inputs=True
    )
    short_result = implement.resolve_spec(
        svc,
        8410,
        "acme/control",
        short,
        control_repo_id=CONTROL["id"],
        with_inputs=True,
    )
    assert short_result == full_result


def test_declared_inputs_are_fetched_at_the_spec_pin(api, alice):
    from atc import protocol

    who, project = alice
    manifest = _manifest(
        ("inputs/tower.svg", _sha(SVG)), ("contracts/example.md", _sha(CONTRACT))
    )
    _pinned(
        api, manifest, [("inputs/tower.svg", SVG), ("contracts/example.md", CONTRACT)]
    )
    # The same paths at another commit, or in the product repo, are never read.
    api.fake.files[("acme/control", "d" * 40, f"{FEATURE}/inputs/tower.svg")] = b"x"
    api.fake.files[("acme/app", SHA, f"{FEATURE}/inputs/tower.svg")] = b"x"
    _, row = _packet(api, who, project)
    packet = row["packet"]
    assert packet["spec_error"] == ""
    files = packet["spec"]["files"]
    assert set(files) == {
        "spec.md",
        "plan.md",
        "tasks.md",
        "constitution.md",
        "inputs.json",
        "inputs/tower.svg",
        "contracts/example.md",
    }
    # Exact bytes through the packet: no newline or BOM normalisation.
    assert files["inputs/tower.svg"].encode() == SVG
    assert files["contracts/example.md"].encode() == CONTRACT
    assert _sha(files["contracts/example.md"].encode()) == _sha(CONTRACT)
    assert files["inputs.json"].encode() == manifest
    assert packet["min_protocol"] == protocol.SPEC_INPUTS
    reads = [p for m, p in api.fake.requests if "/contents/" in p]
    assert reads and all(p.startswith("/repos/acme/control/contents/") for p in reads)
    assert f"/repos/acme/control/contents/{FEATURE}/inputs/tower.svg" in reads
    assert not any(p.startswith("/repos/acme/app/contents/") for p in reads)


def test_a_feature_without_a_manifest_keeps_the_four_documents(api, alice):
    who, project = alice
    _pinned(api, None)
    _, row = _packet(api, who, project)
    packet = row["packet"]
    assert packet["spec_error"] == ""
    assert set(packet["spec"]["files"]) == {
        "spec.md",
        "plan.md",
        "tasks.md",
        "constitution.md",
    }
    assert "min_protocol" not in packet


def test_declared_inputs_take_the_highest_minimum_protocol(api, alice):
    from atc import protocol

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
    _pinned(api, _manifest(("inputs/a.svg", _sha(SVG))), [("inputs/a.svg", SVG)])
    _, row = _packet(api, who, project)
    # C15: no local-review field; the draft-first minimum, raised by the inputs.
    assert "pre_review" not in row["packet"]
    assert row["packet"]["min_protocol"] == max(
        protocol.DRAFT_FIRST, protocol.SPEC_INPUTS
    )


_BIG = b"a" * (64 * 1024 + 1)
_QUARTER = b"b" * (60 * 1024)


@pytest.mark.parametrize(
    "manifest,files,reason",
    [
        pytest.param(
            _manifest(("inputs/../x.svg", _sha(SVG))), [], "unsafe", id="dotdot"
        ),
        pytest.param(_manifest(("/etc/x", _sha(SVG))), [], "unsafe", id="absolute"),
        pytest.param(
            _manifest(("inputs\\x.svg", _sha(SVG))), [], "unsafe", id="backslash"
        ),
        pytest.param(
            _manifest(("inputs//x.svg", _sha(SVG))), [], "unsafe", id="empty-part"
        ),
        pytest.param(
            _manifest(("inputs/./x.svg", _sha(SVG))), [], "unsafe", id="dot-part"
        ),
        pytest.param(
            _manifest(("inputs/x\x00.svg", _sha(SVG))), [], "unsafe", id="nul"
        ),
        pytest.param(
            _manifest(("inputs/" + "x" * 240, _sha(SVG))), [], "too long", id="long"
        ),
        pytest.param(
            _manifest(("spec.md", _sha(SVG))), [], "not under", id="core-spec"
        ),
        pytest.param(
            _manifest(("inputs.json", _sha(SVG))), [], "not under", id="core-manifest"
        ),
        pytest.param(_manifest(("tower.svg", _sha(SVG))), [], "not under", id="root"),
        pytest.param(_manifest(("other/x.svg", _sha(SVG))), [], "not under", id="dir"),
        pytest.param(
            _manifest(("inputs/a.svg", _sha(SVG)), ("inputs/a.svg", _sha(SVG))),
            [("inputs/a.svg", SVG)],
            "duplicate",
            id="duplicate",
        ),
        pytest.param(
            _manifest(("inputs/A.svg", _sha(SVG)), ("inputs/a.svg", _sha(SVG))),
            [("inputs/A.svg", SVG), ("inputs/a.svg", SVG)],
            "duplicate",
            id="case-duplicate",
        ),
        pytest.param(
            _manifest(("inputs/a", _sha(SVG)), ("inputs/a/b.svg", _sha(SVG))),
            [("inputs/a", SVG), ("inputs/a/b.svg", SVG)],
            "duplicate",
            id="file-and-directory",
        ),
        pytest.param(
            _manifest(("inputs/a.svg", "A" * 64)), [], "invalid sha256", id="upper-hex"
        ),
        pytest.param(
            _manifest(("inputs/a.svg", "a" * 63)), [], "invalid sha256", id="short-hex"
        ),
        pytest.param(
            _manifest(("inputs/a.svg", _sha(SVG) + "\n")),
            [("inputs/a.svg", SVG)],
            "invalid sha256",
            id="hex-newline",
        ),
        pytest.param(
            b'{"version": 1, "files": [{"path": "inputs/\\ud800.svg", "sha256": "'
            + _sha(SVG).encode()
            + b'"}]}',
            [],
            "not UTF-8",
            id="lone-surrogate",
        ),
        pytest.param(
            _manifest(("inputs/a.svg", "0" * 64)),
            [("inputs/a.svg", SVG)],
            "does not match",
            id="wrong-hash",
        ),
        pytest.param(
            _manifest(("inputs/a.svg", _sha(b"\xff\xfe<svg/>"))),
            [("inputs/a.svg", b"\xff\xfe<svg/>")],
            "not UTF-8",
            id="invalid-utf8",
        ),
        pytest.param(
            _manifest(("inputs/a.svg", _sha(SVG))), [], "missing", id="unreadable"
        ),
        pytest.param(
            _manifest(("inputs/a.txt", _sha(b"a\x00b"))),
            [("inputs/a.txt", b"a\x00b")],
            "NUL",
            id="nul-content",
        ),
        pytest.param(
            _manifest(
                ("inputs/caf\u00e9.svg", _sha(SVG)),
                ("inputs/cafe\u0301.svg", _sha(SVG)),
            ),
            [("inputs/caf\u00e9.svg", SVG), ("inputs/cafe\u0301.svg", SVG)],
            "duplicate",
            id="unicode-duplicate",
        ),
        pytest.param(
            _manifest(("inputs/big.svg", _sha(_BIG))),
            [("inputs/big.svg", _BIG)],
            "exceeds 65536",
            id="file-limit",
        ),
        pytest.param(
            _manifest(*[(f"inputs/{n}.txt", _sha(_QUARTER)) for n in range(5)]),
            [(f"inputs/{n}.txt", _QUARTER) for n in range(5)],
            "exceed 262144",
            id="total-limit",
        ),
        pytest.param(
            _manifest(*[(f"inputs/{n}.svg", _sha(SVG)) for n in range(17)]),
            [(f"inputs/{n}.svg", SVG) for n in range(17)],
            "more than 16",
            id="count-limit",
        ),
        pytest.param(
            b"{" + b" " * (16 * 1024) + b"}", [], "exceeds", id="manifest-size"
        ),
        pytest.param(b"\xff{}", [], "not valid UTF-8 JSON", id="manifest-utf8"),
        pytest.param(b"[]", [], "must be an object", id="manifest-type"),
        pytest.param(
            _manifest(("inputs/a.svg", _sha(SVG)), extra=1),
            [],
            "must be an object",
            id="manifest-extra-key",
        ),
        pytest.param(
            _manifest(("inputs/a.svg", _sha(SVG)), version=2), [], "version", id="v2"
        ),
        pytest.param(b"[" * 16000, [], "not valid UTF-8 JSON", id="manifest-deep"),
        pytest.param(
            b'{"version": 1, "files": [], "files": [{"path": "inputs/a.svg", '
            b'"sha256": "' + _sha(SVG).encode() + b'"}]}',
            [("inputs/a.svg", SVG)],
            "repeats a key",
            id="manifest-duplicate-key",
        ),
        pytest.param(
            _manifest(("inputs/.Git/config", _sha(SVG))),
            [],
            "unsafe",
            id="git-metadata",
        ),
        pytest.param(
            _manifest(("inputs/\ue000.txt", _sha(SVG))),
            [],
            "unsafe",
            id="private-use",
        ),
        pytest.param(
            _manifest(("inputs/\u202egvs.txt", _sha(SVG))),
            [],
            "unsafe",
            id="bidi-override",
        ),
        pytest.param(
            _manifest(("inputs/" + "\U0001f600" * 70, _sha(SVG))),
            [],
            "unsafe",
            id="component-over-255-bytes",
        ),
        pytest.param(
            b'{"version": 1, "files": [{"path": "inputs/\\ud800/../x", "sha256": "'
            + _sha(SVG).encode()
            + b'"}]}',
            [],
            "not UTF-8",
            id="lone-surrogate-unsafe",
        ),
        pytest.param(
            _manifest(("inputs/a.svg", _sha(SVG)), version=True),
            [],
            "version",
            id="v-bool",
        ),
        pytest.param(_manifest(), [], "nonempty list", id="no-files"),
        pytest.param(
            b'{"version": 1, "files": [{"path": "inputs/a.svg"}]}',
            [],
            "entries must be",
            id="entry-keys",
        ),
        pytest.param(
            b'{"version": 1, "files": [{"path": 7, "sha256": "x"}]}',
            [],
            "nonempty string",
            id="path-type",
        ),
    ],
)
def test_declared_inputs_reject_invalid_or_unreadable_content(
    api, alice, manifest, files, reason
):
    who, project = alice
    _pinned(api, manifest, files)
    _, row = _packet(api, who, project)
    packet = row["packet"]
    assert packet["spec"] is None
    assert packet["spec_error"].startswith(SPEC_LINE + ": ")
    assert reason in packet["spec_error"]
    assert len(packet["spec_error"]) < 400
    assert "<svg" not in packet["spec_error"] and "\x00" not in packet["spec_error"]
    assert "min_protocol" not in packet


def test_declared_input_errors_never_read_as_absence(api, alice):
    who, project = alice
    manifest_key = ("acme/control", SHA, f"{FEATURE}/inputs.json")
    # A refused manifest read is not "no manifest": the job carries a spec
    # error instead of running as a legacy four-document job.
    _pinned(api, None)
    api.fake.file_errors[manifest_key] = 403
    _, row = _packet(api, who, project)
    assert row["packet"]["spec"] is None
    assert "inputs.json is unreadable (403)" in row["packet"]["spec_error"]


def test_a_refused_declared_file_is_a_spec_error(api, alice):
    who, project = alice
    _pinned(api, _manifest(("inputs/a.svg", _sha(SVG))), [("inputs/a.svg", SVG)])
    api.fake.file_errors[("acme/control", SHA, f"{FEATURE}/inputs/a.svg")] = 401
    _, row = _packet(api, who, project)
    assert row["packet"]["spec"] is None
    assert "inputs/a.svg is unreadable (401)" in row["packet"]["spec_error"]


def test_an_outage_reading_declared_inputs_creates_no_job(api, alice):
    who, project = alice
    _pinned(api, _manifest(("inputs/a.svg", _sha(SVG))), [("inputs/a.svg", SVG)])
    api.fake.file_errors[("acme/control", SHA, f"{FEATURE}/inputs/a.svg")] = 503
    assert _implement(who, project).status_code == 502
    assert who.get(who.ws("/jobs")).json() == []


def test_a_review_anchor_does_not_read_declared_inputs(api, alice):
    """Only implement stages inputs; the review anchor reads four documents."""
    from atc.flows import implement

    _pinned(api, b"not json", [])
    svc = api.app.state.services
    spec, error = implement.resolve_spec(svc, 8410, "acme/control", SPEC_LINE)
    assert error == "" and "inputs.json" not in spec["files"]


def test_an_exact_sha_recovery_is_not_gated_on_declared_inputs(api, alice):
    """The recovery starts no agent and stages nothing (D78): it keeps its
    own minimum rather than waiting for a runner that stages inputs."""
    from atc import protocol
    from atc.flows import implement
    from atc.store import WorkspaceStore

    who, project = alice
    _pinned(api, _manifest(("inputs/a.svg", _sha(SVG))), [("inputs/a.svg", SVG)])
    # Not even read: an outage on an input cannot hold the recovery back.
    api.fake.file_errors[("acme/control", SHA, f"{FEATURE}/inputs/a.svg")] = 503
    p = WorkspaceStore(api.db, who.workspace_id).project(project)
    job = implement.build_job(
        api.app.state.services,
        p,
        APP["id"],
        7,
        "P1",
        recover={"sha": "a" * 40, "branch": "feat/issue-7", "runner_id": "r1"},
    )
    assert job.packet["min_protocol"] == protocol.RECOVER
    assert job.packet["spec_error"] == ""
    assert "inputs.json" not in job.packet["spec"]["files"]
    assert not any("inputs" in p for _, p in api.fake.requests)


_LIMIT = "API rate limit exceeded for installation."


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(429),
        httpx.Response(403, headers={"x-ratelimit-remaining": "0"}, text=_LIMIT),
        httpx.Response(403, headers={"retry-after": "60"}),
        httpx.Response(
            403, json={"message": "You have exceeded a secondary rate limit"}
        ),
    ],
    ids=["429", "403-primary", "403-retry-after", "403-secondary"],
)
def test_a_throttled_declared_input_read_creates_no_job(api, alice, refusal):
    """A rate limit (429, or GitHub's rate-limit 403) is not a bad
    declaration: no job now, a later tick builds it."""
    who, project = alice
    _pinned(api, _manifest(("inputs/a.svg", _sha(SVG))), [("inputs/a.svg", SVG)])
    api.fake.file_errors[("acme/control", SHA, f"{FEATURE}/inputs/a.svg")] = refusal
    assert _implement(who, project).status_code == 502
    assert who.get(who.ws("/jobs")).json() == []


def test_declared_input_paths_are_read_in_the_documents_directory(api, alice):
    """One URL encoding for documents and inputs: a name with a space or a
    percent sign is read as written, at the same pinned directory."""
    who, project = alice
    odd = "contracts/a b%20c?.md"
    _pinned(api, _manifest((odd, _sha(CONTRACT))), [(odd, CONTRACT)])
    _, row = _packet(api, who, project)
    assert row["packet"]["spec_error"] == ""
    assert row["packet"]["spec"]["files"][odd].encode() == CONTRACT


@pytest.mark.parametrize(
    "path", ["specs/x/../../../../acme/app/contents/s/spec.md", "specs//x/spec.md"]
)
def test_a_spec_path_that_could_leave_the_control_repo_is_refused(api, alice, path):
    """`..` in the pinned path would resolve past `contents/` into another
    repository of the organisation; nothing is read for it."""
    who, project = alice
    line = f"Spec: acme/control@{SHA}:{path}#user-story-2"
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": line}
    _, row = _packet(api, who, project)
    assert row["packet"]["spec"] is None
    assert "not a plain path" in row["packet"]["spec_error"]
    assert not any("/contents/" in p for _, p in api.fake.requests)
