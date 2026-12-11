"""The agent-route resolver: which runtime/model/turns a flow runs with.

Ported unchanged in behaviour from config.py @48839d0: `AgentConfig` (1790),
`_scope_route` / `_layer_route` / `_RouteLayer` / `_layer_stack` (1832-1900),
`_pick` (1903), `_resolved_backend` (1917), `_route_defaults` (1928),
`_agent_config_from_stack` (1934), `llm_config` / `agent_config` (1983,
2039), `cheap_config` (2065), `_named_layer_value` / `_fallback_names` /
`_primary_profile_name` / `_profile_config` / `fallback_configs` (2128-2218),
`purpose_configured` / `purpose_config` / `_purpose_config_error` /
`implement_provider_error` / `pre_review_route` / `_validate_fallbacks`
(1581-1735), `normalise_model` (1575).

Six layers, highest precedence first: project flow, project defaults, root
flow, root defaults, `DEFAULTS[flow]`, `DEFAULTS["*"]`. Provider-scoped keys
come only from layers resolving to the same runtime/backend. `pr_review` is
opt-in from a flow-specific layer. In Autop the root layers are empty (a
project is not part of a shared projects.json); they are kept so the core's
precedence rules, and its tests, carry over exactly.

Approved authoring guidance (spec 062): `issue_authoring` uses the project's
native Claude or Codex route, filling high reasoning where unset. The plane's
strongest native defaults are recommendations, not model eligibility rules.
"""

from __future__ import annotations

import dataclasses
import re
from typing import TYPE_CHECKING, Any

from atc.projectconfig.schema import (
    AGENT_PROVIDERS,
    AUDIT_RUNTIMES,
    BACKENDS,
    DEFAULTS,
    FLOWS,
    PRE_REVIEW_EFFORT_MARKER,
    PRE_REVIEW_EFFORTS,
    PROVIDER_SCOPED_KEYS,
    PROVIDERS,
    RUNNER_RUNTIMES,
    THINKING_LEVELS,
    as_dict,
    backend_error,
    normalise_backend,
    provider_of,
    route_identity,
    thinking_tokens,
)

if TYPE_CHECKING:
    from atc.projectconfig import ProjectConfig


@dataclasses.dataclass(frozen=True)
class AgentConfig:
    provider: str | None
    model: str | None
    thinking_tokens: int
    effort: str | None
    max_turns: int
    extra_args: tuple[str, ...] = ()
    profile: str = ""
    backend: str = ""

    def wire(self) -> dict[str, Any]:
        """The runner's `AgentConfig.from_wire` shape."""
        return {
            "provider": self.provider,
            "model": self.model,
            "thinking_tokens": self.thinking_tokens,
            "effort": self.effort,
            "max_turns": self.max_turns,
            "extra_args": list(self.extra_args),
            "profile": self.profile,
            "backend": self.backend,
        }


_MODEL_ALIASES = {
    "claude-fable": "fable",
    "gpt-5.6-sol": "sol",
    "gpt-5-sol": "sol",
    "gpt-5.6-terra": "terra",
}


# Versioned ids name their family: claude-opus-5-5 / opus[1m] → opus,
# gpt-6.1-sol → sol. Without this every new release fails the implement policy.
_CLAUDE_FAMILY = re.compile(
    r"^(?:claude-)?(opus|sonnet|fable|haiku)(?:-[0-9][0-9.-]*)?(?:\[1m\])?$"
)
_CODEX_FAMILY = re.compile(r"^gpt-[0-9]+(?:\.[0-9]+)?-([a-z]+)$")


def normalise_model(model: Any) -> str:
    value = str(model or "").strip().lower()
    if value in _MODEL_ALIASES:
        return _MODEL_ALIASES[value]
    match = _CLAUDE_FAMILY.match(value) or _CODEX_FAMILY.match(value)
    return match.group(1) if match else value


