"""Control spec 087 US6: bounded runner tool reports at protocol 34."""

from __future__ import annotations

import pytest

from atc.protocol import RUNNER_TOOLS
from atc.store.runners import RunnerStore
from tests.conftest import requires_db
from tests.runnerworld import (
    BOB_REPO,
    BOBCO,
    _runner,
    _tenant,
)

pytestmark = requires_db

TOOLS = ["mobile-android", "mobile-ios"]
CHECKS = {"android-sdk": "ok", "xcode": "missing"}
VERSIONS = {"flutter": "3.24.5", "xcode": "16.1 (16B40)"}


def _detail(who, runner_id: str) -> dict:
    response = who.get(who.ws(f"/runners/{runner_id}"))
    assert response.status_code == 200, response.text
    return response.json()


def test_register_at_34_stores_and_returns_tools(runner_world):
    api, alice, project = runner_world
    info, runner = _runner(api, alice)

    response = runner.register(
        repos_ready=["acme/api", "acme/control"],
        tools_ready=TOOLS,
        tool_checks=CHECKS,
        tool_versions=VERSIONS,
    )

    assert response.status_code == 200, response.text
    returned = response.json()["capabilities"]
    assert {
        key: returned[key] for key in ("tools", "tool_checks", "tool_versions")
    } == {
        "tools": TOOLS,
        "tool_checks": CHECKS,
        "tool_versions": VERSIONS,
    }
    stored = RunnerStore(api.db, alice.workspace_id).runner(info["id"]).capabilities
    assert stored["tools"] == stored["reported"]["tools"] == TOOLS
    assert stored["tool_checks"] == stored["reported"]["tool_checks"] == CHECKS
    assert stored["tool_versions"] == stored["reported"]["tool_versions"] == VERSIONS
    returned = _detail(alice, info["id"])["capabilities"]
    assert {
        key: returned[key] for key in ("tools", "tool_checks", "tool_versions")
    } == {
        "tools": TOOLS,
        "tool_checks": CHECKS,
        "tool_versions": VERSIONS,
    }
    serving = alice.get(alice.ws(f"/projects/{project}/runners")).json()
    assert (
        next(row for row in serving if row["runner_id"] == info["id"])["tools"] == TOOLS
    )


def test_unknown_names_and_oversized_versions_dropped_not_rejected(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice)
    checks = {
        "invalid": "warning",
        "x" * 41: "ok",
        **{f"check-{index:02}": "ok" for index in range(20)},
        "overflow": "missing",
    }
    versions = {
        "x" * 41: "1",
        "oversized": "v" * 201,
        **{f"tool-{index:02}": str(index) for index in range(40)},
        "overflow": "41",
    }

    response = runner.register(
        tools_ready=[*(f"unknown-{index}" for index in range(11)), *reversed(TOOLS)],
        tool_checks=checks,
        tool_versions=versions,
    )

    assert response.status_code == 200, response.text
    caps = _detail(alice, info["id"])["capabilities"]
    assert caps["tools"] == TOOLS
    assert caps["tool_checks"] == {f"check-{index:02}": "ok" for index in range(20)}
    assert caps["tool_versions"] == {
        f"tool-{index:02}": str(index) for index in range(40)
    }


@pytest.mark.parametrize("invalid", [None, 42, 16.1, True, [], {}])
def test_non_string_tools_and_versions_dropped_not_rejected(runner_world, invalid):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice)

    response = runner.register(
        tools_ready=[invalid, *TOOLS],
        tool_versions={"flutter": invalid, "xcode": "16.1"},
    )

    assert response.status_code == 200, response.text
    stored = RunnerStore(api.db, alice.workspace_id).runner(info["id"]).capabilities
    for caps in (
        response.json()["capabilities"],
        stored,
        stored["reported"],
        _detail(alice, info["id"])["capabilities"],
    ):
        assert caps["tools"] == TOOLS
        assert caps["tool_versions"] == {"xcode": "16.1"}


def test_non_string_check_state_dropped_not_rejected(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice)

    response = runner.register(tool_checks={"xcode": None, "flutter": "ok"})

    assert response.status_code == 200, response.text
    assert _detail(alice, info["id"])["capabilities"]["tool_checks"] == {
        "flutter": "ok"
    }


def test_below_34_or_absent_keys_store_nothing(runner_world):
    api, alice, _ = runner_world
    old_info, old_runner = _runner(api, alice, "old")
    assert (
        old_runner.register(
            tools_ready=TOOLS, tool_checks=CHECKS, tool_versions=VERSIONS
        ).status_code
        == 200
    )
    old = old_runner.register(
        protocol_max=RUNNER_TOOLS - 1,
        tools_ready=TOOLS,
        tool_checks=CHECKS,
        tool_versions=VERSIONS,
    )
    plain_info, plain_runner = _runner(api, alice, "plain")
    assert (
        plain_runner.register(
            tools_ready=TOOLS, tool_checks=CHECKS, tool_versions=VERSIONS
        ).status_code
        == 200
    )
    plain = plain_runner.register()

    assert old.status_code == plain.status_code == 200
    for info in (old_info, plain_info):
        caps = _detail(alice, info["id"])["capabilities"]
        assert caps["tools"] == []
        assert caps["tool_checks"] == {}
        assert caps["tool_versions"] == {}


def test_policy_edit_keeps_reported_tools(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice)
    assert (
        runner.register(
            tools_ready=TOOLS, tool_checks=CHECKS, tool_versions=VERSIONS
        ).status_code
        == 200
    )

    response = alice.patch(
        alice.ws(f"/runners/{info['id']}"),
        json={"name": "renamed", "runtimes": ["claude"]},
    )

    assert response.status_code == 200, response.text
    caps = response.json()["capabilities"]
    assert caps["tools"] == TOOLS
    assert caps["tool_checks"] == CHECKS
    assert caps["tool_versions"] == VERSIONS


def test_foreign_workspace_runner_is_404(runner_world):
    api, alice, _ = runner_world
    bob, _ = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    info, runner = _runner(api, bob)
    assert (
        runner.register(
            repos_ready=["bobco/app"], tools_ready=TOOLS, tool_versions=VERSIONS
        ).status_code
        == 200
    )

    response = alice.get(alice.ws(f"/runners/{info['id']}"))

    assert response.status_code == 404
    listed = alice.get(alice.ws("/runners")).json()
    assert info["id"] not in {item["id"] for item in listed}


def test_plane_34_runner_33_negotiates_33(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice)

    response = runner.register(
        protocol_min=16,
        protocol_max=RUNNER_TOOLS - 1,
        repos_ready=["acme/api", "acme/control"],
        tools_ready=TOOLS,
    )

    assert response.status_code == 200, response.text
    assert response.json()["protocol"] == RUNNER_TOOLS - 1
    detail = _detail(alice, info["id"])
    assert detail["protocol"] == RUNNER_TOOLS - 1
    assert detail["capabilities"]["repos"] == ["acme/api", "acme/control"]
    assert detail["capabilities"]["tools"] == []
