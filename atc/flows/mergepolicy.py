"""The pure half of the per-target merge policy (targetmerge.py @48839d0).

Ported verbatim in behaviour: `accepts_check_conclusion` (28), `_ref`,
`_login_key`, `_checks_state` (41), `_pending_contexts` (68),
`_latest_reviews` (105), `effective_rule` (120), `_requested_humans`,
`_has_unsupported_review_request`, `_review_request_history` (157),
`_restricted`, `_default_human` (200), `designated_human` (214), `evaluate`
(227), and epicmerge.py's `PROTECTED_BASES` / `is_epic_base` (the only live
part of that module).

Two names change for Autop: the reactive labels are `autop` /
`interactive` (D35), and the reviewer bot is this plane's Autop Reviewer App
login, passed in by the caller (the core read `config.REVIEWER_BOT`). One
behaviour changes: `evaluate` has no epic-consent veto (`epic-not-consented`);
a child PR into `epic/*` is decided by its target rule alone (control spec
009).

The input `pr` is the core's `gh pr view --json …` shape (camelCase:
`baseRefName`, `headRefOid`, `reviews[].author.login`, `reviews[].commit.oid`,
`statusCheckRollup`, `files[].path`, …) plus `requestedReviewers` and
`unsupportedHistoricalReviewRequest` from the timeline; `atc.flows.targetmerge`
builds it from GraphQL.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Mapping
from typing import Any

from atc.flows.gatedecl import Declaration

REACTIVE_LABELS = ("autop", "interactive")
HOLD_LABELS = ("needs-human",)
# The one restricted-path list (control spec 014, decision of 2026-10-11).
# `automerge.restricted_paths` replaces it entirely when present: an empty
# list means no path is restricted, and only an absent key (or an object form
# without `*`) falls back to it. It unions the core's `DEFAULT_RESTRICTED_PATHS`
# (config.py 910) with the reviewer's former built-in
# `RESTRICTED_PATH_PATTERNS` (config.py; workflows, actions, migrations, key
# material), which the verdict poster used to apply on top of any
# configuration, so a project that omits the key keeps every path both lists
# protected. `fnmatch` `*` matches `/`, so `*.pem` covers nested files and
# `.github/workflows/**` equals the core's `.github/workflows/*`.
DEFAULT_RESTRICTED_PATHS = (
    ".env*",
    "**/.env*",
    ".github/workflows/**",
    ".github/actions/**",
    "migrations/**",
    "**/migrations/**",
    "*.pem",
    "*.key",
    "Dockerfile*",
    "deploy/**",
    "ecosystem.config.js",
)
SAFE_MERGE_STATES = {"CLEAN", "HAS_HOOKS"}
PROTECTED_BASES = frozenset({"main", "master", "production", "release"})
HARD_REASONS = frozenset(
    {"no-checks", "checks-failing", "conflicting", "restricted-path-no-human-reviewer"}
)
_OK = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_PENDING = frozenset(
    {"", "PENDING", "EXPECTED", "QUEUED", "REQUESTED", "WAITING", "IN_PROGRESS"}
)


def accepts_check_conclusion(conclusion: str | None) -> bool:
    return (conclusion or "").upper() in _OK


def ref(name: str | None) -> str:
    return (name or "").strip().removeprefix("refs/heads/")


def login_key(login: str) -> str:
    return (login or "").strip().lower().removesuffix("[bot]")


def is_epic_base(base: str | None) -> bool:
    name = ref(base)
    if not name or name in PROTECTED_BASES or ".." in name:
        return False
    return name.startswith("epic/") and bool(name[len("epic/") :].strip())


def checks_state(rollup: Any) -> str:
    if not rollup:
        return "none"
    states = set()
    for check in rollup:
        check = check or {}
        value = (check.get("conclusion") or check.get("state") or "").upper()
        # A completed check run can sit at IN_PROGRESS; its conclusion wins.
        if not value and (check.get("status") or "").upper() not in ("", "COMPLETED"):
            states.add("pending")
            continue
        states.add(
            "ok"
            if accepts_check_conclusion(value)
            else "pending"
            if value in _PENDING
            else "failing"
        )
    return (
        "failing"
        if "failing" in states
        else "pending"
        if "pending" in states
        else "success"
    )


def pending_contexts(rollup: Any) -> list[str]:
    contexts = []
    for check in rollup or []:
        check = check or {}
        pending = (check.get("status") or "").upper() not in ("", "COMPLETED")
        value = (check.get("conclusion") or check.get("state") or "").upper()
        if pending or value in _PENDING:
            contexts.append(str(check.get("context") or check.get("name") or "unknown"))
    return contexts


def declared_check_reasons(rollup: Any, declared: Declaration | None) -> list[str]:
    """Declared CI checks that are absent or have a completed non-success."""
    reasons = []
    for gate in declared.ci() if declared else ():
        matching = [
            check or {}
            for check in rollup or []
            if (check or {}).get("name") == gate.ci_check
            or (check or {}).get("context") == gate.ci_check
        ]
        # A head that was a draft keeps that event's SKIPPED run beside the
        # real one `ready_for_review` started (draft heads run no CI). A
        # skipped job proves nothing either way: it is neither the gate
        # passing nor the gate failing, so only the runs that executed count
        # and a check with nothing but skips is still missing (atc#429,
        # runner#205 sat approved and green on this).
        ran = [
            check
            for check in matching
            if (check.get("conclusion") or check.get("state") or "").upper()
            != "SKIPPED"
        ]
        bad = False
        for check in ran:
            value = (check.get("conclusion") or check.get("state") or "").upper()
            status = (check.get("status") or "").upper()
            pending = (
                not value and status not in ("", "COMPLETED")
            ) or value in _PENDING
            if not pending and value != "SUCCESS":
                bad = True
        reason = f"declared-check-missing:{gate.ci_check}"
        if (not ran or bad) and reason not in reasons:
            reasons.append(reason)
    return reasons


def latest_reviews(reviews: Any) -> dict[str, tuple[str, str]]:
    latest = {}
    for review in reviews or []:
        review = review or {}
        state = (review.get("state") or "").upper()
        login = login_key((review.get("author") or {}).get("login") or "")
        if login and state not in ("", "COMMENTED", "PENDING"):
            latest[login] = (
                state,
                ((review.get("commit") or {}).get("oid") or "").strip(),
            )
    return latest


def repo_matches(pattern: str, repo: str) -> bool:
    """A `repos` / `restricted_paths` key against an `owner/repo` full name:
    case-insensitive, `base`'s glob syntax; a bare pattern matches the name
    within the project's (single) organisation."""
    pattern, repo = pattern.strip().lower(), repo.strip().lower()
    return fnmatch.fnmatchcase(repo if "/" in pattern else repo.split("/")[-1], pattern)


