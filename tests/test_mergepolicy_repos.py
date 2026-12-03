"""Repository-scoped automerge policy (control spec 014, US1): the `repos`
filter on target rules and `epic_finalize`, the object form of
`restricted_paths`, and rule selection per repository. Pure: no database."""

from __future__ import annotations

import copy

import pytest

from atc import projectconfig
from atc.flows import mergepolicy as mp
from atc.flows import review_context as rc
from atc.projectconfig import policy

SHA = "a" * 40
BOT = "autop-reviewer[bot]"
REPOS_PROBLEM = "repos must be a non-empty list of repository names"
PATHS_PROBLEM = "restricted_paths must be a list of strings or an object"

# control/examples/autop-project-config.json's automerge block (control main
# 0462876; restricted paths abridged): no `repos`, list-form paths.
EXAMPLE = {
    "target": [
        {
            "base": "main",
            "arm_github_automerge": False,
            "bot_reviewer_approve_needed": True,
            "human_reviewer_approve_needed": True,
            "human_reviewer": "example-user",
        },
        {
            "base": "epic/*",
            "arm_github_automerge": False,
            "bot_reviewer_approve_needed": True,
            "human_reviewer_approve_needed": False,
            "human_reviewer": "example-user",
        },
    ],
    "epic_finalize": {
        "base": "main",
        "head": "epic/*",
        "bot_reviewer_approve_needed": True,
        "human_reviewer_approve_needed": True,
        "human_reviewer": "example-user",
    },
    "restricted_paths": [".env*", "**/.env*", "deploy/**", "atc/flows/*.py"],
}


def _automerge(**block):
    problems: list[str] = []
    return policy.automerge_config("project", block, problems), problems


def _pr(base="main", head="feat/x", files=("app.py",)):
    return {
        "baseRefName": base,
        "headRefName": head,
        "headRefOid": SHA,
        "labels": [{"name": "autop"}],
        "reviews": [
            {"state": "APPROVED", "author": {"login": BOT}, "commit": {"oid": SHA}}
        ],
        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "files": [{"path": p} for p in files],
    }


# ── parsing (S4, S5, S6, S7, S8) ─────────────────────────────────────────────


def test_target_rule_repos_are_validated_and_normalised():
    config, problems = _automerge(
        target=[
            {"base": "main"},
            {"base": "main", "repos": [" autop-dev/ATC ", "landing", "autop-dev/*"]},
            {"base": "main", "repos": []},
            {"base": "main", "repos": "autop-dev/atc"},
            {"base": "main", "repos": ["autop-dev/atc", "  "]},
            {"base": "main", "repos": [7]},
            {"base": "main", "arm_github_automerge": True, "repos": ["web"]},
            {"base": "main", "arm_github_automerge": True, "repos": []},
        ]
    )
    rules = config["target"]
    assert len(rules) == 3
    assert "repos" not in rules[0]
    assert rules[1]["repos"] == ("autop-dev/ATC", "landing", "autop-dev/*")
    assert rules[2]["repos"] == ("web",) and rules[2]["arm_github_automerge"]
    assert problems == [f"project ignores automerge target 'main': {REPOS_PROBLEM}"] * 5


def test_epic_finalize_repos_are_validated():
    finalize = {"base": "main", "head": "epic/*", "human_reviewer": "@bob"}
    config, problems = _automerge(
        target=[{"base": "main"}],
        epic_finalize={**finalize, "repos": ["autop-dev/atc"]},
    )
    assert config["epic_finalize"]["repos"] == ("autop-dev/atc",)
    assert problems == []
    for bad in ([], [""], "autop-dev/atc", None):
        config, problems = _automerge(
            target=[{"base": "main"}], epic_finalize={**finalize, "repos": bad}
        )
        assert config["epic_finalize"] is None
        assert config["target"] == [
            {
                "base": "main",
                "arm_github_automerge": False,
                "bot_reviewer_approve_needed": True,
                "human_reviewer_approve_needed": False,
            }
        ]
        assert problems == [f"project ignores automerge.epic_finalize: {REPOS_PROBLEM}"]


