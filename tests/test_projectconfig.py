"""Project config and the route resolver, ported from the core's
test_llm_config.py, test_agents_config.py, test_adaptive_routing.py (config
half), test_pre_review_config.py, test_config_scheduler.py and the
automerge_config cases of test_target_automerge.py.

`_load(data)` takes the core's projects.json shape (a root `agents` block and
one project entry) so the cases read as they did; in Autop the root block is
always absent, and the resolver's root layers are exercised only here.
"""

from __future__ import annotations

import copy
import json
import pathlib
import re

import pytest

from atc import projectconfig, routing
from atc.db import Rejected
from atc.projectconfig import ProjectConfig, policy
from atc.projectconfig import resolve as res
from atc.projectconfig.schema import DEFAULTS

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _p(llm=None, root=None) -> ProjectConfig:
    return ProjectConfig(llm=llm or {}, llm_root=root or {})


def _load(data: dict) -> tuple[ProjectConfig, list[str]]:
    entry = dict((data.get("projects") or [{}])[0])
    for key in ("name", "workspace", "repos"):
        entry.pop(key, None)
    return projectconfig.parse(entry, root_agents=data.get("agents"))


def _cfg(data: dict) -> ProjectConfig:
    return _load(data)[0]


def test_issue_assignees_absent_means_filer():
    config, problems = projectconfig.parse({})
    assert config.issue_assignees == ("filer",)
    assert problems == []


def test_issue_assignees_null_reports_one_problem_and_falls_back():
    config, problems = projectconfig.parse({"issue_assignees": None})
    assert config.issue_assignees == ("filer",)
    assert len(problems) == 1 and "issue_assignees" in problems[0]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("filer", ("filer",)),
        ([], ()),
        (["filer", "carol"], ("filer", "carol")),
        (["carol", "@dave"], ("carol", "dave")),
    ],
)
def test_issue_assignees_accepted_forms(raw, expected):
    config, problems = projectconfig.parse({"issue_assignees": raw})
    assert config.issue_assignees == expected
    assert problems == []


@pytest.mark.parametrize(
    "raw",
    [
        42,
        "bob",
        ["acme/team"],
        ["bad login!"],
        ["bob-"],
        ["bob--smith"],
        [f"user-{i}" for i in range(11)],
    ],
)
def test_issue_assignees_malformed_reports_one_problem_and_falls_back(raw):
    config, problems = projectconfig.parse({"issue_assignees": raw})
    assert config.issue_assignees == ("filer",)
    assert len(problems) == 1 and "issue_assignees" in problems[0]


def test_resolve_assignees_dedupes_ignoring_case_and_caps_at_ten():
    setting = ("filer", "Alice", *(f"user-{i}" for i in range(11)))
    assert policy.resolve_assignees(setting, "alice") == [
        "alice",
        *(f"user-{i}" for i in range(9)),
    ]


# ── code defaults and the 3x2 grid (test_llm_config.py) ──────────────────────


def test_code_defaults_for_agent_flow():
    c = res.agent_config(_p(), "implement")
    assert (c.provider, c.model, c.thinking_tokens, c.max_turns) == (
        "claude",
        "opus",
        0,
        140,
    )


def test_code_default_model_for_conflict_fix():
    assert res.agent_config(_p(), "conflict_fix").model == "sonnet"


def test_finalize_is_decoupled_from_implement():
    assert res.agent_config(_p(), "finalize").max_turns == 120


def test_root_catchall_beats_code():
    c = res.agent_config(_p(root={"defaults": {"model": "sonnet"}}), "implement")
    assert c.model == "sonnet"


def test_root_flow_beats_root_catchall():
    root = {"defaults": {"model": "sonnet"}, "flows": {"implement": {"model": "fable"}}}
    assert res.agent_config(_p(root=root), "implement").model == "fable"


def test_project_catchall_beats_root_flow():
    root = {"flows": {"implement": {"model": "fable"}}}
    proj = {"defaults": {"model": "haiku"}}
    assert res.agent_config(_p(llm=proj, root=root), "implement").model == "haiku"


def test_project_flow_beats_everything():
    root = {"defaults": {"model": "sonnet"}, "flows": {"implement": {"model": "fable"}}}
    proj = {"defaults": {"model": "haiku"}, "flows": {"implement": {"model": "opus"}}}
    assert res.agent_config(_p(llm=proj, root=root), "implement").model == "opus"


def test_merge_is_per_key():
    root = {"flows": {"implement": {"model": "fable"}}}
    proj = {"flows": {"implement": {"max_turns": 200}}}
    c = res.agent_config(_p(llm=proj, root=root), "implement")
    assert (c.model, c.max_turns) == ("fable", 200)


def test_thinking_level_maps_to_tokens():
    root = {"flows": {"implement": {"thinking": "ultrathink"}}}
    assert res.agent_config(_p(root=root), "implement").thinking_tokens == 31999


def test_kimi_reviewer_ignores_claude_scoped_model_and_thinking():
    root = {
        "defaults": {"provider": "claude", "model": "opus"},
        "flows": {
            "pr_review": {"model": "fable", "thinking": "think-hard", "max_turns": 60}
        },
    }
    proj = {"flows": {"pr_review": {"provider": "kimi"}}}
    c = res.agent_config(_p(llm=proj, root=root), "pr_review")
    assert (c.provider, c.model, c.effort, c.thinking_tokens, c.max_turns) == (
        "kimi",
        "kimi-k3",
        "max",
        0,
        60,
    )


def test_claude_reviewer_inherits_root_pr_review():
    root = {
        "defaults": {"provider": "claude", "model": "opus"},
        "flows": {
            "pr_review": {"model": "fable", "thinking": "think-hard", "max_turns": 60}
        },
    }
    proj = {"flows": {"pr_review": {"provider": "claude"}}}
    c = res.agent_config(_p(llm=proj, root=root), "pr_review")
    assert (c.provider, c.model, c.thinking_tokens, c.max_turns) == (
        "claude",
        "fable",
        10000,
        60,
    )


def test_extra_args_are_provider_scoped():
    root = {
        "defaults": {"provider": "claude"},
        "flows": {"pr_review": {"extra_args": ["--claude-only"]}},
    }
    proj = {"flows": {"pr_review": {"provider": "kimi"}}}
    assert res.agent_config(_p(llm=proj, root=root), "pr_review").extra_args == ()


def test_pr_review_is_opt_in():
    assert res.agent_config(_p(), "pr_review").provider is None
    # A defaults provider never enables a reviewer.
    proj = {"defaults": {"provider": "codex"}}
    assert res.agent_config(_p(llm=proj), "pr_review").provider is None
    assert res.agent_config(_p(llm=proj), "ci_fix").provider == "codex"


def test_pr_review_enabled_by_root_flow():
    root = {"flows": {"pr_review": {"provider": "claude"}}}
    assert res.agent_config(_p(root=root), "pr_review").provider == "claude"


def test_pr_review_default_cap_is_24():
    cfg = _cfg(
        {"projects": [{"agents": {"flows": {"pr_review": {"runtime": "claude"}}}}]}
    )
    assert routing.flow_route(cfg, "pr_review")["full"]["max_turns"] == 24


def test_explicit_pr_review_cap_is_kept():
    cfg = _cfg(
        {
            "projects": [
                {
                    "agents": {
                        "flows": {"pr_review": {"runtime": "claude", "max_turns": 6}}
                    }
                }
            ]
        }
    )
    assert routing.flow_route(cfg, "pr_review")["full"]["max_turns"] == 6


