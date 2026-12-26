"""Enabled unified-comment routing acceptance seam (spec 074 US14)."""

from __future__ import annotations

import concurrent.futures

import pytest

from atc import actions
from atc.flows import comment_recovery
from atc.github import issues, reads
from atc.github.client import GitHubError, GitHubRefused, GitHubUnavailable
from atc.protocol import COMMENT_INTERPRET
from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.world import APP, CONTROL, REVIEW_ON, SHA, World, run

pytestmark = requires_db
STAMP = "2026-11-13T12:00:00Z"
REPO = {"id": APP["id"], "full_name": APP["full_name"]}


def _comment(source_id: int, body: str, number: int) -> dict:
    return {
        "id": source_id,
        "body": body,
        "html_url": f"https://github.test/acme/app/issues/{number}#issuecomment-{source_id}",
        "created_at": STAMP,
        "updated_at": STAMP,
        "user": {"login": "bob", "type": "User"},
        "author_association": "MEMBER",
    }


def _issue(api, source_id: int, body: str = "@autop status", *, pr: bool = False):
    number = 12 if pr else 7
    target = {"number": number, "state": "open", "labels": [{"name": "P1"}]}
    if pr:
        target["pull_request"] = {}
        api.fake.add_pull(APP["full_name"], number, sha=SHA)
    api.fake.issues[(APP["full_name"], number)] = target
    comment = _comment(source_id, body, number)
    if pr:
        comment["html_url"] = (
            f"https://github.test/acme/app/pull/{number}#issuecomment-{source_id}"
        )
    api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
        **comment,
        "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
    }
    return {
        "repository": REPO,
        "action": "created",
        "issue": target,
        "comment": comment,
    }


def _surface(api, source_id: int, body: str, surface: str, number: int = 12):
    if surface == "issue":
        return "issue_comment", _issue(api, source_id, body)
    pull = api.fake.add_pull(
        APP["full_name"], number, sha=SHA, ref=f"feat/issue-{number}", files=["app.py"]
    )
    target = {**pull, "pull_request": {}}
    api.fake.issues[(APP["full_name"], number)] = target
    comment = _comment(source_id, body, number)
    if surface == "pr_conversation":
        comment["html_url"] = (
            f"https://github.test/acme/app/pull/{number}#issuecomment-{source_id}"
        )
        api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
            **comment,
            "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
        }
        return "issue_comment", {
            "repository": REPO,
            "action": "created",
            "issue": target,
            "comment": comment,
        }
    if surface == "review_body":
        review = {
            **comment,
            "html_url": (
                f"https://github.test/acme/app/pull/{number}"
                f"#pullrequestreview-{source_id}"
            ),
            "submitted_at": STAMP,
            "state": "commented",
        }
        api.fake.reviews[(APP["full_name"], number)] = [review]
        return "pull_request_review", {
            "repository": REPO,
            "action": "submitted",
            "pull_request": pull,
            "review": review,
        }
    comment |= {
        "html_url": f"https://github.test/acme/app/pull/{number}#discussion_r{source_id}",
        "path": "app.py",
        "line": 1,
        "side": "RIGHT",
        "diff_hunk": "@@ -1 +1 @@",
    }
    api.fake.review_comments[(APP["full_name"], source_id)] = {
        **comment,
        "pull_request_url": f"https://api.github.test/repos/acme/app/pulls/{number}",
    }
    return "pull_request_review_comment", {
        "repository": REPO,
        "action": "created",
        "pull_request": pull,
        "comment": comment,
    }


def _send(api, event: str, payload: dict, delivery: str):
    response = api.webhook("atc", event, payload, delivery=delivery)
    assert response.status_code == 200, response.text


def _rows(api, table: str):
    queries = {
        "comment_requests": "SELECT * FROM comment_requests",
        "jobs": "SELECT * FROM jobs",
    }
    with api.db.transaction() as conn:
        return [dict(row) for row in conn.execute(queries[table])]