def _scope_route(defaults: dict, parent_provider: str, parent_backend: str):
    direct = provider_of(defaults)
    provider = direct or parent_provider
    if "backend" in defaults:
        backend = normalise_backend(defaults.get("backend"))
    elif direct and direct != parent_provider:
        backend = ""
    else:
        backend = parent_backend
    return provider, backend


class _RouteLayer(dict):
    def __init__(self, value: dict, scope_backend: str):
        super().__init__(value)
        self.scope_backend = scope_backend


def _layer_route(layer: dict, scope_provider: str):
    scope_backend = getattr(layer, "scope_backend", "")
    direct = provider_of(layer)
    provider = direct or scope_provider
    if "backend" in layer:
        backend = normalise_backend(layer.get("backend"))
    elif direct and direct != scope_provider:
        backend = ""
    else:
        backend = scope_backend
    return provider, backend


def _layer_stack(cfg: ProjectConfig, flow: str):
    """[(layer, scope provider, scope provider explicit)] by precedence;
    flow-specific and catch-all layers alternate (llm_config relies on it)."""
    pl, rt = as_dict(cfg.llm), as_dict(cfg.llm_root)
    pd, rd, cd = as_dict(pl.get("defaults")), as_dict(rt.get("defaults")), DEFAULTS["*"]
    code_sp, code_sb = _scope_route(cd, "claude", "")
    root_sp, root_sb = _scope_route(rd, code_sp, code_sb)
    proj_sp, proj_sb = _scope_route(pd, root_sp, root_sb)
    root_named = provider_of(rd) or None
    proj_named = provider_of(pd) or None
    return [
        (
            _RouteLayer(as_dict(as_dict(pl.get("flows")).get(flow)), proj_sb),
            proj_sp,
            bool(proj_named),
        ),
        (_RouteLayer(pd, proj_sb), proj_sp, bool(proj_named)),
        (
            _RouteLayer(as_dict(as_dict(rt.get("flows")).get(flow)), root_sb),
            root_sp,
            bool(root_named),
        ),
        (_RouteLayer(rd, root_sb), root_sp, bool(root_named)),
        (_RouteLayer(as_dict(DEFAULTS.get(flow)), code_sb), code_sp, True),
        (_RouteLayer(cd, code_sb), code_sp, True),
    ]


def _pick(stack, key: str, provider, backend):
    scoped = key in PROVIDER_SCOPED_KEYS
    for layer, scope_sp, _ in stack:
        if scoped and _layer_route(layer, scope_sp) != (provider, backend):
            continue
        if layer.get(key) is not None:
            return layer[key]
    return None


def _resolved_backend(stack, provider: str) -> str:
    for layer, scope_sp, _ in stack:
        eff_provider, eff_backend = _layer_route(layer, scope_sp)
        if eff_provider == provider and (provider_of(layer) or "backend" in layer):
            return eff_backend
    return ""


def _route_defaults(provider: str, backend: str) -> dict:
    if backend and not backend_error(provider, backend):
        return BACKENDS[backend]
    return PROVIDERS.get(provider, {})


def _positive(value: Any) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def _default_turns(flow: str) -> int:
    return DEFAULTS.get(flow, {}).get("max_turns") or DEFAULTS["*"]["max_turns"]


def _from_stack(stack, flow: str, provider, backend=None) -> AgentConfig:
    resolved = provider or ""
    backend = (
        _resolved_backend(stack, resolved)
        if backend is None and provider is not None
        else normalise_backend(backend)
    )
    pdefs = _route_defaults(resolved, backend)
    model = _pick(stack, "model", resolved, backend) or pdefs.get("model")
    effort = _pick(stack, "effort", resolved, backend) or pdefs.get("effort")
    effort = (effort.strip().lower() if isinstance(effort, str) else "") or None
    level = _pick(stack, "thinking", resolved, backend) or "none"
    max_turns = _positive(_pick(stack, "max_turns", resolved, backend)) or (
        _default_turns(flow)
    )
    raw_extra = _pick(stack, "extra_args", resolved, backend)
    extra = tuple(raw_extra) if isinstance(raw_extra, (list, tuple)) else ()
    return AgentConfig(
        provider, model, thinking_tokens(level), effort, max_turns, extra, "", backend
    )