def test_other_flow_defaults_unchanged_by_083():
    cfg = _cfg(
        {"projects": [{"agents": {"flows": {"pre_review": {"runtime": "codex"}}}}]}
    )
    assert routing.flow_route(cfg, "pre_review")["full"]["max_turns"] == 8
    assert DEFAULTS["*"]["max_turns"] == 30
    assert routing.flow_route(cfg, "implement")["full"]["max_turns"] == 140


def test_unknown_provider_disables_reviewer():
    proj = {"flows": {"pr_review": {"provider": "nope"}}}
    assert res.agent_config(_p(llm=proj), "pr_review").provider is None


def test_non_string_provider_disables_reviewer_without_raising():
    proj = {"flows": {"pr_review": {"provider": 7}}}
    assert res.agent_config(_p(llm=proj), "pr_review").provider is None


def test_agent_flow_rejects_review_only_provider():
    proj = {"flows": {"ci_fix": {"provider": "copilot"}}}
    assert res.agent_config(_p(llm=proj), "ci_fix").provider == "claude"


def test_deepseek_does_not_enable_a_pr_review_route():
    proj = {"flows": {"pr_review": {"provider": "claude", "backend": "deepseek"}}}
    assert res.agent_config(_p(llm=proj), "pr_review").provider is None


@pytest.mark.parametrize(
    ("layer", "ok"),
    [
        ({"provider": "claude", "model": "opus"}, True),
        ({"provider": "claude", "model": "sonnet"}, True),
        ({"provider": "claude", "model": "claude-fable"}, True),
        ({"provider": "codex", "model": "gpt-5.6-terra"}, True),
        ({"provider": "codex", "model": "sol"}, True),
        ({"provider": "claude", "model": "claude-opus-5-5"}, True),
        ({"provider": "claude", "model": "claude-sonnet-5"}, True),
        ({"provider": "claude", "model": "claude-fable-5-1"}, True),
        ({"provider": "claude", "model": "opus[1m]"}, True),
        ({"provider": "codex", "model": "gpt-6.1-sol"}, True),
        ({"provider": "codex", "model": "gpt-6.2-sol"}, True),
        ({"provider": "codex", "model": "gpt-6-terra"}, True),
        ({"provider": "claude", "model": "haiku"}, False),
        ({"provider": "claude", "model": "claude-haiku-4-5-20251001"}, False),
        ({"provider": "codex", "model": "gpt-6-astra"}, False),
        ({"provider": "claude", "model": "gpt-6.1-sol"}, False),
        ({"provider": "codex", "model": "gpt-4"}, False),
        ({"provider": "gemini", "model": "gemini-2.5-pro"}, False),
    ],
)
def test_purpose_config_implementation_routes(layer, ok):
    cfg = _p(llm={"flows": {"implement": layer}})
    resolved, reason = res.purpose_config(cfg, "implement")
    assert (resolved is not None) is ok
    assert bool(reason) is not ok


def test_purpose_defaults_activate_issue_authoring_on_the_strong_model():
    # Spec 042 F042-4 (was: inactive until configured); tests/
    # test_issue_authoring_route.py covers the route.
    cfg = _p(llm={"defaults": {"provider": "claude", "model": "opus"}})
    resolved, reason = res.purpose_config(cfg, "issue_authoring")
    assert reason == ""
    assert (resolved.provider, resolved.model, resolved.thinking_tokens) == (
        "claude",
        "fable",
        10000,
    )


# ── schema-v2 agents (test_agents_config.py) ─────────────────────────────────


def test_root_profile_routes_normal_flows():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "implementation": {
                        "runtime": "codex",
                        "model": "gpt-5.6-terra",
                        "effort": "high",
                    }
                },
                "defaults": {"profile": "implementation"},
            }
        }
    )
    resolved = res.agent_config(cfg, "implement")
    assert (resolved.provider, resolved.model, resolved.effort) == (
        "codex",
        "gpt-5.6-terra",
        "high",
    )


def test_deepseek_profile_survives_flow_cheap_and_fallback_resolution():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "native": {"runtime": "claude", "model": "sonnet"},
                    "deepseek": {"runtime": "claude", "backend": "deepseek"},
                    "deepseek-reasoner": {
                        "runtime": "claude",
                        "backend": "deepseek",
                        "model": "deepseek-reasoner",
                    },
                },
                "defaults": {"profile": "native"},
                "flows": {
                    "implement": {
                        "profile": "deepseek",
                        "fallback_profiles": ["deepseek-reasoner"],
                        "routing": {"cheap": {"profile": "deepseek-reasoner"}},
                    }
                },
            }
        }
    )
    resolved = res.agent_config(cfg, "implement")
    cheap = res.cheap_config(cfg, "implement")
    fallback = res.fallback_configs(cfg, "implement")
    assert (resolved.provider, resolved.backend, resolved.model) == (
        "claude",
        "deepseek",
        "deepseek-flash",
    )
    assert (cheap.provider, cheap.backend, cheap.model) == (
        "claude",
        "deepseek",
        "deepseek-reasoner",
    )
    assert [(r.backend, r.model) for r in fallback] == [
        ("deepseek", "deepseek-reasoner")
    ]


def test_native_profile_does_not_inherit_deepseek_route_or_model():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "deepseek": {
                        "runtime": "claude",
                        "backend": "deepseek",
                        "model": "deepseek-reasoner",
                    },
                    "native": {"runtime": "claude", "model": "sonnet"},
                },
                "defaults": {"profile": "deepseek"},
            },
            "projects": [{"agents": {"flows": {"implement": {"profile": "native"}}}}],
        }
    )
    resolved = res.agent_config(cfg, "implement")
    assert (resolved.provider, resolved.backend, resolved.model) == (
        "claude",
        "",
        "sonnet",
    )


def test_root_flow_profiles_route_agent_flows_and_pre_review():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "claude-sonnet": {"runtime": "claude", "model": "sonnet"},
                    "codex-sol": {
                        "runtime": "codex",
                        "model": "gpt-5.6-sol",
                        "effort": "high",
                    },
                    "codex-terra": {"runtime": "codex", "model": "gpt-5.6-terra"},
                    "gemini-review": {"runtime": "gemini", "model": "gemini-2.5-pro"},
                },
                "defaults": {"profile": "claude-sonnet"},
                "flows": {
                    "implement": {"profile": "codex-sol"},
                    "pre_review": {"profile": "codex-terra"},
                    "address_review": {"profile": "gemini-review"},
                },
            }
        }
    )
    implement = res.agent_config(cfg, "implement")
    assert (implement.provider, implement.model, implement.effort) == (
        "codex",
        "gpt-5.6-sol",
        "high",
    )
    assert res.agent_config(cfg, "address_review").provider == "gemini"
    pre_review, reason = res.pre_review_route(cfg)
    assert reason == ""
    assert (pre_review.provider, pre_review.model) == ("codex", "gpt-5.6-terra")
    assert res.purpose_config(cfg, "implement")[1] == ""


@pytest.mark.parametrize("effort", ["ultra", "extreme", 7, None])
def test_pre_review_effort_rejects_unknown_values(effort):
    raw = {
        "agents": {
            "flows": {
                "pre_review": {
                    "runtime": "claude",
                    "model": "sonnet",
                    "effort": effort,
                }
            }
        }
    }
    with pytest.raises(Rejected, match="low, medium, high, xhigh, max"):
        projectconfig.validate(raw, org_login="acme")


