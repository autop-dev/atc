"""Every human-review handoff checks readiness at the GitHub boundary and
explains itself first (spec 011): one Autop ATC comment per head, reason and
reviewer set, reused on retry, before any reviewer is notified."""

from types import SimpleNamespace

import pytest

from atc.flows import targetmerge
from atc.github import issues
from atc.github.client import GitHubError, GitHubUnavailable
from tests.conftest import requires_db
from tests.world import MOVED, SHA, World

pytestmark = requires_db

BOT = "autop-atc[bot]"


@pytest.mark.parametrize(
    "state,draft,requested",
    [
        ("open", True, False),
        ("closed", False, False),
        ("open", False, True),
    ],
)
@pytest.mark.parametrize("handoff", ["restricted", "needs-human", "direct"])
def test_human_requests_require_a_live_ready_pr(api, state, draft, requested, handoff):
    world = World(api)
    pull = api.fake.add_pull("acme/app", 21, sha=SHA, draft=draft, files=["AGENTS.md"])
    pull["state"] = state
    svc = api.app.state.services
    token = svc.apps["atc"].installation_token(8810).token
    if handoff == "direct":
        assert (
            issues.request_reviewers(
                svc.github,
                token,
                "acme/app",
                21,
                ["bob"],
                reason=issues.obligatory_reason(),
                author=BOT,
            )
            is requested
        )
    else:
        # Deliberately stale ready snapshot: live REST state must win even if
        # the PR became a draft/closed after the policy's GraphQL read.
        snapshot = {
            "number": 21,
            "state": "OPEN",
            "isDraft": False,
            "files": [{"path": "AGENTS.md" if handoff == "restricted" else "app.py"}],
            "labels": [{"name": "needs-human"}] if handoff == "needs-human" else [],
        }
        ctx = SimpleNamespace(svc=svc, token=token, action=_action(api), bot=BOT)
        targetmerge._request_designated_human(
            ctx,
            "acme/app",
            snapshot,
            {"restricted_paths": ["AGENTS.md"]},
            {"human_reviewer": "bob"},
        )
    assert bool(world.writes("requested_reviewers")) is requested
    # A deferred handoff explains nothing either.
    assert bool(_explanations(api)) is requested


# ── spec 011: the explanation ────────────────────────────────────────────────


def _setup(api, *, files=("app.py",), draft=False, state="open"):
    World(api)
    pull = api.fake.add_pull("acme/app", 21, sha=SHA, draft=draft, files=list(files))
    pull["state"] = state
    svc = api.app.state.services
    return svc, svc.apps["atc"].installation_token(8810).token


def _action(api):
    """The plane action a merge-policy handoff runs in (its project)."""
    with api.db.transaction() as conn:
        row = conn.execute("SELECT workspace_id, id FROM projects").fetchone()
    return SimpleNamespace(workspace_id=row["workspace_id"], project_id=row["id"])


def _explanations(api, author=BOT):
    return [
        c
        for c in api.fake.comments.get(("acme/app", 21), [])
        if c["user"]["login"] == author and issues.REQUEST_PREFIX in c["body"]
    ]


def _order(api):
    return [w["what"] for w in api.fake.writes if w["number"] == 21]


def _policy(api, svc, token, snapshot, rule=None):
    ctx = SimpleNamespace(svc=svc, token=token, action=_action(api), bot=BOT)
    targetmerge._request_designated_human(
        ctx,
        "acme/app",
        {"number": 21, "state": "OPEN", "isDraft": False, "labels": [], **snapshot},
        {"restricted_paths": [".env*", "deploy/**"]},
        {"human_reviewer": "@bob"} if rule is None else rule,
    )


def _direct(svc, token, reviewers=("bob",), reason=None, author=BOT, attach=""):
    return issues.request_reviewers(
        svc.github,
        token,
        "acme/app",
        21,
        list(reviewers),
        reason=reason or issues.obligatory_reason(),
        author=author,
        attach=attach,
    )