def test_restricted_paths_object_form_and_fallbacks():
    config, problems = _automerge(restricted_paths=["a/**", "b"])
    assert (config["restricted_paths"], problems) == (("a/**", "b"), [])
    shape = {"*": ["x"], "autop-dev/atc": ["atc/**"], " atc ": ["db/**"], "web": []}
    config, problems = _automerge(restricted_paths=shape)
    assert config["restricted_paths"] == {
        "*": ("x",),
        "autop-dev/atc": ("atc/**",),
        "atc": ("db/**",),
        "web": (),
    }
    assert mp.restricted_paths_for(config, "autop-dev/atc") == ("x", "atc/**", "db/**")
    # Keys equal once trimmed add up (nothing is overwritten); " * " is `*`.
    config, problems = _automerge(
        restricted_paths={"atc": ["a/**"], " atc ": ["b/**"], " * ": ["c/**"]}
    )
    assert config["restricted_paths"] == {"atc": ("a/**", "b/**"), "*": ("c/**",)}
    assert problems == []
    assert problems == []
    config, problems = _automerge(restricted_paths={"autop-dev/atc": ["atc/**"]})
    assert config["restricted_paths"] == {"autop-dev/atc": ("atc/**",)}
    assert problems == []
    for bad in ({"atc": "atc/**"}, {"atc": [1]}, {"": ["x"]}, {"*": None}, "oops"):
        config, problems = _automerge(target=[{"base": "main"}], restricted_paths=bad)
        assert config["restricted_paths"] == policy.DEFAULT_RESTRICTED_PATHS
        assert len(config["target"]) == 1
        assert len(problems) == 1 and PATHS_PROBLEM in problems[0]
        assert "using defaults" in problems[0]


# ── selection (S1, S2, S3, S4, S5, S6, S8) ───────────────────────────────────


def test_effective_rule_filters_by_repository():
    config, problems = _automerge(
        target=[
            {
                "base": "main",
                "repos": ["autop-dev/atc"],
                "human_reviewer_approve_needed": True,
                "human_reviewer": "@carol",
            },
            {"base": "main", "bot_reviewer_approve_needed": True},
        ]
    )
    assert problems == []
    atc = mp.effective_rule(config, "main", "feat/x", repo="autop-dev/atc")
    landing = mp.effective_rule(config, "main", "feat/x", repo="autop-dev/landing")
    assert atc["human_reviewer_approve_needed"] is True
    assert landing["human_reviewer_approve_needed"] is False
    pr = _pr()
    assert mp.evaluate(pr, policy=config, reviewer_bot=BOT, repo="autop-dev/atc") == (
        "wait",
        ["human-not-approved-current-head:carol"],
    )
    assert mp.evaluate(
        pr, policy=config, reviewer_bot=BOT, repo="autop-dev/landing"
    ) == ("merge", [])


def test_rule_precedence_exact_scoped_order():
    rules = [
        {"base": "release/*", "human_reviewer": "glob-unscoped"},
        {"base": "*", "repos": ["atc"], "human_reviewer": "glob-scoped"},
        {"base": "main", "human_reviewer": "exact-unscoped"},
        {"base": "main", "repos": ["web"], "human_reviewer": "exact-web"},
        {"base": "main", "repos": ["atc"], "human_reviewer": "exact-scoped-1"},
        {"base": "main", "repos": ["autop-dev/*"], "human_reviewer": "exact-scoped-2"},
    ]
    config, _ = _automerge(target=rules)

    def pick(base, repo):
        return mp.effective_rule(config, base, "feat/x", repo=repo)["human_reviewer"]

    # Exact base beats a glob; scoped beats unscoped; then list order.
    assert pick("main", "autop-dev/atc") == "exact-scoped-1"
    assert pick("main", "autop-dev/web") == "exact-web"
    assert pick("main", "other/landing") == "exact-unscoped"
    # Both globs match: the scoped one beats the earlier unscoped one, which
    # applies where the scoped one does not.
    assert pick("release/1", "autop-dev/atc") == "glob-scoped"
    assert pick("release/1", "autop-dev/web") == "glob-unscoped"
    # The repository's candidates come first for the fallback human.
    fallback = _automerge(
        target=[
            {"base": "dev", "repos": ["web"], "human_reviewer": "@web-human"},
            {"base": "dev", "repos": ["atc"], "human_reviewer": "@atc-human"},
            {"base": "main", "repos": ["atc"]},
        ]
    )[0]
    rule = mp.effective_rule(fallback, "main", "feat/x", repo="autop-dev/atc")
    assert mp.default_human(fallback, rule, repo="autop-dev/atc") == "atc-human"
    assert mp.default_human(fallback, rule) == "web-human"  # unchanged without repo


