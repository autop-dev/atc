"""Project-configured authoring choices with high reasoning guidance.

The plane accepts native Claude and Codex profiles without judging model names;
its strongest defaults recommend a route rather than define eligibility.
"""

import dataclasses

from atc.db import Rejected
from atc.projectconfig import ProjectConfig
from atc.projectconfig import resolve as res
from atc.projectconfig.schema import THINKING_LEVELS

# Accepted, not offered — conversations and consoles before spec 062.
LEGACY = {
    "fable": ("claude", "fable", 10000, None),
    "astra": ("codex", "gpt-6-astra", 0, "high"),
}


def reasoning_label(tier: res.AgentConfig) -> str | None:
    if tier.provider == "claude" and tier.thinking_tokens:
        return next(
            (
                name
                for name, tokens in THINKING_LEVELS.items()
                if tokens == tier.thinking_tokens
            ),
            None,
        )
    if tier.provider == "codex":
        return tier.effort
    return None


def _profile(cfg: ProjectConfig, name: str) -> res.AgentConfig | str:
    tier = res.profile_config(cfg, "issue_authoring", name)
    if tier is None:
        return "unsupported runtime"
    tier = res.high_reasoning(cfg, "issue_authoring", tier)
    reason = res.purpose_error(tier, "issue_authoring")
    if reason:
        return reason
    raw = cfg.profiles.get(name)
    if not isinstance(raw, dict) or "max_turns" not in raw:
        turns = res.agent_config(cfg, "issue_authoring").max_turns
        tier = dataclasses.replace(tier, max_turns=turns)
    return tier


def _choice(name: str, tier: res.AgentConfig, default: bool) -> dict:
    return {
        "id": name,
        "provider": tier.provider,
        "model": tier.model,
        "reasoning": reasoning_label(tier),
        "default": default,
    }


def choices(cfg: ProjectConfig) -> list[dict]:
    primary = res.primary_profile_name(cfg, "issue_authoring")
    out = []
    for name in sorted(cfg.profiles):
        tier = _profile(cfg, name)
        if isinstance(tier, res.AgentConfig):
            out.append(_choice(name, tier, name == primary))
    if not any(choice["default"] for choice in out):
        default, _ = res.purpose_config(cfg, "issue_authoring")
        if default is not None:
            out.insert(0, _choice("", default, True))
    return out


def route(cfg: ProjectConfig, model: str) -> dict:
    turns = res.agent_config(cfg, "issue_authoring").max_turns
    if model in cfg.profiles:
        full = _profile(cfg, model)
        if isinstance(full, str):
            raise Rejected(f"unknown authoring profile {model!r}: {full}")
    elif model in LEGACY:
        provider, wire_model, thinking, effort = LEGACY[model]
        full = res.AgentConfig(provider, wire_model, thinking, effort, turns)
    else:
        raise Rejected(f"unknown authoring profile {model!r}")
    return {
        "flow": "issue_authoring",
        "full": full.wire(),
        "cheap": None,
        "fallbacks": [],
        "open_circuits": [],
        "timeout_seconds": None,
    }
