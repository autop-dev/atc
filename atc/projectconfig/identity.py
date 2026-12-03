"""The commit identity of a project's jobs (control spec 027 US1).

`git_identity` is an optional project config key: `{"name", "email"}`, the
author and committer of every commit a job makes. Absent, the plane sends the
Coder App's bot account, whose noreply address links the commit to the bot on
GitHub — never the runner machine's identity. The pair is public (it is in
every commit) but is still never logged (FR-020).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from typing import Any

BOT_EMAIL = "{user_id}+{slug}[bot]@users.noreply.github.com"
_KEYS = frozenset({"name", "email"})
_LIMITS = {"name": 100, "email": 200}
# Git strips these from the ends of an ident and refuses one left empty.
_GIT_CRUD = " .,:;<>\"\\'"
# Control and format characters, line and paragraph separators.
_HIDDEN = frozenset({"Cc", "Cf", "Zl", "Zp"})
ABSENT = object()  # the key is missing; an explicit null is refused


def validate(scope: str, raw: Any, problems: list[str]) -> dict[str, str] | None:
    """The configured pair, or None (ABSENT, or one problem appended)."""
    if raw is ABSENT:
        return None
    if not isinstance(raw, dict):
        return _bad(scope, " must be an object with name and email", problems)
    if set(raw) != _KEYS:
        extra = sorted(map(str, set(raw) - _KEYS))
        missing = sorted(_KEYS - set(raw))
        what = f" has unknown keys {extra}" if extra else f" needs {missing[0]}"
        return _bad(scope, what, problems)
    for key in ("name", "email"):
        value = raw[key]
        if not isinstance(value, str) or not value.strip():
            return _bad(scope, f".{key} must be a non-empty string", problems)
        # A lone surrogate has no UTF-8 form: PostgreSQL cannot store it.
        if any(unicodedata.category(c) == "Cs" for c in value):
            return _bad(scope, f".{key} must be valid Unicode text", problems)
        # A control character (NUL, CR, LF, …) breaks the runner's environment
        # and git's ident line; git reserves the angle brackets around email.
        if any(c in "<>" or unicodedata.category(c) in _HIDDEN for c in value):
            return _bad(
                scope,
                f".{key} must be one line without control characters or '<' '>'",
                problems,
            )
        if len(value) > _LIMITS[key]:
            return _bad(
                scope, f".{key} must be at most {_LIMITS[key]} characters", problems
            )
    if not raw["name"].strip(_GIT_CRUD):
        return _bad(scope, ".name must hold more than punctuation", problems)
    local, at, domain = raw["email"].partition("@")
    if not at or "@" in domain or not local.strip() or not domain.strip():
        return _bad(scope, ".email must contain exactly one '@'", problems)
    return {"name": raw["name"], "email": raw["email"]}


def _bad(scope: str, what: str, problems: list[str]) -> None:
    problems.append(f"{scope}git_identity{what}; ignored")
    return None


def resolve(
    config: Mapping[str, Any] | None, *, slug: str, bot_user_id: int
) -> dict[str, str]:
    """The identity a job commits as: the project's, else the Coder bot's."""
    raw = (config or {}).get("git_identity", ABSENT)
    configured = validate("", raw, [])
    if configured is not None:
        return configured
    return {
        "name": f"{slug}[bot]",
        "email": BOT_EMAIL.format(user_id=bot_user_id, slug=slug),
    }