def _request(api, source_id: int):
    with api.db.transaction() as conn:
        request = dict(
            conn.execute(
                "SELECT * FROM comment_requests WHERE source_id = %s", (source_id,)
            ).fetchone()
        )
        request["steps"] = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM comment_request_steps WHERE request_id = %s "
                "ORDER BY ordinal",
                (request["id"],),
            )
        ]
    return request


def _recover(api, world: World, source_id: int):
    api.db.execute(
        "UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP "
        "WHERE source_id = %s",
        (source_id,),
    )
    assert comment_recovery.recover_due(api.app.state.services) == 1
    world.run_actions()


def _interpret(world: World, request: dict, template: str):
    claimed = world.runner.claim().json()["job"]
    assert claimed["kind"] == "comment_interpret"
    identity = claimed["packet"]["request"]
    result = world.report(
        claimed,
        {
            "interpretation": {
                "request_id": identity["id"],
                "revision": identity["revision"],
                "source_digest": identity["source_digest"],
                "kind": "plan",
                "template": template,
                "question": None,
                "reason_code": None,
                "fact_ids": [],
            }
        },
    )
    assert result.json()["job_state"] == "succeeded"
    assert _request(world.api, request["source_id"])["template"] == template


def _refuse_interpretation(world: World):
    claimed = world.runner.claim().json()["job"]
    assert claimed["kind"] == "comment_interpret"
    identity = claimed["packet"]["request"]
    result = world.report(
        claimed,
        {
            "interpretation": {
                "request_id": identity["id"],
                "revision": identity["revision"],
                "source_digest": identity["source_digest"],
                "kind": "refuse",
                "template": None,
                "question": None,
                "reason_code": "unsupported",
                "fact_ids": [],
            }
        },
    )
    assert result.json()["job_state"] == "succeeded"


def _complete_role(api, world: World, request: dict, claimed: dict):
    packet = claimed["packet"]
    if claimed["kind"] == "pr_review":
        ordinal = next(
            step["ordinal"] for step in request["steps"] if step["state"] == "running"
        )
        findings = request["template"] == "review_fix_review" and ordinal == 0
        verdict = "REQUEST_CHANGES" if findings else "APPROVE"
        outcome = {
            "verdict": {
                "repo": APP["full_name"],
                "pr": packet["pr"]["number"],
                "head_sha": packet["pr"]["head_sha"],
                "verdict": verdict,
                "findings": "BLOCKING: correct the result" if findings else "",
                "range_start": None,
                "oversized": [],
            }
        }
    elif claimed["kind"] in {"implement", "issue_mention"}:
        number = 1000 + int(request["source_id"])
        head = f"{int(request['source_id']):040x}"
        pull = api.fake.add_pull(
            APP["full_name"], number, sha=head, ref=f"feat/issue-{request['number']}"
        )
        pull["closes"] = [int(request["number"])]
        outcome = {
            "run": run(True, pushed=True, pr=str(number)),
            "pr": number,
            "head_sha": head,
            "pushed_sha": head,
            "completion": {"replied": False, "pr": number, "advanced": False},
        }
    else:
        number = int(request["number"])
        pull = api.fake.pulls[(APP["full_name"], number)]
        before = packet["head_sha"]
        after = f"{int(request['source_id']) + int(request['revision']):040x}"
        pull["head"]["sha"] = after
        outcome = {
            "run": run(True, pushed=True),
            "sha": before,
            "remote_head_before": before,
            "remote_head_after": after,
            "final_sha": after,
            "pushed": True,
            "pushed_sha": after,
            "status": {"description": "revision submitted"},
            "completion": {"effect": "push", "pr": number},
        }
    result = world.report(claimed, outcome)
    assert result.json()["job_state"] == "succeeded"


