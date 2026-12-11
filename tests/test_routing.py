"""Provider-independent routing policies for audit and pre-review flows."""

from __future__ import annotations

import pytest

from atc import projectconfig, routing
from atc.db import Rejected
from atc.projectconfig import ProjectConfig
from atc.projectconfig import resolve as res

BACKUP = {
    "backup": {"runtime": "codex", "model": "sol"},
    "sonnet": {"runtime": "claude", "model": "sonnet", "thinking": "think"},
    "gem": {"runtime": "gemini", "model": "gemini-pro"},
}


def _pre_review_config() -> ProjectConfig:
    raw = {
        "agents": {
            "profiles": {
                "codex": {"runtime": "codex", "model": "sol", "effort": "low"},
                "gemini": {"runtime": "gemini", "model": "gemini-pro"},
            },
            "flows": {
                "pre_review": {
                    "runtime": "claude",
                    "model": "sonnet",
                    "effort": "xhigh",
                    "fallback_profiles": ["codex", "gemini"],
                    "routing": {"cheap": {"runtime": "claude", "model": "haiku"}},
                }
            },
        }
    }
    cfg, problems = projectconfig.parse(raw)
    assert problems == []
    return cfg


def test_pre_review_effort_kept_for_claude_route():
    route = routing.flow_route(_pre_review_config(), "pre_review")
    assert route["full"]["provider"] == "claude"
    assert route["full"]["effort"] == "xhigh"
    assert [tier["effort"] for tier in route["fallbacks"]] == ["xhigh", "xhigh"]


def test_pre_review_route_has_no_cheap_tier():
    cfg = _pre_review_config()
    assert res.cheap_config(cfg, "pre_review") is not None
    route = routing.flow_route(cfg, "pre_review")
    assert route["cheap"] is None
    assert [(tier["provider"], tier["model"]) for tier in route["fallbacks"]] == [
        ("codex", "sol"),
        ("gemini", "gemini-pro"),
    ]


def test_pr_review_route_unchanged():
    raw = {
        "agents": {
            "flows": {
                "pre_review": {
                    "runtime": "codex",
                    "model": "sol",
                    "effort": "max",
                },
                "pr_review": {
                    "runtime": "claude",
                    "model": "sonnet",
                    "routing": {"cheap": {"model": "haiku"}},
                },
            }
        }
    }
    cfg, problems = projectconfig.parse(raw)
    assert problems == []
    route = routing.flow_route(cfg, "pr_review")
    assert route["cheap"] is not None
    assert route["full"]["effort"] is None
    assert route["cheap"]["effort"] is None


def _route(raw: dict) -> dict:
    cfg, _ = projectconfig.parse(raw)
    return routing.flow_route(cfg, "audit")


def test_audit_route_fills_high_reasoning_per_provider():
    route = _route({})
    assert route["flow"] == "audit"
    assert route["full"]["provider"] == "claude"
    assert route["full"]["model"] == "opus"
    assert route["full"]["thinking_tokens"] == 10000  # think-hard
    assert route["full"]["effort"] is None
    assert route["full"]["max_turns"] == 60
    assert route["cheap"] is None and route["fallbacks"] == []
    assert route["open_circuits"] == [] and route["timeout_seconds"] is None

    codex = _route({"agents": {"defaults": {"runtime": "codex", "model": "terra"}}})
    assert codex["full"]["provider"] == "codex"
    assert codex["full"]["model"] == "terra"
    assert codex["full"]["effort"] == "high"
    assert codex["full"]["thinking_tokens"] == 0
    assert codex["full"]["max_turns"] == 60

    # Configured fallbacks carry over; a cheap tier never does.
    raw = {
        "agents": {
            "profiles": BACKUP,
            "flows": {
                "audit": {
                    "fallback_profiles": ["backup", "gem", "sonnet"],
                    "routing": {"cheap": {"runtime": "claude", "model": "haiku"}},
                }
            },
        }
    }
    cfg, problems = projectconfig.parse(raw)
    assert problems == [
        "project agents.flows.audit.routing.cheap ignored; the audit runs no "
        "cheap tier",
        "project audit fallback 'gem' route invalid: audit requires a claude or "
        "codex runtime",
    ]
    route = routing.flow_route(cfg, "audit")
    assert res.cheap_config(cfg, "audit") is not None
    assert route["cheap"] is None
    # The configured chain, minus the runtime the audit refuses, each tier
    # with its own reasoning or the filled one.
    assert len(res.fallback_configs(cfg, "audit")) == 3
    assert [
        (f["provider"], f["model"], f["effort"], f["thinking_tokens"])
        for f in route["fallbacks"]
    ] == [("codex", "sol", "high", 0), ("claude", "sonnet", None, 4000)]


