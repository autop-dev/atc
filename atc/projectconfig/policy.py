"""The non-routing project policies: automerge, review, mentions, scheduler.

Ported from config.py @48839d0: `automerge_config` (957) with
`DEFAULT_RESTRICTED_PATHS` (910, now one list in `atc.flows.mergepolicy`),
`_review_skip_files` (920), `Project`'s
`review_ci` / `branches` / `implement_timeout_seconds` normalisation (230-400),
`implement_timeout_seconds` (2491) and dispatcher.py `question_mentions`
(7324). As in `schema.py`, "warn; ignored" becomes an entry in `problems`.

The scheduler block keeps the core's keys (`poll_minutes`, default 0 =
disabled for stored configs; new projects are saved with 5; `max_agents`,
default 1; `retro_hour`, the UTC hour after which the
daily retrospective runs — unset = no scheduled retro, as the core ran it
only for its own project). `engine` accepts only `deterministic`: the `llm`
engine was the headless-session sweep, which is not a flow Autop runs (D43).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from atc.flows.mergepolicy import DEFAULT_RESTRICTED_PATHS
from atc.flows.rubric import GATES
from atc.projectconfig.schema import deep_copy, repo_keyed, valid_mention

# The core's AUTOPILOT_JOB_TIMEOUT default; per project via
# `implement_timeout_seconds`.
JOB_TIMEOUT_SECONDS = 60 * 60
# Spec 035 FR-004: the project audit files S1 and S2 findings unless
# `audit.floor` says otherwise.
AUDIT_FLOOR = "S2"
SCHEDULER_ENGINES = ("deterministic",)
FEEDBACK_HUMANS = ("write", "any", "none")
FEEDBACK_DEFAULTS = {"humans": "write", "bots": {}, "max_rounds_per_head": 2}
FEEDBACK_MAX_ROUNDS = 10
_BOT_LOGIN = re.compile(r"^[A-Za-z0-9-]+\[bot\]$")
FILER = "filer"
USER_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")


def issue_assignees(scope: str, raw: Any, problems: list[str]) -> tuple[str, ...]:
    """The users assigned to a console-filed issue; ``filer`` is resolved
    against the session only when the proposal is read or confirmed."""
    if raw == FILER:
        return (FILER,)
    if isinstance(raw, list) and len(raw) <= 10:
        normalized = [x.removeprefix("@") if isinstance(x, str) else None for x in raw]
        if all(x is not None and USER_LOGIN.fullmatch(x) for x in normalized):
            return tuple(normalized)  # type: ignore[arg-type]
    problems.append(
        f'{scope} issue_assignees must be "filer" or a list of at most 10 '
        'GitHub user logins or "filer"; using "filer"'
    )
    return (FILER,)


def resolve_assignees(setting: tuple[str, ...], filer: str | None) -> list[str]:
    """Substitute the filer, deduplicate case-insensitively, and cap at ten."""
    resolved: list[str] = []
    seen: set[str] = set()
    for configured in setting:
        login = filer if configured.casefold() == FILER else configured
        folded = login.casefold() if login else ""
        if login and folded not in seen:
            resolved.append(login)
            seen.add(folded)
    return resolved[:10]


def review_skip_files(scope: str, review: Any, problems: list[str]) -> tuple:
    """`_review_skip_files`: `{"skip_files": [glob, …]}`."""
    if review is None:
        return ()
    if not isinstance(review, dict):
        problems.append(f"{scope} review must be an object; ignored")
        return ()
    unknown = sorted(set(review) - {"skip_files", "approval_gate", "feedback"})
    if unknown:
        problems.append(
            f"{scope} review keys {', '.join(map(repr, unknown))} unknown; ignored"
        )
    if "skip_files" not in review:
        return ()
    patterns = review["skip_files"]
    if not isinstance(patterns, list) or not all(
        isinstance(x, str) and x.strip() for x in patterns
    ):
        problems.append(
            f"{scope} review.skip_files must be a list of glob strings; ignored"
        )
        return ()
    return tuple(x.strip() for x in patterns)


def review_approval_gate(
    scope: str, review: Any, problems: list[str]
) -> str | dict[str, str]:
    """`review.approval_gate`: a gate for every repository, or an object of
    `*` / repository-pattern keys to gates (spec 018). Malformed → `blocking`
    with one problem; a non-object `review` is `review_skip_files`'s report."""
    if not isinstance(review, dict) or "approval_gate" not in review:
        return "blocking"

    def gate(value: Any) -> str | None:
        value = value.strip().lower() if isinstance(value, str) else None
        return value if value in GATES else None

    raw = review["approval_gate"]
    if isinstance(raw, dict):
        gates = {
            k.strip() if isinstance(k, str) else "": gate(v) for k, v in raw.items()
        }
        if all(gates.values()) and "" not in gates and len(gates) == len(raw):
            return gates
    elif value := gate(raw):
        return value
    problems.append(
        f"{scope} review.approval_gate must be one of {', '.join(GATES)} or an "
        "object of repository patterns to those; using blocking"
    )
    return "blocking"