def agent_config(cfg: ProjectConfig, flow: str) -> AgentConfig:
    """`llm_config`: pr_review opt-in, others by the
    first explicit provider in precedence order."""
    stack = _layer_stack(cfg, flow)
    if flow == "pr_review":
        provider = None
        for layer, _, _ in stack[::2]:
            named = provider_of(layer)
            if named:
                provider = named if named in PROVIDERS else None
                break
    else:
        provider = "claude"
        for layer, scope_provider, explicit in stack:
            candidate = provider_of(layer) or (scope_provider if explicit else None)
            if candidate:
                provider = candidate if candidate in AGENT_PROVIDERS else "claude"
                break
    resolved = _from_stack(stack, flow, provider)
    if flow == "pr_review" and resolved.backend:
        return AgentConfig(None, None, 0, None, resolved.max_turns, (), "", "")
    return resolved


def agent_config_for_runtime(
    cfg: ProjectConfig, flow: str, runtime: str
) -> AgentConfig:
    """A flow resolved for a runtime fixed by its caller: another runtime's
    provider-scoped layers are skipped, native backend always."""
    provider = str(runtime or "").strip().lower()
    if provider not in AGENT_PROVIDERS:
        raise ValueError(f"unsupported agent runtime: {runtime!r}")
    return _from_stack(_layer_stack(cfg, flow), flow, provider, "")


def thinking_configured(cfg: ProjectConfig, flow: str, tier: AgentConfig) -> bool:
    """Whether the flow's own configuration sets the tier's thinking level
    (an explicit `none` included): a fallback profile's `thinking`, else the
    project and root `flows.<flow>` layers; the defaults layers do not count."""
    if tier.profile:
        raw = cfg.profiles.get(tier.profile)
        return isinstance(raw, dict) and raw.get("thinking") is not None
    stack = _layer_stack(cfg, flow)[0:3:2]  # project and root flows.<flow>
    return _pick(stack, "thinking", tier.provider or "", tier.backend) is not None


def cheap_config(cfg: ProjectConfig, flow: str) -> AgentConfig | None:
    """Optional cheap-first overlay; project routing beats root routing."""
    if flow in cfg.routing:
        overlay = cfg.routing[flow]
        if overlay is False:
            return None
    else:
        overlay = cfg.routing_root.get(flow)
    if not overlay:
        return None
    base = agent_config(cfg, flow)
    provider = provider_of(overlay) or base.provider
    if provider not in AGENT_PROVIDERS:
        return None
    backend = (
        normalise_backend(overlay.get("backend"))
        if "backend" in overlay
        else (base.backend if provider == base.provider else "")
    )
    changed = (provider, backend) != (base.provider, base.backend)
    pdefs = _route_defaults(provider, backend)
    model = overlay.get("model") or (pdefs.get("model") if changed else base.model)
    effort = overlay.get("effort")
    if effort is None:
        effort = pdefs.get("effort") if changed else base.effort
    effort = effort.strip().lower() if isinstance(effort, str) else None
    thinking = overlay.get("thinking")
    tokens = (
        thinking_tokens(thinking)
        if thinking is not None
        else (0 if changed else base.thinking_tokens)
    )
    max_turns = _positive(overlay.get("max_turns")) or base.max_turns
    extra = overlay.get("extra_args")
    if not isinstance(extra, (list, tuple)):
        extra = () if changed else base.extra_args
    return AgentConfig(
        provider, model, tokens, effort, max_turns, tuple(extra), "", backend
    )