def _finish_request(
    api, world: World, source_id: int, template: str, interpreted: bool
):
    request = _request(api, source_id)
    if interpreted:
        _interpret(world, request, template)
        _recover(api, world, source_id)
        activated = _request(api, source_id)
        if template == "explain":
            assert activated["state"] == "succeeded"
        else:
            assert activated["state"] == "running"
            assert activated["steps"]
    while True:
        request = _request(api, source_id)
        if request["state"] in {"succeeded", "refused", "failed", "blocked"}:
            break
        claimed = world.runner.claim().json()["job"]
        assert claimed is not None
        _complete_role(api, world, request, claimed)
        _recover(api, world, source_id)
    assert request["state"] == "succeeded"
    expected_actions = {
        "code": ["code"],
        "review": ["review"],
        "explain": [],
        "code_review": ["code", "review"],
        "review_fix_review": ["review", "code", "review"],
    }
    assert [step["action"] for step in request["steps"]] == expected_actions[template]
    assert all(
        step["state"] in {"succeeded", "skipped"}
        and (
            step["state"] == "skipped"
            or (step["result_evidence"] or {}).get("verified") is True
        )
        for step in request["steps"]
    )
    replies = [
        comment["body"]
        for comments in api.fake.comments.values()
        for comment in comments
        if f"request={request['id']}" in comment["body"]
    ]
    if template == "explain":
        explanations = [body for body in replies if "Observed target facts" in body]
        assert len(explanations) == 1
        if interpreted:
            waiting = [
                body
                for body in replies
                if "waiting for a compatible interpreter" in body
            ]
            assert len(replies) == 2
            assert len(waiting) == 1
        else:
            assert len(replies) == 1
    else:
        selected_roles = {
            "code": "Coder",
            "review": "Reviewer",
            "code_review": "Coder, then Reviewer",
            "review_fix_review": ("Reviewer, conditional Coder repair, then Reviewer"),
        }
        assert any(f"Selected: {selected_roles[template]}" in body for body in replies)
        assert any("Request outcome: **completed**" in body for body in replies)


PR_SURFACES = ("pr_conversation", "review_body", "review_comment")
TEMPLATES = (
    ("code", "code", "please implement this change"),
    ("review", "review", "please assess this pull request"),
    ("status", "explain", "tell me the current state"),
    ("code then review", "code_review", "please implement and verify this change"),
    (
        "review then fix",
        "review_fix_review",
        "please assess, repair findings, and assess again",
    ),
)
END_TO_END_CASES = (
    *(
        (surface, instruction, template, False)
        for surface in PR_SURFACES
        for instruction, template, _interpreted_instruction in TEMPLATES
    ),
    *(
        (surface, interpreted_instruction, template, True)
        for surface in PR_SURFACES
        for _instruction, template, interpreted_instruction in TEMPLATES
    ),
    *(
        ("issue", instruction, template, interpreted)
        for shortcut, template, interpreted_instruction in TEMPLATES
        if template != "review_fix_review"
        for interpreted, instruction in (
            (False, shortcut),
            (True, interpreted_instruction),
        )
    ),
)


def test_unified_review_on_pull_request_queues_review_under_permission_split(api):
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    event, payload = _surface(api, 1399, "@autop review", "pr_conversation")
    # A PR cannot also be the issue named by its conventional head branch.
    # Keep the worked issue distinct so review's epic routing can check it.
    api.fake.pulls[(APP["full_name"], 12)]["head"]["ref"] = "feat/issue-7"
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "labels": [],
    }

    _send(api, event, payload, "seam-pr-review-permission-split")
    world.run_actions()

    request = _request(api, 1399)
    assert request["state"] == "running"
    assert [step["action"] for step in request["steps"]] == ["review"]
    jobs = _rows(api, "jobs")
    assert len(jobs) == 1
    assert jobs[0]["kind"] == "pr_review"
    assert jobs[0]["packet"]["pr"]["head_sha"] == SHA
    assert ("GET", "/repos/acme/app/issues/12/parent") not in api.fake.requests
    assert ("GET", "/repos/acme/app/issues/7/parent") in api.fake.requests