def test_no_candidate_rule_waits_and_keeps_automerge_enabled():
    raw = {"automerge": {"target": [{"base": "main", "repos": ["autop-dev/atc"]}]}}
    config, problems = projectconfig.parse(raw)
    assert problems == []
    # The queue (intake_pr) and sweep enablement checks read just this.
    assert bool(config.automerge.get("target")) is True
    assert mp.effective_rule(config.automerge, "main", "x", repo="acme/web") is None
    assert mp.evaluate(
        _pr(), policy=config.automerge, reviewer_bot=BOT, repo="acme/web"
    ) == ("wait", ["no-target-rule"])
    assert mp.designated_human(config.automerge, "main", "x", repo="acme/web") == ""


def test_epic_finalize_overlay_respects_repos():
    config, problems = _automerge(
        target=[{"base": "main"}],
        epic_finalize={
            "base": "main",
            "head": "epic/*",
            "repos": ["autop-dev/atc"],
            "human_reviewer_approve_needed": True,
            "human_reviewer": "@carol",
        },
    )
    assert problems == []
    atc = mp.effective_rule(config, "main", "epic/x", repo="autop-dev/atc")
    web = mp.effective_rule(config, "main", "epic/x", repo="autop-dev/web")
    assert atc["human_reviewer_approve_needed"] is True
    assert atc["human_reviewer"] == "@carol" and "repos" not in atc
    assert web == {
        "base": "main",
        "arm_github_automerge": False,
        "bot_reviewer_approve_needed": True,
        "human_reviewer_approve_needed": False,
    }
    pr = _pr(head="epic/x")
    assert mp.evaluate(pr, policy=config, reviewer_bot=BOT, repo="autop-dev/web") == (
        "merge",
        [],
    )
    assert mp.evaluate(pr, policy=config, reviewer_bot=BOT, repo="autop-dev/atc")[
        1
    ] == ["human-not-approved-current-head:carol"]


def test_policy_restricted_files_is_the_effective_policy_set():
    """The verdict's set is the policy's: a list form as given, an object
    form's `*` (or the defaults) plus the repository's keys. There is no
    reviewer-only list on top (2026-10-11)."""
    files = ["docs/secret/a.md", "deploy/run.sh", "atc/x.py", "web/y.ts"]
    listed = _automerge(restricted_paths=["docs/**"])[0]
    assert rc.policy_restricted_files(files, listed, "autop-dev/atc") == [
        "docs/secret/a.md"
    ]
    star = _automerge(restricted_paths={"*": ["docs/secret/**"], "atc": ["atc/**"]})[0]
    assert rc.policy_restricted_files(files, star, "autop-dev/atc") == [
        "docs/secret/a.md",
        "atc/x.py",
    ]
    assert rc.policy_restricted_files(files, star, "autop-dev/web") == [
        "docs/secret/a.md"
    ]
    no_star = _automerge(restricted_paths={"web": ["web/**"]})[0]
    assert rc.policy_restricted_files(files, no_star, "autop-dev/atc") == [
        "deploy/run.sh"
    ]
    assert rc.policy_restricted_files(files, no_star, "autop-dev/web") == [
        "deploy/run.sh",
        "web/y.ts",
    ]


def test_an_empty_list_restricts_nothing_and_an_absent_key_means_defaults():
    """The operator's rule: a present `restricted_paths` is applied as is,
    so `[]` turns the human gate off for every path the defaults name; only
    a missing key falls back to the defaults, which now carry the reviewer's
    former built-in patterns (workflows, actions, migrations, key material)."""
    files = [
        ".github/workflows/ci.yml",
        ".github/actions/x/action.yml",
        "migrations/0001.sql",
        "db/migrations/0006.sql",
        "certs/x.pem",
        "deploy/x.key",
        ".env.prod",
        "app.py",
    ]
    off = _automerge(target=[{"base": "main"}], restricted_paths=[])[0]
    assert off["restricted_paths"] == ()
    assert mp.restricted_paths_for(off, "autop-dev/atc") == ()
    assert rc.policy_restricted_files(files, off, "autop-dev/atc") == []
    pr = _pr(files=tuple(files))
    assert mp.evaluate(pr, policy=off, reviewer_bot=BOT, repo="autop-dev/atc") == (
        "merge",
        [],
    )
    # The parser never reinstates the defaults behind an explicit list.
    problems: list[str] = []
    assert (
        policy.automerge_config("project", {"restricted_paths": []}, problems)[
            "restricted_paths"
        ]
        == ()
    )
    assert problems == []
    absent = _automerge(target=[{"base": "main"}])[0]
    assert absent["restricted_paths"] == policy.DEFAULT_RESTRICTED_PATHS
    assert rc.policy_restricted_files(files, absent, "autop-dev/atc") == files[:-1]
    assert mp.evaluate(pr, policy=absent, reviewer_bot=BOT, repo="autop-dev/atc")[
        1
    ] == ["restricted-path-no-human-reviewer"]
    assert not hasattr(rc, "RESTRICTED_PATH_PATTERNS")


