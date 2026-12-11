"""The saved starter is complete, valid, isolated, and independent of defaults."""

from atc import projectconfig
from atc.projectconfig import resolve, schema
from atc.projectconfig.starter import new_config
from atc.settings import AppSettings

CODER = AppSettings("coder", "1", "autop-coder", "unused", "unused", 123)


def test_starter_covers_settings_and_flows_with_a_five_minute_cadence():
    raw = new_config(CODER)
    # Repository-specific settings are deliberately absent from the starter.
    assert set(raw) - {"_help", "_examples"} == projectconfig.PROJECT_KEYS - {
        "read_repos",
        "runner_requires",
    }
    assert set(raw["agents"]["flows"]) == set(schema.FLOWS)
    assert set(raw["prompt_appends"]) == set(schema.FLOWS)
    assert projectconfig.validate(raw, org_login="acme") == raw
    cfg, problems = projectconfig.parse(raw, org_login="acme")
    assert not problems
    assert cfg.poll_minutes == 5
    assert "retro_hour" not in cfg.scheduler
    assert raw["limits"] == {
        "fix_attempts": 2,
        "pre_review_rounds": 6,
        "epic_finding_rounds": 10,
        "pre_review_attempts": 2,
        "review_attempts": 2,
        "reviewer_rounds": 2,
    }
    assert raw["review"]["feedback"] == {
        "humans": "write",
        "bots": {},
        "max_rounds_per_head": 2,
    }
    assert "feedback.bots" in raw["_help"]["review"]
    assert "copilot-pull-request-reviewer[bot]" in raw["_help"]["review"]
    assert "default {}; no external reviewers enabled" in raw["_help"]["review"]
    assert raw["_help"]["limits"] == (
        "fix_attempts: attempts per PR or epic for ci_fix, conflict_fix and "
        "epic_finalize (and consecutive crashes of one job) before Autop labels "
        "needs-human (default 2); pre_review_rounds: review-and-repair rounds on "
        "a draft before it is handed to review (default 6); epic_finding_rounds: "
        "rounds of filed bugs an epic finalize may raise before needs-human "
        "(default 10); pre_review_attempts: pre-review attempts on one unchanged "
        "PR head before needs-human (default 2); review_attempts: coder rounds "
        "answering a bot review before needs-human (default 2); reviewer_rounds: "
        "automatic Reviewer App reviews per PR before a forced re-review is "
        "required (default 2). Each 1\N{EN DASH}50."
    )
    assert cfg.automerge["target"] == []
    assert cfg.automerge["epic_finalize"] is None
    assert cfg.git_identity == {
        "name": "autop-coder[bot]",
        "email": "123+autop-coder[bot]@users.noreply.github.com",
    }
    assert raw["agents"]["flows"]["pre_review"]["effort"] == "high"
    assert resolve.pre_review_route(cfg)[0].model == "sonnet"
    assert resolve.purpose_config(cfg, "issue_authoring")[1] == ""


def test_starter_routes_do_not_depend_on_builtin_route_defaults(monkeypatch):
    cfg, _ = projectconfig.parse(new_config(CODER), org_login="acme")
    before = {flow: resolve.agent_config(cfg, flow) for flow in schema.FLOWS}
    monkeypatch.setitem(
        schema.DEFAULTS,
        "*",
        {"provider": "gemini", "model": "changed", "max_turns": 999},
    )
    for flow in schema.FLOWS:
        monkeypatch.setitem(schema.DEFAULTS, flow, {"max_turns": 999})
    assert {flow: resolve.agent_config(cfg, flow) for flow in schema.FLOWS} == before


def test_starter_instances_do_not_share_mutable_values():
    first = new_config(CODER)
    first["agents"]["flows"]["implement"]["model"] = "changed"
    first["automerge"]["restricted_paths"].clear()
    second = new_config(CODER)
    assert second["agents"]["flows"]["implement"]["model"] == "opus"
    assert second["automerge"]["restricted_paths"]
