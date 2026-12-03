"""An epic's coordinated release set, the pure half (control spec 012).

A multi-repository epic (typically atc + runner + web, its spec and epic
issue in control) integrates on one shared `epic/<slug>` name in every
affected repository and releases as a set: one release PR per repository,
the epic finished only when all of them merged.

* `parse_order` — the epic body's optional `Release order: atc → runner →
  web` line, resolved against the release repositories (full names or bare
  repository names). Each repository waits for every one before it; a
  repository the line does not name is unconstrained.
* `waits` — what one repository's release still waits for: a predecessor
  whose release PR has not merged, or whose merge commit's checks (CI and
  its deploy job) are not all green yet.
* `render` — the one marked status table the plane keeps on the epic and on
  every open release PR: it names the epic and each sibling release PR with
  its state, so the set is visible from every member.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

RELEASE_ORDER_RE = re.compile(r"^\s*Release order:(.*)$", re.IGNORECASE | re.MULTILINE)
_SEPARATOR_RE = re.compile(r"\s*(?:→|->|=>|>|,)\s*")


def marker(epic_ref: str) -> str:
    return f"<!-- autop-epic-release {epic_ref} -->"


def parse_order(body: str, targets: list[str]) -> tuple[list[str], str | None]:
    """([], None) without the line; the resolved order, or ([], why) when a
    named repository is not one of the release repositories, is ambiguous,
    or is named twice."""
    m = RELEASE_ORDER_RE.search(body or "")
    if m is None:
        return [], None
    tokens = [
        t.strip(" `.")
        for t in _SEPARATOR_RE.split(m.group(1).strip())
        if t.strip(" `.")
    ]
    order: list[str] = []
    for token in tokens:
        low = token.lower()
        found = [t for t in targets if t.lower() == low] or [
            t for t in targets if t.split("/")[-1].lower() == low
        ]
        if len(found) != 1:
            return [], (
                f"its `Release order:` names `{token}`, which is not exactly one "
                f"of its release repositories ({', '.join(targets)})"
            )
        if found[0] in order:
            return [], f"its `Release order:` names `{found[0]}` twice"
        order.append(found[0])
    if not order:
        return [], "its `Release order:` line names no repository"
    return order, None


def predecessors(order: list[str], repo: str) -> list[str]:
    return order[: order.index(repo)] if repo in order else []


def waits(order: list[str], repo: str, states: Mapping[str, Mapping]) -> list[str]:
    """The predecessors `repo`'s release still waits for (merged and
    deployed is done; anything else, including unknown, waits)."""
    out = []
    for before in predecessors(order, repo):
        s = states.get(before) or {}
        if s.get("state") != "merged" or not s.get("deployed"):
            out.append(before)
    return out


def _line(repo: str, s: Mapping, waiting: list[str]) -> str:
    pr = f"{repo}#{s['pr']}" if s.get("pr") else ""
    state = s.get("state")
    if state == "merged":
        done = "deployed" if s.get("deployed") else "deploy pending"
        return f"- [x] `{repo}` — {pr} merged, {done}"
    if state == "open":
        text = f"- [ ] `{repo}` — {pr} open, awaiting approval"
    elif state == "closed":
        text = f"- [ ] `{repo}` — {pr} closed without merging"
    elif state == "missing":
        text = f"- [ ] `{repo}` — integration branch missing"
    elif state == "waiting":
        text = f"- [ ] `{repo}` — story PR not opened yet"
    else:
        text = f"- [ ] `{repo}` — release PR not opened yet"
    if waiting:
        text += f"; merge waits for {', '.join(f'`{w}`' for w in waiting)}"
    return text


def render(
    epic_ref: str,
    branch: str,
    targets: list[str],
    order: list[str],
    states: Mapping[str, Mapping],
) -> str:
    done = sum(1 for t in targets if (states.get(t) or {}).get("state") == "merged")
    lines = [
        f"**Epic release** of {epic_ref} from `{branch}`: {done} of "
        f"{len(targets)} repositories released.",
        "",
        *(_line(t, states.get(t) or {}, waits(order, t, states)) for t in targets),
        "",
    ]
    if order:
        lines.append("Release order: " + " → ".join(f"`{r}`" for r in order) + ".")
    lines.append(
        f"The epic closes when every release PR (or direct story PR) has merged. "
        f"Merges still need "
        f"operator approval. Kept up to date by Autop.\n\n{marker(epic_ref)}"
    )
    return "\n".join(lines)