@pytest.mark.parametrize(
    ("surface", "instruction", "template", "interpreted"),
    END_TO_END_CASES,
    ids=[
        f"{surface}-{'interpreted-' if interpreted else ''}{template}"
        for surface, _instruction, template, interpreted in END_TO_END_CASES
    ],
)
def test_unified_comments_end_to_end(api, surface, instruction, template, interpreted):
    """S14.1: enabled surfaces auto-start bounded work and verified replies."""
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    if surface == "issue" and template == "review":
        linked = api.fake.add_pull(
            APP["full_name"], 18, sha=SHA, ref="feat/issue-7", files=["app.py"]
        )
        linked["closes"] = [7]
    event, payload = _surface(api, 1401, f"@autop {instruction}", surface)
    _send(api, event, payload, f"seam-{surface}-{template}-{interpreted}")
    world.run_actions()

    _finish_request(api, world, 1401, template, interpreted)

    if surface == "issue" and template == "review":
        request = _request(api, 1401)
        assert (request["number"], request["target_kind"], request["target_head"]) == (
            7,
            "issue",
            SHA,
        )
        assert [
            (step["action"], step["target_number"], step["target_head"])
            for step in request["steps"]
        ] == [("review", 18, SHA)]
        jobs = _rows(api, "jobs")
        assert sorted(job["kind"] for job in jobs) == (
            ["comment_interpret", "pr_review"] if interpreted else ["pr_review"]
        )
        job = next(job for job in jobs if job["id"] == request["steps"][0]["job_id"])
        assert (
            job["kind"],
            job["packet"]["pr"]["number"],
            job["packet"]["pr"]["head_sha"],
        ) == (
            "pr_review",
            18,
            SHA,
        )
        marker = f"request={request['id']}"
        assert any(
            marker in comment["body"]
            and "Request outcome: **completed**" in comment["body"]
            for comment in api.fake.comments[(APP["full_name"], 7)]
        )
        assert not any(
            marker in comment["body"]
            for comment in api.fake.comments.get((APP["full_name"], 18), [])
        )


def test_unified_comments_rollout(api):
    """S14.2: aliases keep working while interpretation waits for protocol 29."""
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    assert (
        world.runner.register(
            protocol_max=COMMENT_INTERPRET - 1,
            repos_ready=[APP["full_name"], CONTROL["full_name"]],
            runtimes_ready=["claude", "codex"],
        ).status_code
        == 200
    )

    _send(api, "issue_comment", _issue(api, 1501, "@autop please inspect this"), "new")
    world.run_actions()
    interpreter = _rows(api, "jobs")[0]
    assert interpreter["kind"] == "comment_interpret"
    assert interpreter["packet"]["min_protocol"] == COMMENT_INTERPRET
    assert world.runner.claim(protocol_max=COMMENT_INTERPRET - 1).json()["job"] is None

    _send(api, "issue_comment", _issue(api, 1502, "@autop-coder fix this"), "old")
    assert sorted(job["kind"] for job in _rows(api, "jobs")) == [
        "comment_interpret",
        "issue_mention",
    ]