def review_feedback(
    scope: str,
    review: Any,
    org_login: str | None,
    problems: list[str],
) -> dict:
    """Validate the effective ``review.feedback`` policy (spec 070 US1)."""
    defaults = deep_copy(FEEDBACK_DEFAULTS)

    def problem(detail: str) -> None:
        problems.append(f"{scope} review.feedback{detail}")

    if not isinstance(review, dict) or "feedback" not in review:
        return defaults
    raw = review["feedback"]
    if not isinstance(raw, dict):
        problem(" must be an object; using defaults")
        return defaults
    unknown = sorted(set(raw) - set(FEEDBACK_DEFAULTS))
    if unknown:
        problem(f" keys {', '.join(map(repr, unknown))} unknown; ignored")

    humans = raw.get("humans", defaults["humans"])
    if humans not in FEEDBACK_HUMANS:
        problem(f".humans must be one of {', '.join(FEEDBACK_HUMANS)}; using write")
    else:
        defaults["humans"] = humans

    bots = raw.get("bots", {})
    if not isinstance(bots, dict):
        problem(".bots must be an owner/repo → list object; using {}")
    else:
        valid_bots: dict[str, list[str]] = {}
        for key, value in bots.items():
            if key != "*" and not repo_keyed(
                scope, "review.feedback.bots", {key: value}, org_login, problems
            ):
                continue
            if not isinstance(value, list) or not all(
                isinstance(login, str) and _BOT_LOGIN.fullmatch(login)
                for login in value
            ):
                problem(
                    f".bots[{key!r}] must be a list of bot logins ending in [bot]; "
                    "ignored"
                )
                continue
            valid_bots[key] = list(value)
        defaults["bots"] = valid_bots

    rounds = raw.get("max_rounds_per_head", defaults["max_rounds_per_head"])
    if type(rounds) is not int or not 1 <= rounds <= FEEDBACK_MAX_ROUNDS:
        problem(
            f".max_rounds_per_head must be an integer 1-{FEEDBACK_MAX_ROUNDS}; using 2"
        )
    else:
        defaults["max_rounds_per_head"] = rounds
    return defaults