def test_audit_route_override_wins():
    claude = _route(
        {
            "agents": {
                "flows": {
                    "audit": {
                        "runtime": "claude",
                        "model": "sonnet",
                        "thinking": "think",
                        "max_turns": 25,
                    }
                }
            }
        }
    )["full"]
    assert (claude["model"], claude["thinking_tokens"], claude["max_turns"]) == (
        "sonnet",
        4000,
        25,
    )
    codex = _route(
        {
            "agents": {
                "defaults": {"runtime": "claude", "thinking": "ultrathink"},
                "flows": {
                    "audit": {
                        "runtime": "codex",
                        "model": "sol",
                        "effort": "low",
                        "budget": {"turns": 90},
                    }
                },
            }
        }
    )["full"]
    assert (codex["provider"], codex["model"], codex["effort"]) == (
        "codex",
        "sol",
        "low",
    )
    assert codex["thinking_tokens"] == 0 and codex["max_turns"] == 90
    # A project-wide thinking level is the project's choice, not filled in.
    inherited = _route({"agents": {"defaults": {"thinking": "ultrathink"}}})["full"]
    assert inherited["thinking_tokens"] == 31999


def test_audit_route_keeps_an_explicit_thinking_none():
    # US1 scenario 2: a configured `none` wins; the plane fills nothing in.
    explicit = _route({"agents": {"flows": {"audit": {"thinking": "none"}}}})
    assert explicit["full"]["thinking_tokens"] == 0
    root_cfg = ProjectConfig(llm_root={"flows": {"audit": {"thinking": "none"}}})
    assert routing.flow_route(root_cfg, "audit")["full"]["thinking_tokens"] == 0
    # A defaults-level `none` names no audit flow: think-hard is filled (S1.1).
    project = _route({"agents": {"defaults": {"thinking": "none"}}})
    assert project["full"]["thinking_tokens"] == 10000
    # A fallback profile's own `none` is kept too; an unset one is filled.
    route = _route(
        {
            "agents": {
                "profiles": {
                    "plain": {"runtime": "claude", "model": "sonnet"},
                    "off": {"runtime": "claude", "model": "haiku", "thinking": "none"},
                },
                "flows": {"audit": {"fallback_profiles": ["plain", "off"]}},
            }
        }
    )
    assert [f["thinking_tokens"] for f in route["fallbacks"]] == [10000, 0]
    # Another runtime's `none` does not reach the claude route.
    scoped = _route(
        {
            "agents": {
                "defaults": {"runtime": "codex", "thinking": "none"},
                "flows": {"audit": {"runtime": "claude"}},
            }
        }
    )
    assert scoped["full"]["thinking_tokens"] == 10000


@pytest.mark.parametrize(
    "raw",
    [
        {"agents": {"defaults": {"runtime": "gemini"}}},
        {"agents": {"flows": {"audit": {"runtime": "gemini"}}}},
        {"agents": {"flows": {"audit": {"runtime": "claude", "backend": "deepseek"}}}},
        {"agents": {"flows": {"audit": {"runtime": "codex", "extra_args": ["--x"]}}}},
    ],
)
def test_audit_route_refuses_gemini_and_backends(raw):
    # A stored config is parsed tolerantly; the route still refuses.
    with pytest.raises(
        Rejected,
        match=r"audit requires a claude or codex runtime|codex audit extra_args",
    ):
        _route(raw)


def test_other_flows_keep_their_routes_beside_audit():
    cfg, problems = projectconfig.parse({})
    assert not problems
    implement = routing.flow_route(cfg, "implement")["full"]
    assert implement["thinking_tokens"] == 0 and implement["max_turns"] == 140
    assert "audit" in res.DISPATCHED_FLOWS