@pytest.mark.parametrize("root", [False, True])
def test_pre_review_null_effort_is_not_inherited_from_profile(root):
    agents = {
        "profiles": {"reviewer": {"runtime": "codex", "model": "sol", "effort": "low"}},
        "flows": {"pre_review": {"profile": "reviewer", "effort": None}},
    }
    if root:
        cfg, problems = projectconfig.parse({}, root_agents=agents)
    else:
        cfg, problems = projectconfig.parse({"agents": agents})
        with pytest.raises(Rejected, match="low, medium, high, xhigh, max"):
            projectconfig.validate({"agents": agents}, org_login="acme")
    assert any(
        "flows.pre_review effort None must be one of low, medium, high, xhigh, max"
        in problem
        for problem in problems
    )
    # Invalid stored values use the universal default, not the profile effort.
    assert res.pre_review_effort(cfg) == "high"


def test_pre_review_effort_defaults_high():
    cfg = _cfg(
        {
            "projects": [
                {
                    "agents": {
                        "flows": {
                            "pre_review": {
                                "runtime": "claude",
                                "model": "sonnet",
                            }
                        }
                    }
                }
            ]
        }
    )
    assert res.pre_review_effort(cfg) == "high"


def test_pre_review_profile_effort_stays_provider_scoped():
    cfg = _cfg(
        {
            "projects": [
                {
                    "agents": {
                        "profiles": {
                            "reviewer": {
                                "runtime": "codex",
                                "model": "sol",
                                "effort": "low",
                            }
                        },
                        "flows": {"pre_review": {"profile": "reviewer"}},
                    }
                }
            ]
        }
    )
    assert res.pre_review_effort(cfg) == "high"
    assert routing.flow_route(cfg, "pre_review")["full"]["effort"] == "high"


def test_implement_effort_still_dropped_for_claude():
    cfg, problems = projectconfig.parse(
        {
            "agents": {
                "defaults": {"runtime": "codex", "effort": "xhigh"},
                "flows": {
                    "implement": {
                        "runtime": "claude",
                        "model": "sonnet",
                    }
                },
            }
        }
    )
    assert problems == []
    assert routing.flow_route(cfg, "implement")["full"]["effort"] is None


def test_project_flow_profile_beats_root_flow_profile():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "root-codex": {
                        "runtime": "codex",
                        "model": "gpt-5.6-sol",
                        "effort": "high",
                    },
                    "project-claude": {"runtime": "claude", "model": "fable"},
                },
                "flows": {"implement": {"profile": "root-codex"}},
            },
            "projects": [
                {"agents": {"flows": {"implement": {"profile": "project-claude"}}}}
            ],
        }
    )
    resolved = res.agent_config(cfg, "implement")
    assert (resolved.provider, resolved.model, resolved.effort) == (
        "claude",
        "fable",
        None,
    )


def test_project_flow_tuning_keeps_project_default_route():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "claude": {"runtime": "claude", "model": "sonnet"},
                    "codex": {
                        "runtime": "codex",
                        "model": "gpt-5.6-sol",
                        "effort": "high",
                    },
                },
                "flows": {"implement": {"profile": "codex"}},
            },
            "projects": [
                {
                    "agents": {
                        "defaults": {"profile": "claude"},
                        "flows": {"implement": {"budget": {"turns": 55}}},
                    }
                }
            ],
        }
    )
    resolved = res.agent_config(cfg, "implement")
    assert (resolved.provider, resolved.model, resolved.max_turns) == (
        "claude",
        "sonnet",
        55,
    )


def test_invalid_implement_profile_is_reported():
    _, problems = _load(
        {
            "agents": {
                "profiles": {
                    "default": {"runtime": "claude", "model": "sonnet"},
                    "bad": {"runtime": "gemini", "model": "gemini-2.5-pro"},
                },
                "defaults": {"profile": "default"},
                "flows": {"implement": {"profile": "bad"}},
            }
        }
    )
    assert any("implement route invalid" in p for p in problems)
    assert any("implementation requires" in p for p in problems)


def test_invalid_root_implement_provider_does_not_fall_through():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "lower-codex": {"runtime": "codex", "model": "gpt-5.6-sol"},
                    "bad": {"runtime": "copilot", "model": "gpt-5.6-sol"},
                },
                "defaults": {"profile": "lower-codex"},
                "flows": {"implement": {"profile": "bad"}},
            }
        }
    )
    assert res.agent_config(cfg, "implement").provider == "claude"


def test_root_retro_profile_selects_codex():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "claude": {"runtime": "claude", "model": "sonnet"},
                    "codex": {"runtime": "codex", "model": "gpt-5.6-sol"},
                },
                "defaults": {"profile": "claude"},
                "flows": {"retro": {"profile": "codex", "budget": {"turns": 7}}},
            }
        }
    )
    resolved = res.agent_config(cfg, "retro")
    assert (resolved.provider, resolved.model, resolved.max_turns) == (
        "codex",
        "gpt-5.6-sol",
        7,
    )


def test_retro_route_preserves_the_selected_runtime():
    cfg = _cfg(
        {
            "projects": [
                {
                    "agents": {
                        "defaults": {"runtime": "codex", "model": "gpt-5.6-sol"},
                        "flows": {"retro": {"max_turns": 9}},
                    }
                }
            ]
        }
    )
    assert res.agent_config(cfg, "retro").provider == "codex"
    route = routing.flow_route(cfg, "retro")
    assert route["full"]["provider"] == "codex"
    assert route["full"]["model"] == "gpt-5.6-sol" and route["full"]["max_turns"] == 9
    assert route["fallbacks"] == [] and route["cheap"] is None


def test_project_flow_can_select_root_profile_and_budget():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {"review": {"runtime": "gemini", "model": "gemini-2.5-pro"}}
            },
            "projects": [
                {
                    "agents": {
                        "flows": {
                            "pr_review": {"profile": "review", "budget": {"turns": 12}}
                        }
                    }
                }
            ],
        }
    )
    resolved = res.agent_config(cfg, "pr_review")
    assert (resolved.provider, resolved.model, resolved.max_turns) == (
        "gemini",
        "gemini-2.5-pro",
        12,
    )


def test_project_profile_overrides_same_named_root_profile():
    cfg, problems = _load(
        {
            "agents": {"profiles": {"work": {"runtime": "claude", "model": "opus"}}},
            "projects": [
                {
                    "agents": {
                        "profiles": {"work": {"runtime": "kimi", "model": "kimi-k3"}},
                        "defaults": {"profile": "work"},
                    }
                }
            ],
        }
    )
    assert res.agent_config(cfg, "implement").provider == "kimi"
    # Resolution is the core's; storing it is refused (no runner runs kimi, D34).
    assert any("not supported by Autop runners" in p for p in problems)


def test_unknown_profile_is_a_problem_and_falls_back():
    cfg, problems = _load({"agents": {"defaults": {"profile": "missing"}}})
    assert res.agent_config(cfg, "implement").provider == "claude"
    assert any("unknown profile 'missing'" in p for p in problems)


def test_fallback_profiles_inherit_replace_and_disable():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "primary": {"runtime": "claude", "model": "opus"},
                    "root-fallback": {"runtime": "codex", "model": "gpt-5.6-sol"},
                    "project-fallback": {
                        "runtime": "gemini",
                        "model": "gemini-2.5-pro",
                    },
                },
                "defaults": {
                    "profile": "primary",
                    "fallback_profiles": ["root-fallback"],
                },
            },
            "projects": [
                {
                    "agents": {
                        "flows": {
                            "ci_fix": {"fallback_profiles": ["project-fallback"]},
                            "address_review": {"fallback_profiles": []},
                        }
                    }
                }
            ],
        }
    )
    assert [c.profile for c in res.fallback_configs(cfg, "conflict_fix")] == [
        "root-fallback"
    ]
    assert [c.profile for c in res.fallback_configs(cfg, "implement")] == [
        "root-fallback"
    ]
    assert [c.provider for c in res.fallback_configs(cfg, "ci_fix")] == ["gemini"]
    assert res.fallback_configs(cfg, "address_review") == []


