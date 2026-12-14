"""Plane side of the PR/issue repair flows before dispatch (D37).

`ci_fix`, `conflict_fix`, `address_review`, `apply_suggestion` and
`address_issue_comment` jobs carry the GitHub context the plane read as Autop
ATC; the runner only clones, runs the agent and pushes. Ported gates: hold
labels, fork refusal, `bot_round_needs_no_run` (core test_dispatcher's
bot-round cases), the forwarded feedback, the suggestion parse.
"""

from __future__ import annotations

import pytest

from atc.flows import pr_jobs, spec_defect
from atc.flows import review_context as rc
from tests.conftest import requires_db

pytestmark = requires_db

ACME = {"id": 870, "login": "acme", "type": "Organization"}
APP = {"id": 8701, "full_name": "acme/app", "private": True}
CONTROL = {"id": 8702, "full_name": "acme/control", "private": True}
SHA = "a" * 40
REVIEWER = "autop-reviewer[bot]"


@pytest.fixture(autouse=True)
def _red_heads(api):
    """C51: a ci_fix is built only for a red (or unreadable) head rollup."""
    api.fake.default_conclusion = "FAILURE"


@pytest.fixture
def alice(api):
    fake = api.fake
    fake.add_user("alice", 42)
    fake.set_role("acme", "alice", "admin")
    fake.add_board("acme", 1, "PVT_1")
    api.install_all(8710, ACME, [APP, CONTROL])
    who = api.sign_in("alice")
    body = {
        "name": "P",
        "slug": "p",
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": CONTROL["id"],
        "repo_ids": [APP["id"]],
        "config": {"prompt_appends": {"ci_fix": "Use uv."}},
    }
    project = who.post(who.ws("/projects"), json=body).json()
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7")
    return who, project["id"]


def _create(who, project, kind, **body):
    return who.post(
        who.ws(f"/projects/{project}/jobs"),
        json={"kind": kind, "repo_id": APP["id"], **body},
    )


def _packet(api, who, project, kind, **body):
    r = _create(who, project, kind, **body)
    assert r.status_code == 201, r.text
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT packet, mutating, runtime, idempotency_key FROM jobs WHERE id = %s",
            (r.json()["id"],),
        ).fetchone()
    return row


# ── bot rounds (ported rule) ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("feedback", "policy_hold", "expected"),
    [
        ("- [SHOULD] a.py:1 — nicer name", False, True),
        ("- [BLOCKING] a.py:1 — bug", False, False),
        ("- [BLOCKING] a.py:1 — bug", True, False),
        ("prose with no findings at all", False, False),
        ("1. [BLOCKING] a.py:1 — numbered, escaped the parser", False, False),
        ("prose with no findings at all", True, True),
    ],
)
def test_bot_round_needs_no_run(feedback, policy_hold, expected):
    assert pr_jobs.bot_round_needs_no_run(feedback, policy_hold=policy_hold) is expected


# ── ci_fix / conflict_fix ────────────────────────────────────────────────────


def test_ci_fix_ships_the_failing_checks_read_as_atc(api, alice):
    who, project = alice
    api.fake.check_runs[("acme/app", SHA)] = [
        {
            "name": "tests",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "u1",
        },
        {
            "name": "lint",
            "status": "completed",
            "conclusion": "success",
            "html_url": "u2",
        },
        {"name": "e2e", "status": "in_progress", "conclusion": None, "html_url": "u3"},
    ]
    row = _packet(api, who, project, "ci_fix", pr=12)
    packet = row["packet"]
    assert packet["pr"] == 12 and packet["branch"] == "feat/issue-7"
    assert packet["failing_checks"] == "tests: FAILURE u1"
    assert packet["prompt_append"] == "Use uv."
    assert packet["route"]["full"]["max_turns"] == 30
    assert packet["conventions"]["marker"] == "<!-- autop -->"
    assert (
        row["mutating"] is True and row["idempotency_key"] == f"ci_fix:{APP['id']}#12"
    )


def test_conflict_fix_uses_the_cores_cheaper_default(api, alice):
    who, project = alice
    row = _packet(api, who, project, "conflict_fix", pr=12)
    assert row["packet"]["route"]["full"]["model"] == "sonnet"