def _in_scope(rule: Mapping, repo: str | None) -> bool:
    # `repo=None` is the pre-scoping caller: no filtering.
    repos = rule.get("repos")
    return repo is None or not repos or any(repo_matches(p, repo) for p in repos)


def candidate_rules(policy: dict, repo: str | None = None) -> list[dict]:
    return [r for r in policy.get("target", []) if _in_scope(r, repo)]


def effective_rule(
    policy: dict,
    base: str | None,
    head: str | None,
    *,
    repo: str | None = None,
    release: bool = False,
) -> dict | None:
    """Among the repository's candidate rules an exact base beats a glob, a
    rule with `repos` beats one without, then list order; `epic_finalize`
    overlays its approval fields on a matched rule only, and only within its
    own `repos`."""
    base, head = ref(base), ref(head)
    candidates = candidate_rules(policy, repo)
    pool = [r for r in candidates if r["base"] == base] or [
        r for r in candidates if fnmatch.fnmatchcase(base, r["base"])
    ]
    scoped = (r for r in pool if repo is not None and r.get("repos"))
    rule = next(scoped, None) or next(iter(pool), None)
    if rule is None:
        return None
    result = dict(rule)
    final = policy.get("epic_finalize")
    if (
        final
        and _in_scope(final, repo)
        and fnmatch.fnmatchcase(base, final["base"])
        and (release or fnmatch.fnmatchcase(head, final["head"]))
    ):
        result.update(
            {k: v for k, v in final.items() if k not in ("base", "head", "repos")}
        )
    return result


