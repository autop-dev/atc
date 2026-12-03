"""Allowlisted public-target facts for unified comment explanations (US12)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from atc.redact import redact_text

MAX_FACTS, MAX_FACT_TEXT = 32, 1000


class Fact(NamedTuple):
    id: str
    text: str
    source: str

    def packet(self) -> dict[str, str]:
        return self._asdict()


class Projection(NamedTuple):
    facts: tuple[Fact, ...]
    unavailable: tuple[str, ...]


def _text(value: Any, limit: int = MAX_FACT_TEXT) -> str:
    safe = redact_text(" ".join(str(value).split()), max_len=limit)
    return (
        safe.replace("<!--", "<\u200b!--")
        .replace("@", "@\u200b")
        .replace("](", "]\u200b(")[:limit]
    )


def _refs(repo: str, rows: Sequence[Mapping[str, Any]] | None) -> str | None:
    if rows is None:
        return None
    numbers = sorted(
        {
            row["number"]
            for row in rows
            if isinstance(row, Mapping)
            and str(row.get("repo") or "").casefold() == repo.casefold()
            and type(row.get("number")) is int
            and row["number"] > 0
        }
    )
    if not numbers:
        return "none"
    value = ", ".join(f"#{number}" for number in numbers[:MAX_FACTS])
    if len(numbers) > MAX_FACTS:
        value += f" (showing {MAX_FACTS} of {len(numbers)}; results incomplete)"
    return value


def project(
    repo: str,
    target: Mapping[str, Any],
    *,
    blockers: Sequence[Mapping[str, Any]] | None = None,
    links: Sequence[Mapping[str, Any]] | None = None,
    checks: Sequence[Mapping[str, Any]] | None = None,
    autop_outcomes: Sequence[Mapping[str, Any]] | None = None,
) -> Projection:
    """Return public facts; ``None`` means unobserved, while ``[]`` means none."""
    facts: list[Fact] = []
    unavailable: list[str] = []

    def add(fact_id: str, label: str, value: Any, source: str = "target") -> None:
        if value is None:
            unavailable.append(label.casefold())
        else:
            facts.append(Fact(fact_id, _text(f"{label}: {value}."), source))

    number = target.get("number")
    add(
        "target.identity",
        "Target",
        f"{repo}#{number}" if type(number) is int and number > 0 else None,
    )
    state = str(target.get("state") or "").strip().casefold()
    add("target.state", "Target state", state if state in {"open", "closed"} else None)
    labels = target.get("labels")
    names = None
    if isinstance(labels, list):
        names = sorted(
            {
                _text(row.get("name"), 100)
                for row in labels[:MAX_FACTS]
                if isinstance(row, Mapping) and row.get("name")
            },
            key=str.casefold,
        )
    add(
        "target.labels",
        "Labels",
        ", ".join(names) or "none" if names is not None else None,
    )
    add("target.blockers", "Native blockers", _refs(repo, blockers))
    add("target.links", "Native linked pull requests", _refs(repo, links))

    check_values = None
    if checks is not None:
        check_values = [
            f"{_text(row.get('name') or 'check', 100)}: "
            f"{_text(row.get('conclusion') or row.get('status') or 'unavailable', 40).casefold()}"
            for row in checks[:MAX_FACTS]
            if isinstance(row, Mapping)
        ]
    add(
        "target.checks",
        "Public checks",
        ", ".join(check_values) or "none" if check_values is not None else None,
        "checks",
    )
    outcome_values = None
    if autop_outcomes is not None:
        outcome_values = [
            f"{row.get('kind')}: {row.get('state')}"
            for row in autop_outcomes[:MAX_FACTS]
            if isinstance(row, Mapping)
            and row.get("kind") in {"code", "review"}
            and row.get("state") in {"completed", "blocked", "failed", "skipped"}
        ]
    add(
        "target.autop_outcomes",
        "Posted Autop outcomes",
        ", ".join(outcome_values) or "none" if outcome_values is not None else None,
        "autop_comment",
    )
    return Projection(tuple(facts), tuple(unavailable))