def test_fallback_profile_isolated_from_primary_tuning():
    cfg = _cfg(
        {
            "agents": {
                "profiles": {
                    "primary": {
                        "runtime": "claude",
                        "model": "opus",
                        "thinking": "think-hard",
                    },
                    "backup": {
                        "runtime": "codex",
                        "model": "gpt-5.6-terra",
                        "effort": "high",
                    },
                },
                "defaults": {"profile": "primary", "fallback_profiles": ["backup"]},
            }
        }
    )
    fallback = res.fallback_configs(cfg, "ci_fix")[0]
    assert (
        fallback.provider,
        fallback.model,
        fallback.effort,
        fallback.thinking_tokens,
    ) == ("codex", "gpt-5.6-terra", "high", 0)


def test_invalid_fallback_chain_is_reported():
    _, problems = _load(
        {
            "agents": {
                "profiles": {"primary": {"runtime": "claude", "model": "opus"}},
                "defaults": {
                    "profile": "primary",
                    "fallback_profiles": ["primary", "missing"],
                },
            }
        }
    )
    assert any("duplicates primary profile" in p for p in problems)
    assert any("unknown fallback profile 'missing'" in p for p in problems)


def test_fallback_profile_budget_turns_alias():
    cfg = ProjectConfig(
        profiles={"backup": {"provider": "codex", "budget": {"turns": 17}}},
        fallbacks={"defaults": ["backup"], "flows": {}},
    )
    assert res.fallback_configs(cfg, "ci_fix")[0].max_turns == 17
    bad = ProjectConfig(
        profiles={"backup": {"provider": "codex", "budget": {"turns": True}}},
        fallbacks={"defaults": ["backup"], "flows": {}},
    )
    assert (
        res.fallback_configs(bad, "ci_fix")[0].max_turns
        == DEFAULTS["ci_fix"]["max_turns"]
    )


# ── cheap tier (test_adaptive_routing.py, config half) ───────────────────────


def _routing(root_routing=None, project_routing=None):
    agents = {"flows": {"ci_fix": {"routing": root_routing}}} if root_routing else {}
    project = (
        [{"agents": {"flows": {"ci_fix": {"routing": project_routing}}}}]
        if project_routing
        else []
    )
    return _cfg({"agents": agents or None, "projects": project})


def test_cheap_config_is_opt_in_and_project_override_wins():
    assert res.cheap_config(_cfg({}), "ci_fix") is None
    root = _routing({"cheap": {"model": "haiku"}})
    assert res.cheap_config(root, "ci_fix").model == "haiku"
    both = _routing({"cheap": {"model": "haiku"}}, {"cheap": {"model": "sonnet"}})
    assert res.cheap_config(both, "ci_fix").model == "sonnet"


def test_disabled_or_unavailable_cheap_provider_uses_standard():
    off = _routing(None, {"enabled": False, "cheap": {"model": "haiku"}})
    assert res.cheap_config(off, "ci_fix") is None
    unknown = _routing(None, {"cheap": {"runtime": "copilot"}})
    assert res.cheap_config(unknown, "ci_fix") is None


def test_project_disable_prevents_root_routing_fallback():
    cfg = _routing({"cheap": {"model": "haiku"}}, {"enabled": False})
    assert res.cheap_config(cfg, "ci_fix") is None


def test_cheap_tier_on_another_runtime_takes_that_runtimes_defaults():
    cfg = _routing(None, {"cheap": {"runtime": "codex"}})
    cheap = res.cheap_config(cfg, "ci_fix")
    assert (cheap.provider, cheap.model, cheap.thinking_tokens) == ("codex", None, 0)


# ── pre_review (test_pre_review_config.py) ───────────────────────────────────


def test_absent_pre_review_flow_is_disabled():
    assert res.pre_review_route(_cfg({})) == (None, "")


def test_pre_review_on_a_different_profile_resolves():
    cfg = _cfg(
        {"projects": [{"agents": {"flows": {"pre_review": {"runtime": "codex"}}}}]}
    )
    route, reason = res.pre_review_route(cfg)
    assert reason == "" and route.provider == "codex" and route.max_turns == 8


def test_zero_pre_review_budget_is_a_problem_and_uses_default():
    cfg, problems = _load(
        {
            "projects": [
                {
                    "agents": {
                        "flows": {
                            "pre_review": {"runtime": "codex", "budget": {"turns": 0}}
                        }
                    }
                }
            ]
        }
    )
    assert res.pre_review_route(cfg)[0].max_turns == 8
    assert any("budget.turns 0 must be a positive integer" in p for p in problems)


@pytest.mark.parametrize("model", ["opus", "OPUS"])
def test_pre_review_same_as_implement_is_disabled(model):
    cfg, problems = _load(
        {
            "projects": [
                {
                    "agents": {
                        "flows": {"pre_review": {"runtime": "claude", "model": model}}
                    }
                }
            ]
        }
    )
    route, reason = res.pre_review_route(cfg)
    assert route is None and "same runtime and model as implement" in reason
    assert any("pre_review route invalid" in p for p in problems)


def test_pre_review_same_model_alias_counts_as_same():
    cfg = _cfg(
        {
            "projects": [
                {
                    "agents": {
                        "flows": {
                            "implement": {"runtime": "codex", "model": "gpt-5.6-sol"},
                            "pre_review": {"runtime": "codex", "model": "sol"},
                        }
                    }
                }
            ]
        }
    )
    assert res.pre_review_route(cfg)[0] is None


# ── the other policies ───────────────────────────────────────────────────────


def _automerge(**block):
    problems: list[str] = []
    return policy.automerge_config("p", block, problems), problems


def test_missing_restricted_paths_uses_defaults_silently():
    config, problems = _automerge(target=[])
    assert config["restricted_paths"] == policy.DEFAULT_RESTRICTED_PATHS
    assert problems == []


def test_malformed_restricted_paths_use_defaults():
    config, problems = _automerge(restricted_paths="oops")
    assert config["restricted_paths"] == policy.DEFAULT_RESTRICTED_PATHS
    assert any("restricted_paths must be a list" in p for p in problems)


@pytest.mark.parametrize(
    ("field", "value"),
    [("bot_reviewer_approve_needed", 0), ("human_reviewer_approve_needed", "false")],
)
def test_target_rule_rejects_non_boolean_approval_fields(field, value):
    config, _ = _automerge(
        target=[{"base": "main", "human_reviewer": "example-user", field: value}]
    )
    assert config["target"] == []


def test_arming_rule_is_normalised_and_drops_approval_fields():
    config, problems = _automerge(
        target=[
            {
                "base": "main",
                "arm_github_automerge": True,
                "human_reviewer_approve_needed": True,
                "human_reviewer": "example-user",
            }
        ]
    )
    assert config["target"] == [{"base": "main", "arm_github_automerge": True}]
    assert any("ignores approval fields on arming rule" in p for p in problems)
    assert (
        _automerge(target=[{"base": "main", "arm_github_automerge": "yes"}])[0][
            "target"
        ]
        == []
    )


def test_receiver_rule_defaults():
    config, _ = _automerge(target=[{"base": "main"}])
    assert config["target"] == [
        {
            "base": "main",
            "arm_github_automerge": False,
            "bot_reviewer_approve_needed": True,
            "human_reviewer_approve_needed": False,
        }
    ]


@pytest.mark.parametrize("reviewer", [True, "", "   "])
def test_malformed_human_reviewer_is_rejected(reviewer):
    config, _ = _automerge(target=[{"base": "main", "human_reviewer": reviewer}])
    assert config["target"] == []
    finalize, _ = _automerge(
        epic_finalize={"base": "main", "head": "epic/*", "human_reviewer": reviewer}
    )
    assert finalize["epic_finalize"] is None


