"""Project configuration (FR-006): the plane-owned part of projects.json v2.

`projects.config` is a versioned JSONB object shaped like one schema-v2
project entry of the core's `projects.json`, restricted to the keys the plane
owns (D43). The fields that were identity or transport in the core —
`name`, `workspace`, `repos`, `webhook_secret`, `git_user`, `board`,
`control_repo` — are columns of the project (or gone: no per-project secret,
D14); the schema-v1 `llm` / `reviewer` blocks and the retired
`epic_automerge` / boolean `automerge` are not accepted.

Two entry points, one translator (`schema.py`, the core's functions):

* `validate(raw, org_login=…)` — for writes. Size and credential-key checks
  (D22), unknown keys, and every "warn; ignored" the core printed at load
  become a 422 listing all problems, so a stored config always resolves
  exactly as written.
* `for_project(project)` / `parse(raw)` — for reads. Tolerant, like the core's
  resolver: a problem degrades to the same safe default, never an exception on
  a dispatch path.
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from atc.db import Rejected
from atc.projectconfig import identity, policy, schema

MAX_BYTES = 64 * 1024
MAX_READ_REPOS = 5
_SECRETISH_KEY = re.compile(
    r"(?i)(token|secret|passw|private_?key|api_?key|credential)"
)
PROJECT_KEYS = frozenset(
    {
        "agents",
        "automerge",
        "review",
        "review_ci",
        "scheduler",
        "limits",
        "question_mentions",
        "issue_assignees",
        "obligatory_reviewers",
        "prompt_appends",
        "implement_timeout_seconds",
        "branches",
        "apply_suggestions",
        "source_of_truth",
        "audit",
        "git_identity",
        "read_repos",
        "runner_requires",
    }
)
_EMPTY_NAMED = {"defaults": None, "flows": {}}


@dataclasses.dataclass(frozen=True)
class ProjectConfig:
    """A parsed project config in the core's `Project` attribute shape."""

    llm: dict = dataclasses.field(default_factory=dict)
    llm_root: dict = dataclasses.field(default_factory=dict)
    routing: dict = dataclasses.field(default_factory=dict)
    routing_root: dict = dataclasses.field(default_factory=dict)
    profiles: dict = dataclasses.field(default_factory=dict)
    fallbacks: dict = dataclasses.field(default_factory=lambda: dict(_EMPTY_NAMED))
    fallbacks_root: dict = dataclasses.field(default_factory=lambda: dict(_EMPTY_NAMED))
    profile_names: dict = dataclasses.field(default_factory=lambda: dict(_EMPTY_NAMED))
    profile_names_root: dict = dataclasses.field(
        default_factory=lambda: dict(_EMPTY_NAMED)
    )
    automerge: dict = dataclasses.field(
        default_factory=lambda: policy.automerge_config("", None)
    )
    review_skip_files: tuple = ()
    review_approval_gate: str | dict = "blocking"
    review_feedback: dict = dataclasses.field(
        default_factory=lambda: schema.deep_copy(policy.FEEDBACK_DEFAULTS)
    )
    review_ci: dict = dataclasses.field(default_factory=dict)
    scheduler: dict = dataclasses.field(default_factory=dict)
    limits: dict[str, int] = dataclasses.field(
        default_factory=lambda: dict(policy.LIMIT_DEFAULTS)
    )
    question_mentions: dict = dataclasses.field(default_factory=dict)
    issue_assignees: tuple[str, ...] = (policy.FILER,)
    obligatory_reviewers: dict = dataclasses.field(default_factory=dict)
    prompt_appends: dict = dataclasses.field(default_factory=dict)
    implement_timeout_seconds: int | None = None
    branches: dict = dataclasses.field(default_factory=dict)
    apply_suggestions: bool = False
    source_of_truth: str | None = None
    audit: dict = dataclasses.field(default_factory=dict)
    git_identity: dict[str, str] | None = None
    read_repos: dict[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)
    runner_requires: dict[str, tuple[str, ...]] = dataclasses.field(
        default_factory=dict
    )
    org_login: str | None = None

    # ── accessors the flows use (core names) ─────────────────────────────────

    def prompt_append(self, flow: str) -> str:
        return str(self.prompt_appends.get(flow, "") or "")

    def branches_for(self, repo: str) -> dict | None:
        return self.branches.get(repo)

    def read_repos_for(self, repo: str) -> list[str]:
        return list(self.read_repos.get(repo.casefold()) or ())

    def runner_requires_for(self, repo: str) -> tuple[str, ...]:
        return self.runner_requires.get(repo.casefold()) or ()

    def review_ci_policy(self, repo: str) -> bool | None:
        return self.review_ci.get(repo)

    def review_requires_ci(self, repo: str) -> bool:
        # C15: retained accessor/config input for compatibility. CI gates
        # merge, never the start of automated review.
        return False

    def reviewers_for(self, repo: str) -> list[str]:
        return list(self.obligatory_reviewers.get(repo) or [])

    def question_mentions_for(self, repo: str) -> tuple[str, ...]:
        return policy.question_mentions(
            self.question_mentions, self.obligatory_reviewers, repo
        )

    def approval_gate_for(self, repo: str) -> str:
        from atc.flows import mergepolicy  # flows import projectconfig

        return mergepolicy.approval_gate_for(
            self.review_approval_gate, repo, self.org_login
        )

    @property
    def feedback_humans(self) -> str:
        return str(self.review_feedback["humans"])

    def feedback_bots_for(self, repo: str) -> frozenset[str]:
        bots = self.review_feedback["bots"]
        return frozenset(
            login.lower()
            for key, logins in bots.items()
            if key == "*" or key.lower() == repo.lower()
            for login in logins
        )

    @property
    def feedback_max_rounds(self) -> int:
        return int(self.review_feedback["max_rounds_per_head"])

    def implement_timeout(self) -> int:
        return self.implement_timeout_seconds or policy.JOB_TIMEOUT_SECONDS

    def audit_floor(self) -> str:
        return self.audit.get("floor") or policy.AUDIT_FLOOR

    @property
    def poll_minutes(self) -> int:
        return int(self.scheduler.get("poll_minutes") or 0)

    @property
    def max_agents(self) -> int:
        return int(self.scheduler.get("max_agents") or 1)


