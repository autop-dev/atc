"""Validate an authoring proposal (control spec 042 S4.1, FR-021).

The plane never trusts the runner's check of a turn result: before a
proposal is stored and again before it is filed, `validate` re-applies every
structural rule of `contracts/turn-result.md` and answers the failures by
item index and rule name (`items[2]: size_over_300`), or `[]` when the
proposal may be filed. Story, standalone and human-task bodies are limited to
4,096 bytes; epic bodies are limited to 6,144 bytes (spec 067). Pure: the
caller reads the pinned spec file at its sha and passes its text, or `None`
when it is unreadable.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from atc.human_evidence import has_human_evidence
from atc.projectconfig import policy
from atc.redact import redact_text

KINDS = ("epic", "story", "standalone")
PRIORITIES = ("P0", "P1", "P2", "P3")
CHILDREN = (2, 100)  # stories per epic; a proposal may hold several epics
TITLE_MAX = 200
STORY_BODY_MAX = 4096
EPIC_BODY_MAX = 6144
SIZE_MAX = 300
_SHA = re.compile(r"[0-9a-f]{40}")
_SPEC_PATH = re.compile(r"specs/([^/]+)/spec\.md")
_ANCHOR = re.compile(r"user-story-[1-9][0-9]*")
_BRANCH = re.compile(r"epic/[0-9]{3,}-[a-z0-9][a-z0-9-]*")
_REF = re.compile(r"([A-Za-z0-9-]+)/[A-Za-z0-9._-]+#[1-9][0-9]*")
# The skill's `## Size budget` section, up to the next heading of any level.
_BUDGET = re.compile(
    r"^##[ \t]+Size budget[ \t]*\r?$(.*?)(?=^\#{1,6}[ \t]|\Z)",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)
# `upper bound <= N`, and the skill's own `upper bound N <=300` wording. The
# first `upper bound` decides: a number running on (`300.5`, `300k`) is no
# bound at all, never its integer prefix.
_UPPER = re.compile(
    r"upper bound[ \t]*(?:<=[ \t]*)?(?:([0-9]++)(?!\w|[.,][0-9]))?", re.IGNORECASE
)
_DIGITS = 9  # longer bounds are unreadable, never converted


def body_max(kind: Any) -> int:
    return EPIC_BODY_MAX if kind == "epic" else STORY_BODY_MAX


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _strings(value: Any) -> Iterable[str]:
    """Every string in a JSON-like value, keys included."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            yield node
        elif isinstance(node, Mapping):
            stack.extend(str(k) for k in node)
            stack.extend(node.values())
        elif isinstance(node, list | tuple):
            stack.extend(node)


def redacts(value: Any) -> bool:
    """Whether redaction would alter any string in `value`: a token-looking
    value never reaches an issue (the contract's `redaction_would_alter`)."""
    return any(redact_text(t, max_len=len(t) + 1) != t for t in _strings(value))


def _budget(body: str) -> int | None:
    section = _BUDGET.search(body)
    upper = _UPPER.search(section.group(1)) if section else None
    if not upper or not upper.group(1):
        return None
    digits = upper.group(1).lstrip("0") or "0"
    return int(digits) if len(digits) <= _DIGITS else None


def pin_errors(spec: Mapping[str, Any], control: str) -> list[str]:
    """The pin's own shape: the control repository, a sha, a spec path."""
    errors = []
    repo = spec.get("repo")
    if not isinstance(repo, str) or repo.lower() != control.lower():
        errors.append("spec_repo")
    if not isinstance(spec.get("sha"), str) or not _SHA.fullmatch(spec["sha"]):
        errors.append("spec_sha")
    path = spec.get("path")
    if not isinstance(path, str) or not _SPEC_PATH.fullmatch(path) or ".." in path:
        errors.append("spec_path")
    return errors


def _spec_errors(spec: Any, control: str, spec_text: str | None) -> list[str]:
    if not isinstance(spec, Mapping):
        return ["spec_missing"]
    errors = pin_errors(spec, control)
    if spec_text is None:
        errors.append("spec_missing")  # unreadable at the pinned sha
    return errors


def _anchored(anchor: Any, spec_text: str) -> bool:
    """`user-story-N` declared as `<a id="user-story-N">` in the spec."""
    if not isinstance(anchor, str) or not _ANCHOR.fullmatch(anchor):
        return False
    return re.search(rf'<a\s+id="{anchor}"', spec_text) is not None


def _cycles(blockers: Mapping[int, set[int]]) -> set[int]:
    """Items on a blocked-by cycle within the proposal (self-blocking too)."""
    on_cycle: set[int] = set()
    for start in blockers:
        seen: set[int] = set()
        stack = list(blockers[start])
        while stack:
            node = stack.pop()
            if node == start:
                on_cycle.add(start)
                break
            if node not in seen:
                seen.add(node)
                stack.extend(blockers.get(node, ()))
    return on_cycle