def restricted_paths_for(policy: dict, repo: str | None = None) -> tuple[str, ...]:
    """A list applies everywhere; an object unions `*` (or the defaults) with
    every key matching `repo`."""
    paths = policy.get("restricted_paths", DEFAULT_RESTRICTED_PATHS)
    if not isinstance(paths, Mapping):
        return tuple(paths)
    out = list(paths.get("*", DEFAULT_RESTRICTED_PATHS))
    for key, values in paths.items():
        if key != "*" and (repo is None or repo_matches(key, repo)):
            out.extend(values)
    return tuple(dict.fromkeys(out))


def approval_gate_for(gate: str | Mapping, repo: str, org: str | None) -> str:
    """`review.approval_gate` for `repo` (spec 018): a string applies
    everywhere; an object prefers a matching key without glob characters, then
    a matching glob key, each in object order, then `*`, then `blocking`. A
    bare key names a repository of the project's organisation `org` only
    (FR-003); without `org` it matches nothing."""
    if not isinstance(gate, Mapping):
        return gate

    def matches(key: str) -> bool:
        if "/" in key:
            return repo_matches(key, repo)
        return bool(org) and repo_matches(f"{org}/{key}", repo)

    keys = [k for k in gate if k != "*" and matches(k)]
    exact = [k for k in keys if not any(c in k for c in "*?[")]
    key = next(iter(exact or keys), "*")
    return gate.get(key, "blocking")


def requested_humans(pr: dict) -> set[str]:
    requested = {login_key(x) for x in pr.get("requestedReviewers") or []}
    for request in pr.get("reviewRequests") or []:
        requested.add(
            login_key((request.get("requestedReviewer") or {}).get("login") or "")
        )
    return requested - {""}


def has_unsupported_review_request(pr: dict) -> bool:
    return bool(pr.get("unsupportedHistoricalReviewRequest")) or any(
        not (request.get("requestedReviewer") or {}).get("login")
        for request in pr.get("reviewRequests") or []
    )


def review_request_history(events: Iterable[Any]) -> tuple[set[str], bool]:
    """Requests GitHub removed when a review fulfilled them are kept: a later
    push makes that review stale but does not restore the request."""
    events = list(events or [])
    fulfilled = {
        (
            login_key(((e or {}).get("user") or {}).get("login") or ""),
            (e or {}).get("submitted_at"),
        )
        for e in events
        if (e or {}).get("event") == "reviewed"
    }
    active: set[tuple[str, str]] = set()
    for event in events:
        event = event or {}
        kind = event.get("event")
        if kind not in ("review_requested", "review_request_removed"):
            continue
        reviewer = event.get("requested_reviewer") or {}
        login = login_key(reviewer.get("login") or "")
        team = event.get("requested_team") or {}
        subject = ("user", login) if login else ("unsupported", team.get("slug") or "")
        if kind == "review_requested":
            active.add(subject)
        elif (
            subject[0] != "user"
            or (subject[1], event.get("created_at")) not in fulfilled
        ):
            active.discard(subject)
    humans = {value for kind, value in active if kind == "user" and value}
    unsupported = any(kind != "user" or not value for kind, value in active)
    return humans, unsupported


def restricted(pr: dict, patterns: Iterable[str]) -> bool:
    patterns = tuple(patterns)
    return any(
        fnmatch.fnmatchcase((f or {}).get("path", ""), pattern)
        for f in pr.get("files") or []
        for pattern in patterns
    )


def default_human(policy: dict, rule: dict, *, repo: str | None = None) -> str:
    # The repository's candidate rules first, then any rule (as before).
    rules = [*candidate_rules(policy, repo), *policy.get("target", [])]
    return str(
        rule.get("human_reviewer")
        or next((r["human_reviewer"] for r in rules if r.get("human_reviewer")), "")
    ).lstrip("@")