def _named_layer_value(layers: Any, flow: str):
    if not isinstance(layers, dict):
        return None
    flows = layers.get("flows")
    if isinstance(flows, dict) and flow in flows:
        return flows[flow]
    return layers.get("defaults")


def fallback_names(cfg: ProjectConfig, flow: str) -> list[str]:
    """Nearest explicit list wins; `[]` disables an inherited chain."""
    for layers in (cfg.fallbacks, cfg.fallbacks_root):
        value = _named_layer_value(layers, flow)
        if value is not None:
            return list(value)
    return []


def primary_profile_name(cfg: ProjectConfig, flow: str) -> str:
    for layers in (cfg.profile_names, cfg.profile_names_root):
        value = _named_layer_value(layers, flow)
        if value:
            return value
    return ""


def profile_config(cfg: ProjectConfig, flow: str, name: str) -> AgentConfig | None:
    """Exactly one fallback profile, without inheriting from the primary."""
    raw = cfg.profiles.get(name)
    if not isinstance(raw, dict):
        return None
    provider = provider_of(raw)
    if provider not in AGENT_PROVIDERS:
        return None
    backend = normalise_backend(raw.get("backend"))
    defaults = _route_defaults(provider, backend)
    model = raw.get("model") or defaults.get("model")
    effort = raw.get("effort") or defaults.get("effort")
    effort = effort.strip().lower() if isinstance(effort, str) else None
    level = raw.get("thinking") or "none"
    budget = raw.get("budget")
    turns = raw.get("max_turns")
    if turns is None and isinstance(budget, dict):
        turns = budget.get("turns")
    extra = raw.get("extra_args")
    return AgentConfig(
        provider,
        model,
        thinking_tokens(level),
        effort,
        _positive(turns) or _default_turns(flow),
        tuple(extra) if isinstance(extra, (list, tuple)) else (),
        name,
        backend,
    )


def fallback_configs(cfg: ProjectConfig, flow: str) -> list[AgentConfig]:
    out, seen = [], set()
    for name in fallback_names(cfg, flow):
        if name in seen:
            continue
        seen.add(name)
        resolved = profile_config(cfg, flow, name)
        if resolved is None:
            continue
        if flow in ("issue_authoring", "implement") and purpose_error(resolved, flow):
            continue
        out.append(resolved)
    return out


# ── purpose policy ───────────────────────────────────────────────────────────

IMPLEMENT_PROVIDERS = frozenset({"claude", "codex"})
# The plane's strongest native route per implement provider when nothing is
# configured (spec 062: a default, not an eligibility rule).
# The runner hands `model` to the CLI verbatim, so codex gets SOL's full id.
_AUTHORING_DEFAULTS = {
    "claude": ("fable", "think-hard", None),
    "codex": ("gpt-5.6-sol", "none", "high"),
}
AUTHORING_RUNTIME_REASON = "issue authoring requires a native Claude or Codex route"
# The job kinds the plane builds (the core's FLOWS minus issue_authoring, the
# retired `finalize` and the headless `sweep`).
DISPATCHED_FLOWS = tuple(
    f for f in FLOWS if f not in {"issue_authoring", "finalize", "sweep"}
)


def implement_provider_error(resolved: AgentConfig) -> str | None:
    error = backend_error(resolved.provider, resolved.backend)
    if error:
        return error
    if resolved.provider in IMPLEMENT_PROVIDERS:
        return None
    return f"{resolved.provider} carries no pre-PR self-review contract"


def purpose_error(resolved: AgentConfig, purpose: str) -> str | None:
    """`_purpose_config_error`: the protected purposes' model policy."""
    if purpose == "issue_authoring":
        if resolved.backend or resolved.provider not in IMPLEMENT_PROVIDERS:
            return AUTHORING_RUNTIME_REASON
        return None
    if purpose == "implement":
        model = normalise_model(resolved.model)
        problem = backend_error(resolved.provider, resolved.backend)
        if problem:
            return problem
        if resolved.provider == "claude" and resolved.backend == "deepseek":
            return None
        if resolved.provider == "claude" and model in {"opus", "sonnet", "fable"}:
            return None
        if resolved.provider == "codex" and model in {"terra", "sol"}:
            return None
        return (
            "implementation requires Claude Opus/Sonnet/Fable, DeepSeek through "
            "Claude, or Codex Terra/SOL"
        )
    return None