def validate(
    proposal: Any,
    *,
    project_repos: Iterable[str],
    control: str,
    org: str,
    spec: Mapping[str, Any] | None,
    spec_text: str | None,
    inputs_problem: str | None = None,
) -> list[str]:
    """Every failing rule of S4.1, in item order; `[]` when filing may go on.
    `inputs_problem` is why the pinned feature's `inputs.json` fails the
    implement-time check (`spec_inputs`), read by the caller at the pin."""
    items = proposal.get("items") if isinstance(proposal, Mapping) else None
    if not isinstance(items, list) or not items:
        return ["invalid_json"]
    if not all(isinstance(item, Mapping) for item in items):
        return ["invalid_json"]
    if redacts({k: v for k, v in proposal.items() if k != "items"}):
        return ["redaction_would_alter"]
    allowed = {r.lower() for r in project_repos} | {control.lower()}
    # The no-spec fallback: no pin and no anchors (every item then says so).
    errors = _spec_errors(spec, control, spec_text) if spec else []
    if spec and spec_text is not None and inputs_problem:
        errors.append(f"spec_inputs: {inputs_problem}")
    if spec and spec_text is not None and not errors:
        spec_dir = _SPEC_PATH.fullmatch(spec["path"]).group(1)  # type: ignore[union-attr]
    else:
        spec_dir = None
    kinds = [item.get("kind") for item in items]
    children: dict[int, int] = {}
    blockers: dict[int, set[int]] = {}
    for i, item in enumerate(items):
        found: list[str] = []
        kind = item.get("kind")
        if (
            not _int(item.get("index"))
            or item["index"] != i
            or not isinstance(item.get("human", False), bool)
        ):
            found.append("invalid_json")
        if kind not in KINDS:
            found.append("unknown_kind")
        if str(item.get("repo", "")).lower() not in allowed:
            found.append("repo_outside_project")
        if item.get("priority") not in PRIORITIES:
            found.append("bad_priority")
        title = item.get("title")
        if (
            not isinstance(title, str)
            or not 1 <= len(title) <= TITLE_MAX
            or ("\n" in title or "\r" in title)
        ):
            found.append("bad_title")
        body = item.get("body")
        if not isinstance(body, str):
            found.append("invalid_json")
        elif len(body.encode("utf-8", "replace")) > body_max(kind):
            found.append("body_too_large")
        if item.get("human") is True and (
            not isinstance(body, str) or not has_human_evidence(body)
        ):
            found.append("human_intervention_missing")
        if redacts(item):
            found.append("redaction_would_alter")
        if "assignees" in item:
            assignees = item["assignees"]
            if not (
                isinstance(assignees, list)
                and len(assignees) <= 10
                and all(
                    isinstance(login, str)
                    and login.removeprefix("@").casefold() != policy.FILER
                    and policy.USER_LOGIN.fullmatch(login.removeprefix("@"))
                    for login in assignees
                )
            ):
                found.append("bad_assignee")
        parent = item.get("parent")
        if kind == "story" and parent is not None:  # at most one, an epic
            if (
                not _int(parent)
                or not 0 <= parent < len(items)
                or kinds[parent] != "epic"
            ):
                found.append("parent_not_epic")
            else:
                children[parent] = children.get(parent, 0) + 1
        elif kind != "story" and parent is not None:  # epics, standalone: none
            found.append("parent_not_epic")
        if kind == "epic":
            branch = item.get("integration_branch")
            if (
                not isinstance(branch, str)
                or not _BRANCH.fullmatch(branch)
                or (spec_dir is not None and branch != f"epic/{spec_dir}")
            ):
                found.append("bad_integration_branch")
        elif kind in KINDS and isinstance(body, str):
            bound = item.get("size_upper_bound")
            stated = _budget(body)
            if stated is None or not _int(bound) or stated != bound:
                found.append("size_budget_missing")
            elif bound > SIZE_MAX:
                found.append("size_over_300")
        refs = item.get("blocked_by")
        refs = [] if refs is None else refs
        mine: set[int] = set()
        for ref in refs if isinstance(refs, list) else [None]:
            if _int(ref) and 0 <= ref < len(items):
                mine.add(ref)
            elif not (isinstance(ref, str) and (m := _REF.fullmatch(ref))) or (
                m.group(1).lower() != org.lower()
            ):
                found.append("blocked_by_unknown")
                break
        blockers[i] = mine
        anchor = item.get("spec_anchor")
        if anchor is not None and not spec:
            found.append("spec_missing")
        elif spec and spec_text is not None and not _anchored(anchor, spec_text):
            found.append("anchor_missing")
        errors.extend(f"items[{i}]: {rule}" for rule in dict.fromkeys(found))
    cyclic = _cycles(blockers)
    errors.extend(f"items[{i}]: blocked_by_cycle" for i in sorted(cyclic))
    for i, kind in enumerate(kinds):
        if kind == "epic" and not CHILDREN[0] <= children.get(i, 0) <= CHILDREN[1]:
            errors.append(f"items[{i}]: epic_children_count")
    return errors
