"""Resolve console-filed issue assignees from a session and project policy."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atc.projectconfig import policy
from atc.store.authoring import Session


def filer(conn: Any, session: Session) -> str | None:
    """The creator's current login, falling back to the confirmer's login."""
    account = session.created_by or session.confirmed_by
    if account is None:
        return None
    row = conn.execute("SELECT login FROM tenants WHERE id = %s", (account,)).fetchone()
    return str(row["login"]) if row is not None else None


def for_item(
    item: Mapping[str, Any], setting: tuple[str, ...], filer_login: str | None
) -> list[str]:
    """Resolve one validated item's override, or the project setting."""
    if "assignees" not in item:
        return policy.resolve_assignees(setting, filer_login)
    raw = item["assignees"]
    if not isinstance(raw, list) or not all(isinstance(login, str) for login in raw):
        return []
    override = tuple(login.removeprefix("@") for login in raw)
    resolved: list[str] = []
    seen: set[str] = set()
    for login in override:
        if login.casefold() not in seen:
            resolved.append(login)
            seen.add(login.casefold())
    return resolved[:10]