def parse(
    raw: Mapping[str, Any] | None,
    *,
    org_login: str | None = None,
    root_agents: Any = None,
    scope: str = "project",
) -> tuple[ProjectConfig, list[str]]:
    """(config, problems). `root_agents` is the core's root `agents` block —
    always absent in Autop, accepted so the resolver's root layers stay
    testable against the core's own cases."""
    problems: list[str] = []
    raw = dict(raw or {})
    unknown = sorted(k for k in set(raw) - PROJECT_KEYS if not str(k).startswith("_"))
    if unknown:
        problems.append(
            f"{scope} keys {', '.join(map(repr, unknown))} are not project settings"
        )
    if root_agents is not None:
        root_llm, root_profiles, root_fallbacks, root_names = schema.agents_to_llm(
            "root", root_agents, problems
        )
        root_routing = schema.routing_layers(
            "root", root_agents, root_profiles, problems
        )
    else:
        root_llm, root_profiles, root_routing = {}, {}, {}
        root_fallbacks, root_names = dict(_EMPTY_NAMED), dict(_EMPTY_NAMED)
    schema.validate_llm("root", root_llm, problems)
    if raw.get("agents") is not None:
        llm, profiles, fallbacks, names = schema.agents_to_llm(
            scope, raw["agents"], problems, root_profiles
        )
        routing = schema.routing_layers(scope, raw["agents"], profiles, problems)
    else:
        llm, profiles, routing = {}, dict(root_profiles), {}
        fallbacks, names = dict(_EMPTY_NAMED), dict(_EMPTY_NAMED)
    schema.validate_llm(scope, llm, problems, is_project=True)
    schema.validate_question_mentions(scope, raw.get("question_mentions"), problems)

    def keyed(key: str) -> dict:
        return schema.repo_keyed(scope, key, raw.get(key), org_login, problems)

    read_repos: dict[str, tuple[str, ...]] = {}
    for repo, targets in keyed("read_repos").items():
        if not isinstance(targets, list):
            problems.append(f"{scope} read_repos[{repo!r}] must be a list; ignored")
            continue
        if len(targets) > MAX_READ_REPOS:
            problems.append(
                f"{scope} read_repos[{repo!r}] has more than 5 repositories; ignored"
            )
        accepted: list[str] = []
        seen: set[str] = set()
        for target in targets[:MAX_READ_REPOS]:
            if not isinstance(target, str):
                problems.append(
                    f"{scope} read_repos[{repo!r}] target {target!r} is not owner/repo"
                )
                continue
            found = schema.repo_keyed(
                scope, "read_repos target", {target: True}, org_login, problems
            )
            if not found:
                continue
            name = next(iter(found))
            folded = name.casefold()
            if folded == repo.casefold():
                problem = "must not name itself"
            elif folded in seen:
                problem = f"contains duplicate repository {name!r}"
            else:
                problem = ""
            if problem:
                problems.append(f"{scope} read_repos[{repo!r}] {problem}; ignored")
                continue
            seen.add(folded)
            accepted.append(name)
        read_repos[repo.casefold()] = tuple(accepted)

    from atc.store.runners import TOOLS

    runner_requires: dict[str, tuple[str, ...]] = {}
    seen_runner_repos: set[str] = set()
    for repo, required in keyed("runner_requires").items():
        folded = repo.casefold()
        if folded in seen_runner_repos:
            problems.append(
                f"{scope} runner_requires contains duplicate repository {repo!r}; "
                "ignored"
            )
            continue
        seen_runner_repos.add(folded)
        if not isinstance(required, list):
            problems.append(
                f"{scope} runner_requires[{repo!r}] must be a list; ignored"
            )
            continue
        for name in required:
            if name not in TOOLS:
                problems.append(
                    f"{scope} runner_requires[{repo!r}]: "
                    f"unknown capability {name!r}; ignored"
                )
                break
        else:
            runner_requires[folded] = tuple(required)

    apply = raw.get("apply_suggestions", False)
    if not isinstance(apply, bool):
        problems.append(f"{scope} apply_suggestions must be a boolean; ignored")
        apply = False
    source = raw.get("source_of_truth")
    if source is not None:
        found = schema.repo_keyed(
            scope, "source_of_truth", {source: True}, org_login, problems
        )
        source = next(iter(found), None) if isinstance(source, str) else None
    config = ProjectConfig(
        llm=llm,
        llm_root=root_llm,
        routing=routing,
        routing_root=root_routing,
        profiles=profiles,
        fallbacks=fallbacks,
        fallbacks_root=root_fallbacks,
        profile_names=names,
        profile_names_root=root_names,
        automerge=policy.automerge_config(scope, raw.get("automerge"), problems),
        review_skip_files=policy.review_skip_files(scope, raw.get("review"), problems),
        review_approval_gate=policy.review_approval_gate(
            scope, raw.get("review"), problems
        ),
        review_feedback=policy.review_feedback(
            scope, raw.get("review"), org_login, problems
        ),
        review_ci=policy.review_ci(scope, keyed("review_ci"), problems),
        scheduler=policy.scheduler(scope, raw.get("scheduler"), problems),
        limits=policy.limits(scope, raw.get("limits", {}), problems),
        question_mentions=keyed("question_mentions"),
        issue_assignees=policy.issue_assignees(
            scope, raw.get("issue_assignees", policy.FILER), problems
        ),
        obligatory_reviewers=policy.reviewer_lists(
            scope, "obligatory_reviewers", keyed("obligatory_reviewers"), problems
        ),
        prompt_appends=policy.prompt_appends(
            scope, raw.get("prompt_appends"), schema.FLOWS, problems
        ),
        audit=schema.validate_audit(scope, raw.get("audit"), problems),
        implement_timeout_seconds=policy.implement_timeout(
            scope, raw.get("implement_timeout_seconds"), problems
        ),
        branches=policy.branches(scope, keyed("branches"), problems),
        apply_suggestions=apply,
        source_of_truth=source,
        git_identity=identity.validate(
            scope, raw.get("git_identity", identity.ABSENT), problems
        ),
        read_repos=read_repos,
        runner_requires=runner_requires,
        org_login=org_login,
    )
    from atc.projectconfig import resolve  # the resolver reads ProjectConfig

    problems.extend(resolve.route_problems(config, scope))
    return config, problems