def automerge_config(
    scope: str, raw: Any, problems: list[str] | None = None
) -> dict[str, Any]:
    """Validated per-target merge policy (`automerge_config`). A legacy boolean
    or a missing block is "no targets": nothing merges."""
    problems = [] if problems is None else problems
    approval_fields = ("bot_reviewer_approve_needed", "human_reviewer_approve_needed")
    arming_fields = (*approval_fields, "human_reviewer")

    def invalid_approval(rule: Mapping[str, Any]) -> bool:
        return any(
            field in rule and not isinstance(rule[field], bool)
            for field in approval_fields
        )

    def invalid_reviewer(rule: Mapping[str, Any]) -> bool:
        reviewer = rule.get("human_reviewer")
        return "human_reviewer" in rule and (
            not isinstance(reviewer, str) or not reviewer.lstrip("@").strip()
        )

    def scoped(rule: dict, label: str) -> bool:
        """Normalise an optional `repos` filter in place; False (with a
        problem) when it is not a non-empty list of non-empty strings."""
        if "repos" not in rule:
            return True
        repos = rule["repos"]
        if not isinstance(repos, list) or not all(
            isinstance(x, str) and x.strip() for x in repos or [None]
        ):
            problems.append(
                f"{scope} ignores {label}: repos must be a non-empty list of "
                "repository names"
            )
            return False
        rule["repos"] = tuple(x.strip() for x in repos)
        return True

    if isinstance(raw, bool):
        problems.append(
            f"{scope} boolean automerge is retired and has been disabled; use "
            "the per-target automerge block"
        )
    if not isinstance(raw, dict):
        return {
            "target": [],
            "epic_finalize": None,
            "restricted_paths": DEFAULT_RESTRICTED_PATHS,
        }
    unknown = sorted(set(raw) - {"target", "epic_finalize", "restricted_paths"})
    if unknown:
        problems.append(
            f"{scope} automerge keys {', '.join(map(repr, unknown))} unknown; ignored"
        )
    targets = raw.get("target", [])
    if not isinstance(targets, list):
        problems.append(f"{scope} automerge.target must be a list")
        targets = []
    valid = []
    for rule in targets:
        arm = (
            rule.get("arm_github_automerge", False) if isinstance(rule, dict) else False
        )
        if (
            not isinstance(rule, dict)
            or not isinstance(rule.get("base"), str)
            or not isinstance(arm, bool)
            or (not arm and (invalid_approval(rule) or invalid_reviewer(rule)))
        ):
            problems.append(f"{scope} ignores malformed automerge target")
            continue
        normalized = dict(rule)
        if not scoped(normalized, f"automerge target {rule['base']!r}"):
            continue
        normalized["arm_github_automerge"] = arm
        if arm:
            if any(field in normalized for field in arming_fields):
                problems.append(f"{scope} ignores approval fields on arming rule")
            for field in arming_fields:
                normalized.pop(field, None)
            valid.append(normalized)
            continue
        normalized["bot_reviewer_approve_needed"] = rule.get(
            "bot_reviewer_approve_needed", True
        )
        normalized["human_reviewer_approve_needed"] = rule.get(
            "human_reviewer_approve_needed", False
        )
        if normalized["human_reviewer_approve_needed"] and not rule.get(
            "human_reviewer"
        ):
            problems.append(
                f"{scope} ignores target {rule['base']!r}: human_reviewer required"
            )
            continue
        valid.append(normalized)
    finalize = raw.get("epic_finalize")
    if (
        finalize is not None
        and (
            not isinstance(finalize, dict)
            or not isinstance(finalize.get("base"), str)
            or not isinstance(finalize.get("head"), str)
            or invalid_approval(finalize)
            or invalid_reviewer(finalize)
        )
    ) or (
        isinstance(finalize, dict)
        and (
            finalize.get("human_reviewer_approve_needed")
            and not finalize.get("human_reviewer")
        )
    ):
        problems.append(f"{scope} ignores invalid automerge.epic_finalize")
        finalize = None
    if isinstance(finalize, dict):
        finalize = dict(finalize)
        if not scoped(finalize, "automerge.epic_finalize"):
            finalize = None
    return {
        "target": valid,
        "epic_finalize": finalize,
        "restricted_paths": _restricted_paths(scope, raw, problems),
    }


def _restricted_paths(
    scope: str, raw: Mapping[str, Any], problems: list[str]
) -> tuple | dict:
    """A list applies to every repository; an object maps `*` or repository
    patterns to path lists (mergepolicy.restricted_paths_for unions them).
    A present key replaces the defaults — `[]` restricts nothing — and only
    an absent key (or an object without `*`) uses them. The verdict poster
    and the merge decision read the same set; the reviewer has no built-in
    list of its own (2026-10-11)."""
    paths = raw.get("restricted_paths", DEFAULT_RESTRICTED_PATHS)

    def strings(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(p, str) for p in value)

    if "restricted_paths" not in raw or strings(paths):
        return tuple(paths)
    if isinstance(paths, dict) and all(
        isinstance(k, str) and k.strip() and strings(v) for k, v in paths.items()
    ):
        merged: dict[str, tuple] = {}
        for key, values in paths.items():  # keys equal once trimmed add up
            merged[key.strip()] = (*merged.get(key.strip(), ()), *values)
        return merged
    problems.append(
        f"{scope} automerge.restricted_paths must be a list of strings or an "
        "object of repository pattern to lists of strings; using defaults"
    )
    return DEFAULT_RESTRICTED_PATHS


def review_ci(scope: str, raw: Mapping[str, Any], problems: list[str]) -> dict:
    out = {}
    for repo, required in raw.items():
        if not isinstance(required, bool):
            problems.append(f"{scope} review_ci[{repo!r}] must be a boolean; ignored")
            continue
        out[repo] = required
    return out


def branches(scope: str, raw: Mapping[str, Any], problems: list[str]) -> dict:
    """Per-repo dev/prod roles; a malformed or dev==prod entry is dropped."""
    out = {}
    for repo, roles in raw.items():
        if isinstance(roles, dict) and roles.get("dev") and roles.get("prod"):
            if roles["dev"] == roles["prod"]:
                problems.append(
                    f"{scope} branches entry for {repo!r} has dev==prod "
                    f"({roles['dev']!r}); ignored"
                )
                continue
            out[repo] = {"dev": str(roles["dev"]), "prod": str(roles["prod"])}
        else:
            problems.append(
                f"{scope} malformed branches entry for {repo!r} (need dev+prod); "
                "ignored"
            )
    return out


def implement_timeout(scope: str, value: Any, problems: list[str]) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        problems.append(
            f"{scope} implement_timeout_seconds must be a positive integer; ignored"
        )
        return None
    return value


