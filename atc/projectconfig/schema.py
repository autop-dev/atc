"""projects.json schema v2 → the resolver's stable layer shape.

Ported from the core's config.py @48839d0: the provider/backend registries
(1402-1480), `FLOWS` / `DEFAULTS` (1524-1565), `_agent_layer` (504),
`_named_agent_layers` (588), `_agents_to_llm` (625), `_routing_layers` (674),
`_validate_llm` (2220) and `_validate_question_mentions` (418), with one
mechanical change: where the core `print()`ed "config: … ignored" and carried
on, these functions append the same message to a `problems` list. The
translation result is identical either way — a bad value is still ignored —
so the resolver can run tolerantly on stored config while the API refuses to
*store* config that has any problem (D43: the operator sees the message at
save time instead of in a receiver log).

What is not ported: the schema-v1 `llm` / `reviewer` blocks (Autop has no
legacy files to stay compatible with) and the provider-key environment checks
(`key_env` "is not set" warnings): the plane never sees provider credentials —
readiness is the runner's report (FR-024).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any

# ── registries (copied) ──────────────────────────────────────────────────────

THINKING_LEVELS = {
    "none": 0,
    "think": 4000,
    "think-hard": 10000,
    "ultrathink": 31999,
}

PROVIDERS: dict[str, dict[str, Any]] = {
    "claude": {"keys": {"model", "thinking", "extra_args"}, "agent": True},
    "codex": {"keys": {"model", "effort", "extra_args"}, "agent": True},
    "gemini": {"keys": {"model", "extra_args"}, "agent": True},
    "kimi": {
        "keys": {"model", "effort", "extra_args"},
        "model": "kimi-k3",
        "effort": "max",
        "agent": True,
    },
    "copilot": {"keys": set()},
}
BACKENDS: dict[str, dict[str, Any]] = {
    "deepseek": {"runtime": "claude", "model": "deepseek-flash"},
}
AGENT_PROVIDERS = frozenset(n for n, p in PROVIDERS.items() if p.get("agent"))
# What an Autop runner can execute today (D32, D34): Kimi and every non-native
# backend need the runner to handle a provider key, which it never does.
RUNNER_RUNTIMES = frozenset({"claude", "codex", "gemini"})
# The runtimes the project audit runs on (spec 035): those with a high
# reasoning setting the plane can fill in.
AUDIT_RUNTIMES = frozenset({"claude", "codex"})

FLOWS = (
    "issue_authoring",
    "implement",
    "finalize",
    "ci_fix",
    "address_review",
    "address_issue_comment",
    "apply_suggestion",
    "sweep",
    "conflict_fix",
    "epic_finalize",
    "retro",
    "epic_human_followups",
    "pr_review",
    "pre_review",
    "audit",
)
DEFAULTS: dict[str, dict[str, Any]] = {
    "*": {"provider": "claude", "model": "opus", "thinking": "none", "max_turns": 30},
    # Spec 042 (F042-4): the model and reasoning come from the implement
    # provider in `resolve.purpose_config`, active without configuration.
    "issue_authoring": {"max_turns": 160},
    "implement": {"max_turns": 140},
    "finalize": {"max_turns": 120},
    "ci_fix": {"max_turns": 30},
    "address_review": {"max_turns": 80},
    "address_issue_comment": {"max_turns": 80},
    "sweep": {"max_turns": 60},
    "conflict_fix": {"model": "sonnet", "max_turns": 40},
    "epic_finalize": {"model": "sonnet", "max_turns": 60},
    "apply_suggestion": {"model": "haiku", "max_turns": 4},
    # Spec 083: checkout makes each lookup one turn; pre_review already runs
    # in a worktree and keeps its 8-turn cap.
    "pr_review": {"max_turns": 24},
    "pre_review": {"max_turns": 8},
    # Spec 035: reasoning is filled per provider by `routing.flow_route`, since
    # provider-scoped keys here would never reach the other provider.
    "audit": {"max_turns": 60},
}
PROVIDER_SCOPED_KEYS = ("model", "thinking", "effort", "extra_args")
PRE_REVIEW_EFFORTS = ("low", "medium", "high", "xhigh", "max")
PRE_REVIEW_EFFORT_MARKER = "_pre_review_effort"
LLM_KEYS = frozenset(PROVIDER_SCOPED_KEYS) | {"provider", "backend", "max_turns"}


def thinking_tokens(level: Any) -> int:
    return THINKING_LEVELS.get(str(level).strip().lower() if level else "none", 0)


def normalise_backend(backend: Any) -> str:
    return str(backend).strip().lower() if backend else ""


def backend_error(runtime: Any, backend: Any) -> str | None:
    backend = normalise_backend(backend)
    if not backend:
        return None
    spec = BACKENDS.get(backend)
    if spec is None:
        return f"backend {backend!r} unknown"
    runtime = str(runtime or "").strip().lower()
    if runtime != spec["runtime"]:
        return f"backend {backend!r} requires runtime {spec['runtime']!r}"
    return None


def route_identity(runtime: Any, backend: Any = "") -> str:
    runtime = str(runtime or "").strip().lower()
    backend = normalise_backend(backend)
    return f"{runtime}:{backend}" if backend else runtime


def provider_of(layer: Mapping[str, Any]) -> str:
    raw = layer.get("provider")
    return str(raw).strip().lower() if raw else ""


def as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


# ── schema-v2 agents → llm layers ────────────────────────────────────────────

_AGENT_LAYER_KEYS = {
    "profile",
    "runtime",
    "backend",
    "model",
    "thinking",
    "effort",
    "extra_args",
    "max_turns",
    "budget",
    "routing",
    "fallback_profiles",
}


def agent_layer(
    scope: str,
    raw: Any,
    profiles: Mapping[str, dict],
    problems: list[str],
    *,
    allow_profile: bool = True,
) -> dict:
    """One schema-v2 agent layer in the stable llm-layer shape (`_agent_layer`)."""
    if not isinstance(raw, dict):
        problems.append(f"{scope} must be an object; ignored")
        return {}
    out: dict[str, Any] = {}
    profile_name = raw.get("profile") if allow_profile else None
    if profile_name:
        profile = profiles.get(str(profile_name))
        if profile is None:
            problems.append(
                f"{scope} references unknown profile {profile_name!r}; ignored"
            )
        else:
            out.update(profile)
            # Selecting a profile is a complete route choice: an omitted
            # backend on it means native runtime access.
            out.setdefault("backend", None)
    unknown = sorted(set(raw) - _AGENT_LAYER_KEYS)
    if unknown:
        problems.append(
            f"{scope} agent keys {', '.join(map(repr, unknown))} unknown; ignored"
        )
    runtime = raw.get("runtime")
    if runtime is not None:
        selected = str(runtime).strip().lower()
        if provider_of(out) and selected != provider_of(out):
            for key in PROVIDER_SCOPED_KEYS:
                out.pop(key, None)
            out["backend"] = None
        out["provider"] = selected
    if "backend" in raw:
        selected_backend = normalise_backend(raw.get("backend"))
        if selected_backend != normalise_backend(out.get("backend")):
            for key in PROVIDER_SCOPED_KEYS:
                out.pop(key, None)
        out["backend"] = selected_backend or None
    for key in ("model", "thinking", "effort", "extra_args", "max_turns"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    budget = raw.get("budget")
    if budget is not None:
        if not isinstance(budget, dict):
            problems.append(f"{scope}.budget must be an object; ignored")
        elif budget.get("turns") is not None:
            turns = budget["turns"]
            if not (
                isinstance(turns, int) and not isinstance(turns, bool) and turns > 0
            ):
                problems.append(
                    f"{scope}.budget.turns {turns!r} must be a positive integer; "
                    "ignored"
                )
            elif raw.get("max_turns") is None:
                out["max_turns"] = turns
        unknown_budget = (
            sorted(set(budget) - {"turns"}) if isinstance(budget, dict) else []
        )
        if unknown_budget:
            problems.append(
                f"{scope}.budget keys {', '.join(map(repr, unknown_budget))} "
                "unknown; ignored"
            )
    return out


def named_agent_layers(
    scope: str, raw: Any, key: str, problems: list[str], *, list_value: bool = False
) -> dict:
    """Schema-v2 routing names the llm shape cannot hold (`_named_agent_layers`).
    None means inherit; an explicitly empty fallback list means disable."""
    out: dict[str, Any] = {"defaults": None, "flows": {}}
    if not isinstance(raw, dict):
        return out

    def read(where: str, layer: Any):
        if not isinstance(layer, dict) or key not in layer:
            return None
        value = layer[key]
        if not list_value:
            return str(value) if value else None
        if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
            problems.append(f"{where}.{key} must be a list of profile names; ignored")
            return None
        return list(value)

    out["defaults"] = read(f"{scope} agents.defaults", raw.get("defaults"))
    flows = raw.get("flows")
    if isinstance(flows, dict):
        for flow, layer in flows.items():
            value = read(f"{scope} agents.flows.{flow}", layer)
            if value is not None:
                out["flows"][str(flow)] = value
    return out


def agents_to_llm(
    scope: str,
    raw: Any,
    problems: list[str],
    inherited_profiles: Mapping[str, dict] | None = None,
) -> tuple[dict, dict, dict, dict]:
    """(llm block, profiles, fallback names, primary profile names)."""
    empty = {"defaults": None, "flows": {}}
    if not isinstance(raw, dict):
        problems.append(f"{scope} agents must be an object; ignored")
        return {}, dict(inherited_profiles or {}), dict(empty), dict(empty)
    unknown = sorted(set(raw) - {"profiles", "defaults", "flows"})
    if unknown:
        problems.append(
            f"{scope} agents keys {', '.join(map(repr, unknown))} unknown; ignored"
        )
    profiles = dict(inherited_profiles or {})
    raw_profiles = raw.get("profiles") or {}
    if not isinstance(raw_profiles, dict):
        problems.append(f"{scope} agents.profiles must be an object; ignored")
        raw_profiles = {}
    for name, profile in raw_profiles.items():
        profiles[str(name)] = agent_layer(
            f"{scope} agents.profiles.{name}",
            profile,
            {},
            problems,
            allow_profile=False,
        )
    block: dict[str, Any] = {
        "defaults": agent_layer(
            f"{scope} agents.defaults", raw.get("defaults") or {}, profiles, problems
        )
    }
    raw_flows = raw.get("flows") or {}
    if not isinstance(raw_flows, dict):
        problems.append(f"{scope} agents.flows must be an object; ignored")
        raw_flows = {}
    block["flows"] = {
        str(flow): agent_layer(
            f"{scope} agents.flows.{flow}", layer, profiles, problems
        )
        for flow, layer in raw_flows.items()
    }
    pre_review = raw_flows.get("pre_review")
    if isinstance(pre_review, dict) and pre_review.get("effort") is not None:
        block["flows"]["pre_review"][PRE_REVIEW_EFFORT_MARKER] = True
    return (
        block,
        profiles,
        named_agent_layers(scope, raw, "fallback_profiles", problems, list_value=True),
        named_agent_layers(scope, raw, "profile", problems),
    )


def routing_layers(
    scope: str, raw: Any, profiles: Mapping[str, dict], problems: list[str]
) -> dict:
    """Opt-in `flows.<name>.routing.cheap` overlays (`_routing_layers`)."""
    if not isinstance(raw, dict):
        return {}
    flows = raw.get("flows")
    if not isinstance(flows, dict):
        return {}
    out: dict[str, Any] = {}
    for flow, raw_flow in flows.items():
        if flow not in FLOWS or not isinstance(raw_flow, dict):
            continue
        routing = raw_flow.get("routing")
        if not isinstance(routing, dict):
            continue
        if routing.get("enabled", True) is False:
            out[str(flow)] = False
            continue
        cheap = routing.get("cheap")
        if cheap is None:
            continue
        out[str(flow)] = agent_layer(
            f"{scope} agents.flows.{flow}.routing.cheap", cheap, profiles, problems
        )
    return out


def validate_llm(
    scope: str, block: Any, problems: list[str], *, is_project: bool = False
) -> None:
    """The core's `_validate_llm` over a translated block, minus provider-key
    environment checks (the plane holds no provider keys)."""
    if not isinstance(block, dict):
        return
    sections: list[tuple[str, Any]] = [("defaults", block.get("defaults") or {})]
    raw_flows = block.get("flows")
    if raw_flows is not None and not isinstance(raw_flows, dict):
        problems.append(f"{scope} llm.flows must be an object; ignored")
        raw_flows = {}
    for flow, layer in (raw_flows or {}).items():
        if flow not in FLOWS:
            problems.append(
                f"{scope} agents.flows {flow!r} is not a known flow "
                f"({', '.join(FLOWS)}); ignored"
            )
            continue
        sections.append((f"flows.{flow}", layer or {}))
    default_provider = provider_of(as_dict(block.get("defaults"))) or "claude"
    for where, layer in sections:
        if not isinstance(layer, dict):
            problems.append(f"{scope} agents.{where} must be an object; ignored")
            continue
        flow = where.split(".", 1)[1] if where.startswith("flows.") else None
        raw_provider = layer.get("provider")
        provider = str(raw_provider).strip().lower() if raw_provider else None
        if provider and provider not in PROVIDERS:
            problems.append(
                f"{scope} agents.{where} runtime {provider!r} unknown "
                f"({', '.join(sorted(PROVIDERS))})"
                + ("; reviewer disabled" if flow == "pr_review" else "; claude stands")
            )
            provider = None
        elif (
            provider
            and flow in {"retro", "epic_human_followups"}
            and provider not in {"claude", "codex"}
        ):
            problems.append(
                f"{scope} agents.{where} runtime {provider!r} ignored; {flow} "
                "requires claude or codex for an isolated analyst"
            )
            provider = None
        elif provider and flow == "audit" and provider not in AUDIT_RUNTIMES:
            problems.append(
                f"{scope} agents.{where} runtime {provider!r} ignored; audit "
                "requires claude or codex"
            )
            provider = None
        elif (
            provider
            and flow
            and flow != "pr_review"
            and provider not in AGENT_PROVIDERS
        ):
            problems.append(
                f"{scope} agents.{where} runtime {provider!r} has no agent runner "
                "and is only supported on pr_review; ignored"
            )
            provider = None
        if provider and provider not in RUNNER_RUNTIMES:
            # Autop addition (D34): a route no runner can execute would sit
            # queued forever; say so when it is written.
            problems.append(
                f"{scope} agents.{where} runtime {provider!r} is not supported by "
                f"Autop runners ({', '.join(sorted(RUNNER_RUNTIMES))})"
            )
        backend = normalise_backend(layer.get("backend")) if "backend" in layer else ""
        backend_problem = backend_error(provider or default_provider, backend)
        if backend_problem:
            problems.append(
                f"{scope} agents.{where} {backend_problem}; route will refuse "
                "before spawn"
            )
        elif backend:
            problems.append(
                f"{scope} agents.{where} backend {backend!r} is not supported by "
                "Autop runners (they never handle a provider key, D34)"
            )
        for key in layer:
            if key not in LLM_KEYS and key != PRE_REVIEW_EFFORT_MARKER:
                problems.append(
                    f"{scope} agents.{where} key {key!r} is not an agent setting "
                    f"({', '.join(sorted(LLM_KEYS))}); ignored"
                )
        if where == "defaults" and provider and provider not in AGENT_PROVIDERS:
            problems.append(
                f"{scope} agents.defaults runtime {provider!r} has no agent runner "
                "and cannot enable PR review (which opts in from "
                "agents.flows.pr_review); ignored for execution"
            )
        tuning = sorted(set(layer) - {"max_turns", "provider", "backend"})
        if is_project and where == "flows.pr_review" and not raw_provider and tuning:
            problems.append(
                f"{scope} agents.flows.pr_review sets {', '.join(tuning)} but names "
                "no runtime — PR review stays OFF for this project; add a runtime "
                "or profile to turn it on"
            )
        if provider:
            allowed = PROVIDERS[provider]["keys"] | {"provider", "backend", "max_turns"}
            for key in layer:
                if (
                    key in LLM_KEYS
                    and key not in allowed
                    and not (
                        flow == "pre_review"
                        and key == "effort"
                        and layer.get(PRE_REVIEW_EFFORT_MARKER)
                    )
                ):
                    problems.append(
                        f"{scope} agents.{where} key {key!r} not used by runtime "
                        f"{provider!r}; ignored"
                    )
        effort = layer.get("effort")
        if (
            layer.get(PRE_REVIEW_EFFORT_MARKER)
            and effort is not None
            and (
                not isinstance(effort, str)
                or effort.strip().lower() not in PRE_REVIEW_EFFORTS
            )
        ):
            problems.append(
                f"{scope} agents.{where} effort {effort!r} must be one of "
                f"{', '.join(PRE_REVIEW_EFFORTS)}; ignored"
            )
        level = layer.get("thinking")
        if level is not None and str(level).strip().lower() not in THINKING_LEVELS:
            problems.append(
                f"{scope} agents.{where} thinking {level!r} unknown "
                f"({', '.join(THINKING_LEVELS)}); treated as none"
            )
        turns = layer.get("max_turns")
        if turns is not None and not (
            isinstance(turns, int) and not isinstance(turns, bool) and turns > 0
        ):
            problems.append(
                f"{scope} agents.{where} max_turns {turns!r} must be a positive "
                "integer; ignored"
            )


# ── the other plane-owned project keys ───────────────────────────────────────

GITHUB_MENTION = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:/[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))?$"
)
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


AUDIT_FLOOR_LEVELS = ("S1", "S2", "S3", "S4")


def validate_audit(scope: str, raw: Any, problems: list[str]) -> dict:
    """`audit`: `{"floor": "S1".."S4"}`, the least severity the project audit
    files (spec 035 FR-004); absent means the default floor."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{scope} audit must be an object; ignored")
        return {}
    unknown = sorted(set(raw) - {"floor"})
    if unknown:
        problems.append(
            f"{scope} audit keys {', '.join(map(repr, unknown))} unknown; ignored"
        )
    if "floor" not in raw:
        return {}
    floor = raw["floor"]
    if floor not in AUDIT_FLOOR_LEVELS:
        problems.append(
            f"{scope} audit.floor must be one of {', '.join(AUDIT_FLOOR_LEVELS)}; "
            "ignored"
        )
        return {}
    return {"floor": floor}