def test_unified_comments_adversarial(api):
    """S14.3: negative and concurrent input buys no speculative work."""
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    payload = _issue(api, 1601, "@autop code")
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        list(
            pool.map(
                lambda index: _send(
                    api, "issue_comment", payload, f"adversarial-{index}"
                ),
                range(4),
            )
        )
    _send(api, "issue_comment", payload, "adversarial-0")
    world.run_actions()
    assert len(_rows(api, "comment_requests")) == 1
    assert len(_rows(api, "jobs")) == 1
    _finish_request(api, world, 1601, "code", False)
    duplicate = _request(api, 1601)
    assert len(duplicate["steps"]) == 1
    assert duplicate["steps"][0]["job_id"] is not None
    duplicate_replies = [
        comment["body"]
        for comments in api.fake.comments.values()
        for comment in comments
        if f"request={duplicate['id']}" in comment["body"]
    ]
    assert sum("Selected:" in body for body in duplicate_replies) == 1
    assert (
        sum("Request outcome: **completed**" in body for body in duplicate_replies) == 1
    )

    api.fake.permissions[(APP["full_name"], "bob")] = "read"
    unauthorized = _issue(api, 1602, "@autop code")
    _send(api, "issue_comment", unauthorized, "adversarial-unauthorized")
    world.run_actions()
    assert _request(api, 1602)["state"] == "refused"
    assert len(_rows(api, "jobs")) == 1

    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    mixed = _issue(api, 1603, "@autop review with @autop-coder")
    _send(api, "issue_comment", mixed, "adversarial-mixed")
    assert _request(api, 1603)["state"] == "needs_clarification"
    assert len(_rows(api, "jobs")) == 1

    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    stale = _issue(api, 1604, "@autop code")
    # The webhook runs the outbox before the test client returns. Model an edit
    # after GitHub formed the payload but before the dispatch guard rereads it.
    api.fake.issue_comment_by_id[(APP["full_name"], 1604)]["body"] = "edited"
    _send(api, "issue_comment", stale, "adversarial-stale")
    world.run_actions()
    assert _request(api, 1604)["state"] == "superseded"
    assert len(_rows(api, "jobs")) == 1

    for source_id, instruction in (
        (1605, "cancel all current work"),
        (1606, "deploy this repository to production"),
    ):
        unsupported = _issue(api, source_id, f"@autop {instruction}")
        _send(api, "issue_comment", unsupported, f"adversarial-unsupported-{source_id}")
        world.run_actions()
        _refuse_interpretation(world)
        world.run_actions()
        request = _request(api, source_id)
        assert request["state"] == "refused" and request["steps"] == []
        replies = [
            comment["body"]
            for comments in api.fake.comments.values()
            for comment in comments
            if f"request={request['id']}" in comment["body"]
        ]
        assert len(replies) == 2
        assert any("no work has started" in body for body in replies)
        assert any("does not support" in body for body in replies)

    jobs = _rows(api, "jobs")
    assert [job["kind"] for job in jobs].count("comment_interpret") == 2
    assert len([job for job in jobs if job["kind"] != "comment_interpret"]) == 1


@pytest.mark.parametrize(
    ("hold", "reason", "text"),
    (
        (
            "needs-human",
            "policy_hold_needs_human_pr",
            "held by its current project policy",
        ),
        ("read", "access_denied", None),
    ),
    ids=["held-target", "read-only-author"],
)
def test_unified_guard_refusal_reply(api, hold, reason, text):
    """FR-003/FR-010: a request the live guard refuses says so in-thread, except
    to an author without write access (never answer strangers).

    2026-11-16: `@autop fix ci` on a `needs-human` release PR (autop-dev/atc#384)
    went silent — the request was refused durably but nothing was posted, so the
    operator read it as a plane crash."""
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    event, payload = _surface(api, 1701, "@autop fix ci", "pr_conversation")
    if hold == "read":
        api.fake.permissions[(APP["full_name"], "bob")] = "read"
    else:
        for target in (api.fake.pulls[(APP["full_name"], 12)], payload["issue"]):
            if {"name": hold} not in target["labels"]:
                target["labels"].append({"name": hold})
    _send(api, event, payload, f"seam-refusal-{reason}")
    world.run_actions()

    request = _request(api, 1701)
    assert (request["state"], request["reason"]) == ("refused", reason)
    assert _rows(api, "jobs") == []

    def replies():
        return [
            comment["body"]
            for comment in api.fake.comments.get((APP["full_name"], 12), [])
            if f"request={request['id']}" in comment["body"]
        ]

    if text is None:
        assert replies() == []
        return
    assert len(replies()) == 1
    assert text in replies()[0]
    assert "No work was started" in replies()[0]
    if hold == "needs-human":
        assert "`@autop-reviewer <note>`" in replies()[0]
        assert "`@autop-coder <request>`" in replies()[0]
    # A replayed delivery or another outbox pass never posts a second notice.
    _send(api, event, payload, f"seam-refusal-{reason}-replay")
    world.run_actions()
    assert len(replies()) == 1


def _eyes(api):
    return [(r["path"], r["content"], r["app"]) for r in api.fake.reactions]