LIMIT_DEFAULTS = {
    "fix_attempts": 2,
    "pre_review_rounds": 6,
    "epic_finding_rounds": 10,
    "pre_review_attempts": 2,
    "review_attempts": 2,
    "reviewer_rounds": 2,
}
LIMIT_MAX = 50


def limits(scope: str, raw: Any, problems: list[str]) -> dict[str, int]:
    defaults = dict(LIMIT_DEFAULTS)
    if not isinstance(raw, dict):
        problems.append(f"{scope} limits must be an object; ignored")
        return defaults
    unknown = sorted(set(raw) - set(LIMIT_DEFAULTS))
    if unknown:
        problems.append(
            f"{scope} limits keys {', '.join(map(repr, unknown))} unknown; ignored"
        )
    for key, default in LIMIT_DEFAULTS.items():
        if key not in raw:
            continue
        value = raw[key]
        valid = type(value) is int and 1 <= value <= LIMIT_MAX
        if not valid:
            problems.append(
                f"{scope} limits.{key} must be an integer 1-{LIMIT_MAX}; "
                f"using {default}"
            )
            continue
        defaults[key] = value
    return defaults


def scheduler(scope: str, raw: Any, problems: list[str]) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{scope} scheduler must be an object; ignored")
        return {}
    out: dict[str, Any] = {}
    unknown = sorted(set(raw) - {"poll_minutes", "max_agents", "engine", "retro_hour"})
    if unknown:
        problems.append(
            f"{scope} scheduler keys {', '.join(map(repr, unknown))} unknown; ignored"
        )
    poll = raw.get("poll_minutes", 0)
    if isinstance(poll, bool) or not isinstance(poll, int) or poll < 0:
        problems.append(
            f"{scope} scheduler.poll_minutes must be a non-negative integer; "
            "scheduler disabled"
        )
        poll = 0
    agents = raw.get("max_agents", 1)
    if isinstance(agents, bool) or not isinstance(agents, int) or agents < 1:
        problems.append(
            f"{scope} scheduler.max_agents must be a positive integer; using 1"
        )
        agents = 1
    engine = raw.get("engine", "deterministic")
    if engine not in SCHEDULER_ENGINES:
        problems.append(
            f"{scope} scheduler.engine {engine!r} is not supported "
            "(Autop runs the deterministic sweep only)"
        )
        engine = "deterministic"
    out.update(poll_minutes=poll, max_agents=agents, engine=engine)
    if raw.get("retro_hour") is not None:
        hour = raw["retro_hour"]
        if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
            problems.append(
                f"{scope} scheduler.retro_hour must be an hour 0-23; retro not scheduled"
            )
        else:
            out["retro_hour"] = hour
    return out


def prompt_appends(scope: str, raw: Any, flows: tuple, problems: list[str]) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{scope} prompt_appends must be an object; ignored")
        return {}
    out = {}
    for flow, text in raw.items():
        if flow not in flows:
            problems.append(f"{scope} prompt_appends {flow!r} is not a known flow")
            continue
        if not isinstance(text, str):
            problems.append(f"{scope} prompt_appends[{flow!r}] must be a string")
            continue
        out[flow] = text
    return out


def reviewer_lists(
    scope: str, key: str, raw: Mapping[str, Any], problems: list[str]
) -> dict:
    """`obligatory_reviewers`: repo → list of `@login` / `org/team` strings."""
    out = {}
    for repo, logins in raw.items():
        if not isinstance(logins, list) or not all(
            isinstance(x, str) and valid_mention(x) for x in logins
        ):
            problems.append(
                f"{scope} {key}[{repo!r}] must be a list of GitHub logins or "
                "team slugs; ignored"
            )
            continue
        out[repo] = list(logins)
    return out


def question_mentions(
    configured: Mapping[str, Any], reviewers: Mapping[str, Any], repo: str
) -> tuple[str, ...]:
    """dispatcher.py `question_mentions`: literal, safe mentions for an issue
    question. `[]` opts out; a missing or malformed entry falls back to the
    repo's obligatory reviewers."""
    fallback = reviewers.get(repo, []) if isinstance(reviewers, Mapping) else []
    raw = fallback
    if isinstance(configured, Mapping) and repo in configured:
        candidate = configured[repo]
        if isinstance(candidate, list) and all(
            isinstance(m, str) and valid_mention(m) for m in candidate
        ):
            raw = candidate
    if not isinstance(raw, list) or not all(isinstance(m, str) for m in raw):
        return ()
    return tuple(f"@{m.removeprefix('@')}" for m in raw if valid_mention(m))