def valid_mention(value: str) -> bool:
    return bool(GITHUB_MENTION.fullmatch(value.removeprefix("@")))


def validate_question_mentions(scope: str, raw: Any, problems: list[str]) -> None:
    """`_validate_question_mentions` (config.py 418)."""
    if raw is None:
        return
    if not isinstance(raw, dict):
        problems.append(f"{scope} question_mentions must be an object; ignored")
        return
    for repo, mentions in raw.items():
        if not isinstance(mentions, list) or not all(
            isinstance(m, str) for m in mentions
        ):
            problems.append(
                f"{scope} question_mentions[{repo!r}] must be a list of strings; "
                "ignored"
            )
            continue
        for mention in mentions:
            if not valid_mention(mention):
                problems.append(
                    f"{scope} question_mentions[{repo!r}] contains {mention!r}, "
                    "which is not a valid GitHub login or team slug; entry ignored"
                )


def repo_keyed(
    scope: str,
    key: str,
    raw: Any,
    org_login: str | None,
    problems: list[str],
) -> dict:
    """A `owner/repo` → value map. Autop addition (D-B): every key must be a
    repository of the project's own organisation."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{scope} {key} must be an owner/repo → value object; ignored")
        return {}
    out = {}
    for repo, value in raw.items():
        if not isinstance(repo, str) or not _REPO.fullmatch(repo):
            problems.append(f"{scope} {key} key {repo!r} is not owner/repo; ignored")
            continue
        if org_login and repo.split("/")[0].lower() != org_login.lower():
            problems.append(
                f"{scope} {key} names {repo!r}, which is outside the project's "
                f"organisation {org_login!r}"
            )
            continue
        out[repo] = value
    return out


def deep_copy(value: Any) -> Any:
    return copy.deepcopy(value)