def test_a_human_gate_needs_a_named_human():
    config, problems = _automerge(
        target=[{"base": "main", "human_reviewer_approve_needed": True}]
    )
    assert config["target"] == [] and any(
        "human_reviewer required" in p for p in problems
    )


def test_boolean_automerge_is_retired():
    config, problems = policy.automerge_config("p", True, []), []
    assert config["target"] == []
    policy.automerge_config("p", True, problems)
    assert any("retired" in p for p in problems)


def test_question_mentions_fall_back_to_reviewers_and_empty_opts_out():
    mentions = {"o/a": ["@alice", "org/team"], "o/b": [], "o/c": ["bad mention!"]}
    reviewers = {"o/c": ["carol"], "o/d": ["dave"]}
    assert policy.question_mentions(mentions, reviewers, "o/a") == (
        "@alice",
        "@org/team",
    )
    assert policy.question_mentions(mentions, reviewers, "o/b") == ()
    assert policy.question_mentions(mentions, reviewers, "o/c") == ("@carol",)
    assert policy.question_mentions(mentions, reviewers, "o/d") == ("@dave",)


def test_scheduler_defaults_off_and_parses():
    assert _cfg({"projects": [{}]}).poll_minutes == 0
    cfg = _cfg({"projects": [{"scheduler": {"poll_minutes": 15, "max_agents": 2}}]})
    assert (cfg.poll_minutes, cfg.max_agents) == (15, 2)


def test_limits_default_and_validate():
    defaults = {
        "fix_attempts": 2,
        "pre_review_rounds": 6,
        "epic_finding_rounds": 10,
        "pre_review_attempts": 2,
        "review_attempts": 2,
        "reviewer_rounds": 2,
    }
    cfg, problems = projectconfig.parse({})
    assert cfg.limits == defaults and problems == []

    invalid = [
        (
            {"fix_attempts": 0},
            "project limits.fix_attempts must be an integer 1-50; using 2",
        ),
        (
            {"pre_review_rounds": True},
            "project limits.pre_review_rounds must be an integer 1-50; using 6",
        ),
        (
            {"epic_finding_rounds": "ten"},
            "project limits.epic_finding_rounds must be an integer 1-50; using 10",
        ),
        (
            {"epic_finding_rounds": 51},
            "project limits.epic_finding_rounds must be an integer 1-50; using 10",
        ),
        ({"retries": 4}, "project limits keys 'retries' unknown; ignored"),
        ("3", "project limits must be an object; ignored"),
        (None, "project limits must be an object; ignored"),
        (
            {"pre_review_rounds": None},
            "project limits.pre_review_rounds must be an integer 1-50; using 6",
        ),
    ]
    for raw, problem in invalid:
        cfg, problems = projectconfig.parse({"limits": raw})
        assert cfg.limits == defaults
        assert problems == [problem]

    cfg, problems = projectconfig.parse(
        {
            "limits": {
                "fix_attempts": 1,
                "epic_finding_rounds": 50,
            }
        }
    )
    assert cfg.limits == {
        "fix_attempts": 1,
        "pre_review_rounds": 6,
        "epic_finding_rounds": 50,
        "pre_review_attempts": 2,
        "review_attempts": 2,
        "reviewer_rounds": 2,
    }
    assert problems == []
    for raw in (None, {}, {"limits": {"pre_review_rounds": 1}}):
        effective = projectconfig.limits_of(raw)
        assert set(effective) == set(defaults)
    assert projectconfig.limits_of(None) == defaults
    assert projectconfig.limits_of({}) == defaults
    assert projectconfig.limits_of({"limits": {"pre_review_rounds": 1}}) == defaults | {
        "pre_review_rounds": 1
    }


def test_attempt_limits_default_and_validate():
    keys = ("pre_review_attempts", "review_attempts", "reviewer_rounds")
    cfg, problems = projectconfig.parse({})
    assert problems == []
    assert {key: cfg.limits[key] for key in keys} == dict.fromkeys(keys, 2)

    for key in keys:
        for value in (0, True, "three", 51, None):
            cfg, problems = projectconfig.parse({"limits": {key: value}})
            assert cfg.limits[key] == 2
            assert problems == [
                f"project limits.{key} must be an integer 1-50; using 2"
            ]
        for value in (1, 50):
            cfg, problems = projectconfig.parse({"limits": {key: value}})
            assert cfg.limits[key] == value
            assert problems == []


def test_review_feedback_defaults_and_validates():
    defaults = {"humans": "write", "bots": {}, "max_rounds_per_head": 2}
    for raw in ({}, {"review": {"skip_files": []}}):
        cfg, problems = projectconfig.parse(raw, org_login="acme")
        assert cfg.review_feedback == defaults and problems == []

    invalid = [
        ("any", "review.feedback must be an object", defaults),
        ({"humans": "all"}, "review.feedback.humans", defaults),
        ({"humans": 1}, "review.feedback.humans", defaults),
        ({"bots": ["x[bot]"]}, "review.feedback.bots must", defaults),
        ({"bots": {"*": "x[bot]"}}, "review.feedback.bots['*']", defaults),
        ({"bots": {"*": ["copilot"]}}, "review.feedback.bots['*']", defaults),
        ({"bots": {"*": ["*"]}}, "review.feedback.bots['*']", defaults),
        (
            {"bots": {"other/app": ["x[bot]"]}},
            "outside the project's organisation",
            defaults,
        ),
        ({"max_rounds_per_head": 0}, "must be an integer 1-10", defaults),
        ({"max_rounds_per_head": 11}, "must be an integer 1-10", defaults),
        ({"max_rounds_per_head": True}, "must be an integer 1-10", defaults),
        ({"reply_threads": True}, "keys 'reply_threads' unknown", defaults),
    ]
    for feedback, problem, expected in invalid:
        cfg, problems = projectconfig.parse(
            {
                "review": {
                    "feedback": feedback
                    if not isinstance(feedback, dict)
                    else {"humans": "any", **feedback}
                }
            },
            org_login="acme",
        )
        assert any(problem in item for item in problems)
        if isinstance(feedback, dict) and "humans" not in feedback:
            expected = expected | {"humans": "any"}
        assert cfg.review_feedback == expected

    feedback = {
        "bots": {
            "*": [
                "Copilot-Pull-Request-Reviewer[bot]",
                "copilot-pull-request-reviewer[bot]",
            ],
            "acme/app": ["coderabbitai[bot]"],
        }
    }
    cfg, problems = projectconfig.parse(
        {"review": {"feedback": feedback}}, org_login="acme"
    )
    assert problems == []
    assert cfg.review_feedback["bots"]["*"] == feedback["bots"]["*"]
    assert cfg.feedback_bots_for("ACME/App") == {
        "copilot-pull-request-reviewer[bot]",
        "coderabbitai[bot]",
    }
    assert cfg.feedback_bots_for("acme/other") == {"copilot-pull-request-reviewer[bot]"}
    for rounds in (1, 10):
        cfg, problems = projectconfig.parse(
            {"review": {"feedback": {"max_rounds_per_head": rounds}}}
        )
        assert cfg.feedback_max_rounds == rounds and problems == []


@pytest.mark.parametrize("value", [0, -1, True, "7200"])
def test_invalid_implement_timeout_falls_back_to_default(value):
    cfg, problems = _load({"projects": [{"implement_timeout_seconds": value}]})
    assert cfg.implement_timeout() == policy.JOB_TIMEOUT_SECONDS
    assert any("implement_timeout_seconds" in p for p in problems)
    ok = _cfg({"projects": [{"implement_timeout_seconds": 7200}]})
    assert ok.implement_timeout() == 7200