def limits_of(raw: Mapping[str, Any] | None) -> dict[str, int]:
    """Return only the effective limits from an already stored config."""
    return policy.limits("project", (raw or {}).get("limits", {}), [])


def _credential_keys(value: Any, found: list[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if _SECRETISH_KEY.search(str(key)):
                found.append(str(key))
            _credential_keys(child, found)
    elif isinstance(value, list):
        for child in value:
            _credential_keys(child, found)


def validate(
    raw: Any, *, org_login: str, repos: Iterable[str] | None = None
) -> dict[str, Any]:
    """Refuse a config with any problem; return it unchanged when clean."""
    if not isinstance(raw, dict):
        raise Rejected("project config must be an object")
    if len(json.dumps(raw)) > MAX_BYTES:
        raise Rejected("project config is larger than 64 KiB")
    found: list[str] = []
    _credential_keys(raw, found)
    if found:
        raise Rejected(
            f"project config must not contain credentials (key {found[0]!r})"
        )
    config, problems = parse(raw, org_login=org_login, scope="config:")
    if repos is not None:
        members = {repo.casefold() for repo in repos}
        for repo, targets in config.read_repos.items():
            for name in (repo, *targets):
                if name.casefold() not in members:
                    problems.append(
                        f"read_repos: {name} is not a repository of this project"
                    )
        for repo in config.runner_requires:
            if repo.casefold() not in members:
                problems.append(
                    f"runner_requires: {repo} is not a repository of this project"
                )
    if problems:
        raise Rejected("invalid project config: " + "; ".join(problems[:20]))
    return raw


def for_project(project: Any) -> ProjectConfig:
    """The tolerant parse of a stored project's config."""
    config, _ = parse(project.config or {}, org_login=project.org_login)
    return config