def test_conflict_fix_waits_while_another_job_holds_the_branch(api, alice):
    """landing#20: a conflict_fix queued beside a running address_review was
    claimed three times into a busy worktree and ended in needs-human. It is
    refused until the branch's other live change-making job ends."""
    who, project = alice
    holder = _create(who, project, "ci_fix", pr=12).json()["id"]
    r = _create(who, project, "conflict_fix", pr=12)
    assert r.status_code != 201
    assert "a live ci_fix job holds feat/issue-7" in r.text
    # Another branch of the repo is free.
    api.fake.add_pull("acme/app", 15, sha=SHA, ref="feat/issue-8")
    assert _create(who, project, "conflict_fix", pr=15).status_code == 201
    api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE id = %s", (holder,))
    assert _create(who, project, "conflict_fix", pr=12).status_code == 201


def test_a_read_only_job_on_the_branch_does_not_hold_it(api, alice):
    who, project = alice
    holder = _create(who, project, "ci_fix", pr=12).json()["id"]
    api.db.execute("UPDATE jobs SET mutating = false WHERE id = %s", (holder,))
    assert _create(who, project, "conflict_fix", pr=12).status_code == 201


@pytest.mark.parametrize("kind", ["ci_fix", "conflict_fix"])
def test_holds_and_forks_are_refused(api, alice, kind):
    who, project = alice
    api.fake.add_pull("acme/app", 13, sha=SHA, labels=("autop", "needs-human"))
    api.fake.add_pull("acme/app", 14, sha=SHA, head_repo="stranger/app")
    assert "automation hold" in _create(who, project, kind, pr=13).text
    assert "fork" in _create(who, project, kind, pr=14).text


@pytest.mark.parametrize("kind", ["ci_fix", "conflict_fix", "address_review"])
def test_a_release_pr_whose_head_is_the_default_branch_is_refused(api, alice, kind):
    """A `main` → `production` release PR: the coder would commit to the
    default branch the runner's base clone holds (mail-web#1452)."""
    who, project = alice
    api.fake.add_pull("acme/app", 16, sha=SHA, ref="main", base="production")
    extra = {"review_id": 501} if kind == "address_review" else {}
    r = _create(who, project, kind, pr=16, **extra)
    assert r.status_code != 201
    assert "the PR head is the default branch main" in r.text


# ── address_review ───────────────────────────────────────────────────────────


def _review(api, review_id, body, *, user=REVIEWER, state="CHANGES_REQUESTED"):
    api.fake.reviews.setdefault(("acme/app", 12), []).append(
        {
            "id": review_id,
            "user": {"login": user},
            "state": state,
            "body": body,
            "submitted_at": "2026-01-01T00:00:00Z",
        }
    )


def test_a_bot_round_forwards_only_its_blocking_findings(api, alice):
    who, project = alice
    _review(
        api,
        501,
        "Reviewed scope: full PR diff.\n\n- [BLOCKING] a.py:1 — bug (spec: none)\n"
        "- [NIT] b.py:2 — typo (spec: none)",
    )
    row = _packet(api, who, project, "address_review", pr=12, review_id=501)
    packet = row["packet"]
    assert packet["source"] == "bot" and packet["state"] == "CHANGES_REQUESTED"
    assert packet["feedback"] == "- [BLOCKING] a.py:1 — bug (spec: none)"
    assert packet["bots"] == {"coder": "autop-coder[bot]"}
    assert row["idempotency_key"] == f"address_review:{APP['id']}#12:review:501"


def test_a_bot_round_with_only_nits_costs_no_run(api, alice):
    who, project = alice
    _review(api, 502, "- [SHOULD] a.py:1 — nicer (spec: none)")
    r = _create(who, project, "address_review", pr=12, review_id=502)
    assert r.status_code == 422 and "no BLOCKING finding" in r.text


def test_repair_from_held_reviewer_review_is_refused(api, alice):
    who, project = alice
    _review(
        api,
        505,
        f"{spec_defect.MARKER}\n{spec_defect.NOTICE}\n\n"
        "- [BLOCKING] app.py:1 — hazard (spec: defect)",
    )
    r = _create(who, project, "address_review", pr=12, review_id=505)
    assert r.status_code == 422
    assert "spec-defect hold — waiting for a person's decision" in r.text


