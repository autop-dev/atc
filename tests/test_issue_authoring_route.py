"""The project's native authoring route, with high reasoning filled where
unset; strongest defaults are guidance rather than model eligibility rules."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from atc import projectconfig, routing
from atc.db import Rejected
from atc.projectconfig import resolve as res

NATIVE = "issue authoring requires a native Claude or Codex route"


def _cfg(raw: dict):
    cfg, problems = projectconfig.parse(raw)
    return cfg, problems


def _route(raw: dict) -> dict:
    return routing.flow_route(_cfg(raw)[0], "issue_authoring")


# ── S2.1: the default ────────────────────────────────────────────────────────


CLAUDE_DEFAULT = {
    "provider": "claude",
    "model": "fable",
    "thinking_tokens": 10000,
    "effort": None,
    "max_turns": 160,
    "extra_args": [],
    "profile": "",
    "backend": "",
}
CODEX_DEFAULT = CLAUDE_DEFAULT | {
    "provider": "codex",
    "model": "gpt-5.6-sol",
    "thinking_tokens": 0,
    "effort": "high",
}


@pytest.mark.parametrize(
    ("raw", "full"),
    [
        ({}, CLAUDE_DEFAULT),
        (
            {"agents": {"defaults": {"runtime": "claude", "model": "sonnet"}}},
            CLAUDE_DEFAULT,
        ),
        (
            {
                "agents": {
                    "flows": {"implement": {"runtime": "claude", "model": "opus"}}
                }
            },
            CLAUDE_DEFAULT,
        ),
        ({"agents": {"defaults": {"runtime": "codex"}}}, CODEX_DEFAULT),
        (
            {
                "agents": {
                    "flows": {
                        "implement": {"runtime": "codex", "model": "gpt-5.6-terra"}
                    }
                }
            },
            CODEX_DEFAULT,
        ),
    ],
)
def test_unconfigured_route_is_the_implement_providers_strong_default(raw, full):
    assert projectconfig.validate(raw, org_login="acme") is raw
    cfg, problems = _cfg(raw)
    assert problems == []
    resolved, reason = res.purpose_config(cfg, "issue_authoring")
    assert reason == "" and resolved.wire() == full
    assert res.purpose_error(resolved, "issue_authoring") is None
    assert routing.flow_route(cfg, "issue_authoring") == {
        "flow": "issue_authoring",
        "full": full,
        "cheap": None,
        "fallbacks": [],
        "open_circuits": [],
        "timeout_seconds": None,
    }


def test_default_route_runs_no_cheap_tier_or_fallback():
    # Every other flow inherits the defaults' cheap tier and fallback chain;
    # the chat never runs on them.
    raw = {
        "agents": {
            "profiles": {"alt": {"runtime": "codex", "model": "gpt-5.6-terra"}},
            "defaults": {
                "runtime": "claude",
                "model": "opus",
                "fallback_profiles": ["alt"],
                "routing": {"cheap": {"model": "haiku"}},
            },
        }
    }
    cfg, problems = _cfg(raw)
    assert problems == []
    assert routing.flow_route(cfg, "implement")["fallbacks"]
    route = routing.flow_route(cfg, "issue_authoring")
    assert route["full"] == CLAUDE_DEFAULT
    assert route["cheap"] is None and route["fallbacks"] == []


def test_issue_authoring_is_not_a_dispatched_flow():
    assert "issue_authoring" not in res.DISPATCHED_FLOWS


# ── S2.2: any native route wins, with high reasoning filled ─────────────────


@pytest.mark.parametrize(
    ("flow", "expected"),
    [
        (
            {
                "runtime": "codex",
                "model": "gpt-5.6-sol",
                "effort": "high",
                "max_turns": 90,
            },
            ("codex", "gpt-5.6-sol", 0, "high", 90),
        ),
        (
            {"runtime": "claude", "model": "fable", "thinking": "ultrathink"},
            ("claude", "fable", 31999, None, 160),
        ),
    ],
)
def test_explicit_route_wins(flow, expected):
    raw = {"agents": {"flows": {"issue_authoring": flow}}}
    assert projectconfig.validate(raw, org_login="acme") is raw
    full = _route(raw)["full"]
    got = (
        full["provider"],
        full["model"],
        full["thinking_tokens"],
        full["effort"],
        full["max_turns"],
    )
    assert got == expected


@pytest.mark.parametrize(
    ("flow", "expected"),
    [
        (
            {"runtime": "codex", "model": "gpt-5.6-terra"},
            ("codex", "gpt-5.6-terra", 0, "high"),
        ),
        (
            {"runtime": "claude", "model": "fable", "thinking": "think"},
            ("claude", "fable", 4000, None),
        ),
        (
            {"runtime": "codex", "model": "sol", "effort": "medium"},
            ("codex", "sol", 0, "medium"),
        ),
        (
            {"runtime": "claude", "model": "sonnet", "thinking": "none"},
            ("claude", "sonnet", 0, None),
        ),
        (
            {"runtime": "claude", "model": "opus"},
            ("claude", "opus", 10000, None),
        ),
    ],
)
def test_any_native_route_is_accepted_with_high_reasoning_filled(flow, expected):
    raw = {"agents": {"flows": {"issue_authoring": flow}}}
    assert projectconfig.validate(raw, org_login="acme") is raw
    cfg, problems = _cfg(raw)
    assert problems == []
    resolved, reason = res.purpose_config(cfg, "issue_authoring")
    assert reason == ""
    assert (
        resolved.provider,
        resolved.model,
        resolved.thinking_tokens,
        resolved.effort,
    ) == expected
    assert routing.flow_route(cfg, "issue_authoring")["full"] == resolved.wire()


@pytest.mark.parametrize(
    "flow",
    [
        {
            "runtime": "claude",
            "backend": "deepseek",
            "model": "fable",
            "thinking": "think-hard",
        },
        {"runtime": "gemini", "model": "gemini-pro"},
    ],
)
def test_a_backend_or_foreign_runtime_route_reports_the_runtime_reason(flow):
    raw = {"agents": {"flows": {"issue_authoring": flow}}}
    cfg, problems = _cfg(raw)
    assert f"project issue_authoring route invalid: {NATIVE}" in problems
    assert res.purpose_config(cfg, "issue_authoring") == (None, NATIVE)
    with pytest.raises(Rejected, match=re.escape(NATIVE)):
        routing.flow_route(cfg, "issue_authoring")
    with pytest.raises(Rejected, match="issue_authoring route invalid"):
        projectconfig.validate(raw, org_login="acme")


def test_the_strong_model_reason_is_gone():
    assert not any(
        "requires Claude Fable" in path.read_text()
        for path in Path("atc").rglob("*.py")
    )


# ── S2.3: neither claude nor codex ───────────────────────────────────────────


def test_gemini_project_without_an_explicit_route_reports_the_runtime_reason():
    cfg, _ = _cfg({"agents": {"defaults": {"runtime": "gemini"}}})
    assert res.agent_config(cfg, "implement").provider == "gemini"
    assert res.purpose_config(cfg, "issue_authoring") == (None, NATIVE)
    with pytest.raises(Rejected, match=re.escape(NATIVE)):
        routing.flow_route(cfg, "issue_authoring")


def test_gemini_project_with_an_explicit_strong_route_runs_it():
    raw = {
        "agents": {
            "defaults": {"runtime": "gemini"},
            "flows": {
                "issue_authoring": {
                    "runtime": "claude",
                    "model": "fable",
                    "thinking": "think-hard",
                }
            },
        }
    }
    assert _route(raw)["full"] == CLAUDE_DEFAULT


# ── S2.5: prompt_appends.issue_authoring ─────────────────────────────────────


def test_issue_authoring_prompt_append_must_be_a_string():
    raw = {"prompt_appends": {"issue_authoring": "Prefer small stories."}}
    assert projectconfig.validate(raw, org_login="acme") is raw
    assert _cfg(raw)[0].prompt_append("issue_authoring") == "Prefer small stories."
    for bad in (3, ["x"], {"text": "x"}, None):
        with pytest.raises(
            Rejected, match=re.escape("prompt_appends['issue_authoring']")
        ):
            projectconfig.validate(
                {"prompt_appends": {"issue_authoring": bad}}, org_login="acme"
            )