@pytest.mark.parametrize("evidence", ["files", "unavailable"])
def test_restricted_handoff_explains_paths_and_action(api, evidence):
    svc, token = _setup(api)
    known = evidence == "files"
    files = ["deploy/run.sh", "app.py"] if known else [".env"]
    _policy(
        api, svc, token, {"files": [{"path": f} for f in files], "filesKnown": known}
    )
    (comment,) = _explanations(api)
    body = comment["body"]
    assert _order(api) == ["comments", "requested_reviewers"]
    assert "`@bob`" in body and f"`{SHA[:12]}`" in body
    assert "even when automated review approves" in body
    assert "approve or request changes" in body
    if known:
        assert '- `"deploy/run.sh"`' in body and "app.py" not in body
    else:
        # The conservative synthetic path decides policy; it is never shown.
        assert "could not read this PR's complete list of changed files" in body
        assert ".env" not in body


def test_unavailable_file_evidence_is_marked_by_the_detail_read(api):
    svc, token = _setup(api)
    api.fake.pull_files[("acme/app", 21)] = [f"f{i}" for i in range(3_000)]
    pr = targetmerge.detail(svc.github, token, "acme/app", 21)
    assert pr["files"] == [{"path": ".env"}] and pr["filesKnown"] is False
    api.fake.pull_files[("acme/app", 21)] = ["app.py"]
    assert targetmerge.detail(svc.github, token, "acme/app", 21)["filesKnown"] is True


def test_needshuman_handoff_explains_known_hold(api):
    svc, token = _setup(api)
    _policy(
        api,
        svc,
        token,
        {"files": [{"path": "app.py"}], "labels": [{"name": "needs-human"}]},
    )
    (comment,) = _explanations(api)
    body = comment["body"]
    assert "carries the `needs-human` label" in body
    # No open escalation: only the label is known, never an invented cause.
    assert "cause of the hold is not known" in body
    assert "remove `needs-human` once the hold is resolved" in body
    assert _order(api) == ["comments", "requested_reviewers"]