def _gate(who, project, gate):
    config = {"prompt_appends": {"ci_fix": "Use uv."}}
    if gate is not None:
        config["review"] = {"approval_gate": gate}
    r = who.patch(who.ws(f"/projects/{project}"), json={"config": config})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("gate", ["should", {"*": "blocking", "acme/app": "should"}])
def test_bot_round_under_should_gate_forwards_blocking_and_should_lines(
    api, alice, gate
):
    who, project = alice
    _gate(who, project, gate)
    _review(
        api,
        511,
        "Reviewed scope: full PR diff.\n\n- [BLOCKING] a.py:1 — bug (spec: none)\n"
        "- **[SHOULD]** b.py:2 — nicer (spec: none)\n- [NIT] c.py:3 — typo",
    )
    packet = _packet(api, who, project, "address_review", pr=12, review_id=511)[
        "packet"
    ]
    assert packet["feedback"] == (
        "- [BLOCKING] a.py:1 — bug (spec: none)\n- [SHOULD] b.py:2 — nicer (spec: none)"
    )


@pytest.mark.parametrize("gate", [None, "blocking", "should"])
def test_bot_round_below_the_gate_is_refused_with_the_default_reason(api, alice, gate):
    who, project = alice
    _gate(who, project, gate)
    _review(api, 512, "- [SHOULD] a.py:1 — nicer (spec: none)\n- [NIT] b.py:2 — x")
    if gate == "should":
        packet = _packet(api, who, project, "address_review", pr=12, review_id=512)
        assert packet["packet"]["feedback"] == "- [SHOULD] a.py:1 — nicer (spec: none)"
    else:
        r = _create(who, project, "address_review", pr=12, review_id=512)
        assert r.status_code == 422
        assert "no BLOCKING finding — nothing to address" in r.text
    _review(api, 513, "- [NIT] b.py:2 — x (spec: none)")
    r = _create(who, project, "address_review", pr=12, review_id=513)
    assert r.status_code == 422
    label = "BLOCKING or SHOULD" if gate == "should" else "BLOCKING"
    assert f"no {label} finding — nothing to address" in r.text


@pytest.mark.parametrize(
    ("feedback", "gate", "expected"),
    [
        ("- [SHOULD] a.py:1 — nicer name", "should", False),
        ("- [NIT] a.py:1 — style", "should", True),
        ("- [NIT] a.py:1 — style", "nit", False),
        ("- [SHOULD] a.py:1 — nicer name", "blocking", True),
    ],
)
def test_bot_round_needs_no_run_follows_the_gate(feedback, gate, expected):
    assert pr_jobs.bot_round_needs_no_run(feedback, gate=gate) is expected


def test_the_planes_own_policy_hold_is_a_human_decision(api, alice):
    who, project = alice
    _review(api, 503, f"{rc.POLICY_HOLD_MARKER}\nAutop policy: restricted paths")
    with api.db.transaction() as conn:
        job = conn.execute(
            "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
            "target, priority, state, repo_id) VALUES (gen_random_uuid(), %s, %s, "
            "'k', 'pr_review', 't', 'P1', 'succeeded', %s) RETURNING id",
            (who.workspace_id, project, APP["id"]),
        ).fetchone()
        conn.execute(
            "INSERT INTO review_posts (workspace_id, job_id, kind, repo_id, pr_number, "
            "head_sha, attempt_id, epoch, state, policy_hold, github_ids) VALUES "
            "(%s, %s, 'pr_review', %s, 12, %s, gen_random_uuid(), 1, 'posted', TRUE, "
            "'[503]'::jsonb)",
            (who.workspace_id, job["id"], APP["id"], SHA),
        )
    r = _create(who, project, "address_review", pr=12, review_id=503)
    assert r.status_code == 422 and "policy hold" in r.text


def test_a_human_review_forwards_its_full_text(api, alice):
    who, project = alice
    _review(api, 504, "Please also handle the empty case.", user="bob")
    row = _packet(api, who, project, "address_review", pr=12, review_id=504)
    assert row["packet"]["source"] == "human"
    assert row["packet"]["feedback"] == "Please also handle the empty case."