def _action(api, kind: str):
    with api.db.transaction() as conn:
        return dict(
            conn.execute(
                "SELECT * FROM plane_actions WHERE kind = %s", (kind,)
            ).fetchone()
        )


@pytest.mark.parametrize(
    ("surface", "path"),
    [
        ("issue", "/repos/acme/app/issues/comments/1801/reactions"),
        ("pr_conversation", "/repos/acme/app/issues/comments/1801/reactions"),
        ("review_comment", "/repos/acme/app/pulls/comments/1801/reactions"),
        ("review_body", None),
    ],
)
def test_accepted_comment_gets_eyes_once(api, surface, path):
    """2026-12-24: `@autop review` stayed unanswered for 2.5 minutes, so its
    author read it as ignored."""
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    event, payload = _surface(api, 1801, "@autop status", surface)
    _send(api, event, payload, f"eyes-{surface}")
    _send(api, event, payload, f"eyes-{surface}-again")
    world.run_actions()
    assert _eyes(api) == ([(path, "eyes", "atc")] if path else [])
    assert _request(api, 1801)["state"] == "succeeded"


def test_eyes_run_before_an_older_backlog(api, monkeypatch):
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    monkeypatch.setattr(actions, "run_due", lambda *_a, **_k: 0)
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            "older",
            [outbox.Planned("label", "older", APP["id"], 7, {"labels": ["x"]})],
        )
    event, payload = _surface(api, 1802, "@autop status", "issue")
    _send(api, event, payload, "eyes-backlog")
    claimed = [outbox.claim_due(api.db)[0].kind for _ in range(3)]
    assert claimed == ["comment_ack", "label", "comment_advance"]


@pytest.mark.parametrize("gate", ["read-only", "uncovered", "paused"])
def test_no_eyes_when_no_work_can_start(api, monkeypatch, gate):
    world = World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    run_due = actions.run_due
    monkeypatch.setattr(actions, "run_due", lambda *_a, **_k: 0)
    event, payload = _surface(api, 1803, "@autop status", "issue")
    _send(api, event, payload, f"eyes-{gate}")
    if gate == "read-only":
        api.fake.permissions[(APP["full_name"], "bob")] = "read"
    elif gate == "uncovered":
        api.db.execute(
            "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
        )
    else:
        api.db.execute(
            "UPDATE projects SET status = 'paused' WHERE id = %s", (world.project,)
        )
    run_due(api.app.state.services)
    assert _eyes(api) == []
    assert _action(api, "comment_ack")["state"] == "skipped"


@pytest.mark.parametrize(
    ("target", "error", "state"),
    [
        (issues, GitHubError(422, "reaction"), "done"),
        (issues, GitHubRefused("reaction"), "failed"),
        (issues, GitHubUnavailable(503, "reaction"), "pending"),
        (reads, GitHubUnavailable(503, "permission"), "pending"),
    ],
    ids=["error", "refused", "unavailable", "permission-unknown"],
)
def test_failed_eyes_never_hold_the_request(api, monkeypatch, target, error, state):
    """The reaction is cosmetic: the answer arrives whatever happens to it."""
    World(api, REVIEW_ON)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    run_due = actions.run_due
    monkeypatch.setattr(actions, "run_due", lambda *_a, **_k: 0)
    event, payload = _surface(api, 1804, "@autop status", "issue")
    _send(api, event, payload, f"eyes-failure-{state}")

    def fail(*_a, **_k):
        raise error

    if target is issues:
        monkeypatch.setattr(issues, "add_reaction", fail)
    else:
        # Only the acknowledgement's own read fails, not the request's guard.
        real = reads.has_write_access
        calls = iter([fail])
        monkeypatch.setattr(
            reads, "has_write_access", lambda *a, **k: next(calls, real)(*a, **k)
        )
    run_due(api.app.state.services)
    assert _eyes(api) == []
    assert _action(api, "comment_ack")["state"] == state
    assert _request(api, 1804)["state"] == "succeeded"