# ── validation on write (D43) ────────────────────────────────────────────────


def test_validate_accepts_a_clean_config():
    raw = {
        "agents": {
            "profiles": {
                "main": {"runtime": "claude", "model": "opus"},
                "backup": {"runtime": "codex", "model": "gpt-5.6-sol"},
            },
            "defaults": {"profile": "main", "fallback_profiles": ["backup"]},
            "flows": {
                "pr_review": {"runtime": "claude", "budget": {"turns": 12}},
                "pre_review": {"runtime": "codex", "model": "gpt-5.6-terra"},
            },
        },
        "automerge": {"target": [{"base": "main"}]},
        "review": {"skip_files": ["openapi.json"]},
        "review_ci": {"acme/app": True},
        "scheduler": {"poll_minutes": 15, "max_agents": 2},
        "question_mentions": {"acme/app": ["@alice"]},
        "obligatory_reviewers": {"acme/app": ["bob"]},
        "prompt_appends": {"implement": "Use uv."},
        "implement_timeout_seconds": 7200,
        "branches": {"acme/app": {"dev": "main", "prod": "production"}},
        "_comment": "notes are ignored",
    }
    assert projectconfig.validate(raw, org_login="acme") is raw


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"llm": {}}, "not project settings"),
        ({"agents": {"flows": {"implement": {"runtime": "gemini"}}}}, "implement"),
        ({"agents": {"defaults": {"backend": "deepseek"}}}, "Autop runners"),
        ({"agents": {"flows": {"pr_review": {"model": "x"}}}}, "PR review stays OFF"),
        ({"agents": {"flows": {"retro": {"runtime": "gemini"}}}}, "retro"),
        ({"agents": {"flows": {"bogus": {}}}}, "not a known flow"),
        ({"branches": {"acme/app": {"dev": "x", "prod": "x"}}}, "dev==prod"),
        ({"review_ci": {"elsewhere/app": True}}, "outside"),
        ({"prompt_appends": {"implement": 3}}, "must be a string"),
        ({"automerge": True}, "retired"),
        ({"api_key": "x"}, "credentials"),
    ],
)
def test_validate_refuses_every_problem(raw, message):
    with pytest.raises(Rejected, match=message):
        projectconfig.validate(raw, org_login="acme")


def test_read_repos_accepts_a_project_bound_map():
    raw = {"read_repos": {"acme/app": ["acme/api"]}}
    assert (
        projectconfig.validate(
            raw, org_login="acme", repos={"acme/app", "acme/api", "acme/control"}
        )
        is raw
    )
    config, problems = projectconfig.parse(raw, org_login="acme")
    assert problems == []
    assert config.read_repos_for("acme/app") == ["acme/api"]
    assert config.read_repos_for("acme/control") == []


@pytest.mark.parametrize(
    ("read_repos", "repos", "message"),
    [
        ({"other/app": ["acme/api"]}, {"acme/app", "acme/api"}, "outside"),
        ({"acme/app": ["other/api"]}, {"acme/app", "acme/api"}, "outside"),
        ({"acme/missing": ["acme/api"]}, {"acme/app", "acme/api"}, "acme/missing"),
        ({"acme/app": ["acme/missing"]}, {"acme/app", "acme/api"}, "acme/missing"),
        ({"acme/app": ["acme/app"]}, {"acme/app"}, "must not name itself"),
        (
            {"acme/app": ["acme/api", "ACME/API"]},
            {"acme/app", "acme/api"},
            "duplicate repository",
        ),
        (
            {"acme/app": [f"acme/r{i}" for i in range(6)]},
            {"acme/app", *(f"acme/r{i}" for i in range(6))},
            "more than 5 repositories",
        ),
        ({"acme/app": "acme/api"}, {"acme/app", "acme/api"}, "must be a list"),
    ],
)
def test_read_repos_refuses_invalid_or_unbound_entries(read_repos, repos, message):
    with pytest.raises(Rejected, match=message):
        projectconfig.validate(
            {"read_repos": read_repos}, org_login="acme", repos=repos
        )


# ── the audit configuration (spec 035 US1) ───────────────────────────────────


@pytest.mark.parametrize(
    ("audit", "message"),
    [
        ({"floor": "S5"}, "audit.floor must be one of S1, S2, S3, S4"),
        ({"floor": "s1"}, "audit.floor must be one of S1, S2, S3, S4"),
        ({"floor": 2}, "audit.floor must be one of S1, S2, S3, S4"),
        ({"floor": None}, "audit.floor must be one of S1, S2, S3, S4"),
        ({"level": "S1"}, "audit keys 'level' unknown"),
        ("S1", "audit must be an object"),
    ],
)
def test_audit_floor_defaults_and_rejects_bad_values(audit, message):
    for absent in ({}, {"audit": None}, {"audit": {}}):
        cfg, problems = projectconfig.parse(absent)
        assert not problems
        assert cfg.audit_floor() == "S2"
    for level in ("S1", "S2", "S3", "S4"):
        raw = {"audit": {"floor": level}}
        assert projectconfig.validate(raw, org_login="acme") is raw
        assert projectconfig.parse(raw)[0].audit_floor() == level
    with pytest.raises(Rejected, match=re.escape(message)):
        projectconfig.validate({"audit": audit}, org_login="acme")
    cfg, problems = projectconfig.parse({"audit": audit})
    assert problems and cfg.audit_floor() == "S2"


def test_audit_prompt_append_must_be_a_string():
    raw = {"prompt_appends": {"audit": "Weigh the payment paths first."}}
    assert projectconfig.validate(raw, org_login="acme") is raw
    cfg, _ = projectconfig.parse(raw)
    assert cfg.prompt_append("audit") == "Weigh the payment paths first."
    assert projectconfig.parse({})[0].prompt_append("audit") == ""
    for bad in (3, ["x"], {"text": "x"}):
        with pytest.raises(Rejected, match=re.escape("prompt_appends['audit']")):
            projectconfig.validate({"prompt_appends": {"audit": bad}}, org_login="acme")