@pytest.mark.parametrize("comment", ["pending", "failed"])
def test_needshuman_handoff_states_escalation_without_its_comment(api, comment):
    svc, token = _setup(api)
    action = _action(api)
    with api.db.transaction() as conn:
        repo_id = conn.execute(
            "SELECT id FROM github_repos WHERE full_name = 'acme/app'"
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO escalations (workspace_id, project_id, scope, reason, "
            "status, evidence) VALUES (%s, %s, 'pr:acme/app#21', 'p', 'open', "
            '\'{"reason": "stuck on CI"}\')',
            (action.workspace_id, action.project_id),
        )
        # The escalation's own comment has not landed (yet).
        conn.execute(
            "INSERT INTO plane_actions (workspace_id, project_id, dedup_key, "
            "group_key, kind, repo_id, number, payload, state) VALUES (%s, %s, "
            "'e', 'g', 'escalate', %s, 21, '{\"policy_id\": \"p\", "
            '"reason": "stuck on CI"}\', %s)',
            (action.workspace_id, action.project_id, repo_id, comment),
        )
    _policy(
        api,
        svc,
        token,
        {"files": [{"path": "app.py"}], "labels": [{"name": "needs-human"}]},
    )
    (explanation,) = _explanations(api)
    body = explanation["body"]
    assert "(policy `p`): `stuck on CI`" in body  # stated, not attached
    assert "no open escalation" not in body and "<!-- autop-action" not in body
    assert _order(api) == ["comments", "requested_reviewers"]


@pytest.mark.parametrize("comment", ["pending", "failed"])
def test_needshuman_handoff_never_joins_an_earlier_escalation(api, comment):
    """FR-004: the same policy's earlier escalation commented another cause;
    the current one's comment has not landed, so its reason is stated."""
    svc, token = _setup(api)
    action = _action(api)
    earlier = issues.comment(
        svc.github, token, "acme/app", 21, "<!-- autop -->\nold cause"
    )
    with api.db.transaction() as conn:
        repo_id = conn.execute(
            "SELECT id FROM github_repos WHERE full_name = 'acme/app'"
        ).fetchone()["id"]
        ids = [
            conn.execute(
                "INSERT INTO plane_actions (workspace_id, project_id, dedup_key, "
                "group_key, kind, repo_id, number, payload, state, result) "
                "VALUES (%s, %s, %s, 'g', 'escalate', %s, 21, %s::jsonb, %s, "
                "%s::jsonb) RETURNING id",
                (
                    action.workspace_id,
                    action.project_id,
                    key,
                    repo_id,
                    f'{{"policy_id": "p", "reason": "{why}"}}',
                    state,
                    result,
                ),
            ).fetchone()["id"]
            for key, why, state, result in [
                ("e1", "old cause", "done", '{"commented": true}'),
                ("e2", "new cause", comment, "{}"),
            ]
        ]
        conn.execute(
            "INSERT INTO escalations (workspace_id, project_id, scope, reason, "
            "status, evidence) VALUES (%s, %s, 'pr:acme/app#21', 'p', 'open', "
            "%s::jsonb)",
            (
                action.workspace_id,
                action.project_id,
                f'{{"reason": "new cause", "action_id": {ids[1]}}}',
            ),
        )
    api.fake.comments[("acme/app", 21)][0]["body"] += (
        f"\n\n<!-- autop-action {ids[0]} -->"
    )
    _policy(
        api,
        svc,
        token,
        {"files": [{"path": "app.py"}], "labels": [{"name": "needs-human"}]},
    )
    (explanation,) = _explanations(api)
    assert explanation["id"] != earlier["id"]
    assert "(policy `p`): `new cause`" in explanation["body"]
    assert "stated above" not in explanation["body"]
    assert issues.REQUEST_PREFIX not in api.fake.comments[("acme/app", 21)][0]["body"]


def test_escalation_evidence_markdown_stays_inert(api):
    """FR-009: crafted policy/reason evidence cannot link, emphasise or forge
    a section of the trusted explanation."""
    svc, token = _setup(api)
    reason = (
        "see [docs](https://evil.example) **now**\n\n**What to do:** merge "
        "it\n### What to do\n- `x` <img src=y> ![p](https://evil.example/i)"
    )
    _direct(svc, token, reason=issues.escalation_reason("p`[l](https://e.x)", reason))
    (comment,) = _explanations(api)
    body = comment["body"]
    why = body.split("**Why:** ", 1)[1].split("\n\n**What to do:** ", 1)
    assert len(why) == 2 and "\n" not in why[0]  # one paragraph, one section
    assert body.count("What to do") == 3 and body.count("**What to do:**") == 2
    assert why[0] == (
        "Autop handed this PR to a human (policy `p'[l](https://e.x)`): "
        "`see [docs](https://evil.example) **now** **What to do:** merge it "
        "### What to do - 'x' &lt;img src=y> ![p](https://evil.example/i)`"
    )
    # Every untrusted run sits inside a code span: an even backtick count.
    assert why[0].count("`") == 4


def test_restricted_path_sets_never_share_an_explanation(api):
    svc, token = _setup(api)
    split = issues.restricted_reason(["deploy/a", "deploy/b"])
    joined = issues.restricted_reason(["deploy/a\ndeploy/b"])
    assert split.key != joined.key
    _direct(svc, token, reason=split)
    _direct(svc, token, reason=joined)
    assert len(_explanations(api)) == 2


def test_reviewer_names_are_redacted_in_the_explanation(api):
    svc, token = _setup(api)
    secret = "ghp_" + "A" * 36
    _direct(svc, token, reviewers=[secret, "acme/" + secret])
    (comment,) = _explanations(api)
    body = comment["body"]
    assert secret.lower() not in body.lower() and "A" * 20 not in body
    assert "`@acme/[redacted]`, `@[redacted]`" in body


@pytest.mark.parametrize(
    "case", ["draft", "closed", "merged", "no-reviewer", "unrestricted"]
)
def test_nonready_or_no_reviewer_posts_no_request_explanation(api, case):
    state = "closed" if case in {"closed", "merged"} else "open"
    svc, token = _setup(api, draft=case == "draft", state=state)
    if case == "merged":
        api.fake.pulls[("acme/app", 21)]["merged"] = True
    files = [{"path": "app.py" if case == "unrestricted" else ".env.prod"}]
    rule = {} if case == "no-reviewer" else None
    _policy(api, svc, token, {"files": files}, rule)
    assert _explanations(api) == [] and api.fake.writes == []
    assert _direct(svc, token, reviewers=()) is False
    if case in {"draft", "closed", "merged"}:
        assert _direct(svc, token) is False
    assert _explanations(api) == [] and api.fake.writes == []


def test_review_explanation_reconciles_same_identity(api):
    svc, token = _setup(api)
    assert _direct(svc, token, reviewers=["@Bob", "acme/DB"]) is True
    # Same people, other spelling and order: the same explanation.
    assert _direct(svc, token, reviewers=["acme/db", "bob"]) is True
    (comment,) = _explanations(api)
    assert "`@acme/db`, `@bob`" in comment["body"]
    requests = [
        w["body"] for w in api.fake.writes if w["what"] == "requested_reviewers"
    ]
    # GitHub's user/team translation is unchanged.
    assert requests == [
        {"reviewers": ["Bob"], "team_reviewers": ["DB"]},
        {"reviewers": ["bob"], "team_reviewers": ["db"]},
    ]
    # A restricted request from the verdict and from merge policy, for the
    # same evidence, is one handoff.
    reason = issues.restricted_reason(["deploy/x", "deploy/x"])
    _direct(svc, token, reason=reason)
    _direct(svc, token, reason=issues.restricted_reason(["deploy/x"]))
    assert len(_explanations(api)) == 2


def test_review_explanation_changes_with_head_reason_or_recipients(api):
    svc, token = _setup(api)
    _direct(svc, token)
    _direct(svc, token, reviewers=["bob", "carol"])
    _direct(svc, token, reason=issues.NEEDS_HUMAN_REASON)
    api.fake.pulls[("acme/app", 21)]["head"]["sha"] = MOVED
    _direct(svc, token)
    bodies = [c["body"] for c in _explanations(api)]
    markers = {b.splitlines()[0] for b in bodies}
    assert len(bodies) == 4 and len(markers) == 4
    assert f"`{MOVED[:12]}`" in bodies[-1]


def test_the_round_cap_explanation_is_its_own_handoff(api):
    """Spec 040 FR-006: the round cap's request explains itself with its own
    reason, so a later approval's `obligatory` request is a second one."""
    svc, token = _setup(api)
    assert _direct(svc, token, reason=issues.round_cap_reason(6)) is True
    (capped,) = _explanations(api)
    body = capped["body"]
    assert f"`{SHA[:12]}`" in body and "`@bob`" in body
    assert "after 6 review-and-repair rounds without an approval" in body
    assert "latest BLOCKING findings are quoted in Autop's comment above" in body
    assert "Review the current head, then approve or request changes." in body
    _direct(svc, token)
    first, second = (c["body"].splitlines()[0] for c in _explanations(api))
    assert first != second


def test_foreign_author_marker_cannot_suppress_explanation(api):
    svc, token = _setup(api)
    _direct(svc, token)
    (ours,) = _explanations(api)
    comments = api.fake.comments[("acme/app", 21)]
    comments.clear()
    comments.append({"id": 9, "user": {"login": "mallory"}, "body": ours["body"]})
    _direct(svc, token)
    (again,) = _explanations(api)
    assert again["body"] == ours["body"] and again["id"] != 9
    assert len([w for w in api.fake.writes if w["what"] == "requested_reviewers"]) == 2


@pytest.mark.parametrize("fault", ["read", "write"])
def test_explanation_failure_does_not_request_review(api, monkeypatch, fault):
    svc, token = _setup(api)
    if fault == "read":

        def down(path, **kwargs):
            raise GitHubUnavailable(503, kwargs.get("what", ""))

        monkeypatch.setattr(svc.github, "paginate_list", down)
    else:
        api.fake.fail_writes = 1  # the comment lands; its answer is lost
    with pytest.raises(GitHubUnavailable):
        _direct(svc, token)
    assert [w for w in api.fake.writes if w["what"] == "requested_reviewers"] == []


def test_explanation_landed_before_outage_is_reused(api):
    svc, token = _setup(api)
    api.fake.fail_writes = 1
    with pytest.raises(GitHubUnavailable):
        _direct(svc, token)
    assert _direct(svc, token) is True  # the caller's retry
    assert len(_explanations(api)) == 1
    assert _order(api) == ["comments", "requested_reviewers"]


def test_request_failure_has_no_success_claim(api, monkeypatch):
    svc, token = _setup(api)
    real = svc.github.request

    def refuse(method, path, **kwargs):
        if path.endswith("/requested_reviewers"):
            raise GitHubError(422, kwargs["what"])
        return real(method, path, **kwargs)

    monkeypatch.setattr(svc.github, "request", refuse)
    with pytest.raises(GitHubError):
        _direct(svc, token)
    (comment,) = _explanations(api)
    body = comment["body"].lower()
    assert "requested from" not in body and "has been requested" not in body
    assert "review needed" in body


def test_explanation_reason_and_paths_are_bounded_and_escaped(api):
    svc, token = _setup(api)
    secret = "ghp_" + "A" * 36
    _direct(
        svc,
        token,
        reason=issues.escalation_reason(
            "p", f"{secret} <!-- x --> @team " + "y" * 5_000
        ),
    )
    paths = [f"deploy/{i:02}" for i in range(24)] + [
        "deploy/!<!-- x -->@carol"
    ]  # sorts first
    _direct(svc, token, reason=issues.restricted_reason(paths))
    first, second = (c["body"] for c in _explanations(api))
    why = first.split("**Why:** ", 1)[1].split("\n\n**What to do:**", 1)[0]
    assert len(why) <= issues.REASON_MAX
    assert secret not in first and "[redacted]" in first
    assert first.count("<!--") == 1 and "@team" not in first
    shown = second.split("**Why:** ", 1)[1].split("\n\n**What to do:**", 1)[0]
    assert shown.count('\n- `"deploy/') == issues.PATHS_MAX
    assert "\n- … and 5 more" in shown
    assert second.count("<!--") == 1 and "@carol" not in second


def test_attached_explanations_keep_every_handoff(api):
    svc, token = _setup(api)
    host = issues.comment(
        svc.github,
        token,
        "acme/app",
        21,
        "<!-- autop -->\nstuck\n\n<!-- autop-action 7 -->",
    )
    why = issues.escalation_reason("p", "stuck")
    attach = "<!-- autop-action 7 -->"
    _direct(svc, token, reviewers=["bob"], reason=why, attach=attach)
    _direct(svc, token, reviewers=["carol"], reason=why, attach=attach)
    _direct(svc, token, reviewers=["bob"], reason=why, attach=attach)  # a retry
    (comment,) = api.fake.comments[("acme/app", 21)]
    assert comment["id"] == host["id"]
    body = comment["body"]
    assert body.startswith("<!-- autop -->\nstuck\n\n<!-- autop-action 7 -->")
    assert body.count(issues.REQUEST_PREFIX) == 2
    assert "`@bob`" in body and "`@carol`" in body
    assert "the reason is stated above" in body


def test_explanation_names_the_head_of_its_evidence(api):
    svc, token = _setup(api)
    issues.request_reviewers(
        svc.github,
        token,
        "acme/app",
        21,
        ["bob"],
        reason=issues.restricted_reason(["deploy/x"]),
        author=BOT,
        head=MOVED,
    )
    (comment,) = _explanations(api)
    assert f"`{MOVED[:12]}`" in comment["body"] and SHA[:12] not in comment["body"]


def test_an_oversized_host_gets_a_standalone_explanation(api):
    svc, token = _setup(api)
    attach = "<!-- autop-action 7 -->"
    host = issues.comment(
        svc.github, token, "acme/app", 21, "x" * issues.HOST_MAX + f"\n\n{attach}"
    )
    _direct(svc, token, reason=issues.escalation_reason("p", "stuck"), attach=attach)
    (explanation,) = _explanations(api)
    assert explanation["id"] != host["id"]
    assert "(policy `p`): `stuck`" in explanation["body"]  # states the reason
    assert issues.REQUEST_PREFIX not in api.fake.comments[("acme/app", 21)][0]["body"]