def designated_human(
    policy: dict,
    base: str | None,
    head: str | None,
    *,
    receiver_owned_only=False,
    repo: str | None = None,
) -> str:
    rule = effective_rule(policy, base, head, repo=repo)
    if rule is None or (receiver_owned_only and rule.get("arm_github_automerge")):
        return ""
    return default_human(policy, rule, repo=repo)


def evaluate(
    pr: dict,
    *,
    policy: dict,
    reviewer_bot: str,
    rule: dict | None = None,
    repo: str | None = None,
    declared: Declaration | None = None,
) -> tuple[str, list[str]]:
    """The merge decision: ("merge", []) or ("wait" | "refuse", reasons)."""
    rule = rule or effective_rule(
        policy, pr.get("baseRefName"), pr.get("headRefName"), repo=repo
    )
    if rule is None:
        return "wait", ["no-target-rule"]
    reasons = []
    if (pr.get("state") or "OPEN").upper() != "OPEN":
        reasons.append("not-open")
    if pr.get("isDraft"):
        reasons.append("draft")
    labels = {(x or {}).get("name") for x in pr.get("labels") or []}
    if not any(name in REACTIVE_LABELS for name in labels):
        reasons.append("not-autop-labeled")
    held = [x for x in HOLD_LABELS if x in labels]
    sha = (pr.get("headRefOid") or "").strip()
    latest = latest_reviews(pr.get("reviews"))
    configured = login_key(default_human(policy, rule, repo=repo))
    # The designated human's current-head approval releases `needs-human` for
    # this target; the label itself stays until the merge.
    if (
        configured
        and latest.get(configured) == ("APPROVED", sha)
        and "needs-human" in held
    ):
        held.remove("needs-human")
    reasons.extend(f"hold-label:{x}" for x in held)
    if any(state == "CHANGES_REQUESTED" for state, _commit in latest.values()):
        reasons.append("changes-requested")
    if rule.get("bot_reviewer_approve_needed", True) and latest.get(
        login_key(reviewer_bot)
    ) != ("APPROVED", sha):
        reasons.append("approver-not-approved-current-head")
    humans = requested_humans(pr)
    if has_unsupported_review_request(pr):
        reasons.append("outstanding-unsupported-review-request")
    # C28: restricted paths into an epic integration branch are gated on the
    # epic's release PR, which carries them all into the default branch.
    is_restricted = not is_epic_base(pr.get("baseRefName")) and restricted(
        pr, restricted_paths_for(policy, repo)
    )
    if rule.get("human_reviewer_approve_needed"):
        humans.add(configured)
    if is_restricted:
        if not configured:
            reasons.append("restricted-path-no-human-reviewer")
        else:
            humans.add(configured)
    for human in sorted(humans):
        if latest.get(human) != ("APPROVED", sha):
            reasons.append(f"human-not-approved-current-head:{human}")
    checks = checks_state(pr.get("statusCheckRollup"))
    if checks != "success":
        pending = pending_contexts(pr.get("statusCheckRollup"))
        reasons.append(
            {"none": "no-checks", "failing": "checks-failing"}.get(
                checks, "checks-pending" + (f":{','.join(pending)}" if pending else "")
            )
        )
    reasons.extend(declared_check_reasons(pr.get("statusCheckRollup"), declared))
    mergeable = (pr.get("mergeable") or "").upper()
    if mergeable == "CONFLICTING":
        reasons.append("conflicting")
    elif mergeable != "MERGEABLE":
        reasons.append("mergeability-unknown")
    merge_state = (pr.get("mergeStateStatus") or "").upper()
    if merge_state == "BEHIND":
        reasons.append("behind")
    elif merge_state not in SAFE_MERGE_STATES:
        reasons.append(f"merge-state-not-safe:{merge_state.lower() or 'missing'}")
    if not reasons:
        return "merge", []
    return ("refuse" if HARD_REASONS.intersection(reasons) else "wait"), reasons