@pytest.mark.parametrize(
    ("layer", "message"),
    [
        ({"runtime": "kimi"}, "audit requires claude or codex"),
        ({"runtime": "copilot"}, "audit requires claude or codex"),
        ({"runtime": "gemini"}, "audit requires claude or codex"),
        ({"runtime": "nope"}, "runtime 'nope' unknown"),
        ({"runtime": "claude", "backend": "deepseek"}, "not supported by Autop"),
    ],
)
def test_audit_runtime_outside_runners_is_refused_at_save(layer, message):
    raw = {"agents": {"flows": {"audit": layer}}}
    with pytest.raises(Rejected, match=r"agents\.flows\.audit .*" + message):
        projectconfig.validate(raw, org_login="acme")
    chain = {
        "agents": {
            "profiles": {"gem": {"runtime": "gemini"}},
            "flows": {"audit": {"fallback_profiles": ["gem"]}},
        }
    }
    with pytest.raises(Rejected, match="audit fallback 'gem' route invalid"):
        projectconfig.validate(chain, org_login="acme")
    # A config naming no audit setting stays as valid as before the flow
    # existed; its audit route is refused when built instead.
    for before in (
        {
            "agents": {
                "defaults": {"runtime": "gemini"},
                "flows": {"retro": {"runtime": "claude"}},
            }
        },
        {
            "agents": {
                "profiles": {"gem": {"runtime": "gemini"}},
                "defaults": {"fallback_profiles": ["gem"]},
                "flows": {"implement": {"fallback_profiles": []}},
            }
        },
    ):
        assert projectconfig.validate(before, org_login="acme") is before
    # Every existing flow overrides an unrunnable defaults-level chain: the
    # audit inheriting it fails only once an audit setting names the audit.
    flows = [f for f in res.DISPATCHED_FLOWS if f != "audit"]
    overridden = {
        "agents": {
            "profiles": {"k": {"runtime": "kimi"}},
            "defaults": {"fallback_profiles": ["k"]},
            "flows": {f: {"fallback_profiles": []} for f in flows},
        }
    }
    assert projectconfig.validate(overridden, org_login="acme") is overridden
    overridden["agents"]["flows"]["audit"] = {"max_turns": 80}
    with pytest.raises(Rejected, match="audit fallback 'k' uses 'kimi'"):
        projectconfig.validate(overridden, org_login="acme")
    tuned = {
        "agents": {
            "defaults": {"runtime": "gemini"},
            "flows": {"retro": {"runtime": "claude"}, "audit": {"max_turns": 80}},
        }
    }
    with pytest.raises(Rejected, match="audit requires a claude or codex runtime"):
        projectconfig.validate(tuned, org_login="acme")
    unsandboxed = {
        "agents": {"flows": {"audit": {"runtime": "codex", "extra_args": ["--x"]}}}
    }
    with pytest.raises(Rejected, match="codex audit extra_args"):
        projectconfig.validate(unsandboxed, org_login="acme")
    cheap = {"agents": {"flows": {"audit": {"routing": {"cheap": {"model": "x"}}}}}}
    with pytest.raises(Rejected, match=r"audit\.routing\.cheap ignored"):
        projectconfig.validate(cheap, org_login="acme")
    for runtime in ("claude", "codex"):
        ok = {"agents": {"flows": {"audit": {"runtime": runtime}}}}
        assert projectconfig.validate(ok, org_login="acme") is ok


@pytest.mark.parametrize(
    ("profile", "message"),
    [
        ({"runtime": "gemini"}, "audit requires a claude or codex runtime"),
        ({"runtime": "kimi"}, "audit requires a claude or codex runtime"),
        ({"runtime": "copilot"}, "audit requires claude or codex"),
        ({"runtime": "claude", "backend": "deepseek"}, "not supported by Autop"),
        ({"runtime": "codex", "extra_args": ["--x"]}, "codex audit extra_args"),
    ],
)
def test_audit_named_profile_outside_runners_is_refused_at_save(profile, message):
    # A primary audit route selected through a named profile is checked at
    # save exactly as an inline one (FR-003), not first when the route is built.
    raw = {
        "agents": {
            "profiles": {"p": profile},
            "flows": {"audit": {"profile": "p"}},
        }
    }
    with pytest.raises(Rejected, match=r"agents\.flows\.audit.*" + re.escape(message)):
        projectconfig.validate(raw, org_login="acme")
    for runtime in ("claude", "codex"):
        ok = {
            "agents": {
                "profiles": {"p": {"runtime": runtime}},
                "flows": {"audit": {"profile": "p"}},
            }
        }
        assert projectconfig.validate(ok, org_login="acme") is ok


# ── wire routes (atc.routing) ────────────────────────────────────────────────


def test_astra_retro_profile_validates_and_resolves_without_fallbacks():
    raw = {
        "agents": {
            "profiles": {
                "codex-astra-high": {
                    "runtime": "codex",
                    "model": "gpt-6-astra",
                    "effort": "high",
                }
            },
            "flows": {"retro": {"profile": "codex-astra-high", "budget": {"turns": 8}}},
        }
    }
    projectconfig.validate(raw, org_login="acme")
    cfg, problems = projectconfig.parse(raw)
    assert not problems
    route = routing.flow_route(cfg, "retro")
    assert route["full"]["provider"] == "codex"
    assert route["full"]["model"] == "gpt-6-astra"
    assert route["full"]["effort"] == "high"
    assert route["full"]["max_turns"] == 8
    assert route["cheap"] is None and route["fallbacks"] == []


def test_codex_retro_rejects_arguments_that_could_override_isolation():
    raw = {
        "agents": {
            "flows": {
                "retro": {
                    "runtime": "codex",
                    "extra_args": ["--dangerously-bypass-approvals-and-sandbox"],
                }
            }
        }
    }
    with pytest.raises(Rejected, match="extra_args"):
        projectconfig.validate(raw, org_login="acme")


def test_flow_route_wire_shape_and_gates():
    cfg = _cfg(
        {
            "projects": [
                {
                    "agents": {
                        "profiles": {"backup": {"runtime": "codex", "model": "sol"}},
                        "defaults": {"fallback_profiles": ["backup"]},
                        "flows": {"ci_fix": {"routing": {"cheap": {"model": "haiku"}}}},
                    },
                    "implement_timeout_seconds": 900,
                }
            ]
        }
    )
    route = routing.flow_route(cfg, "implement")
    assert route["flow"] == "implement" and route["timeout_seconds"] == 900
    assert route["full"]["provider"] == "claude" and route["open_circuits"] == []
    assert [f["profile"] for f in route["fallbacks"]] == ["backup"]
    ci = routing.flow_route(cfg, "ci_fix")
    assert ci["cheap"]["model"] == "haiku" and ci["timeout_seconds"] is None
    with pytest.raises(Rejected, match="PR review is not configured"):
        routing.flow_route(cfg, "pr_review")
    with pytest.raises(Rejected, match="pre-review disabled"):
        routing.flow_route(cfg, "pre_review")
    bad = ProjectConfig(llm={"flows": {"implement": {"provider": "gemini"}}})
    with pytest.raises(Rejected, match="invalid implement route"):
        routing.flow_route(bad, "implement")


def test_open_circuits_are_set_on_every_route_of_the_packet():
    packet = {
        "route": {"full": {}, "open_circuits": []},
        "fix_route": {"full": {}},
        "pre_review": {"route": {"full": {}}},
    }
    out = routing.with_open_circuits(packet, ["codex", "claude"], ["codex", "claude"])
    assert out["route"]["open_circuits"] == ["claude", "codex"]
    assert out["fix_route"]["open_circuits"] == ["claude", "codex"]
    assert out["pre_review"]["route"]["runner_runtimes"] == ["claude", "codex"]
    assert out["route"]["runner_runtimes"] == ["claude", "codex"]
    assert packet["route"]["open_circuits"] == []  # the stored packet is untouched


# ── review.approval_gate (control spec 018) ──────────────────────────────────


def _gate(gate, **review):
    raw = {"review": {**review, "approval_gate": gate}}
    return projectconfig.parse(raw, org_login="autop-dev")


@pytest.mark.parametrize("gate", ["should", " Should "])
def test_review_approval_gate_string_form_applies_to_every_repository(gate):
    config, problems = _gate(gate)
    assert problems == []
    for repo in ("autop-dev/atc", "autop-dev/web", "other-org/x"):
        assert config.approval_gate_for(repo) == "should"
    for raw in ({}, {"review": {"skip_files": ["*.lock"]}}):
        default, problems = projectconfig.parse(raw, org_login="autop-dev")
        assert problems == [] and default.review_approval_gate == "blocking"
        assert default.approval_gate_for("autop-dev/atc") == "blocking"
    explicit, problems = _gate("blocking")
    assert problems == [] and explicit.approval_gate_for("autop-dev/atc") == "blocking"