def purpose_configured(cfg: ProjectConfig, purpose: str) -> bool:
    stack = _layer_stack(cfg, purpose)
    return bool(stack[0][0]) or bool(stack[2][0])


def _authoring_default(cfg: ProjectConfig) -> AgentConfig | None:
    """The implement provider's recommended native default when authoring has
    no configured route; this default is not a model eligibility rule."""
    provider = agent_config(cfg, "implement").provider
    if provider not in _AUTHORING_DEFAULTS:
        return None
    model, level, effort = _AUTHORING_DEFAULTS[provider]
    return AgentConfig(
        provider,
        model,
        thinking_tokens(level),
        effort,
        _default_turns("issue_authoring"),
    )


def high_reasoning(cfg: ProjectConfig, flow: str, tier: AgentConfig) -> AgentConfig:
    """Fill the native runtime's high reasoning only when the flow sets none."""
    if (
        tier.provider == "claude"
        and not tier.thinking_tokens
        and not thinking_configured(cfg, flow, tier)
    ):
        return dataclasses.replace(tier, thinking_tokens=THINKING_LEVELS["think-hard"])
    if tier.provider == "codex" and not tier.effort:
        return dataclasses.replace(tier, effort="high")
    return tier


def purpose_config(cfg: ProjectConfig, purpose: str) -> tuple[AgentConfig | None, str]:
    """A purpose-safe route or the operator-visible reason ("" when fine)."""
    if purpose == "issue_authoring" and not purpose_configured(cfg, purpose):
        resolved = _authoring_default(cfg)
        if resolved is None:
            return None, AUTHORING_RUNTIME_REASON
    else:
        resolved = agent_config(cfg, purpose)
    if purpose == "issue_authoring":
        resolved = high_reasoning(cfg, purpose, resolved)
    reason = purpose_error(resolved, purpose)
    return (None, reason) if reason else (resolved, "")


def pre_review_route(cfg: ProjectConfig) -> tuple[AgentConfig | None, str]:
    """(None, "") = not configured; (None, reason) = configured but unusable
    (the same runtime and model as implement is refused, not honoured)."""
    if not purpose_configured(cfg, "pre_review"):
        return None, ""
    resolved = agent_config(cfg, "pre_review")
    if resolved.provider not in AGENT_PROVIDERS:
        return None, f"provider {resolved.provider!r} has no agent runner"
    impl = agent_config(cfg, "implement")
    if (resolved.provider, resolved.backend, normalise_model(resolved.model)) == (
        impl.provider,
        impl.backend,
        normalise_model(impl.model),
    ):
        return None, (
            "resolves to the same runtime and model as implement "
            f"({route_identity(impl.provider, impl.backend)}/"
            f"{normalise_model(impl.model)})"
        )
    return resolved, ""


def pre_review_effort(cfg: ProjectConfig) -> str:
    """The provider-independent flow setting, safe for tolerant stored reads."""
    for layer, _, _ in _layer_stack(cfg, "pre_review")[0:3:2]:
        if layer.get(PRE_REVIEW_EFFORT_MARKER):
            raw = layer.get("effort")
            effort = raw.strip().lower() if isinstance(raw, str) else ""
            return effort if effort in PRE_REVIEW_EFFORTS else "high"
    return "high"


def audit_error(resolved: AgentConfig) -> str | None:
    """Spec 035: the audit runs as a native claude or codex analyst, which
    codex arguments may not unsandbox (as for retro)."""
    if resolved.provider not in AUDIT_RUNTIMES or resolved.backend:
        return "audit requires a claude or codex runtime"
    if resolved.provider == "codex" and resolved.extra_args:
        return "codex audit extra_args cannot override analyst isolation"
    return None