def test_a_mention_ships_the_plane_built_context(api, alice):
    who, project = alice
    api.fake.issue_comment_by_id[("acme/app", 77)] = {
        "id": 77,
        "user": {"login": "alice"},
        "body": "@autop-coder rename this",
        "created_at": "2026-01-02T00:00:00Z",
    }
    api.fake.comments[("acme/app", 12)] = [
        {
            "id": 76,
            "user": {"login": "bob"},
            "body": "the variable x is unclear",
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    api.fake.threads[("acme/app", 12)] = [
        {
            "id": "T1",
            "isResolved": False,
            "path": "a.py",
            "line": 3,
            "startLine": None,
            "originalLine": 3,
            "originalStartLine": None,
            "diffSide": "RIGHT",
            "comments": {
                "nodes": [
                    {
                        "author": {"login": "bob"},
                        "body": "rename x",
                        "diffHunk": "@@ -1 +1 @@\n+x = 1",
                        "createdAt": "2026-01-01T00:00:00Z",
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }
    ]
    row = _packet(api, who, project, "address_review", pr=12, comment_id=77)
    packet = row["packet"]
    assert packet["source"] == "mention" and packet["mention_author"] == "alice"
    assert packet["trigger_comment_id"] == 77
    context = packet["mention_context"]
    assert context.startswith("=== MENTION CONTEXT ===")
    assert "a.py:3 (RIGHT)" in context and "@bob: rename x" in context
    assert "@bob: the variable x is unclear" in context


def test_address_review_needs_exactly_one_feedback_source(api, alice):
    who, project = alice
    assert _create(who, project, "address_review", pr=12).status_code == 422
    r = _create(who, project, "address_review", pr=12, review_id=1, comment_id=2)
    assert r.status_code == 422


# ── apply_suggestion ─────────────────────────────────────────────────────────


def test_a_committable_suggestion_is_parsed_on_the_plane(api, alice):
    who, project = alice
    api.fake.review_comments[("acme/app", 88)] = {
        "id": 88,
        "pull_request_url": "https://api.github.test/repos/acme/app/pulls/12",
        "path": "a.py",
        "start_line": None,
        "line": 2,
        "side": "RIGHT",
        "body": "Nicer:\n```suggestion\nTWO\n```",
    }
    row = _packet(api, who, project, "apply_suggestion", pr=12, comment_id=88)
    assert row["packet"]["suggestion"] == {
        "path": "a.py",
        "start_line": 2,
        "line": 2,
        "replacement": ["TWO"],
    }
    assert row["packet"]["route"]["full"]["model"] == "haiku"


def test_a_left_side_or_plain_comment_is_not_a_suggestion(api, alice):
    who, project = alice
    api.fake.review_comments[("acme/app", 89)] = {
        "id": 89,
        "pull_request_url": "https://api.github.test/repos/acme/app/pulls/12",
        "path": "a.py",
        "line": 2,
        "side": "LEFT",
        "body": "```suggestion\nTWO\n```",
    }
    r = _create(who, project, "apply_suggestion", pr=12, comment_id=89)
    assert r.status_code == 422 and "no applicable" in r.text


# ── address_issue_comment ────────────────────────────────────────────────────


def test_an_issue_comment_job_carries_the_comment(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "labels": []}
    api.fake.issue_comment_by_id[("acme/app", 99)] = {
        "id": 99,
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
        "user": {"login": "carol"},
        "body": "Why async?",
    }
    row = _packet(api, who, project, "address_issue_comment", issue=7, comment_id=99)
    assert row["packet"]["issue"] == 7 and row["packet"]["feedback"] == "Why async?"


def test_issue_comments_on_prs_or_held_issues_are_refused(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 8)] = {"number": 8, "body": "", "pull_request": {}}
    api.fake.issues[("acme/app", 9)] = {
        "number": 9,
        "body": "",
        "labels": [{"name": "needs-human"}],
    }
    r = _create(who, project, "address_issue_comment", issue=8, comment_id=1)
    assert r.status_code == 422 and "pull request" in r.text
    r = _create(who, project, "address_issue_comment", issue=9, comment_id=1)
    assert r.status_code == 422 and "needs-human" in r.text