def test_review_approval_gate_object_form_precedence():
    config, problems = _gate(
        {
            "*": "blocking",
            "autop-dev/*": "should",
            "autop-dev/atc": "NIT",
            "landing": "should",
        }
    )
    assert problems == []
    resolved = {
        repo: config.approval_gate_for(repo)
        for repo in ("autop-dev/atc", "autop-dev/landing", "autop-dev/web")
    }
    # An exact key beats a glob key; a bare name matches within the org.
    assert resolved == {
        "autop-dev/atc": "nit",
        "autop-dev/landing": "should",
        "autop-dev/web": "should",
    }
    assert config.approval_gate_for("other-org/x") == "blocking"  # the `*` entry
    no_star, problems = _gate({"autop-dev/atc": "nit"})
    assert problems == [] and no_star.approval_gate_for("autop-dev/web") == "blocking"
    # Two matching keys of the same kind: the first in object order wins.
    globs, _ = _gate({"autop-dev/*": "nit", "*/web": "should", "*": "should"})
    assert globs.approval_gate_for("autop-dev/web") == "nit"
    exact, _ = _gate({"web": "should", "autop-dev/web": "nit"})
    assert exact.approval_gate_for("autop-dev/web") == "should"


def test_review_approval_gate_bare_key_matches_only_the_project_organisation():
    """FR-003: a bare name is a repository of the project's organisation."""
    config, problems = _gate({"landing": "should", "web*": "nit", "*": "blocking"})
    assert problems == []
    assert config.approval_gate_for("autop-dev/landing") == "should"
    assert config.approval_gate_for("Autop-Dev/Landing") == "should"
    assert config.approval_gate_for("autop-dev/web-app") == "nit"
    for foreign in ("other-org/landing", "other-org/web-app"):
        assert config.approval_gate_for(foreign) == "blocking"
    # Without a known organisation a bare key matches nothing.
    orgless, problems = projectconfig.parse(
        {"review": {"approval_gate": {"landing": "should"}}}
    )
    assert problems == [] and orgless.approval_gate_for("autop-dev/landing") == (
        "blocking"
    )


@pytest.mark.parametrize(
    "gate",
    [
        "major",
        2,
        {"": "should"},
        {1: "nit"},
        {"autop-dev/atc": "major"},
        {"*": 1},
        None,
    ],
)
def test_review_approval_gate_malformed_falls_back_to_blocking_with_one_problem(
    gate,
):
    config, problems = _gate(gate, skip_files=["*.lock"])
    assert config.review_approval_gate == "blocking"
    for repo in ("autop-dev/atc", "other-org/x"):
        assert config.approval_gate_for(repo) == "blocking"
    assert len(problems) == 1 and "review.approval_gate" in problems[0]
    assert config.review_skip_files == ("*.lock",)
    with pytest.raises(Rejected, match=r"review\.approval_gate"):
        projectconfig.validate(
            {"review": {"skip_files": ["*.lock"], "approval_gate": gate}},
            org_login="autop-dev",
        )


def test_example_configuration_resolves_blocking_everywhere():
    """FR-012 (S10): the complete control example configuration, vendored
    from autop-dev/control@6ed3012 examples/autop-project-config.json, sets
    no gate, parses and validates clean and resolves `blocking` everywhere."""
    raw = json.loads((FIXTURES / "control-example-config.json").read_text())
    assert "approval_gate" not in raw["review"]
    config, problems = projectconfig.parse(raw, org_login="autop-dev")
    assert problems == [] and config.review_approval_gate == "blocking"
    for repo in (*raw["question_mentions"], "other-org/x"):
        assert config.approval_gate_for(repo) == "blocking"
    assert projectconfig.validate(raw, org_login="autop-dev") == raw
    explicit = copy.deepcopy(raw)
    explicit["review"]["approval_gate"] = "blocking"
    assert projectconfig.parse(explicit, org_login="autop-dev") == (config, [])


# ── commit identity (control spec 027 US1) ───────────────────────────────────


def test_git_identity_is_accepted_and_kept():
    pair = {"name": "Acme Autopilot", "email": "autopilot@acme.example"}
    raw = {"git_identity": pair}
    assert projectconfig.validate(raw, org_login="acme") is raw
    cfg, problems = projectconfig.parse(raw, org_login="acme")
    assert problems == [] and cfg.git_identity == pair


@pytest.mark.parametrize(
    ("value", "what"),
    [
        ("Acme <autopilot@acme.example>", "must be an object"),
        (None, "must be an object"),
        ({"name": "Acme\ud800", "email": "a@acme.example"}, "valid Unicode text"),
        ({"name": "Acme", "email": "a@acme.example\udfff"}, "valid Unicode text"),
        ({"name": "Acme"}, "needs email"),
        ({"name": "Acme", "email": "a@acme.example", "signing": "x"}, "unknown"),
        ({"name": "  ", "email": "a@acme.example"}, "name must be a non-empty"),
        ({"name": "Acme", "email": "a@b@acme.example"}, "exactly one '@'"),
        ({"name": "Acme\nEvil", "email": "a@acme.example"}, "name must be one line"),
        ({"name": "Acme", "email": "a@acme.example\r"}, "email must be one line"),
        ({"name": "Acme\u0000", "email": "a@acme.example"}, "name must be one line"),
        ({"name": "Acme\tBot", "email": "a@acme.example"}, "name must be one line"),
        ({"name": "Acme <x", "email": "a@acme.example"}, "'<' '>'"),
        ({"name": "Acme", "email": "<a@acme.example>"}, "'<' '>'"),
        ({"name": "Acme\u2028Evil", "email": "a@acme.example"}, "name must be one"),
        ({"name": "\u202eredoC", "email": "a@acme.example"}, "name must be one"),
        ({"name": " . ", "email": "a@acme.example"}, "more than punctuation"),
        ({"name": "Acme", "email": "@acme.example"}, "exactly one '@'"),
        ({"name": "Acme", "email": "autopilot"}, "exactly one '@'"),
        ({"name": "A" * 101, "email": "a@acme.example"}, "at most 100"),
        ({"name": "Acme", "email": "a@" + "b" * 199}, "at most 200"),
        ({"name": 7, "email": "a@acme.example"}, "name must be a non-empty"),
    ],
)
def test_git_identity_rejects_each_bad_shape(value, what):
    cfg, problems = projectconfig.parse({"git_identity": value}, scope="config:")
    assert cfg.git_identity is None
    assert len(problems) == 1
    assert problems[0].startswith("config:git_identity") and what in problems[0]
    with pytest.raises(Rejected, match=r"invalid project config: config:git_identity"):
        projectconfig.validate({"git_identity": value}, org_login="acme")


def test_git_identity_absent_is_none():
    cfg, problems = projectconfig.parse({}, org_login="acme")
    assert problems == [] and cfg.git_identity is None
    assert ProjectConfig().git_identity is None


def test_git_identity_resolves_to_the_configured_pair_or_the_coder_bot():
    from atc.projectconfig import identity

    pair = {"name": "Acme Autopilot", "email": "autopilot@acme.example"}
    resolve = identity.resolve
    assert resolve({"git_identity": pair}, slug="autop-coder", bot_user_id=1) == pair
    bot = {
        "name": "autop-coder[bot]",
        "email": "334160847+autop-coder[bot]@users.noreply.github.com",
    }
    for config in (None, {}, {"git_identity": None}, {"git_identity": {"name": "x"}}):
        assert resolve(config, slug="autop-coder", bot_user_id=334160847) == bot


@pytest.mark.parametrize(
    ("model", "family"),
    [
        ("claude-opus-5-5", "opus"),
        ("Claude-Sonnet-5", "sonnet"),
        ("opus[1m]", "opus"),
        ("gpt-6.1-sol", "sol"),
        ("gpt-5.6-terra", "terra"),
        ("gpt-6-astra", "astra"),
        ("claude-opus", "opus"),
        ("opus-plus", "opus-plus"),
        ("", ""),
    ],
)
def test_normalise_model_reduces_versioned_ids_to_their_family(model, family):
    assert res.normalise_model(model) == family
