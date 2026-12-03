"""Configured authoring choices and selected profile routes (spec 062 US2)."""

import re

import pytest

from atc import projectconfig
from atc.db import Rejected
from atc.flows import authoring_models
from atc.projectconfig.resolve import AgentConfig

PROFILES = {
    "a": {"runtime": "claude", "model": "opus", "thinking": "think-hard"},
    "b": {"runtime": "codex", "model": "gpt-6-astra", "effort": "high"},
    "c": {
        "runtime": "claude",
        "backend": "deepseek",
        "model": "fable",
    },
    "d": {"runtime": "gemini"},
    "e": {"runtime": "codex", "model": "gpt-6-luna"},
}


def _cfg(*, flow=None, defaults=None, profiles=None):
    agents = {
        "profiles": profiles if profiles is not None else PROFILES,
        "defaults": defaults or {"runtime": "claude"},
    }
    flows = {}
    if (defaults or {}).get("runtime") == "gemini":
        flows["retro"] = {"runtime": "claude"}
    if flow is not None:
        flows["issue_authoring"] = flow
    if flows:
        agents["flows"] = flows
    cfg, problems = projectconfig.parse({"agents": agents})
    assert problems == []
    return cfg


def test_choices_list_the_default_then_accepted_profiles_sorted():
    assert authoring_models.choices(_cfg()) == [
        {
            "id": "",
            "provider": "claude",
            "model": "fable",
            "reasoning": "think-hard",
            "default": True,
        },
        {
            "id": "a",
            "provider": "claude",
            "model": "opus",
            "reasoning": "think-hard",
            "default": False,
        },
        {
            "id": "b",
            "provider": "codex",
            "model": "gpt-6-astra",
            "reasoning": "high",
            "default": False,
        },
        {
            "id": "e",
            "provider": "codex",
            "model": "gpt-6-luna",
            "reasoning": "high",
            "default": False,
        },
    ]


def test_choices_flag_the_primary_profile_and_omit_the_default_entry():
    choices = authoring_models.choices(_cfg(flow={"profile": "a"}))
    assert [choice["id"] for choice in choices] == ["a", "b", "e"]
    assert [choice["default"] for choice in choices] == [True, False, False]


def test_choices_without_a_usable_default_list_only_profiles():
    choices = authoring_models.choices(_cfg(defaults={"runtime": "gemini"}))
    assert [choice["id"] for choice in choices] == ["a", "b", "e"]
    assert not any(choice["default"] for choice in choices)


@pytest.mark.parametrize(
    ("tier", "label"),
    [
        (AgentConfig("claude", "fable", 10000, None, 10), "think-hard"),
        (AgentConfig("claude", "fable", 0, None, 10), None),
        (AgentConfig("claude", "fable", 123, None, 10), None),
        (AgentConfig("codex", "sol", 0, "medium", 10), "medium"),
    ],
)
def test_reasoning_label_names_the_thinking_level_or_effort(tier, label):
    assert authoring_models.reasoning_label(tier) == label


def test_route_prefers_a_profile_over_the_legacy_alias_and_keeps_turns():
    cfg = _cfg(
        flow={"runtime": "claude", "model": "sonnet", "max_turns": 71},
        profiles={
            "fable": {"runtime": "codex", "model": "profile", "max_turns": 11},
            "budgeted": {
                "runtime": "claude",
                "model": "opus",
                "budget": {"turns": 13},
            },
            "inherited": {"runtime": "codex", "model": "other"},
        },
    )
    assert authoring_models.route(cfg, "fable")["full"] == {
        "provider": "codex",
        "model": "profile",
        "thinking_tokens": 0,
        "effort": "high",
        "max_turns": 11,
        "extra_args": [],
        "profile": "fable",
        "backend": "",
    }
    assert authoring_models.route(cfg, "budgeted")["full"]["max_turns"] == 13
    assert authoring_models.route(cfg, "inherited")["full"]["max_turns"] == 71


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("zzz", "unknown authoring profile 'zzz'"),
        (
            "c",
            "unknown authoring profile 'c': issue authoring requires a native "
            "Claude or Codex route",
        ),
        (
            "d",
            "unknown authoring profile 'd': issue authoring requires a native "
            "Claude or Codex route",
        ),
    ],
)
def test_route_refuses_unknown_backend_and_unsupported_profiles_by_name(name, reason):
    with pytest.raises(Rejected, match=f"^{re.escape(reason)}$"):
        authoring_models.route(_cfg(), name)
