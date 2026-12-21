"""Keep every forge operation behind ``atc.github``."""

import ast
from dataclasses import dataclass
from pathlib import Path

RAW_OPERATIONS = {
    "request",
    "graphql",
    "graphql_aliases",
    "paginate",
    "paginate_list",
    "get_capped",
}
PERMANENT = "sign-in and intake, not forge operations"


@dataclass(frozen=True)
class Allowance:
    count: int
    reason: str = ""


@dataclass(frozen=True)
class RawCall:
    line: int
    operation: str


ALLOWANCE = {
    "flows/epic_release.py": Allowance(6),
    "flows/boardsnap.py": Allowance(5),
    "flows/epic_routing.py": Allowance(4),
    "flows/sweep.py": Allowance(4),
    "flows/epic.py": Allowance(3),
    "flows/main_ci.py": Allowance(3),
    "orphans.py": Allowance(3),
    "actions.py": Allowance(2),
    "flows/implementation_hold.py": Allowance(2),
    "flows/read_repos.py": Allowance(2),
    "flows/setup_actions.py": Allowance(2),
    "authoring_actions.py": Allowance(1),
    "autop_blocker_task.py": Allowance(1),
    "epic_finding_task.py": Allowance(1),
    "human_followup_task.py": Allowance(1),
    "incident_task.py": Allowance(1),
    "flows/audit_actions.py": Allowance(1),
    "flows/declared_gates.py": Allowance(1),
    "flows/intake.py": Allowance(1),
    "flows/issue_mention.py": Allowance(1),
    "flows/reap.py": Allowance(1),
    "flows/reconcile.py": Allowance(1),
    "auth/oauth.py": Allowance(4, PERMANENT),
    "webhook_recovery.py": Allowance(2, PERMANENT),
}


def scan(source: str) -> list[RawCall]:
    found = []
    for node in ast.walk(ast.parse(source)):
        function = node.func if isinstance(node, ast.Call) else None
        if not isinstance(function, ast.Attribute):
            continue
        receiver = ast.get_source_segment(source, function.value) or ""
        if function.attr in RAW_OPERATIONS and (
            "github" in receiver.lower() or receiver in {"client", "gh"}
        ):
            found.append(RawCall(node.lineno, function.attr))
    return sorted(found, key=lambda call: (call.line, call.operation))


def scan_token_mints(source: str) -> list[RawCall]:
    """Find direct App token mints; calls through the package seam are safe."""
    found = []
    for node in ast.walk(ast.parse(source)):
        function = node.func if isinstance(node, ast.Call) else None
        if not isinstance(function, ast.Attribute):
            continue
        if function.attr != "installation_token":
            continue
        if isinstance(function.value, ast.Name) and function.value.id == "repo_auth":
            continue
        found.append(RawCall(node.lineno, function.attr))
    return sorted(found, key=lambda call: call.line)


def allowance_errors(
    calls: dict[str, list[RawCall]], allowance: dict[str, Allowance]
) -> list[str]:
    errors = []
    for path in sorted(set(calls) | set(allowance)):
        found = calls.get(path, [])
        allowed = allowance.get(path)
        details = ", ".join(f"line {call.line} {call.operation}" for call in found)
        if allowed is None:
            errors.append(f"{path}: {details} (no allowance)")
        elif len(found) > allowed.count:
            errors.append(
                f"{path}: {details} (above allowance {allowed.count}: {len(found)})"
            )
        elif len(found) < allowed.count:
            errors.append(
                f"{path}: below allowance: lower it from {allowed.count} to {len(found)}"
            )
    return errors


def _tree_calls() -> dict[str, list[RawCall]]:
    root = Path(__file__).parents[1] / "atc"
    found = {}
    for path in root.rglob("*.py"):
        relative = path.relative_to(root).as_posix()
        if relative.startswith("github/"):
            continue
        calls = scan(path.read_text())
        if calls:
            found[relative] = calls
    return found


def _tree_token_mints() -> dict[str, list[RawCall]]:
    root = Path(__file__).parents[1] / "atc"
    found = {}
    for path in root.rglob("*.py"):
        relative = path.relative_to(root).as_posix()
        if relative.startswith("github/"):
            continue
        calls = scan_token_mints(path.read_text())
        if calls:
            found[relative] = calls
    return found


def test_tree_matches_allowance():
    assert allowance_errors(_tree_calls(), ALLOWANCE) == []


def test_no_installation_token_outside_package():
    assert _tree_token_mints() == {}


def test_token_rule_flags_a_mint():
    source = 'svc.apps["atc"].installation_token(123)\n'
    assert scan_token_mints(source) == [RawCall(1, "installation_token")]


def test_count_above_allowance_fails():
    calls = {"flows/new.py": scan("gh.request()\ngh.graphql()\n")}
    assert allowance_errors(calls, {"flows/new.py": Allowance(1)}) == [
        "flows/new.py: line 1 request, line 2 graphql (above allowance 1: 2)"
    ]


def test_file_without_allowance_fails():
    calls = {"flows/new.py": scan("client.paginate_list()\n")}
    assert allowance_errors(calls, {}) == [
        "flows/new.py: line 1 paginate_list (no allowance)"
    ]


def test_count_below_allowance_fails():
    calls = {"flows/new.py": scan("gh.request()\n")}
    assert allowance_errors(calls, {"flows/new.py": Allowance(2)}) == [
        "flows/new.py: below allowance: lower it from 2 to 1"
    ]


def test_permanent_entries_carry_reason():
    permanent = {path: item for path, item in ALLOWANCE.items() if item.reason}
    assert permanent == {
        "auth/oauth.py": Allowance(4, PERMANENT),
        "webhook_recovery.py": Allowance(2, PERMANENT),
    }


def test_aliased_and_multiline_calls_are_counted():
    source = """\
github_alias = client
github_alias.graphql(
    query,
    variables,
)
gh.paginate_list(
    path,
)
"""
    assert scan(source) == [RawCall(2, "graphql"), RawCall(6, "paginate_list")]
