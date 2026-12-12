"""Flow routes for job packets, and the provider circuits they carry.

The plane resolves a project's routing (D33) and ships it as the runner's
`FlowRoute` (`runner/autop_runner/executor/routing.py`): the full tier, the
optional cheap tier, the fallback chain, the implement wall clock, and the
route identities whose provider circuit is open. The runner applies the core's
tiering and fallback rules to exactly that and never writes circuit state.

Resolution is `atc.projectconfig.resolve` (the core's resolver). The gates the
core applied where it dispatched are applied here, where the plane builds the
job, so an unusable route refuses the job instead of queueing work no runner
may run:

* implement — `purpose_config` (dispatcher.py 13934: "invalid implement
  route"); cheap and fallback tiers are re-checked by the runner at provider
  granularity, as in the core's `run_flow_agent.invoke`;
* pr_review — opt-in: no runtime named by a flow layer means review is off
  (app.py 279 `agent_config(project, "pr_review").provider`);
* pre_review — `pre_review_route` (off, or refused when it matches implement).
* issue_authoring — `purpose_config` (the project's native Claude or Codex
  route, high reasoning filled where unset; strongest defaults are guidance,
  not an eligibility rule); no cheap tier or fallbacks.
* audit — claude or codex only, with `think-hard` / `high` filled where the
  configuration sets no reasoning; an explicit `thinking: none` is kept
  (spec 035).

Provider circuits (dispatcher.py `_open_provider_circuit` 10591,
`_provider_circuit` 10572) are in PostgreSQL per workspace and project, keyed
by route identity. They are *opened* from the runner's `provider_exhausted`
telemetry and *read* when a job is claimed — not when it is built — because a
job can sit queued past a circuit opening or closing, and the core consulted
the circuit at run time.
"""

from __future__ import annotations

from typing import Any

from atc.db import Rejected
from atc.projectconfig import ProjectConfig
from atc.projectconfig import resolve as res

ROUTE_KEYS = ("route", "fix_route")


def _high_reasoning(cfg: ProjectConfig, tier: res.AgentConfig) -> res.AgentConfig:
    """Spec 035 FR-002: `think-hard` on claude, `high` on codex, only where
    the tier resolved no reasoning of its own; a configured `thinking: none`
    wins (US1 scenario 2)."""
    return res.high_reasoning(cfg, "audit", tier)


def flow_route(cfg: ProjectConfig, flow: str) -> dict[str, Any]:
    """The wire `FlowRoute` for one flow of one project (circuits filled at
    claim time)."""
    if flow == "implement":
        full, reason = res.purpose_config(cfg, "implement")
        if full is None:
            raise Rejected(f"invalid implement route: {reason}")
    elif flow == "pr_review":
        full = res.agent_config(cfg, "pr_review")
        if not full.provider:
            raise Rejected(
                "PR review is not configured for this project "
                "(agents.flows.pr_review names no runtime)"
            )
    elif flow == "pre_review":
        full, reason = res.pre_review_route(cfg)
        if full is None:
            raise Rejected(
                f"pre-review disabled ({reason or 'not configured for this project'})"
            )
        effort = res.pre_review_effort(cfg)

        def tier_wire(tier: res.AgentConfig) -> dict[str, Any]:
            return {**tier.wire(), "effort": effort}

        return {
            "flow": flow,
            "full": tier_wire(full),
            "cheap": None,
            "fallbacks": [tier_wire(f) for f in res.fallback_configs(cfg, flow)],
            "open_circuits": [],
            "timeout_seconds": None,
        }
    elif flow in {"retro", "epic_human_followups"}:
        # C11: Claude is tool-free; Codex runs without an execution environment.
        # Neither analyst may use coding tiers or provider fallbacks (the
        # post-release analysis of spec 023 is the same isolated analyst).
        full = res.agent_config(cfg, flow)
        if full.provider not in {"claude", "codex"} or full.backend:
            raise Rejected(f"{flow} requires a native claude or codex analyst")
        if full.provider == "codex" and full.extra_args:
            raise Rejected(f"codex {flow} extra_args cannot override analyst isolation")
        return {
            "flow": flow,
            "full": full.wire(),
            "cheap": None,
            "fallbacks": [],
            "open_circuits": [],
            "timeout_seconds": None,
        }
    elif flow == "issue_authoring":
        # Spec 062: the project's native route with high reasoning filled where
        # unset. The chat has no cheap tier or fallback.
        full, reason = res.purpose_config(cfg, flow)
        if full is None:
            raise Rejected(reason)
        return {
            "flow": flow,
            "full": full.wire(),
            "cheap": None,
            "fallbacks": [],
            "open_circuits": [],
            "timeout_seconds": None,
        }
    elif flow == "audit":
        # Spec 035 FR-001/FR-002: the project's own route with high reasoning
        # where the configuration sets none; no cheap tier for an analysis.
        # A fallback the primary would be refused for (refused at save; a
        # stored config is read tolerantly) is skipped, never run as the audit.
        full = res.agent_config(cfg, "audit")
        reason = res.audit_error(full)
        if reason:
            raise Rejected(reason)
        fallbacks = [
            _high_reasoning(cfg, f).wire()
            for f in res.fallback_configs(cfg, flow)
            if not res.audit_error(f)
        ]
        return {
            "flow": flow,
            "full": _high_reasoning(cfg, full).wire(),
            "cheap": None,
            "fallbacks": fallbacks,
            "open_circuits": [],
            "timeout_seconds": None,
        }
    else:
        full = res.agent_config(cfg, flow)
    cheap = res.cheap_config(cfg, flow)
    return {
        "flow": flow,
        "full": full.wire(),
        "cheap": cheap.wire() if cheap is not None else None,
        "fallbacks": [f.wire() for f in res.fallback_configs(cfg, flow)],
        "open_circuits": [],
        "timeout_seconds": cfg.implement_timeout() if flow == "implement" else None,
    }


def with_open_circuits(
    packet: dict[str, Any], identities: list[str], runner_runtimes=()
) -> dict:
    """The packet with every route's `open_circuits` set to the circuits open
    now. Only routes with fallbacks consult circuits (the core's
    `circuits_enabled`), but the list is the same for every route."""
    out = dict(packet)
    for key in ROUTE_KEYS:
        route = out.get(key)
        if isinstance(route, dict) and "full" in route:
            out[key] = {
                **route,
                "open_circuits": sorted(identities),
                "runner_runtimes": sorted(runner_runtimes),
            }
    if isinstance(out.get("pre_review"), dict):
        out["pre_review"] = with_open_circuits(
            out["pre_review"], identities, runner_runtimes
        )
    return out