def route_problems(cfg: ProjectConfig, scope: str) -> list[str]:
    """The load-time route checks of `load_projects` and `_validate_fallbacks`,
    plus Autop's runner-support check for materialised fallbacks (D34)."""
    problems: list[str] = []
    retro = agent_config(cfg, "retro")
    if retro.provider not in {"claude", "codex"}:
        problems.append(
            f"{scope} retro requires claude or codex for an isolated analyst"
        )
    elif retro.provider == "codex" and retro.extra_args:
        problems.append(
            f"{scope} codex retro extra_args cannot override analyst isolation"
        )
    # Audit problems only for what `agents.flows.audit` itself names: a config
    # valid before the audit flow existed stays valid (spec 035 US1).
    if "audit" in as_dict(cfg.llm.get("flows")):
        reason = audit_error(agent_config(cfg, "audit"))
        if reason:
            problems.append(f"{scope} agents.flows.audit: {reason}")
    if isinstance(cfg.routing.get("audit"), dict):
        problems.append(
            f"{scope} agents.flows.audit.routing.cheap ignored; the audit runs no "
            "cheap tier"
        )
    flows = as_dict(cfg.llm.get("flows"))
    root_flows = as_dict(cfg.llm_root.get("flows"))
    for purpose in ("issue_authoring", "implement"):
        if purpose in flows or purpose in root_flows:
            _, reason = purpose_config(cfg, purpose)
            if reason:
                problems.append(f"{scope} {purpose} route invalid: {reason}")
    _, reason = pre_review_route(cfg)
    if reason:
        problems.append(f"{scope} pre_review route invalid: {reason}")
    # Only flows Autop dispatches: a defaults-level chain is not an error for
    # the core's issue_authoring/finalize/sweep, which no Autop job runs. The
    # audit's inherited chain is checked only once an audit setting exists
    # (spec 035 US1); flow_route skips an unrunnable fallback when built.
    audit_named = any(
        "audit" in as_dict(layers.get("flows"))
        for layers in (cfg.llm, cfg.fallbacks, cfg.profile_names)
    )
    for flow in DISPATCHED_FLOWS:
        if flow == "audit" and not audit_named:
            continue
        names = fallback_names(cfg, flow)
        if not names:
            continue
        primary = primary_profile_name(cfg, flow)
        seen = {primary} if primary else set()
        for name in names:
            if name in seen:
                problems.append(
                    f"{scope} {flow} fallback {name!r} duplicates primary profile"
                    if name == primary
                    else f"{scope} {flow} fallback profile {name!r} is "
                    "duplicated/cyclic"
                )
                continue
            seen.add(name)
            resolved = profile_config(cfg, flow, name)
            if resolved is None:
                problems.append(
                    f"{scope} {flow} references unknown fallback profile {name!r} "
                    "or unsupported runtime"
                )
                continue
            if flow in ("issue_authoring", "implement"):
                reason = purpose_error(resolved, flow)
                if reason:
                    problems.append(
                        f"{scope} {flow} fallback {name!r} route invalid: {reason}"
                    )
            elif (
                flow == "audit"
                and "audit" in as_dict(cfg.fallbacks.get("flows"))
                and resolved.provider in RUNNER_RUNTIMES
                and not resolved.backend
                and audit_error(resolved)
            ):
                problems.append(
                    f"{scope} audit fallback {name!r} route invalid: "
                    f"{audit_error(resolved)}"
                )
            if resolved.provider not in RUNNER_RUNTIMES or resolved.backend:
                problems.append(
                    f"{scope} {flow} fallback {name!r} uses "
                    f"{route_identity(resolved.provider, resolved.backend)!r}, "
                    "which Autop runners cannot run"
                )
    return problems