def test_restricted_paths_for_unions_star_defaults_and_matching_keys():
    listed = _automerge(restricted_paths=["a", "b"])[0]
    assert mp.restricted_paths_for(listed, "autop-dev/atc") == ("a", "b")
    shape = {
        "*": ["shared/**", "dup"],
        "autop-dev/ATC": ["atc/**", "dup"],
        "landing": ["site/**"],
        "AUTOP-DEV/*": ["org/**"],
    }
    config = _automerge(restricted_paths=shape)[0]
    assert mp.restricted_paths_for(config, "Autop-Dev/atc") == (
        "shared/**",
        "dup",
        "atc/**",
        "org/**",
    )
    assert mp.restricted_paths_for(config, "autop-dev/web") == (
        "shared/**",
        "dup",
        "org/**",
    )
    assert mp.restricted_paths_for(config, "autop-dev/landing") == (
        "shared/**",
        "dup",
        "site/**",
        "org/**",
    )
    no_star = _automerge(
        target=[{"base": "main"}], restricted_paths={"atc": ["atc/**"]}
    )[0]
    assert mp.restricted_paths_for(no_star, "autop-dev/atc") == (
        *policy.DEFAULT_RESTRICTED_PATHS,
        "atc/**",
    )
    assert (
        mp.restricted_paths_for(no_star, "autop-dev/web")
        == policy.DEFAULT_RESTRICTED_PATHS
    )
    # The merge decision applies the repository's set.
    pr = _pr(files=("atc/x.py",))
    decide = mp.evaluate
    assert decide(pr, policy=no_star, reviewer_bot=BOT, repo="autop-dev/web") == (
        "merge",
        [],
    )
    assert decide(pr, policy=no_star, reviewer_bot=BOT, repo="autop-dev/atc") == (
        "refuse",
        ["restricted-path-no-human-reviewer"],
    )


@pytest.mark.parametrize(
    ("pattern", "repo", "expected"),
    [
        ("autop-dev/atc", "Autop-Dev/ATC", True),
        ("ATC", "autop-dev/atc", True),
        ("atc", "autop-dev/atc-web", False),
        ("autop-dev/*", "autop-dev/web", True),
        ("other/*", "autop-dev/web", False),
        ("a?c", "autop-dev/atc", True),
    ],
)
def test_repo_matches(pattern, repo, expected):
    assert mp.repo_matches(pattern, repo) is expected


# ── FR-007: today's configurations decide identically (S10) ──────────────────


def test_example_configuration_decides_identically_without_repos():
    raw = {"automerge": copy.deepcopy(EXAMPLE)}
    config, problems = projectconfig.parse(raw)
    assert problems == []
    am = config.automerge
    assert am["restricted_paths"] == tuple(EXAMPLE["restricted_paths"])
    for base, head in (("main", "feat/x"), ("main", "epic/x"), ("epic/x", "feat/y")):
        legacy = mp.effective_rule(am, base, head)
        assert legacy is not None
        for repo in ("autop-dev/atc", "autop-dev/web"):
            assert mp.effective_rule(am, base, head, repo=repo) == legacy
            assert mp.restricted_paths_for(am, repo) == am["restricted_paths"]
            assert mp.designated_human(am, base, head, repo=repo) == "example-user"
            for files in (("app.py",), ("deploy/x.sh",)):
                pr = _pr(base=base, head=head, files=files)
                assert mp.evaluate(
                    pr, policy=am, reviewer_bot=BOT, repo=repo
                ) == mp.evaluate(pr, policy=am, reviewer_bot=BOT)
