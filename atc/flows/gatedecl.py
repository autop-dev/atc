"""The base branch's declaration of local and CI-only repository gates."""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass
from typing import Literal

from atc.github import queries

PATH = ".github/autop-gates.toml"
_TOP_KEYS = frozenset({"version", "gate"})
_GATE_KEYS = frozenset({"name", "run", "where", "ci_check", "why"})
MAX_BYTES = 16 * 1024
MAX_GATES = 50
# Upper bounds per string key; `name` and `run` count after strip.
_LIMITS = {"name": 80, "run": 500, "ci_check": 200, "why": 200}

log = logging.getLogger("atc.flows.gatedecl")


@dataclass(frozen=True)
class Gate:
    name: str
    run: str
    where: Literal["local", "ci"]
    ci_check: str | None
    why: str | None


@dataclass(frozen=True)
class Declaration:
    gates: tuple[Gate, ...]

    def local(self) -> tuple[Gate, ...]:
        return tuple(gate for gate in self.gates if gate.where == "local")

    def ci(self) -> tuple[Gate, ...]:
        return tuple(gate for gate in self.gates if gate.where == "ci")


def _text(
    value: object, location: str, *, required: bool = False, strip: bool = False
) -> tuple[str | None, str | None]:
    if value is None:
        return (None, f"{location}: required" if required else None)
    if not isinstance(value, str):
        return None, f"{location}: must be a string"
    text = value.strip() if strip else value
    key = location.rsplit(".", 1)[-1]
    if not text:
        return None, f"{location}: must not be empty"
    if len(text) > _LIMITS[key]:
        return None, f"{location}: must be at most {_LIMITS[key]} characters"
    return text, None


def parse(text: str) -> Declaration | str:
    """Parse version 1, returning the contract's first validation error."""
    if len(text.encode("utf-8", "surrogatepass")) > MAX_BYTES:
        return "file: larger than 16 KiB"
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return f"toml: {str(exc).splitlines()[0]}"

    version = document.get("version")
    if version is None:
        return "version: required"
    if type(version) is not int:
        return "version: must be an integer"
    if version != 1:
        return f"version: unsupported {version}"
    for key in document:
        if key not in _TOP_KEYS:
            return f"{key}: unknown key"

    entries = document.get("gate")
    if entries is None or entries == []:
        return "gate: required"
    if not isinstance(entries, list):
        return "gate: must be an array of tables"
    if len(entries) > MAX_GATES:
        return f"gate: at most {MAX_GATES} gates"

    gates: list[Gate] = []
    names: set[str] = set()
    for index, entry in enumerate(entries, 1):
        here = f"gate[{index}]"
        if not isinstance(entry, dict):
            return f"{here}: must be a table"
        for key in entry:
            if key not in _GATE_KEYS:
                return f"{here}.{key}: unknown key"

        name, error = _text(
            entry.get("name"), f"{here}.name", required=True, strip=True
        )
        if error:
            return error
        assert name is not None
        if name.casefold() in names:
            return f"{here}.name: duplicate"
        names.add(name.casefold())

        run, error = _text(entry.get("run"), f"{here}.run", required=True, strip=True)
        if error:
            return error
        assert run is not None
        # The command is rendered on one prompt line; a newline would let the
        # declaration inject its own prompt text.
        if "\n" in run or "\r" in run:
            return f"{here}.run: must be one line"
        if "\0" in run:
            return f"{here}.run: must not contain NUL"

        where = entry.get("where", "local")
        if not isinstance(where, str):
            return f"{here}.where: must be a string"
        if where not in ("local", "ci"):
            return f'{here}.where: must be "local" or "ci"'

        ci_check, error = _text(entry.get("ci_check"), f"{here}.ci_check")
        if error:
            return error
        if where == "ci" and ci_check is None:
            return f'{here}.ci_check: required when where = "ci"'
        if where == "local" and ci_check is not None:
            return f'{here}.ci_check: only for where = "ci"'

        why = entry.get("why")
        if why is not None and not isinstance(why, str):
            return f"{here}.why: must be a string"
        if why is not None and len(why) > _LIMITS["why"]:
            return f"{here}.why: must be at most {_LIMITS['why']} characters"
        gates.append(Gate(name, run, where, ci_check, why))

    declaration = Declaration(tuple(gates))
    if not declaration.local():
        return "gate: at least one local gate is required"
    return declaration


def read(
    apps, client, inst: int, repo: str, base_ref: str, *, token: str
) -> Declaration | None:
    """Read a declaration at the base ref; an unavailable read propagates."""
    text = queries.repo_file(apps, client, inst, repo, PATH, base_ref, token=token)
    if text is None:
        return None
    result = parse(text)
    if isinstance(result, str):
        log.debug("invalid gate declaration for %s at %s: %s", repo, base_ref, result)
        return None
    return result
